"""Core domain types, configuration, and adapter protocols for AMOR v2."""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Mapping, Protocol, Sequence

import numpy as np


@dataclass(frozen=True)
class Record:
    """One immutable source record stored in non-parametric agent memory."""

    record_id: str
    text: str
    position: int
    timestamp: str | None = None
    window_neighbors: tuple[str, ...] = ()
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class FactTriple:
    """An atomic (subject, relation, object) fact extracted from a source record."""

    subject: str
    relation: str
    obj: str
    record_id: str

    def as_list(self) -> list[str]:
        return [self.subject, self.relation, self.obj]


@dataclass(frozen=True)
class RelationSpec:
    """Canonical schema entry for a raw extracted relation label."""

    canonical: str
    cardinality: str = "multiple"  # "single" | "multiple"
    role: str = "content"          # "content" | "discourse"

    def __post_init__(self) -> None:
        if self.cardinality not in ("single", "multiple"):
            raise ValueError(f"Invalid cardinality {self.cardinality!r}")
        if self.role not in ("content", "discourse"):
            raise ValueError(f"Invalid role {self.role!r}")


@dataclass(frozen=True)
class SupersessionPointer:
    """Explicit pointer from a superseded fact on an older record to its active replacement."""

    old_record_id: str
    old_triple: FactTriple
    canonical_subject: str
    canonical_relation: str
    target_record_ids: tuple[str, ...]


@dataclass(frozen=True)
class CompiledMemory:
    """Immutable compiled state of an AMOR v2 memory store for one corpus/session."""

    records: tuple[Record, ...]
    raw_facts: tuple[FactTriple, ...]
    retained_facts: tuple[FactTriple, ...]
    relation_schema: dict[str, RelationSpec]
    entity_aliases: dict[str, str]
    supersessions: tuple[SupersessionPointer, ...] = ()
    stats: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class QuerySignals:
    """Optional precomputed query-time signals injected at the retrieval seam."""

    query_embedding: np.ndarray | None = None
    accepted_facts: tuple[tuple[str, str, str], ...] | None = None
    pull_scores: Mapping[int, float] | None = None


@dataclass(frozen=True)
class RetrievalResult:
    """Full structured output of one AMOR v2 recommendation call."""

    query: str
    record_indices: tuple[int, ...]
    record_scores: tuple[float, ...]
    context_items: tuple[Any, ...]
    pull_saturation: float
    alpha_used: float
    beta_used: float
    ppr_iterations: int
    ppr_milliseconds: float
    stale_redirects: int
    fact_scores: np.ndarray | None = None


@dataclass(frozen=True)
class AMORConfig:
    """Single task-agnostic hyperparameter configuration shared across all benchmarks."""

    # Graph construction & relation weighting
    gamma_relation_floor: float = 0.25
    tau_record_to_fact: float = 12.0
    fact_to_record_weight: float = 0.50
    subj_to_fact_weight: float = 1.0
    fact_to_subj_weight: float = 0.7
    obj_to_fact_weight: float = 0.6
    fact_to_obj_weight: float = 1.0

    # Pull-saturation-calibrated Personalized PageRank
    alpha_max: float = 0.74
    alpha_norr: float = 0.72
    saturation_damping_slope: float = 0.55
    beta_min: float = 0.35
    beta_max: float = 0.85
    beta_norr: float = 0.20
    ppr_tol: float = 1e-6
    ppr_max_iter: int = 100
    pull_anchor_top_m: int = 10
    rank_decay: float = 0.25

    # Entity seeding & supersession redirect
    max_selected_entities: int = 5
    max_total_entities: int = 6
    entity_seed_share: float = 0.80
    empty_fact_sim_threshold: float = 0.55
    stale_min_sim: float = 0.65
    stale_target_margin: float = 0.12
    stale_active_margin: float = 0.02
    stale_transfer_ratio: float = 0.95
    stale_min_pull_score: float = 0.10

    # Context compiler & fusion
    neighbor_confidence_gate: float = 0.50
    bridge_fact_max: int = 3
    fact_context_limit: int = 10
    local_sim_weight: float = 0.75
    rrf_kappa: int = 60
    norr_push_weight: float = 1.2

    # Offline memory compiler thresholds
    relation_centroid_min_cos: float = 0.68
    alias_candidate_min_cos: float = 0.89
    alias_max_cluster_size: int = 6
    alias_max_candidates: int = 3000


class Embedder(Protocol):
    """Seam for L2-normalized dense vector encoding."""

    def encode(self, texts: Sequence[str]) -> np.ndarray: ...


class ChatCompleter(Protocol):
    """Seam for batched chat completion (used by offline compiler & iterative CoT)."""

    def complete_batch(
        self,
        messages_list: Sequence[Sequence[Mapping[str, str]]],
        *,
        max_tokens: int = 1024,
        temperature: float = 0.0,
    ) -> tuple[list[str], int, int]:
        """Return (response_texts, input_tokens, output_tokens)."""
        ...


class Reranker(Protocol):
    """Seam for pointwise query-record Pull scoring returning probabilities in [0, 1]."""

    def score(self, query: str, candidate_texts: Sequence[str]) -> list[float]: ...
