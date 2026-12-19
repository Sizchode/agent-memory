"""AMORHarness: Unified Push-Based Memory Recommendation Harness for frozen LLMs.

Implements both:
  - Full AMOR v2 Harness (`use_reranker=True` / injected `reranker` or `QuerySignals.pull_scores`):
      Pull-Saturation-Calibrated Pure-PPR over the Query-Attentive Directed EFR Graph
      with Slot-Verified Supersession Redirect and Non-Displacing Context Compilation.
  - Zero-Reranker AMOR v2 (`use_reranker=False` / no reranker):
      Same Clean Memory + Directed EFR Graph + Supersession Redirect + BM25 RRF fusion.

Also satisfies `baseline.base.MemoryBaseline` (`build`, `retrieve`, `close`) so AMOR v2 plugs
directly into `main.py` and `experiments/runner.py`.
"""
from __future__ import annotations

from collections import defaultdict
import json
from pathlib import Path
from time import perf_counter
from typing import Mapping, Sequence

import numpy as np

from amor.compiler import MemoryCompiler, load_compiled_memory, save_compiled_memory
from amor.context import ContextCompiler
from amor.graph import FactMediatedGraph, sparse_ppr
from amor.text import (
    fact_key,
    fuse_rrf,
    minmax_normalize,
    normalize_text,
    normalize_triple,
    parse_json_object,
)
from amor.types import (
    AMORConfig,
    ChatCompleter,
    CompiledMemory,
    Embedder,
    FactTriple,
    QuerySignals,
    Record,
    Reranker,
    RetrievalResult,
)
from baseline.base import RetrievedItem
from baseline.bm25 import BM25Baseline, _tokenize

OPENIE_EXTRACTION_PROMPT = """Extract concise atomic factual triples (subject, relation, object) from the given text record.
Return ONLY valid JSON: {"triples": [["subject", "relation", "object"], ...]}.
Keep entities concrete and self-contained; omit empty or malformed triples."""

FACT_SELECTION_PROMPT = """Select only the candidate facts that are directly relevant to answering the question.
Return ONLY valid JSON: {"selected_ids": [int, ...]}. If none are relevant, return {"selected_ids": []}."""


