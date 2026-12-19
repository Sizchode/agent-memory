"""Non-Displacing Push-Guided Context Compiler for AMOR v2.

Assembles the final QA context in three deterministic sections:
  1. Top-K pushed source records with confidence-gated temporal neighbor windows
     (neighbors expanded iff redirected Pull probability >= neighbor_confidence_gate).
  2. Up to `bridge_budget` strictly non-local multi-hop bridge facts pushed from records
     outside the top-K eligible pool (placed BEFORE local facts so they assist multi-hop
     synthesis without displacing primary direct evidence).
  3. Primary local active retained facts from top-K eligible records, ordered ascending
     so the highest-scoring direct evidence always sits last (closest to the question).
"""
from __future__ import annotations

import json
from typing import Mapping, Sequence

import numpy as np

from amor.graph import FactMediatedGraph
from amor.text import fact_key
from amor.types import AMORConfig, Record
from baseline.base import RetrievedItem


class ContextCompiler:
    """Render top-K recommended records and non-displacing active retained facts."""

    def __init__(self, graph: FactMediatedGraph, config: AMORConfig | None = None) -> None:
        self.graph = graph
        self.config = config or AMORConfig()
        self._records_by_id: dict[str, Record] = {r.record_id: r for r in graph.records}

    def render(
        self,
        rec_indices: Sequence[int],
        rec_scores: Sequence[float],
        query_fact_sims: np.ndarray,
        *,
        pull_probs: Mapping[int, float] | None = None,
        neighbor_gate: float | None = None,
        pi_facts: np.ndarray | None = None,
        bridge_budget: int = 0,
    ) -> list[RetrievedItem]:
        """Return ordered `RetrievedItem` list ready for any frozen reader LLM."""
        cfg = self.config
        sources: list[RetrievedItem] = []
        eligible_ids: list[str] = []

        for idx, score in zip(rec_indices, rec_scores, strict=True):
            rec = self.graph.records[idx]
            lines = [f"Source position: {rec.position}"]
            if rec.timestamp is not None:
                lines.append(f"Source timestamp: {rec.timestamp}")
            lines.extend(["Original source record:", rec.text])

            use_neighbors = list(rec.window_neighbors)
            if neighbor_gate is not None and pull_probs is not None:
                if pull_probs.get(idx, 0.0) < neighbor_gate:
                    use_neighbors = []

            valid_neighbors = [nid for nid in use_neighbors if nid in self._records_by_id]
            if valid_neighbors:
                lines.append("Surrounding records with the same source timestamp:")
                lines.append(
                    "\n\n".join(
                        f"Source position: {self._records_by_id[nid].position}\n"
                        f"Original source record:\n{self._records_by_id[nid].text}"
                        for nid in valid_neighbors
                    )
                )

            sources.append(
                RetrievedItem(
                    text="\n".join(lines),
                    score=float(score),
                    metadata=dict(
                        source_index=idx,
                        source_passage=rec.record_id,
                        original_source_text=rec.text,
                        window_sources=valid_neighbors,
                        context_representation="original_source_and_frozen_window",
                    ),
                )
            )
            eligible_ids.append(rec.record_id)
            eligible_ids.extend(valid_neighbors)

        eligible_ids = list(dict.fromkeys(eligible_ids))
        eligible_set = set(eligible_ids)

        # 1. Gather primary local active retained facts from top-K eligible records
        local_assertions: dict[str, list[str]] = {}
        local_support: dict[str, list[str]] = {}
        local_fvec: dict[str, int] = {}
        local_ppr: dict[str, float] = {}

        for rid in eligible_ids:
            ridx = self.graph.record_id_to_idx.get(rid)
            if ridx is None:
                continue
            for fid in self.graph.rec_to_fids[ridx]:
                fact = self.graph.facts[fid]
                fkey = fact_key(fact.as_list())
                local_assertions.setdefault(fkey, fact.as_list())
                local_support.setdefault(fkey, []).append(rid)
                fvec_idx = int(self.graph.f_vec[fid])
                if fvec_idx >= 0:
                    local_fvec[fkey] = fvec_idx
                if pi_facts is not None:
                    local_ppr[fkey] = max(local_ppr.get(fkey, 0.0), float(pi_facts[fid]))

        # 2. Prepend up to `bridge_budget` strictly NON-LOCAL multi-hop bridge facts
        bridge_items: list[RetrievedItem] = []
        seen_fkeys: set[str] = set()
        if pi_facts is not None and bridge_budget > 0 and self.graph.n_fact > 0:
            cand_fids = np.argsort(-pi_facts, kind="stable")[:40].tolist()
            ppr_max = float(pi_facts[cand_fids[0]]) if cand_fids else 0.0
            if ppr_max > 0.0:
                for fid in cand_fids:
                    if len(bridge_items) >= bridge_budget:
                        break
                    fact = self.graph.facts[fid]
                    if fact.record_id in eligible_set:
                        continue
                    fkey = fact_key(fact.as_list())
                    if fkey in seen_fkeys or fkey in local_assertions:
                        continue
                    seen_fkeys.add(fkey)
                    sc = float(pi_facts[fid]) / ppr_max
                    bridge_items.append(self._format_fact(fact.as_list(), [fact.record_id], sc, "pushed_bridge_triples"))
                bridge_items.reverse()

        # 3. Fill remaining fact slots with primary local active facts (highest score LAST)
        local_limit = max(1, cfg.fact_context_limit - len(bridge_items))
        local_scored: list[tuple[float, RetrievedItem]] = []
        if local_assertions:
            ppr_local_max = max(local_ppr.values()) if local_ppr else 0.0
            for fkey, raw_tri in local_assertions.items():
                if fkey in seen_fkeys:
                    continue
                fvec_idx = local_fvec.get(fkey, -1)
                q_sc = float(query_fact_sims[fvec_idx]) if (fvec_idx >= 0 and len(query_fact_sims) > 0) else 0.0
                p_sc = (local_ppr.get(fkey, 0.0) / ppr_local_max) if ppr_local_max > 0.0 else 0.0
                comb = (
                    cfg.local_sim_weight * q_sc + (1.0 - cfg.local_sim_weight) * p_sc
                    if pi_facts is not None
                    else q_sc
                )
                local_scored.append((comb, self._format_fact(raw_tri, local_support[fkey], comb, "retrieved_triples")))
            local_scored.sort(key=lambda pair: -pair[0])
            local_scored = local_scored[:local_limit]
            local_scored.reverse()

        return sources + bridge_items + [item for _, item in local_scored]

    def _format_fact(
        self, raw_triple: Sequence[str], record_ids: Sequence[str], score: float, rep_tag: str
    ) -> RetrievedItem:
        uniq_ids = list(dict.fromkeys(record_ids))
        timestamps = list(
            dict.fromkeys(
                self._records_by_id[rid].timestamp
                for rid in uniq_ids
                if rid in self._records_by_id and self._records_by_id[rid].timestamp is not None
            )
        )
        text = "(" + ", ".join(raw_triple) + ")"
        if timestamps:
            text = "Source timestamps: " + json.dumps(timestamps, ensure_ascii=False) + "\n" + text
        return RetrievedItem(
            text=text,
            score=float(score),
            metadata=dict(
                source_passages=uniq_ids,
                source_timestamps=timestamps,
                context_representation=rep_tag,
            ),
        )
