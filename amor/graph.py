"""Sparse Directed Fact-Mediated Tripartite Graph (Entity <-> Fact <-> Record),
Personalized PageRank solver, Slot-Verified Supersession Redirect, and Matched HippoRAG 2 control.
"""
from __future__ import annotations

from collections import defaultdict
import math
from typing import Mapping, Sequence

import numpy as np
from scipy import sparse

from amor.text import (
    SurfaceEntityMatcher,
    fact_key,
    filter_alias_map,
    normalize_text,
    normalize_triple,
)
from amor.types import AMORConfig, CompiledMemory, FactTriple, Record, RelationSpec


def sparse_ppr(
    adjacency: sparse.csr_matrix,
    personalization: np.ndarray,
    *,
    alpha: float = 0.70,
    tol: float = 1e-6,
    max_iter: int = 100,
) -> tuple[np.ndarray, int, float]:
    """Solve pi = alpha * T^T @ pi + (1 - alpha) * v via sparse power iteration.

    Dangling nodes (zero out-degree) teleport to `personalization`, preserving unit L1 mass.
    """
    v = np.asarray(personalization, dtype=np.float64)
    v_sum = float(v.sum())
    if v_sum <= 0.0 or not math.isfinite(v_sum):
        raise ValueError("Personalization vector must have positive finite sum")
    v = v / v_sum

    row_sums = np.asarray(adjacency.sum(axis=1), dtype=np.float64).ravel()
    inv_deg = np.divide(1.0, row_sums, out=np.zeros_like(row_sums), where=row_sums > 0.0)
    dangling = row_sums <= 0.0
    adj_t = adjacency.T.tocsr()

    pi = v.copy()
    resid = 1.0
    iters = 0
    for it in range(1, max_iter + 1):
        iters = it
        dangling_mass = float(pi[dangling].sum()) if np.any(dangling) else 0.0
        nxt = alpha * (adj_t @ (inv_deg * pi)) + (alpha * dangling_mass + (1.0 - alpha)) * v
        resid = float(np.abs(nxt - pi).sum())
        pi = nxt
        if resid < tol:
            break
    return pi, iters, resid


