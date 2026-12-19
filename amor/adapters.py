"""Concrete ML adapters behind the `Embedder`, `ChatCompleter`, and `Reranker` seams.

All heavy ML dependencies (`torch`, `sentence_transformers`, `transformers`, `vllm`, `openai`)
are imported lazily so core `amor` modules remain lightweight and testable on CPU.
"""
from __future__ import annotations

import math
from typing import Mapping, Sequence

import numpy as np


class SentenceTransformerEmbedder:
    """L2-normalized dense encoder backed by `sentence-transformers` (default: Qwen3-Embedding-0.6B)."""

    def __init__(
        self,
        model_id: str = "Qwen/Qwen3-Embedding-0.6B",
        *,
        device: str | None = None,
        batch_size: int = 64,
    ) -> None:
        self.model_id = model_id
        self.device = device
        self.batch_size = batch_size
        self._model = None

    def _ensure_loaded(self) -> None:
        if self._model is None:
            import torch
            from sentence_transformers import SentenceTransformer

            dev = self.device or ("cuda" if torch.cuda.is_available() else "cpu")
            self._model = SentenceTransformer(self.model_id, device=dev, trust_remote_code=True)

    def encode(self, texts: Sequence[str]) -> np.ndarray:
        if not texts:
            return np.zeros((0, 0), dtype=np.float32)
        self._ensure_loaded()
        vecs = self._model.encode(
            list(texts),
            batch_size=self.batch_size,
            normalize_embeddings=True,
            show_progress_bar=False,
        )
        return np.asarray(vecs, dtype=np.float32)


class VLLMChatCompleter:
    """Batched offline vLLM chat completer for MemoryCompiler & IterativeAgentLoop."""

    def __init__(
        self,
        model_id: str,
        *,
        revision: str | None = None,
        seed: int = 42,
        max_model_len: int = 32768,
        gpu_memory_utilization: float = 0.85,
        max_num_seqs: int = 64,
        enable_thinking: bool = False,
    ) -> None:
        self.model_id = model_id
        self.revision = revision
        self.seed = seed
        self.max_model_len = max_model_len
        self.gpu_memory_utilization = gpu_memory_utilization
        self.max_num_seqs = max_num_seqs
        self.enable_thinking = enable_thinking
        self._llm = None
        self._tokenizer = None

    def _ensure_loaded(self) -> None:
        if self._llm is None:
            from vllm import LLM

            kwargs = dict(
                model=self.model_id,
                revision=self.revision,
                dtype="bfloat16",
                tensor_parallel_size=1,
                seed=self.seed,
                max_model_len=self.max_model_len,
                gpu_memory_utilization=self.gpu_memory_utilization,
                enable_prefix_caching=True,
                max_num_seqs=self.max_num_seqs,
                max_num_batched_tokens=8192,
                safetensors_load_strategy="lazy",
            )
            if self.model_id.startswith("Qwen/Qwen3.5-") or self.model_id.startswith("google/gemma-3-"):
                kwargs["language_model_only"] = True
            self._llm = LLM(**kwargs)
            self._tokenizer = self._llm.get_tokenizer()

    def complete_batch(
        self,
        messages_list: Sequence[Sequence[Mapping[str, str]]],
        *,
        max_tokens: int = 1024,
        temperature: float = 0.0,
    ) -> tuple[list[str], int, int]:
        if not messages_list:
            return [], 0, 0
        self._ensure_loaded()
        from vllm import SamplingParams

        prompts = []
        for msgs in messages_list:
            ids = self._tokenizer.apply_chat_template(
                [dict(m) for m in msgs],
                add_generation_prompt=True,
                enable_thinking=self.enable_thinking,
                tokenize=True,
                return_dict=False,
            )
            if len(ids) + max_tokens > self.max_model_len:
                ids = ids[: self.max_model_len - max_tokens]
            prompts.append(dict(prompt_token_ids=ids))

        sp = SamplingParams(temperature=temperature, top_k=-1, top_p=1.0, max_tokens=max_tokens, seed=self.seed)
        outputs = self._llm.generate(prompts, sp, use_tqdm=False)
        texts = [o.outputs[0].text.strip() for o in outputs]
        in_tok = sum(len(o.prompt_token_ids) for o in outputs)
        out_tok = sum(len(o.outputs[0].token_ids) for o in outputs)
        return texts, in_tok, out_tok


