"""Tests for amor.graph, amor.context, and amor.harness:
  - Sparse PPR conservation & convergence
  - Anti-chunk-leakage multi-hop traversal in EFR graph
  - Slot-verified supersession redirect (fires on true updates, protects unrelated history)
  - Pull-saturation-calibrated alpha/beta/bridge allocation
  - Non-displacing context ordering & confidence-gated neighbor windows
  - Matched HippoRAG 2 graph density contrast
"""
from __future__ import annotations

import numpy as np
from scipy import sparse

from amor.compiler import MemoryCompiler
from amor.graph import FactMediatedGraph, build_hipporag2_graph, sparse_ppr
from amor.harness import AMORHarness
from amor.types import AMORConfig, CompiledMemory, FactTriple, QuerySignals, Record, RelationSpec


class KeywordEmbedder:
    """Deterministic vocabulary-axis embedder giving exact control over cosine similarities."""

    def __init__(self, vocab: list[str]) -> None:
        self.vocab = {w.casefold(): i for i, w in enumerate(vocab)}
        self.dim = len(vocab) + 1

    def encode(self, texts):
        out = np.zeros((len(texts), self.dim), dtype=np.float32)
        for i, txt in enumerate(texts):
            toks = "".join(c if c.isalnum() or c.isspace() else " " for c in txt.casefold()).split()
            for t in toks:
                if t in self.vocab:
                    out[i, self.vocab[t]] += 1.0
            norm = float(np.linalg.norm(out[i]))
            if norm > 0:
                out[i] /= norm
            else:
                out[i, -1] = 1.0
        return out


def test_sparse_ppr_probability_conservation_and_dangling():
    # Node 2 is dangling (zero out-degree) -> mass must restart cleanly so sum(pi) == 1
    adj = sparse.csr_matrix([[0.0, 1.0, 0.0], [0.0, 0.0, 1.0], [0.0, 0.0, 0.0]])
    v = np.array([1.0, 0.0, 0.0])
    pi, iters, resid = sparse_ppr(adj, v, alpha=0.7, tol=1e-9, max_iter=200)
    assert abs(float(pi.sum()) - 1.0) < 1e-8
    assert pi[0] > pi[1] > pi[2] > 0.0
    assert resid < 1e-9 and iters > 0


def test_multihop_efr_recovers_bridge_record_inside_dense_chunk():
    # Chunk r0 packs 12 unrelated distractor facts PLUS the true hop-1 fact (Alpha -> Beta).
    # Record r1 has the hop-2 fact (Beta -> Gamma) with ZERO lexical overlap to the query about Alpha!
    distractor_text = " ".join(f"Noise{i} owns Item{i}." for i in range(12))
    records = [
        Record("r0", f"Alpha directed Beta. {distractor_text}", 0),
        Record("r1", "Beta born in Gamma.", 1),
        Record("r2", "Delta works at Epsilon.", 2),
        Record("r3", "Zeta visited Eta.", 3),
        Record("r4", "Theta plays Iota.", 4),
    ]
    facts = [FactTriple("Alpha", "directed", "Beta", "r0")]
    for i in range(12):
        facts.append(FactTriple(f"Noise{i}", "owns", f"Item{i}", "r0"))
    facts.extend([
        FactTriple("Beta", "born in", "Gamma", "r1"),
        FactTriple("Delta", "works at", "Epsilon", "r2"),
        FactTriple("Zeta", "visited", "Eta", "r3"),
        FactTriple("Theta", "plays", "Iota", "r4"),
    ])

    vocab = ["alpha", "beta", "gamma", "delta", "epsilon", "zeta", "eta", "theta", "iota", "directed", "born", "in", "owns", "works", "visited", "plays"] + [f"noise{i}" for i in range(12)] + [f"item{i}" for i in range(12)]
    embedder = KeywordEmbedder(vocab)
    compiled = MemoryCompiler(embedder=embedder).compile(records, facts, retention_policy="keep_all")

    # Full Harness with Reranker Pull hitting ONLY hop-1 (r0=0.95) and blind to hop-2 (r1=0.01)!
    harness = AMORHarness.from_compiled_memory(compiled, embedder=embedder, use_reranker=True)
    result = harness.recommend(
        "Where was the person directed by Alpha born in?",
        top_k=2,
        signals=QuerySignals(
            accepted_facts=(("Alpha", "directed", "Beta"),),
            pull_scores={0: 0.95, 1: 0.01, 2: 0.20, 3: 0.15, 4: 0.10},
        ),
    )
    # Push EFR must pull hop-2 record r1 (index 1) into top-2 ahead of distractors r2/r3/r4!
    assert set(result.record_indices) == {0, 1}
    assert result.pull_saturation < 0.25
    assert result.beta_used == harness.config.beta_min

    # Verify EFR graph stays sparser than Matched HippoRAG 2 when synonymy edges are added
    efr_topo = harness.graph.topology_summary()
    ent_names = [None] * harness.graph.n_ent
    for name, eid in harness.graph.ent_to_id.items():
        ent_names[eid] = name
    ent_vecs = embedder.encode(ent_names)
    _, hippo_stats = build_hipporag2_graph(harness.graph, ent_vecs, synonymy_threshold=0.5)
    assert efr_topo["avg_degree"] < hippo_stats["avg_degree"]