class AMORHarness:
    """Deep module exposing AMOR v2 Push-Based Memory Recommendation behind a small interface."""

    def __init__(
        self,
        *,
        embedder: Embedder,
        completer: ChatCompleter | None = None,
        reranker: Reranker | None = None,
        config: AMORConfig | None = None,
        use_reranker: bool = True,
        rerank_pool_size: int = 50,
        save_dir: str | Path | None = None,
    ) -> None:
        self.embedder = embedder
        self.completer = completer
        self.reranker = reranker
        self.config = config or AMORConfig()
        self.use_reranker = use_reranker
        self.rerank_pool_size = rerank_pool_size
        self.save_dir = Path(save_dir) if save_dir is not None else None

        self.memory: CompiledMemory | None = None
        self.graph: FactMediatedGraph | None = None
        self.context_compiler: ContextCompiler | None = None
        self._bm25: BM25Baseline | None = None

        self._rec_vecs: np.ndarray = np.zeros((0, 0), dtype=np.float32)
        self._fact_vecs: np.ndarray = np.zeros((0, 0), dtype=np.float32)
        self._rel_vecs: np.ndarray = np.zeros((0, 0), dtype=np.float32)
        self._fact_str_to_idx: dict[str, int] = {}
        self._rel_str_to_idx: dict[str, int] = {}

    @classmethod
    def from_compiled_memory(
        cls,
        memory: CompiledMemory,
        *,
        embedder: Embedder,
        completer: ChatCompleter | None = None,
        reranker: Reranker | None = None,
        config: AMORConfig | None = None,
        use_reranker: bool = True,
        precomputed_embeddings: Mapping[str, np.ndarray | Sequence[str]] | None = None,
    ) -> AMORHarness:
        """Instantiate and index a harness directly from a `CompiledMemory` (with optional cached vectors)."""
        harness = cls(
            embedder=embedder,
            completer=completer,
            reranker=reranker,
            config=config,
            use_reranker=use_reranker,
        )
        harness.load_memory(memory, precomputed_embeddings=precomputed_embeddings)
        return harness

    @classmethod
    def from_artifact_dir(
        cls,
        directory: str | Path,
        *,
        embedder: Embedder,
        completer: ChatCompleter | None = None,
        reranker: Reranker | None = None,
        config: AMORConfig | None = None,
        use_reranker: bool = True,
    ) -> AMORHarness:
        """Load a saved `CompiledMemory` directory (and optional `embeddings.npz`) into a ready harness."""
        path = Path(directory)
        memory = load_compiled_memory(path)
        emb_path = path / "embeddings.npz"
        precomputed = None
        if emb_path.exists():
            data = np.load(emb_path, allow_pickle=True)
            precomputed = {
                "rec_vecs": np.asarray(data["rec_vecs"], dtype=np.float32),
                "fact_vecs": np.asarray(data["fact_vecs"], dtype=np.float32),
                "rel_vecs": np.asarray(data["rel_vecs"], dtype=np.float32),
                "fact_strings": data["fact_strings"].tolist(),
                "rel_strings": data["rel_strings"].tolist(),
            }
        return cls.from_compiled_memory(
            memory,
            embedder=embedder,
            completer=completer,
            reranker=reranker,
            config=config,
            use_reranker=use_reranker,
            precomputed_embeddings=precomputed,
        )

    def build(
        self,
        memory_items: Sequence[str],
        *,
        timestamps: Sequence[str | None] | None = None,
        extracted_facts: Sequence[FactTriple] | None = None,
        retention_policy: str = "conflict_verified",
    ) -> None:
        """Satisfies `MemoryBaseline.build`: compile source strings into an indexed AMOR v2 store."""
        records = [
            Record(
                record_id=f"rec-{i}",
                text=text,
                position=i,
                timestamp=timestamps[i] if timestamps is not None else None,
            )
            for i, text in enumerate(memory_items)
        ]
        if extracted_facts is None:
            extracted_facts = self._extract_triples(records)
        compiler = MemoryCompiler(embedder=self.embedder, completer=self.completer, config=self.config)
        compiled = compiler.compile(records, extracted_facts, retention_policy=retention_policy)
        self.load_memory(compiled)
        if self.save_dir is not None:
            self.save(self.save_dir)

    def save(self, directory: str | Path) -> Path:
        """Persist compiled memory artifacts and dense embedding caches for zero-rebuild reloads."""
        if self.memory is None:
            raise RuntimeError("Harness is not indexed; call build() or load_memory() before save().")
        target = save_compiled_memory(self.memory, directory)
        fact_strings = [s for s, _ in sorted(self._fact_str_to_idx.items(), key=lambda kv: kv[1])]
        rel_strings = [s for s, _ in sorted(self._rel_str_to_idx.items(), key=lambda kv: kv[1])]
        np.savez(
            target / "embeddings.npz",
            rec_vecs=self._rec_vecs,
            fact_vecs=self._fact_vecs,
            rel_vecs=self._rel_vecs,
            fact_strings=np.asarray(fact_strings, dtype=object),
            rel_strings=np.asarray(rel_strings, dtype=object),
        )
        return target

    def ingest(
        self,
        new_records: Sequence[Record],
        new_facts: Sequence[FactTriple] | None = None,
        *,
        retention_policy: str = "conflict_verified",
    ) -> dict:
        """Incrementally ingest a chronological stream batch and refresh graph indices."""
        if self.memory is None:
            raise RuntimeError("Call build() or load_memory() before ingest()")
        facts = self._extract_triples(new_records) if new_facts is None else new_facts
        compiler = MemoryCompiler(embedder=self.embedder, completer=self.completer, config=self.config)
        updated, inc_stats = compiler.ingest_batch(
            self.memory, new_records, facts, retention_policy=retention_policy
        )
        self.load_memory(updated)
        return inc_stats

    def load_memory(
        self,
        memory: CompiledMemory,
        *,
        precomputed_embeddings: Mapping[str, np.ndarray | Sequence[str]] | None = None,
    ) -> None:
        """Index a `CompiledMemory` into BM25, dense vector caches, EFR graph, and ContextCompiler."""
        self.memory = memory
        texts = [r.text for r in memory.records]
        self._bm25 = BM25Baseline()
        self._bm25.build(texts)

        if precomputed_embeddings is not None:
            self._rec_vecs = np.asarray(precomputed_embeddings["rec_vecs"], dtype=np.float32)
            self._fact_vecs = np.asarray(precomputed_embeddings["fact_vecs"], dtype=np.float32)
            self._rel_vecs = np.asarray(precomputed_embeddings["rel_vecs"], dtype=np.float32)
            self._fact_str_to_idx = {s: i for i, s in enumerate(precomputed_embeddings["fact_strings"])}
            self._rel_str_to_idx = {s: i for i, s in enumerate(precomputed_embeddings["rel_strings"])}
        else:
            fact_strings: dict[str, int] = {}
            rel_strings: dict[str, int] = {}
            for fact in memory.raw_facts:
                s, r, o = normalize_triple(fact.as_list())
                spec = memory.relation_schema.get(r)
                if spec and spec.role == "discourse":
                    continue
                fact_strings.setdefault(str((s, r, o)), len(fact_strings))
                cr = spec.canonical if spec else r
                rel_strings.setdefault(cr, len(rel_strings))
                rel_strings.setdefault(r, len(rel_strings))
            for fact in memory.retained_facts:
                s, r, o = normalize_triple(fact.as_list())
                spec = memory.relation_schema.get(r)
                if spec and spec.role == "discourse":
                    continue
                fact_strings.setdefault(str((s, r, o)), len(fact_strings))
                cr = spec.canonical if spec else r
                rel_strings.setdefault(cr, len(rel_strings))
                rel_strings.setdefault(r, len(rel_strings))

            f_list = list(fact_strings.keys())
            r_list = list(rel_strings.keys())
            self._fact_str_to_idx = fact_strings
            self._rel_str_to_idx = rel_strings
            self._rec_vecs = self._encode_safe(texts)
            self._fact_vecs = self._encode_safe(f_list)
            self._rel_vecs = self._encode_safe(r_list)

        self.graph = FactMediatedGraph(
            memory, self._fact_str_to_idx, self._rel_str_to_idx, config=self.config
        )
        self.context_compiler = ContextCompiler(self.graph, config=self.config)

    def recommend(
        self,
        query: str,
        top_k: int = 5,
        *,
        signals: QuerySignals | None = None,
    ) -> RetrievalResult:
        """Run full AMOR v2 recommendation and return structured diagnostics + compiled context."""
        if self.graph is None or self.context_compiler is None or self._bm25 is None:
            raise RuntimeError("Harness is not indexed; call build() or load_memory() first.")

        cfg = self.config
        graph = self.graph
        n_rec = graph.n_rec
        k_eff = min(top_k, n_rec)
        if k_eff == 0:
            return RetrievalResult(query, (), (), (), 0.0, 0.0, 0.0, 0, 0.0, 0, None)

        sig = signals or QuerySignals()
        q_vec = (
            np.asarray(sig.query_embedding, dtype=np.float32).reshape(-1)
            if sig.query_embedding is not None
            else self._encode_safe([query])[0]
        )
        q_rec_sims = self._rec_vecs @ q_vec if len(self._rec_vecs) > 0 else np.zeros(n_rec, dtype=np.float32)
        q_fact_sims = self._fact_vecs @ q_vec if len(self._fact_vecs) > 0 else np.zeros(0, dtype=np.float32)
        q_rel_sims = self._rel_vecs @ q_vec if len(self._rel_vecs) > 0 else np.zeros(0, dtype=np.float32)
        fact_sim_norm = minmax_normalize(q_fact_sims) if len(q_fact_sims) > 0 else np.zeros(0)
        rel_sim_norm = minmax_normalize(q_rel_sims) if len(q_rel_sims) > 0 else np.zeros(0)

        # 1. Staleness-redirected BM25 top-K
        q_toks = _tokenize(query)
        bm_scores = [self._bm25._score(q_toks, row) for row in self._bm25._tokens]
        bm25_raw = [i for i in sorted(range(n_rec), key=lambda i: (-bm_scores[i], i))[:k_eff] if bm_scores[i] > 0]
        bm25_redir = graph.redirect_ranked_list(bm25_raw, q_fact_sims)

        # 2. Entity + Fact seeds (from injected accepted facts, FilterLLM, or empty-selection fallback)
        accepted = sig.accepted_facts
        if accepted is None:
            accepted = self._select_query_facts(query, q_fact_sims)
        a_ent, f_seed = self._build_seeds(query, accepted, q_fact_sims, fact_sim_norm)

        # 3. Build query-conditioned sparse directed EFR matrix
        adj_efr = graph.build_query_matrix(rel_sim_norm, q_fact_sims)

        # 4. Determine Pull channel: Full Harness (Reranker Pull anchors) vs Zero-Reranker (Dense + BM25)
        raw_pull: dict[int, float] | None = None
        if self.use_reranker:
            if sig.pull_scores is not None:
                raw_pull = dict(sig.pull_scores)
            elif self.reranker is not None:
                raw_pull = self._score_pull_candidates(query, q_rec_sims, bm_scores)

        t0 = perf_counter()
        if raw_pull is not None:
            rr_redir, n_redir = graph.redirect_pull_scores(raw_pull, q_fact_sims)
            rr_sorted = sorted(rr_redir.items(), key=lambda kv: (-kv[1], kv[0]))
            s_q = float(rr_sorted[k_eff - 1][1]) if len(rr_sorted) >= k_eff else 0.0
            beta_q = max(cfg.beta_min, min(cfg.beta_max, s_q))
            alpha_q = cfg.alpha_max * (1.0 - cfg.saturation_damping_slope * s_q)
            bridge_k = int(round(cfg.bridge_fact_max * (1.0 - s_q)))

            top_anchors = rr_sorted[: cfg.pull_anchor_top_m]
            r_prior = np.zeros(n_rec, dtype=np.float64)
            if top_anchors:
                weights = np.array(
                    [(p * p) / (1.0 + cfg.rank_decay * rk) for rk, (_, p) in enumerate(top_anchors)],
                    dtype=np.float64,
                )
                if weights.sum() > 1e-12:
                    weights /= weights.sum()
                else:
                    weights = np.array([1.0 / (rk + 1) for rk in range(len(top_anchors))], dtype=np.float64)
                    weights /= weights.sum()
                for (rec_idx, _), w in zip(top_anchors, weights, strict=True):
                    r_prior[rec_idx] = w

            pers = self._make_personalization(a_ent, f_seed, r_prior, beta_q)
            pi, iters, _ = sparse_ppr(adj_efr, pers, alpha=alpha_q, tol=cfg.ppr_tol, max_iter=cfg.ppr_max_iter)
            ms = (perf_counter() - t0) * 1000.0

            rec_ids = np.argsort(-pi[:n_rec], kind="stable")[:k_eff].tolist()
            rec_scores = [float(pi[i]) for i in rec_ids]
            pi_facts = pi[n_rec + graph.n_ent :]
            context = self.context_compiler.render(
                rec_ids,
                rec_scores,
                q_fact_sims,
                pull_probs=rr_redir,
                neighbor_gate=cfg.neighbor_confidence_gate,
                pi_facts=pi_facts,
                bridge_budget=bridge_k,
            )
            return RetrievalResult(
                query=query,
                record_indices=tuple(rec_ids),
                record_scores=tuple(rec_scores),
                context_items=tuple(context),
                pull_saturation=s_q,
                alpha_used=alpha_q,
                beta_used=beta_q,
                ppr_iterations=iters,
                ppr_milliseconds=ms,
                stale_redirects=n_redir,
                fact_scores=pi_facts,
            )

        # Zero-Reranker AMOR v2 path (Dense Pull Prior + Supersession Redirect + Directed EFR + BM25 RRF)
        b_q = minmax_normalize(q_rec_sims)
        top_dense = np.argsort(-b_q, kind="stable")[: min(20, n_rec)]
        b_dict = {int(i): float(b_q[i]) for i in top_dense}
        b_redir, n_redir = graph.redirect_pull_scores(b_dict, q_fact_sims)
        b_q_redir = b_q.copy()
        for idx_k, sc_v in b_redir.items():
            b_q_redir[idx_k] = sc_v

        top_m = np.argsort(-b_q_redir, kind="stable")[: min(cfg.pull_anchor_top_m, n_rec)]
        d_sharp = np.zeros(n_rec, dtype=np.float64)
        d_vals = np.maximum(0.0, b_q_redir[top_m]) ** 2
        if d_vals.sum() > 1e-12:
            d_sharp[top_m] = d_vals / float(d_vals.sum())
        else:
            d_sharp[top_m] = 1.0 / max(1, len(top_m))

        pers = self._make_personalization(a_ent, f_seed, d_sharp, cfg.beta_norr)
        pi, iters, _ = sparse_ppr(adj_efr, pers, alpha=cfg.alpha_norr, tol=cfg.ppr_tol, max_iter=cfg.ppr_max_iter)
        ms = (perf_counter() - t0) * 1000.0

        efr_top = np.argsort(-pi[:n_rec], kind="stable")[:k_eff].tolist()
        fused = fuse_rrf(
            [efr_top, bm25_redir], top_k=k_eff, kappa=cfg.rrf_kappa, weights=[cfg.norr_push_weight, 1.0]
        )
        rec_ids = [idx for idx, _ in fused]
        rec_scores = [sc for _, sc in fused]
        pi_facts = pi[n_rec + graph.n_ent :]
        context = self.context_compiler.render(
            rec_ids,
            rec_scores,
            q_fact_sims,
            pull_probs=None,
            neighbor_gate=None,
            pi_facts=pi_facts,
            bridge_budget=cfg.bridge_fact_max,
        )
        return RetrievalResult(
            query=query,
            record_indices=tuple(rec_ids),
            record_scores=tuple(rec_scores),
            context_items=tuple(context),
            pull_saturation=0.0,
            alpha_used=cfg.alpha_norr,
            beta_used=cfg.beta_norr,
            ppr_iterations=iters,
            ppr_milliseconds=ms,
            stale_redirects=n_redir,
            fact_scores=pi_facts,
        )

    def retrieve(self, query: str, top_k: int = 5) -> list[RetrievedItem]:
        """Satisfies `MemoryBaseline.retrieve`: return rendered `RetrievedItem` context."""
        return list(self.recommend(query, top_k=top_k).context_items)

    def close(self) -> None:
        """Satisfies `MemoryBaseline.close`."""
        return None

    def _encode_safe(self, texts: Sequence[str]) -> np.ndarray:
        if not texts:
            return np.zeros((0, 0), dtype=np.float32)
        vecs = np.asarray(self.embedder.encode(texts), dtype=np.float32)
        norms = np.linalg.norm(vecs, axis=1, keepdims=True)
        return np.divide(vecs, np.maximum(norms, 1e-12), dtype=np.float32)

    def _extract_triples(self, records: Sequence[Record]) -> list[FactTriple]:
        if self.completer is None or not records:
            return []
        msgs = [
            [
                {"role": "system", "content": OPENIE_EXTRACTION_PROMPT},
                {"role": "user", "content": rec.text},
            ]
            for rec in records
        ]
        resps, _, _ = self.completer.complete_batch(msgs, max_tokens=1024)
        out: list[FactTriple] = []
        for rec, resp in zip(records, resps, strict=True):
            obj = parse_json_object(resp)
            if not obj or not isinstance(obj.get("triples"), list):
                continue
            for item in obj["triples"]:
                if isinstance(item, (list, tuple)) and len(item) == 3 and all(isinstance(x, str) for x in item):
                    s, r, o = item[0].strip(), item[1].strip(), item[2].strip()
                    if s and r and o:
                        out.append(FactTriple(s, r, o, rec.record_id))
        return out

    def _select_query_facts(
        self, query: str, q_fact_sims: np.ndarray, top_candidates: int = 10
    ) -> tuple[tuple[str, str, str], ...]:
        assert self.graph is not None
        if self.completer is None or self.graph.n_fact == 0 or len(q_fact_sims) == 0:
            return ()
        act_sims = np.where(
            self.graph.f_vec >= 0, q_fact_sims[np.maximum(self.graph.f_vec, 0)], -1.0
        )
        top_fids = np.argsort(-act_sims, kind="stable")[: min(top_candidates, self.graph.n_fact)].tolist()
        cands = [dict(id=i, fact=self.graph.facts[fid].as_list()) for i, fid in enumerate(top_fids)]
        resps, _, _ = self.completer.complete_batch(
            [
                [
                    {"role": "system", "content": FACT_SELECTION_PROMPT},
                    {"role": "user", "content": json.dumps(dict(question=query, candidates=cands), ensure_ascii=False)},
                ]
            ],
            max_tokens=128,
        )
        obj = parse_json_object(resps[0]) if resps else None
        selected: list[tuple[str, str, str]] = []
        if obj and isinstance(obj.get("selected_ids"), list):
            for idx in obj["selected_ids"]:
                if isinstance(idx, int) and 0 <= idx < len(top_fids):
                    f = self.graph.facts[top_fids[idx]]
                    selected.append((f.subject, f.relation, f.obj))
        return tuple(selected)

    def _score_pull_candidates(
        self, query: str, q_rec_sims: np.ndarray, bm_scores: Sequence[float]
    ) -> dict[int, float]:
        assert self.graph is not None and self.reranker is not None
        n_rec = self.graph.n_rec
        pool_k = min(self.rerank_pool_size, n_rec)
        dense_ids = np.argsort(-q_rec_sims, kind="stable")[:pool_k].tolist()
        bm_ids = sorted(range(n_rec), key=lambda i: (-bm_scores[i], i))[:pool_k]
        cand_ids = list(dict.fromkeys(dense_ids + bm_ids))[: self.rerank_pool_size]
        texts = [self.graph.records[i].text for i in cand_ids]
        probs = self.reranker.score(query, texts)
        return {idx: float(p) for idx, p in zip(cand_ids, probs, strict=True)}

    def _build_seeds(
        self,
        query: str,
        accepted: Sequence[Sequence[str]],
        q_fact_sims: np.ndarray,
        fact_sim_norm: np.ndarray,
    ) -> tuple[np.ndarray, np.ndarray]:
        assert self.graph is not None
        cfg = self.config
        graph = self.graph
        ent_scores: dict[int, list[float]] = defaultdict(list)
        f_seed = np.zeros(graph.n_fact, dtype=np.float64)

        for tri in accepted:
            cs, cr, co, role = graph.canonicalize_triple(tri)
            if role == "discourse":
                continue
            fvec_idx = self._fact_str_to_idx.get(fact_key(tri))
            fscore = float(fact_sim_norm[fvec_idx]) if (fvec_idx is not None and len(fact_sim_norm) > 0) else 0.5
            for e_str in (cs, co):
                eid = graph.ent_to_id.get(e_str)
                if eid is not None:
                    ent_scores[eid].append(fscore)
            for fid in graph.canon_fact_to_fids.get((cs, cr, co), ()):
                f_seed[fid] = max(f_seed[fid], fscore)

        a_ent = np.zeros(graph.n_ent, dtype=np.float64)
        if ent_scores:
            ranked = sorted(
                ((eid, (sum(vs) / len(vs)) / graph.ent_doc_freq[eid]) for eid, vs in ent_scores.items()),
                key=lambda pair: (-pair[1], pair[0]),
            )
            for eid, sc in ranked[: cfg.max_selected_entities]:
                a_ent[eid] = sc

        if not accepted:
            if graph.n_fact > 0 and len(q_fact_sims) > 0:
                act_sims = np.where(graph.f_vec >= 0, q_fact_sims[np.maximum(graph.f_vec, 0)], -1.0)
                for fid in np.argsort(-act_sims, kind="stable")[:3]:
                    sc = float(act_sims[fid])
                    if sc >= cfg.empty_fact_sim_threshold:
                        f_seed[fid] = max(f_seed[fid], sc)
                        sid_f, oid_f = int(graph.f_sid[fid]), int(graph.f_oid[fid])
                        a_ent[sid_f] = max(a_ent[sid_f], 0.5 * sc / graph.ent_doc_freq[sid_f])
                        a_ent[oid_f] = max(a_ent[oid_f], 0.5 * sc / graph.ent_doc_freq[oid_f])
            for eid, _ in graph.surface_matcher.match(query):
                a_ent[eid] = max(a_ent[eid], 0.85 / graph.ent_doc_freq[eid])
        else:
            for eid, surface in graph.surface_matcher.match(query):
                if a_ent[eid] == 0.0 and len(surface.split()) >= 2 and graph.ent_doc_freq[eid] <= 4:
                    a_ent[eid] = 0.20 / graph.ent_doc_freq[eid]

        nz = np.flatnonzero(a_ent > 0.0)
        if len(nz) > cfg.max_total_entities:
            keep = nz[np.argsort(-a_ent[nz], kind="stable")[: cfg.max_total_entities]]
            mask = np.zeros_like(a_ent, dtype=bool)
            mask[keep] = True
            a_ent[~mask] = 0.0
        return a_ent, f_seed

    def _make_personalization(
        self, a_ent: np.ndarray, f_seed: np.ndarray, r_prior: np.ndarray, beta_pull: float
    ) -> np.ndarray:
        assert self.graph is not None
        g = self.graph
        v = np.zeros(g.n_nodes, dtype=np.float64)
        e_sum = float(a_ent.sum())
        f_sum = float(f_seed.sum())
        if e_sum > 0.0:
            if f_sum > 0.0:
                e_share = self.config.entity_seed_share * (1.0 - beta_pull)
                f_share = (1.0 - self.config.entity_seed_share) * (1.0 - beta_pull)
                v[g.n_rec : g.n_rec + g.n_ent] = e_share * (a_ent / e_sum)
                v[g.n_rec + g.n_ent :] = f_share * (f_seed / f_sum)
            else:
                v[g.n_rec : g.n_rec + g.n_ent] = (1.0 - beta_pull) * (a_ent / e_sum)
            v[: g.n_rec] = beta_pull * r_prior
        else:
            v[: g.n_rec] = r_prior
        if float(v.sum()) <= 0.0 and g.n_rec > 0:
            v[: g.n_rec] = 1.0 / g.n_rec
        return v