class OpenAIChatCompleter:
    """Chat completer for OpenAI-compatible HTTP endpoints (e.g., `vllm serve`)."""

    def __init__(self, model: str, *, base_url: str | None = None, api_key: str | None = None) -> None:
        self.model = model
        self.base_url = base_url
        self.api_key = api_key
        self._client = None

    def _ensure_client(self) -> None:
        if self._client is None:
            from openai import OpenAI

            self._client = OpenAI(base_url=self.base_url, api_key=self.api_key)

    def complete_batch(
        self,
        messages_list: Sequence[Sequence[Mapping[str, str]]],
        *,
        max_tokens: int = 1024,
        temperature: float = 0.0,
    ) -> tuple[list[str], int, int]:
        self._ensure_client()
        texts: list[str] = []
        in_tok = out_tok = 0
        for msgs in messages_list:
            resp = self._client.chat.completions.create(
                model=self.model,
                messages=[dict(m) for m in msgs],
                max_tokens=max_tokens,
                temperature=temperature,
            )
            texts.append((resp.choices[0].message.content or "").strip())
            if resp.usage is not None:
                in_tok += int(resp.usage.prompt_tokens or 0)
                out_tok += int(resp.usage.completion_tokens or 0)
        return texts, in_tok, out_tok


class QwenRerankerAdapter:
    """Pointwise Pull probability scorer for Qwen3-Reranker models (returns calibrated P(yes) in [0, 1])."""

    INSTRUCTION = "Given a search query, retrieve relevant memory records that answer the query."

    def __init__(
        self,
        model_id: str = "Qwen/Qwen3-Reranker-4B",
        *,
        device: str | None = None,
        batch_size: int = 16,
        max_length: int = 4096,
    ) -> None:
        self.model_id = model_id
        self.device = device
        self.batch_size = batch_size
        self.max_length = max_length
        self._model = None
        self._tokenizer = None
        self._yes_id: int = 0
        self._no_id: int = 0

    def _ensure_loaded(self) -> None:
        if self._model is None:
            import torch
            from transformers import AutoModelForCausalLM, AutoTokenizer

            dev = self.device or ("cuda" if torch.cuda.is_available() else "cpu")
            self._tokenizer = AutoTokenizer.from_pretrained(self.model_id, padding_side="left")
            self._model = AutoModelForCausalLM.from_pretrained(self.model_id, torch_dtype=torch.bfloat16).to(dev)
            self._model.eval()
            self._yes_id = self._tokenizer.convert_tokens_to_ids("yes")
            self._no_id = self._tokenizer.convert_tokens_to_ids("no")

    def score(self, query: str, candidate_texts: Sequence[str]) -> list[float]:
        if not candidate_texts:
            return []
        self._ensure_loaded()
        import torch

        probs: list[float] = []
        dev = next(self._model.parameters()).device
        for start in range(0, len(candidate_texts), self.batch_size):
            batch = candidate_texts[start : start + self.batch_size]
            prompts = [
                (
                    f"<|im_start|>system\nJudge whether the Document meets the requirements based on the "
                    f"Query and the Instruct provided. Note that the answer can only be \"yes\" or \"no\".<|im_end|>\n"
                    f"<|im_start|>user\n<Instruct>: {self.INSTRUCTION}\n<Query>: {query}\n"
                    f"<Document>: {doc}<|im_end|>\n<|im_start|>assistant\n<think>\n\n</think>\n\n"
                )
                for doc in batch
            ]
            enc = self._tokenizer(
                prompts, padding=True, truncation=True, max_length=self.max_length, return_tensors="pt"
            ).to(dev)
            with torch.inference_mode():
                logits = self._model(**enc).logits[:, -1, :]
                yes_no = logits[:, [self._no_id, self._yes_id]]
                p_yes = torch.softmax(yes_no.float(), dim=-1)[:, 1].cpu().tolist()
            probs.extend(float(p) if math.isfinite(p) else 0.0 for p in p_yes)
        return probs