def test_slot_verified_supersession_redirect_and_non_displacing_context():
    records = [
        Record("r0", "Hanshin Tigers league is OldLeague.", 0, timestamp="2023-01-01", window_neighbors=("r3",)),
        Record("r1", "Hanshin Tigers league is NewLeague.", 1, timestamp="2024-01-01", window_neighbors=("r2",)),
        Record("r2", "Surrounding confirmation of NewLeague.", 2, timestamp="2024-01-01"),
        Record("r3", "Surrounding old chatter.", 3, timestamp="2023-01-01"),
        Record("r4", "Unrelated bridge fact Hanshin Tigers city is Osaka.", 4, timestamp="2024-05-01"),
    ]
    raw_facts = [
        FactTriple("Hanshin Tigers", "league", "OldLeague", "r0"),
        FactTriple("Hanshin Tigers", "league", "NewLeague", "r1"),
        FactTriple("Hanshin Tigers", "city", "Osaka", "r4"),
    ]
    schema = {
        "league": RelationSpec("league", cardinality="single", role="content"),
        "city": RelationSpec("city", cardinality="single", role="content"),
    }
    vocab = ["hanshin", "tigers", "league", "oldleague", "newleague", "city", "osaka", "surrounding", "chatter"]
    embedder = KeywordEmbedder(vocab)
    compiled = MemoryCompiler(embedder=embedder).compile(
        records, raw_facts, retention_policy="cardinality_only", relation_schema=schema
    )

    harness = AMORHarness.from_compiled_memory(compiled, embedder=embedder, use_reranker=True)
    # Reranker mistakenly gives stale record r0 score 0.96 and fresh record r1 only 0.40!
    res = harness.recommend(
        "What league do Hanshin Tigers play in?",
        top_k=2,
        signals=QuerySignals(
            accepted_facts=(("Hanshin Tigers", "league", "NewLeague"),),
            pull_scores={0: 0.96, 1: 0.40, 2: 0.05, 3: 0.02, 4: 0.01},
        ),
    )
    # Slot-verified supersession redirect must fire on r0 -> r1 and rank r1 #1!
    assert res.stale_redirects >= 1
    assert res.record_indices[0] == 1

    # Context ordering check:
    # - r1 received redirected Pull probability >= 0.50 -> its temporal window r2 IS expanded!
    # - r0 was demoted below 0.50 -> its temporal window r3 is GATED OFF!
    source_items = [it for it in res.context_items if it.metadata.get("context_representation") == "original_source_and_frozen_window"]
    assert source_items[0].metadata["source_passage"] == "r1"
    assert source_items[0].metadata["window_sources"] == ["r2"]

    # Non-displacing fact ordering: if any bridge fact is present, it precedes primary local retrieved_triples,
    # and the final item closest to the question is a primary local fact ('NewLeague')!
    fact_items = [it for it in res.context_items if "triples" in it.metadata.get("context_representation", "")]
    assert len(fact_items) >= 1
    assert fact_items[-1].metadata["context_representation"] == "retrieved_triples"
    assert "NewLeague" in fact_items[-1].text


def test_pull_saturation_calibration_and_zero_reranker_baseline_protocol(tmp_path):
    records = [Record(f"r{i}", f"Topic{i} detail{i} value{i}.", i) for i in range(6)]
    facts = [FactTriple(f"Topic{i}", "has", f"value{i}", f"r{i}") for i in range(6)]
    vocab = [f"topic{i}" for i in range(6)] + [f"value{i}" for i in range(6)] + ["has"]
    embedder = KeywordEmbedder(vocab)
    compiled = MemoryCompiler(embedder=embedder).compile(records, facts, retention_policy="keep_all")

    # High Pull saturation (all top-5 >= 0.90) -> beta_q clamped to beta_max (0.85), reduced alpha_q
    harness_full = AMORHarness.from_compiled_memory(compiled, embedder=embedder, use_reranker=True)
    sat_res = harness_full.recommend(
        "Topic0 has",
        top_k=5,
        signals=QuerySignals(pull_scores={0: 0.99, 1: 0.96, 2: 0.94, 3: 0.92, 4: 0.90, 5: 0.05}),
    )
    assert sat_res.pull_saturation == 0.90
    assert sat_res.beta_used == harness_full.config.beta_max
    assert sat_res.alpha_used < 0.45
    assert set(sat_res.record_indices) == {0, 1, 2, 3, 4}

    # Zero-Reranker AMOR v2 satisfies MemoryBaseline (build -> save -> from_artifact_dir -> retrieve -> close)
    save_dir = tmp_path / "amor_store"
    harness_norr = AMORHarness(embedder=embedder, use_reranker=False, save_dir=save_dir)
    harness_norr.build([r.text for r in records], extracted_facts=[FactTriple(f.subject, f.relation, f.obj, f"rec-{i}") for i, f in enumerate(facts)])
    items = harness_norr.retrieve("Topic2 value2", top_k=3)
    assert len(items) >= 3
    assert any("Topic2" in it.text for it in items[:3])
    assert (save_dir / "records.json").exists() and (save_dir / "embeddings.npz").exists()

    reloaded = AMORHarness.from_artifact_dir(save_dir, embedder=embedder, use_reranker=False)
    reloaded_items = reloaded.retrieve("Topic2 value2", top_k=3)
    assert [it.text for it in reloaded_items[:3]] == [it.text for it in items[:3]]
    harness_norr.close()
    reloaded.close()