class FactMediatedGraph:
    """Query-Attentive Sparse Directed Tripartite Graph (Entity <-> Fact <-> Record).

    Node layout:
      [0 .. n_rec - 1]                         : source records
      [n_rec .. n_rec + n_ent - 1]             : canonical entities
      [n_rec + n_ent .. n_rec + n_ent + n_f -1]: active retained atomic facts

    Key structural properties:
      - Multi-hop reasoning traverses atomic Entity <-> Fact edges weighted by
        query-conditioned canonical relation similarity and subject/object roles,
        avoiding multi-topic chunk pooling diffusion.
      - Fact -> Record edges emit accumulated Push mass back to source records.
      - Record -> Fact edges use query-attentive softmax(tau * cos(q, f)) over the
        active retained facts inside each record, focusing Pull anchor mass onto
        only the query-relevant facts of dense chunks.
      - Superseded facts are excluded from active nodes and indexed strictly for
        Slot-Verified Supersession Redirect.
    """

    def __init__(
        self,
        memory: CompiledMemory,
        fact_str_to_idx: Mapping[str, int],
        rel_str_to_idx: Mapping[str, int],
        *,
        config: AMORConfig | None = None,
    ) -> None:
        self.config = config or AMORConfig()
        self.records: tuple[Record, ...] = memory.records
        self.record_id_to_idx: dict[str, int] = {r.record_id: i for i, r in enumerate(self.records)}
        self.n_rec = len(self.records)
        self.rel_schema: dict[str, RelationSpec] = dict(memory.relation_schema)
        self.entity_aliases: dict[str, str] = filter_alias_map(memory.entity_aliases)

        # Build canonical entity vocabulary & active fact arrays
        self.ent_to_id: dict[str, int] = {}
        self.facts: list[FactTriple] = []
        self.rec_to_fids: list[list[int]] = [[] for _ in range(self.n_rec)]
        self.canon_fact_to_fids: dict[tuple[str, str, str], list[int]] = defaultdict(list)
        self.active_slot_entries: dict[tuple[str, str], list[tuple[int, int]]] = defaultdict(list)

        f_sid: list[int] = []
        f_oid: list[int] = []
        f_rec: list[int] = []
        f_rel: list[int] = []
        f_vec: list[int] = []
        retained_norm_by_rec: list[set[tuple[str, str, str]]] = [set() for _ in range(self.n_rec)]

        for fact in memory.retained_facts:
            rec_idx = self.record_id_to_idx.get(fact.record_id)
            if rec_idx is None:
                continue
            s_raw, r_raw, o_raw = normalize_triple(fact.as_list())
            retained_norm_by_rec[rec_idx].add((s_raw, r_raw, o_raw))
            cs, cr, co, role = self.canonicalize_triple(fact.as_list())
            if role == "discourse" or not cs or not co:
                continue
            sid = self.ent_to_id.setdefault(cs, len(self.ent_to_id))
            oid = self.ent_to_id.setdefault(co, len(self.ent_to_id))
            crel_idx = rel_str_to_idx.get(cr, 0)
            fvec_idx = fact_str_to_idx.get(fact_key(fact.as_list()), -1)
            fid = len(self.facts)
            self.facts.append(fact)
            self.rec_to_fids[rec_idx].append(fid)
            self.canon_fact_to_fids[(cs, cr, co)].append(fid)
            if fvec_idx >= 0:
                self.active_slot_entries[(cs, cr)].append((rec_idx, fvec_idx))
            f_sid.append(sid)
            f_oid.append(oid)
            f_rec.append(rec_idx)
            f_rel.append(crel_idx)
            f_vec.append(fvec_idx)

        self.n_ent = len(self.ent_to_id)
        self.n_fact = len(self.facts)
        self.n_nodes = self.n_rec + self.n_ent + self.n_fact

        # Entity document frequency over ALL non-discourse extracted facts + slot-verified supersession pointers
        ent_all_recs: dict[int, set[int]] = defaultdict(set)
        self.sup_facts_by_rec: dict[int, list[tuple[int, list[tuple[int, int]]]]] = defaultdict(list)

        for fact in memory.raw_facts:
            rec_idx = self.record_id_to_idx.get(fact.record_id)
            if rec_idx is None:
                continue
            s_raw, r_raw, o_raw = normalize_triple(fact.as_list())
            cs, cr, co, role = self.canonicalize_triple(fact.as_list())
            if role == "discourse":
                continue
            if cs in self.ent_to_id:
                ent_all_recs[self.ent_to_id[cs]].add(rec_idx)
            if co in self.ent_to_id:
                ent_all_recs[self.ent_to_id[co]].add(rec_idx)
            if (s_raw, r_raw, o_raw) not in retained_norm_by_rec[rec_idx]:
                entries = self.active_slot_entries.get((cs, cr))
                if entries and all(tr != rec_idx for tr, _ in entries):
                    old_fv = fact_str_to_idx.get(fact_key(fact.as_list()), -1)
                    if old_fv >= 0:
                        self.sup_facts_by_rec[rec_idx].append((old_fv, list(entries)))

        self.ent_doc_freq = np.array(
            [max(1, len(ent_all_recs[e])) for e in range(self.n_ent)], dtype=np.float64
        )

        # Vectorized sparse edge index arrays for fast per-query assembly
        self.f_sid = np.asarray(f_sid, dtype=np.int32)
        self.f_oid = np.asarray(f_oid, dtype=np.int32)
        self.f_rec = np.asarray(f_rec, dtype=np.int32)
        self.f_rel = np.asarray(f_rel, dtype=np.int32)
        self.f_vec = np.asarray(f_vec, dtype=np.int32)

        s_nodes = self.n_rec + self.f_sid
        o_nodes = self.n_rec + self.f_oid
        f_nodes = self.n_rec + self.n_ent + np.arange(self.n_fact, dtype=np.int32)
        self._efr_base_rows = np.concatenate([s_nodes, f_nodes, o_nodes, f_nodes, f_nodes])
        self._efr_base_cols = np.concatenate([f_nodes, s_nodes, f_nodes, o_nodes, self.f_rec])
        self._efr_f_nodes = f_nodes

        self.surface_matcher = SurfaceEntityMatcher(
            self.ent_to_id, self.ent_doc_freq, self.entity_aliases
        )

    def canonicalize_triple(self, triple: Sequence[str]) -> tuple[str, str, str, str]:
        s, r, o = normalize_triple(triple)
        spec = self.rel_schema.get(r)
        cr = spec.canonical if spec else r
        role = spec.role if spec else "content"
        return self.entity_aliases.get(s, s), cr, self.entity_aliases.get(o, o), role

    def topology_summary(self) -> dict[str, float | int]:
        """Return node, edge, and average degree statistics for this sparse EFR graph."""
        n_undirected_edges = 3 * self.n_fact
        return dict(
            records=self.n_rec,
            entities=self.n_ent,
            active_facts=self.n_fact,
            total_nodes=self.n_nodes,
            undirected_edges=n_undirected_edges,
            avg_degree=round(2.0 * n_undirected_edges / max(1, self.n_nodes), 2),
        )

    def detect_stale_targets(self, rec_idx: int, query_fact_sims: np.ndarray) -> list[int] | None:
        """Return superseding target record indices iff `rec_idx` matches query via a superseded fact
        whose active replacement in the same canonical slot also strongly matches the query.
        """
        sups = self.sup_facts_by_rec.get(rec_idx)
        if not sups or len(query_fact_sims) == 0:
            return None
        cfg = self.config
        best_sup_sim = -1.0
        best_targets: list[int] | None = None
        for old_fv, tgt_entries in sups:
            sc_old = float(query_fact_sims[old_fv])
            if sc_old < cfg.stale_min_sim or sc_old <= best_sup_sim:
                continue
            valid_tgts = sorted({
                tr for tr, tfv in tgt_entries if float(query_fact_sims[tfv]) >= sc_old - cfg.stale_target_margin
            })
            if valid_tgts:
                best_sup_sim = sc_old
                best_targets = valid_tgts
        if not best_targets:
            return None

        active_fids = self.rec_to_fids[rec_idx]
        valid_fvecs = [self.f_vec[fid] for fid in active_fids if self.f_vec[fid] >= 0]
        best_act_sim = float(query_fact_sims[valid_fvecs].max()) if valid_fvecs else -1.0
        if best_sup_sim >= best_act_sim - cfg.stale_active_margin:
            return best_targets
        return None

    def redirect_pull_scores(
        self, scores: Mapping[int, float], query_fact_sims: np.ndarray
    ) -> tuple[dict[int, float], int]:
        """Transfer Pull anchor mass from stale records along slot-verified supersession pointers."""
        out = dict(scores)
        n_redir = 0
        cfg = self.config
        for rec_idx, sc in list(scores.items()):
            if sc <= cfg.stale_min_pull_score:
                continue
            targets = self.detect_stale_targets(rec_idx, query_fact_sims)
            if targets:
                n_redir += 1
                moved = cfg.stale_transfer_ratio * sc
                out[rec_idx] = (1.0 - cfg.stale_transfer_ratio) * sc
                share = moved / len(targets)
                for tgt in targets:
                    out[tgt] = max(out.get(tgt, 0.0), min(1.0, out.get(tgt, 0.0) + share))
        return out, n_redir

    def redirect_ranked_list(self, rec_list: Sequence[int], query_fact_sims: np.ndarray) -> list[int]:
        """Replace query-stale records in a ranked list (e.g., BM25) with their active replacements."""
        out: list[int] = []
        seen: set[int] = set()
        for rec_idx in rec_list:
            targets = self.detect_stale_targets(rec_idx, query_fact_sims)
            candidates = targets if targets else [rec_idx]
            for c in candidates:
                if c not in seen:
                    seen.add(c)
                    out.append(c)
        return out[: len(rec_list)]

    def build_query_matrix(
        self,
        rel_sim_norm: np.ndarray,
        query_fact_sims: np.ndarray,
    ) -> sparse.csr_matrix:
        """Assemble the query-conditioned sparse directed EFR adjacency matrix."""
        cfg = self.config
        if self.n_fact == 0:
            return sparse.csr_matrix((self.n_nodes, self.n_nodes), dtype=np.float64)

        g_rel = cfg.gamma_relation_floor + (1.0 - cfg.gamma_relation_floor) * rel_sim_norm[self.f_rel]
        base_vals = np.concatenate([
            g_rel * cfg.subj_to_fact_weight,
            g_rel * cfg.fact_to_subj_weight,
            g_rel * cfg.obj_to_fact_weight,
            g_rel * cfg.fact_to_obj_weight,
            np.full(self.n_fact, cfg.fact_to_record_weight, dtype=np.float64),
        ])

        # Vectorized per-record softmax attention for Record -> Fact anti-leakage gate
        if len(query_fact_sims) > 0:
            raw_f_sims = np.where(
                self.f_vec >= 0, query_fact_sims[np.maximum(self.f_vec, 0)], 0.0
            ).astype(np.float64)
        else:
            raw_f_sims = np.zeros(self.n_fact, dtype=np.float64)

        scaled = cfg.tau_record_to_fact * raw_f_sims
        rec_max = np.full(self.n_rec, -1e9, dtype=np.float64)
        np.maximum.at(rec_max, self.f_rec, scaled)
        exps = np.exp(scaled - rec_max[self.f_rec])
        rec_sum = np.zeros(self.n_rec, dtype=np.float64)
        np.add.at(rec_sum, self.f_rec, exps)
        r2f_vals = np.divide(exps, rec_sum[self.f_rec], out=np.zeros_like(exps), where=rec_sum[self.f_rec] > 0.0)

        rows = np.concatenate([self._efr_base_rows, self.f_rec])
        cols = np.concatenate([self._efr_base_cols, self._efr_f_nodes])
        vals = np.concatenate([base_vals, r2f_vals])
        return sparse.coo_matrix((vals, (rows, cols)), shape=(self.n_nodes, self.n_nodes)).tocsr()


