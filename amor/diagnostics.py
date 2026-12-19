"""Reviewer-mandated verification & diagnostic suite for AMOR v2.

Provides pure, deterministic diagnostics:
  1. Extraction, noise, entity-alias, and relation-canonicalization perturbations (`perturb_memory`).
  2. Chronological streaming continual-update speedup profiler (`benchmark_streaming_update`).
  3. Paired bootstrap significance testing (`paired_bootstrap_test`).
"""
from __future__ import annotations

from collections import defaultdict
import random
from time import perf_counter
from typing import Sequence

import numpy as np

from amor.compiler import MemoryCompiler
from amor.types import CompiledMemory, FactTriple, RelationSpec


def perturb_memory(
    memory: CompiledMemory,
    *,
    drop_rate: float = 0.0,
    noise_rate: float = 0.0,
    disable_aliases: bool = False,
    disable_relation_canonicalization: bool = False,
    seed: int = 42,
) -> CompiledMemory:
    """Create a perturbed copy of `CompiledMemory` for sensitivity stress testing."""
    if not (0.0 <= drop_rate <= 1.0):
        raise ValueError("drop_rate must lie in [0, 1]")
    if noise_rate < 0.0:
        raise ValueError("noise_rate must be non-negative")

    rng = random.Random(seed)
    all_objs = [f.obj for f in memory.retained_facts]
    by_rec: dict[str, list[FactTriple]] = defaultdict(list)
    for f in memory.retained_facts:
        by_rec[f.record_id].append(f)

    perturbed_facts: list[FactTriple] = []
    for rec in memory.records:
        facts = by_rec.get(rec.record_id, [])
        kept = [f for f in facts if rng.random() >= drop_rate] if drop_rate > 0.0 else list(facts)
        perturbed_facts.extend(kept)

    if noise_rate > 0.0 and perturbed_facts and all_objs:
        n_add = int(round(len(perturbed_facts) * noise_rate))
        base_pool = list(perturbed_facts)
        for _ in range(n_add):
            base = rng.choice(base_pool)
            perturbed_facts.append(FactTriple(base.subject, base.relation, rng.choice(all_objs), base.record_id))

    aliases = {} if disable_aliases else dict(memory.entity_aliases)
    if disable_relation_canonicalization:
        schema = {
            r: RelationSpec(canonical=r, cardinality=spec.cardinality, role=spec.role)
            for r, spec in memory.relation_schema.items()
        }
    else:
        schema = dict(memory.relation_schema)

    return CompiledMemory(
        records=memory.records,
        raw_facts=memory.raw_facts,
        retained_facts=tuple(perturbed_facts),
        relation_schema=schema,
        entity_aliases=aliases,
        supersessions=memory.supersessions,
        stats=dict(memory.stats),
    )


def benchmark_streaming_update(
    memory: CompiledMemory,
    *,
    base_fraction: float = 0.90,
    stream_fractions: Sequence[float] = (0.01, 0.05, 0.10),
) -> dict[str, dict]:
    """Compare full offline rebuild cost vs chronological streaming `ingest_batch`."""
    ordered = sorted(memory.records, key=lambda r: r.position)
    n = len(ordered)
    if n < 2:
        raise ValueError("Streaming benchmark requires at least 2 records")

    facts_by_rec: dict[str, list[FactTriple]] = defaultdict(list)
    for f in memory.raw_facts:
        facts_by_rec[f.record_id].append(f)

    compiler = MemoryCompiler()
    t_full = perf_counter()
    full_mem = compiler.compile(
        ordered,
        memory.raw_facts,
        retention_policy="cardinality_only",
        relation_schema=memory.relation_schema,
        entity_aliases=memory.entity_aliases,
    )
    full_ms = (perf_counter() - t_full) * 1000.0
    full_edges = max(1, 3 * len(full_mem.retained_facts))

    base_n = max(1, min(n - 1, int(round(base_fraction * n))))
    base_records = ordered[:base_n]
    tail_records = ordered[base_n:]
    base_facts = [f for r in base_records for f in facts_by_rec.get(r.record_id, ())]

    base_mem = compiler.compile(
        base_records,
        base_facts,
        retention_policy="cardinality_only",
        relation_schema=memory.relation_schema,
        entity_aliases=memory.entity_aliases,
    )

    results: dict[str, dict] = {}
    for frac in stream_fractions:
        batch_n = max(1, min(len(tail_records), int(round(frac * n))))
        batch_recs = tail_records[:batch_n]
        batch_facts = [f for r in batch_recs for f in facts_by_rec.get(r.record_id, ())]
        _, inc_stats = compiler.ingest_batch(
            base_mem, batch_recs, batch_facts, retention_policy="cardinality_only"
        )
        edges_added = 3 * len(batch_facts)
        results[f"stream_{int(round(frac * 100))}pct"] = dict(
            batch_records=batch_n,
            touched_slots=inc_stats["touched_slots"],
            edges_added_pct=round(100.0 * edges_added / full_edges, 2),
            incremental_ms=inc_stats["incremental_ms"],
            full_rebuild_ms=round(full_ms, 3),
            speedup_x=round(full_ms / max(1e-6, inc_stats["incremental_ms"]), 2),
        )
    return results


def paired_bootstrap_test(
    scores_a: Sequence[float] | np.ndarray,
    scores_b: Sequence[float] | np.ndarray,
    *,
    n_resamples: int = 10000,
    seed: int = 42,
) -> dict[str, float | int]:
    """Two-sided paired bootstrap significance test for mean(scores_a - scores_b)."""
    a = np.asarray(scores_a, dtype=np.float64)
    b = np.asarray(scores_b, dtype=np.float64)
    if a.shape != b.shape or a.ndim != 1 or a.size == 0:
        raise ValueError("scores_a and scores_b must be non-empty 1-D arrays of equal length")
    diff = a - b
    obs = float(diff.mean())
    centered = diff - obs
    rng = np.random.default_rng(seed)
    idx = rng.integers(0, diff.size, size=(n_resamples, diff.size))
    boot_means = centered[idx].mean(axis=1)
    p_value = float((np.abs(boot_means) >= abs(obs) - 1e-12).mean())
    return dict(
        n=int(diff.size),
        mean_a=round(float(a.mean()), 6),
        mean_b=round(float(b.mean()), 6),
        delta=round(obs, 6),
        p_value=round(p_value, 6),
    )
