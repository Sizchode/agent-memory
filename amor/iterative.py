"""Iterative Multi-Step Agent Loop (IRCoT-style Reasoning-Retrieval Harness).

Cleanly swaps any memory backend (AMORHarness, BM25, Pull Hybrid) inside an identical
multi-round chain-of-thought reasoning loop with cumulative record caps K = (3, 5, 7).
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Sequence

from amor.harness import AMORHarness
from amor.types import ChatCompleter, QuerySignals
from baseline.base import RetrievedItem

COT_STEP_SYSTEM_PROMPT = (
    "You are an iterative multi-hop reasoning assistant. Given the question, the evidence "
    "retrieved so far, and any previous reasoning steps, write ONE concise next reasoning "
    "sentence identifying the intermediate entity or fact needed to answer the question. "
    "If the evidence already answers the question, conclude with 'So the answer is: <answer>.' "
    "Keep your response to one single sentence."
)


@dataclass(frozen=True)
class IterativeStepTrace:
    """State snapshot after one round of iterative reasoning-retrieval."""

    round_number: int
    cap: int
    record_indices: tuple[int, ...]
    cot_sentence: str | None
    context_items: tuple[RetrievedItem, ...]


class IterativeAgentLoop:
    """Drop-in multi-round CoT agent loop driven by an injected `AMORHarness` & `ChatCompleter`."""

    def __init__(
        self,
        harness: AMORHarness,
        completer: ChatCompleter,
        *,
        step_caps: Sequence[int] = (3, 5, 7),
        max_cot_tokens: int = 96,
    ) -> None:
        if not step_caps or any(c <= 0 for c in step_caps):
            raise ValueError("step_caps must be a non-empty sequence of positive integers")
        self.harness = harness
        self.completer = completer
        self.step_caps = tuple(step_caps)
        self.max_cot_tokens = max_cot_tokens

    def run_batch(
        self,
        questions: Sequence[str],
        *,
        initial_signals: Sequence[QuerySignals | None] | None = None,
    ) -> list[list[IterativeStepTrace]]:
        """Execute multi-round iterative retrieval + CoT generation for a batch of questions."""
        n_q = len(questions)
        traces: list[list[IterativeStepTrace]] = [[] for _ in range(n_q)]
        accum_ids: list[list[int]] = [[] for _ in range(n_q)]
        cot_history: list[list[str]] = [[] for _ in range(n_q)]
        finished: list[bool] = [False] * n_q

        for r_idx, cap in enumerate(self.step_caps):
            step_contexts: list[tuple[RetrievedItem, ...]] = []
            for qi, question in enumerate(questions):
                if not finished[qi] or len(accum_ids[qi]) < cap:
                    step_q = (
                        f"{question} {cot_history[qi][-1]}"
                        if (r_idx > 0 and cot_history[qi])
                        else question
                    )
                    sig = initial_signals[qi] if (r_idx == 0 and initial_signals is not None) else None
                    res = self.harness.recommend(step_q, top_k=cap, signals=sig)
                    seen = set(accum_ids[qi])
                    for rid in res.record_indices:
                        if rid not in seen and len(accum_ids[qi]) < cap:
                            seen.add(rid)
                            accum_ids[qi].append(rid)
                    ctx = res.context_items
                else:
                    ctx = traces[qi][-1].context_items
                step_contexts.append(ctx)

            next_sents: dict[int, str] = {}
            if r_idx + 1 < len(self.step_caps):
                active = [qi for qi in range(n_q) if not finished[qi]]
                if active:
                    msgs_list = [
                        self._cot_messages(
                            questions[qi],
                            [item.text for item in step_contexts[qi][:cap]],
                            cot_history[qi],
                        )
                        for qi in active
                    ]
                    outs, _, _ = self.completer.complete_batch(msgs_list, max_tokens=self.max_cot_tokens)
                    for qi, out in zip(active, outs, strict=True):
                        sent = out.split("\n")[0].strip()
                        cot_history[qi].append(sent)
                        next_sents[qi] = sent
                        if "so the answer is" in sent.casefold():
                            finished[qi] = True

            for qi in range(n_q):
                traces[qi].append(
                    IterativeStepTrace(
                        round_number=r_idx + 1,
                        cap=cap,
                        record_indices=tuple(accum_ids[qi]),
                        cot_sentence=next_sents.get(qi),
                        context_items=step_contexts[qi],
                    )
                )
        return traces

    @staticmethod
    def _cot_messages(question: str, context_texts: Sequence[str], prev_steps: Sequence[str]) -> list[dict[str, str]]:
        ev_block = "\n\n".join(f"[{i+1}] {t[:1200]}" for i, t in enumerate(context_texts))
        hist = "\n".join(f"Step {i+1}: {s}" for i, s in enumerate(prev_steps)) if prev_steps else "(none yet)"
        user = (
            f"Question: {question}\n\n"
            f"Retrieved evidence so far:\n{ev_block}\n\n"
            f"Previous reasoning steps:\n{hist}\n\n"
            "Write the next single reasoning sentence:"
        )
        return [
            {"role": "system", "content": COT_STEP_SYSTEM_PROMPT},
            {"role": "user", "content": user},
        ]