def build_hipporag2_graph(
    graph: FactMediatedGraph,
    entity_vecs: np.ndarray,
    *,
    synonymy_threshold: float = 0.80,
    synonymy_topk: int = 100,
) -> tuple[sparse.csr_matrix, dict[str, float | int]]:
    """Construct the matched HippoRAG 2 undirected graph (fact + passage + synonymy edges)
    over the exact same records and retained facts for controlled comparison.
    """
    n_rec, n_ent = graph.n_rec, graph.n_ent
    n_nodes = n_rec + n_ent
    edge_weights: dict[tuple[int, int], float] = defaultdict(float)

    for sid, oid, rec_idx in zip(graph.f_sid, graph.f_oid, graph.f_rec, strict=True):
        sid_i, oid_i, rec_i = int(sid), int(oid), int(rec_idx)
        if sid_i != oid_i:
            u, v = (n_rec + sid_i, n_rec + oid_i) if sid_i < oid_i else (n_rec + oid_i, n_rec + sid_i)
            edge_weights[(u, v)] += 1.0
        edge_weights[(rec_i, n_rec + sid_i)] = 1.0
        edge_weights[(rec_i, n_rec + oid_i)] = 1.0

    n_syn = 0
    if n_ent >= 2 and len(entity_vecs) == n_ent:
        k_eff = min(synonymy_topk + 1, n_ent)
        bs = 1024
        for start in range(0, n_ent, bs):
            end = min(n_ent, start + bs)
            sims = entity_vecs[start:end] @ entity_vecs.T
            top_idx = np.argpartition(-sims, kth=k_eff - 1, axis=1)[:, :k_eff]
            for off in range(end - start):
                i = start + off
                for j in top_idx[off]:
                    j = int(j)
                    sc = float(sims[off, j])
                    if j == i or sc < synonymy_threshold:
                        continue
                    u, v = (n_rec + i, n_rec + j) if i < j else (n_rec + j, n_rec + i)
                    if (u, v) not in edge_weights:
                        edge_weights[(u, v)] = sc
                        n_syn += 1

    rows, cols, vals = [], [], []
    for (u, v), w in edge_weights.items():
        rows.extend((u, v))
        cols.extend((v, u))
        vals.extend((w, w))
    matrix = sparse.coo_matrix((vals, (rows, cols)), shape=(n_nodes, n_nodes)).tocsr()
    stats = dict(
        total_nodes=n_nodes,
        undirected_edges=len(edge_weights),
        synonymy_edges=n_syn,
        avg_degree=round(2.0 * len(edge_weights) / max(1, n_nodes), 2),
    )
    return matrix, stats
