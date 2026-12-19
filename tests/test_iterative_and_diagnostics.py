"""Tests for amor.iterative, amor.diagnostics, and amor.cli."""
from __future__ import annotations

import json
import numpy as np

from amor.cli import main as cli_main
from amor.compiler import MemoryCompiler, save_compiled_memory
from amor.diagnostics import benchmark_streaming_update, paired_bootstrap_test, perturb_memory
from amor.harness import AMORHarness
from amor.iterative import IterativeAgentLoop
from amor.types import FactTriple, Record
from tests.test_compiler_and_streaming import HashEmbedder


class ScriptedCoTCompleter:
    def __init__(self) -> None:
        self.calls = 0

    def complete_batch(self, messages_list, *, max_tokens=96, temperature=0.0):
        self.calls += 1
        out = []
        for _ in messages_list:
            if self.calls == 1:
                out.append("The director of FilmA is DirectorB.")
            else:
                out.append("So the answer is: CityC.")
        return out, len(messages_list) * 40, len(messages_list) * 10


def _sample_memory():
    records = [Record(f"r{i}", f"Entity{i} relates to Target{i}.", i) for i in range(10)]
    facts = [FactTriple(f"Entity{i}", "relates to", f"Target{i}", f"r{i}") for i in range(10)]
    return MemoryCompiler().compile(records, facts, retention_policy="keep_all")


def test_iterative_agent_loop_accumulates_and_exits():
    records = [
        Record("r0", "FilmA was directed by DirectorB.", 0),
        Record("r1", "DirectorB was born in CityC.", 1),
        Record("r2", "Unrelated record about Weather.", 2),
    ]
    facts = [
        FactTriple("FilmA", "directed by", "DirectorB", "r0"),
        FactTriple("DirectorB", "born in", "CityC", "r1"),
    ]
    embedder = HashEmbedder()
    mem = MemoryCompiler(embedder=embedder).compile(records, facts, retention_policy="keep_all")
    harness = AMORHarness.from_compiled_memory(mem, embedder=embedder, use_reranker=False)
    loop = IterativeAgentLoop(harness, ScriptedCoTCompleter(), step_caps=(1, 2, 3))
    traces = loop.run_batch(["Where was the director of FilmA born?"])
    assert len(traces) == 1 and len(traces[0]) == 3
    assert traces[0][0].cap == 1 and len(traces[0][0].record_indices) == 1
    assert traces[0][1].cap == 2 and len(traces[0][1].record_indices) <= 2
    assert "So the answer is:" in (traces[0][1].cot_sentence or "")


def test_diagnostics_perturb_streaming_and_bootstrap():
    mem = _sample_memory()
    dropped = perturb_memory(mem, drop_rate=0.5, seed=42)
    assert len(dropped.retained_facts) < len(mem.retained_facts)
    noisy = perturb_memory(mem, noise_rate=0.5, seed=42)
    assert len(noisy.retained_facts) > len(mem.retained_facts)

    stream_report = benchmark_streaming_update(mem, base_fraction=0.80, stream_fractions=(0.10, 0.20))
    assert "stream_10pct" in stream_report and "stream_20pct" in stream_report
    assert stream_report["stream_10pct"]["batch_records"] == 1

    sig = paired_bootstrap_test([1.0] * 40 + [0.0] * 10, [0.0] * 25 + [1.0] * 25, n_resamples=2000, seed=42)
    assert sig["delta"] > 0.25 and sig["p_value"] < 0.05
    null = paired_bootstrap_test([1.0, 0.0] * 20, [1.0, 0.0] * 20, n_resamples=1000, seed=42)
    assert null["delta"] == 0.0 and null["p_value"] >= 0.99


def test_cli_topology_and_streaming_bench(tmp_path, capsys):
    from amor.cli import build_parser

    assert "streaming-bench" in build_parser().format_help()
    mem = _sample_memory()
    save_compiled_memory(mem, tmp_path / "m")
    cli_main(["topology", "--memory-dir", str(tmp_path / "m")])
    out = json.loads(capsys.readouterr().out)
    assert out["graph"]["records"] == 10
    assert out["graph"]["active_facts"] == 10

    cli_main(["streaming-bench", "--memory-dir", str(tmp_path / "m"), "--base-fraction", "0.8"])
    stream_out = json.loads(capsys.readouterr().out)
    assert "stream_10pct" in stream_out
