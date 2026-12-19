# AMOR v2: Push-Based Memory Recommendation Harness

**AMOR (Agent Memory Organization and Recommendation)** is a training-free, push-based memory recommendation harness for frozen large language models. Instead of relying solely on pull-based retrieval (dense search + cross-encoder reranking) that misses low-similarity multi-hop bridges and amplifies stale statements after factual updates, AMOR compiles incoming records into a sparse, directed, fact-mediated entity–fact–record graph and pushes calibrated supporting records and atomic bridge facts into the reader context.

---

## Architecture Overview

```text
Incoming Records (p_t)
  │
  ▼  amor.compiler.MemoryCompiler (offline build & chronological streaming ingest)
  ├─ 1. Direction- & polarity-preserving relation schema (active/passive hard guard + cosine floor 0.68)
  ├─ 2. Discourse-triple filter (strips conversational bookkeeping hub noise)
  ├─ 3. Precision-guarded entity alias resolver (numeral-invariance & distinct-first-name guards)
  └─ 4. Conflict-verified retention (SUPERSEDES / COEXISTS / REDUNDANT) + Supersession Pointers (p_old -> p_new)
  │
  ▼  amor.graph.FactMediatedGraph (sparse directed Entity <-> Fact <-> Record tripartite graph)
  ├─ Query-attentive softmax Record -> Fact gate (eliminates multi-topic chunk diffusion)
  ├─ Query-relation & argument-role weighted Entity <-> Fact transitions
  └─ Slot-verified supersession redirect (demotes stale pull anchors to active replacement records)
  │
  ▼  amor.harness.AMORHarness (Pull-Saturation-Calibrated Pure-PPR)
  ├─ Computes pull saturation margin s_q = r_q^(K) -> allocates beta_q, alpha_q, and bridge budget k_bridge
  ├─ Runs sparse Personalized PageRank (or zero-reranker EFR PPR + BM25 RRF fusion)
  └─ Compiles non-displacing reader context via amor.context.ContextCompiler
       ├─ Confidence-gated temporal neighbor windows (expanded iff redirected pull >= 0.50)
       └─ Off-record bridge facts prepended before ascending-ordered primary local facts
```

---

## Headline Results (4 Frozen LLMs × 6 Benchmarks × 3 Seeds)

Evaluated across **6 benchmarks (3,386 questions)** — `SH-Doc`, `MH-Doc`, `FC-SH`, `FC-MH`, `LoCoMo`, and `2WikiMultiHopQA` — over **4 frozen reader LLMs** (`Qwen3.5-9B`, `Qwen3.5-4B`, `Llama-3.1-8B-Instruct`, `Gemma-3-4B-it`) and **3 seeds (42, 52, 62)** under **one fixed, task-agnostic hyperparameter configuration** (`AMORConfig` defaults):

| Method | Qwen3.5-9B | Qwen3.5-4B | Llama-3.1-8B | Gemma-3-4B | **4-Model Mean** |
|---|---:|---:|---:|---:|---:|
| Hybrid + Qwen3-Reranker-4B | 52.85 | 50.80 | 46.25 | 46.13 | 49.01 |
| AMOR v1 + Reranker (Push→RR) | 59.98 | 58.28 | 49.70 | 50.79 | 54.69 |
| AMOR v1 (published) | 60.54 | 58.32 | 49.14 | 51.88 | 54.97 |
| Matched HippoRAG 2 (No-RR, s42) | 57.84 | 55.92 | — | — | — |
| Matched HippoRAG 2 + Push Harness (s42) | 62.86 | 60.12 | — | — | — |
| **AMOR v2 (No-Reranker)** | **62.05** | **60.45** | **49.87** | **53.75** | **56.53** |
| **AMOR v2 (Full Push Harness)** | **64.96** | **62.29** | **52.87** | **55.18** | **58.83** |

- **Statistical significance**: Paired bootstrap over all 3,386 questions yields $p < 0.0001$ vs. AMOR v1, Hybrid + Reranker-4B, and 6-task Matched HippoRAG 2 (both with and without the identical Push Harness).
- **Iterative multi-step reasoning (`amor.iterative.IterativeAgentLoop`)**: Over 3 rounds ($K \in \{3, 5, 7\}$) on `2WikiMultiHopQA`, `Qwen3.5-9B` reaches **66.96%** (95.4% Complete@7) vs. `60.24%` (official BM25 IRCoT) and `63.98%` (Pull Hybrid+Reranker); on `FC-MH`, AMOR v2 reaches **25.0%** vs. `5%–9%`.
- **Efficiency & robustness**: Sparse EFR graph average degree is **2.63–3.46** (up to **15.8× sparser** than HippoRAG 2), chronological 90%→100% streaming updates run **9.5×–10.6× faster** with **5.4×–7.8× fewer** conflict checks, and dropping 50% of extracted triples degrades 2Wiki Complete@5 by only **2.3%**.

---

## Repository Layout

