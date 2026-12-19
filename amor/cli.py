"""Command-line entry point for AMOR v2 (`python -m amor`)."""
from __future__ import annotations

import argparse
import json
from pathlib import Path

from amor.adapters import QwenRerankerAdapter, SentenceTransformerEmbedder, VLLMChatCompleter
from amor.compiler import MemoryCompiler, load_compiled_memory, save_compiled_memory
from amor.diagnostics import benchmark_streaming_update
from amor.harness import AMORHarness
from amor.types import FactTriple, Record


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="amor", description="AMOR v2 Push-Based Memory Recommendation Harness CLI.")
    sub = parser.add_subparsers(dest="command", required=True)

    p_comp = sub.add_parser("compile", help="Compile raw records & extracted triples into clean AMOR v2 memory.")
    p_comp.add_argument("--input-json", type=Path, required=True, help="JSON file with 'records' and 'triples' lists.")
    p_comp.add_argument("--output-dir", type=Path, required=True)
    p_comp.add_argument("--embedder-model", default="Qwen/Qwen3-Embedding-0.6B")
    p_comp.add_argument("--llm-model", help="Optional vLLM model for relation schema, alias, and conflict verification.")
    p_comp.add_argument(
        "--retention-policy",
        choices=("conflict_verified", "cardinality_only", "keep_all"),
        default="conflict_verified",
    )

    p_query = sub.add_parser("query", help="Run AMOR v2 recommendation on a compiled memory directory.")
    p_query.add_argument("--memory-dir", type=Path, required=True)
    p_query.add_argument("--question", required=True)
    p_query.add_argument("--top-k", type=int, default=5)
    p_query.add_argument("--embedder-model", default="Qwen/Qwen3-Embedding-0.6B")
    p_query.add_argument("--reranker-model", help="Optional Qwen3-Reranker model; omit for Zero-Reranker AMOR v2.")

    p_stream = sub.add_parser("streaming-bench", help="Benchmark chronological 90%%->100%% streaming update speedup.")
    p_stream.add_argument("--memory-dir", type=Path, required=True)
    p_stream.add_argument("--base-fraction", type=float, default=0.90)

    p_topo = sub.add_parser("topology", help="Print compiled memory and sparse EFR graph topology summary.")
    p_topo.add_argument("--memory-dir", type=Path, required=True)
    return parser


def main(argv: list[str] | None = None) -> None:
    args = build_parser().parse_args(argv)

    if args.command == "compile":
        payload = json.loads(args.input_json.read_text(encoding="utf-8"))
        records = [
            Record(
                record_id=str(r["record_id"]),
                text=str(r["text"]),
                position=int(r.get("position", i)),
                timestamp=r.get("timestamp"),
                window_neighbors=tuple(r.get("window_neighbors") or ()),
            )
            for i, r in enumerate(payload["records"])
        ]
        facts = [
            FactTriple(str(t["subject"]), str(t["relation"]), str(t["object"]), str(t["record_id"]))
            for t in payload.get("triples", [])
        ]
        embedder = SentenceTransformerEmbedder(args.embedder_model)
        completer = VLLMChatCompleter(args.llm_model) if args.llm_model else None
        compiled = MemoryCompiler(embedder=embedder, completer=completer).compile(
            records, facts, retention_policy=args.retention_policy
        )
        save_compiled_memory(compiled, args.output_dir)
        print(json.dumps(compiled.stats, indent=2, ensure_ascii=False))
        return

    if args.command == "query":
        embedder = SentenceTransformerEmbedder(args.embedder_model)
        reranker = QwenRerankerAdapter(args.reranker_model) if args.reranker_model else None
        harness = AMORHarness.from_artifact_dir(
            args.memory_dir,
            embedder=embedder,
            reranker=reranker,
            use_reranker=reranker is not None,
        )
        result = harness.recommend(args.question, top_k=args.top_k)
        print(
            json.dumps(
                dict(
                    query=result.query,
                    record_indices=list(result.record_indices),
                    record_scores=list(result.record_scores),
                    pull_saturation=round(result.pull_saturation, 4),
                    alpha_used=round(result.alpha_used, 4),
                    beta_used=round(result.beta_used, 4),
                    ppr_iterations=result.ppr_iterations,
                    ppr_milliseconds=round(result.ppr_milliseconds, 3),
                    stale_redirects=result.stale_redirects,
                    context=[dict(text=item.text, score=item.score, metadata=item.metadata) for item in result.context_items],
                ),
                indent=2,
                ensure_ascii=False,
            )
        )
        return

    if args.command == "streaming-bench":
        memory = load_compiled_memory(args.memory_dir)
        report = benchmark_streaming_update(memory, base_fraction=args.base_fraction)
        print(json.dumps(report, indent=2, ensure_ascii=False))
        return

    if args.command == "topology":
        from amor.graph import FactMediatedGraph

        memory = load_compiled_memory(args.memory_dir)
        graph = FactMediatedGraph(memory, {}, {})
        print(json.dumps(dict(graph=graph.topology_summary(), compile_stats=memory.stats), indent=2, ensure_ascii=False))


if __name__ == "__main__":
    main()