```text
agent-memory/
├── amor/                       # Core AMOR v2 package (zero external framework coupling)
│   ├── types.py                # Frozen dataclasses & Embedder/ChatCompleter/Reranker Protocols
│   ├── text.py                 # Normalization, deterministic alias guards, longest-span matcher, RRF
│   ├── compiler.py             # MemoryCompiler (schema, aliases, conflict-verified retention, streaming ingest)
│   ├── graph.py                # FactMediatedGraph (sparse directed EFR PPR, supersession redirect, HippoRAG2 control)
│   ├── context.py              # ContextCompiler (confidence-gated windows & non-displacing bridge facts)
│   ├── harness.py              # AMORHarness (full push harness + zero-reranker mode + MemoryBaseline protocol)
│   ├── iterative.py            # IterativeAgentLoop (multi-round CoT + cumulative record caps)
│   ├── diagnostics.py          # Perturbation stress tests, streaming benchmarks, paired bootstrap
│   ├── adapters.py             # Lazy-imported SentenceTransformers, vLLM, OpenAI, and Qwen3-Reranker adapters
│   └── cli.py                  # `python -m amor` CLI (compile, query, streaming-bench, topology)
├── baseline/                   # Unified MemoryBaseline wrappers (BM25, Dense, HippoRAG 2, LightMem, Mem0)
├── dataset_loader/             # Loaders for MemoryAgentBench, LoCoMo, and 2WikiMultiHopQA
├── experiments/                # Controlled retrieval/evaluation runner and baseline configs
├── utils/                      # Evaluation metrics, model wrappers, and extraction prompts
├── tests/                      # Fast deterministic CPU pytest suite (no GPU or network required)
├── main.py                     # Unified benchmark runner (`--baseline amor|amor-norr|bm25|dense|...`)
└── pyproject.toml              # Package metadata & optional dependency groups
```

---

## Installation

Core package (lightweight `numpy` + `scipy` only — sufficient for testing, graph analysis, and custom injected adapters):

```bash
pip install -e ".[dev]"
```

With full local ML inference backends (`torch`, `transformers`, `sentence-transformers`, `openai`, `nltk`, `scikit-learn`):

```bash
pip install -e ".[ml,dev]"
```

For multi-baseline cluster environment setup (`lightmem`, `hipporag2`, `mem0`), see [`requirements/create_environments.sh`](requirements/create_environments.sh).

---

## Quickstart

### 1. Python API

```python
from amor import AMORHarness, FactTriple, MemoryCompiler, Record
from amor.adapters import QwenRerankerAdapter, SentenceTransformerEmbedder

embedder = SentenceTransformerEmbedder("Qwen/Qwen3-Embedding-0.6B")
reranker = QwenRerankerAdapter("Qwen/Qwen3-Reranker-4B")

records = [
    Record("r0", "Hanshin Tigers played in OldLeague in 2023.", position=0),
    Record("r1", "In 2024, Hanshin Tigers joined NewLeague.", position=1),
    Record("r2", "NewLeague holds its championship in Osaka.", position=2),
]
facts = [
    FactTriple("Hanshin Tigers", "plays in", "OldLeague", "r0"),
    FactTriple("Hanshin Tigers", "plays in", "NewLeague", "r1"),
    FactTriple("NewLeague", "championship city", "Osaka", "r2"),
]

# Compile offline memory (pass completer=... for LLM-verified relation/alias/conflict resolution)
compiled = MemoryCompiler(embedder=embedder).compile(records, facts)

# Build push-based recommendation harness (set use_reranker=False for zero-reranker AMOR v2)
harness = AMORHarness.from_compiled_memory(compiled, embedder=embedder, reranker=reranker)
result = harness.recommend("Which city hosts the current league of Hanshin Tigers?", top_k=2)

print("Recommended record indices:", result.record_indices)
print("Pull saturation s_q:", round(result.pull_saturation, 3), "redirects:", result.stale_redirects)
for item in result.context_items:
    print(f"[{item.metadata['context_representation']}] {item.text}")

# Chronological streaming update without full rebuild (omit new_facts if completer is provided)
stats = harness.ingest(
    [Record("r3", "Osaka hosted the 2025 opening ceremony.", position=3)],
    [FactTriple("Osaka", "hosted", "2025 opening ceremony", "r3")],
)
```

### 2. AMOR CLI (`python -m amor`)

```bash
# Compile raw records & extracted triples into persistent AMOR v2 artifacts
python -m amor compile --input-json memory_input.json --output-dir ./compiled_mem

# Query compiled memory (omit --reranker-model for Zero-Reranker AMOR v2)
python -m amor query --memory-dir ./compiled_mem --question "Where is the championship held?" --top-k 5

# Inspect EFR graph sparsity and compilation statistics
python -m amor topology --memory-dir ./compiled_mem

# Benchmark chronological 90% -> 100% streaming update speedup
python -m amor streaming-bench --memory-dir ./compiled_mem --base-fraction 0.90
```

### 3. Unified Benchmark Runner (`main.py`)

```bash
# Full AMOR v2 Push Harness on 2WikiMultiHopQA
python main.py \
  --task 2WikiMultiHopQA \
  --data-root /path/to/hipporag2_data \
  --baseline amor \
  --generator-model Qwen/Qwen3.5-9B \
  --generator-base-url http://localhost:8000/v1 \
  --reranker-model Qwen/Qwen3-Reranker-4B \
  --evaluation-backbone Qwen/Qwen3.5-9B \
  --output-dir ./output/2wiki_amor_v2

# Zero-Reranker AMOR v2 (`--baseline amor-norr`) on FactConsolidation-SH
python main.py \
  --task FactConsolidation-SH \
  --baseline amor-norr \
  --generator-model Qwen/Qwen3.5-9B \
  --generator-base-url http://localhost:8000/v1 \
  --evaluation-backbone Qwen/Qwen3.5-4B \
  --output-dir ./output/fc_sh_amor_norr
```

---

## Testing

All core algorithmic components — relation schema guards, alias precision guards, conflict-verified retention, chronological streaming updates, sparse EFR Personalized PageRank, slot-verified supersession redirect, pull-saturation calibration, non-displacing context compilation, save/reload round-trips, iterative agent loops, perturbation diagnostics, and CLI parsing — are covered by a fast deterministic CPU test suite:

```bash
pytest -v
```
