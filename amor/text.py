"""Pure text normalization, JSON parsing, precision alias guards, and surface entity matching."""
from __future__ import annotations

from collections import defaultdict
import json
import re
from typing import Iterable, Mapping, Sequence

import numpy as np

DETERMINERS: frozenset[str] = frozenset({"a", "an", "the"})

GENERIC_STOP_ENTITIES: frozenset[str] = frozenset({
    "the", "and", "for", "with", "from", "that", "this", "what", "which", "who", "where",
    "when", "why", "how", "film", "movie", "book", "song", "album", "first", "last", "same",
    "both", "more", "most", "born", "died", "american", "english", "british", "french",
    "german", "indian", "country", "city", "state", "place", "year", "date", "time", "name",
    "father", "mother", "wife", "husband", "son", "daughter", "director", "author", "writer",
    "actor", "actress", "king", "queen", "president", "person", "people", "man", "woman",
    "child", "children", "work", "life", "world", "new", "old", "one", "two", "three",
    "true", "false", "yes", "no", "not", "none", "null", "unknown",
})

_ACRONYM_SKIP = frozenset({"of", "the", "and", "in", "for"})


def normalize_text(text: str) -> str:
    """Casefold and collapse non-alphanumeric punctuation to single ASCII spaces."""
    if not isinstance(text, str):
        text = str(text)
    cleaned = "".join(ch if ch.isalnum() or ch.isspace() else " " for ch in text.casefold())
    return " ".join(cleaned.split())


def normalize_triple(triple: Sequence[str]) -> tuple[str, str, str]:
    """Normalize a 3-element (subject, relation, object) triple."""
    if len(triple) != 3:
        raise ValueError(f"Expected 3-element triple, got length {len(triple)}")
    return (normalize_text(triple[0]), normalize_text(triple[1]), normalize_text(triple[2]))


def fact_key(triple: Sequence[str]) -> str:
    """Canonical string key matching serialized normalized triple embeddings."""
    return str(normalize_triple(triple))


def is_passive_relation(label: str) -> bool:
    """Detect English passive voice predicates ending in 'by' (e.g., 'was authored by')."""
    tokens = normalize_text(label).split()
    return bool(tokens) and tokens[-1] == "by"


def acronym(label: str) -> str:
    """Return initialism for multi-word entity strings (e.g., 'united states' -> 'us')."""
    tokens = [t for t in normalize_text(label).split() if t not in _ACRONYM_SKIP]
    if len(tokens) < 2:
        return ""
    return "".join(t[0] for t in tokens)


def minmax_normalize(values: np.ndarray) -> np.ndarray:
    """Scale an array linearly into [0, 1]; returns zeros if constant or empty."""
    arr = np.asarray(values, dtype=np.float64)
    if arr.size == 0:
        return arr
    lo, hi = float(arr.min()), float(arr.max())
    if hi - lo <= 1e-12:
        return np.zeros_like(arr)
    return (arr - lo) / (hi - lo)


def parse_json_object(text: str) -> dict | None:
    """Extract the first valid JSON object from an LLM completion, stripping code fences."""
    cleaned = text.strip()
    if cleaned.startswith("```"):
        cleaned = re.sub(r"^```[a-zA-Z]*\n?", "", cleaned)
        cleaned = re.sub(r"\n?```$", "", cleaned).strip()
    try:
        obj = json.loads(cleaned)
        return obj if isinstance(obj, dict) else None
    except Exception:
        match = re.search(r"\{.*\}", cleaned, flags=re.S)
        if not match:
            return None
        try:
            obj = json.loads(match.group(0))
            return obj if isinstance(obj, dict) else None
        except Exception:
            return None


def is_valid_alias_pair(src: str, dst: str) -> bool:
    """Deterministic precision guard preventing false entity merges:
      1. Never merge strings that both contain digits with distinct digit sequences
         (e.g., '2011 world judo championships' != '2017 world judo championships').
      2. Never merge two 2-token names sharing the exact same last token with distinct
         multi-character non-determiner first tokens (e.g., 'alice coltrane' != 'john coltrane').
    """
    a, b = normalize_text(src), normalize_text(dst)
    if not a or not b or a == b:
        return False
    digits_a = re.findall(r"\d+", a)
    digits_b = re.findall(r"\d+", b)
    if digits_a and digits_b and digits_a != digits_b:
        return False
    toks_a, toks_b = a.split(), b.split()
    if (
        len(toks_a) == 2
        and len(toks_b) == 2
        and toks_a[1] == toks_b[1]
        and toks_a[0] != toks_b[0]
        and len(toks_a[0]) > 1
        and len(toks_b[0]) > 1
        and not any(ch.isdigit() for ch in toks_a[0] + toks_b[0])
        and toks_a[0] not in DETERMINERS
        and toks_b[0] not in DETERMINERS
    ):
        return False
    return True


def filter_alias_map(raw_map: Mapping[str, str]) -> dict[str, str]:
    """Apply deterministic precision guards to an entity alias map."""
    clean: dict[str, str] = {}
    for src, dst in raw_map.items():
        n_src, n_dst = normalize_text(src), normalize_text(dst)
        if is_valid_alias_pair(n_src, n_dst):
            clean[n_src] = n_dst
    return clean


class SurfaceEntityMatcher:
    """Longest-span non-overlapping matcher over normalized entity names and aliases."""

    def __init__(
        self,
        entity_to_id: Mapping[str, int],
        entity_doc_freq: np.ndarray,
        entity_aliases: Mapping[str, str] | None = None,
        *,
        max_doc_freq: int = 10,
        min_chars: int = 3,
    ) -> None:
        surface_to_id: dict[str, int] = dict(entity_to_id)
        if entity_aliases:
            for raw_e, canon_e in entity_aliases.items():
                if canon_e in entity_to_id and raw_e not in surface_to_id:
                    surface_to_id[raw_e] = entity_to_id[canon_e]

        self._by_first_tok: dict[str, list[tuple[int, str, int]]] = defaultdict(list)
        for surface, eid in surface_to_id.items():
            if (
                len(surface) < min_chars
                or surface in GENERIC_STOP_ENTITIES
                or surface.replace(" ", "").isdigit()
            ):
                continue
            if float(entity_doc_freq[eid]) > max_doc_freq:
                continue
            toks = surface.split()
            if toks:
                self._by_first_tok[toks[0]].append((len(toks), surface, eid))
        for tok in self._by_first_tok:
            self._by_first_tok[tok].sort(key=lambda x: (-x[0], x[1]))

    def match(self, query: str) -> list[tuple[int, str]]:
        """Return matched (entity_id, surface_form) pairs via greedy longest-span scan."""
        q_toks = normalize_text(query).split()
        matched: list[tuple[int, str]] = []
        i = 0
        while i < len(q_toks):
            found = None
            for length, surface, eid in self._by_first_tok.get(q_toks[i], ()):
                if i + length <= len(q_toks) and " ".join(q_toks[i : i + length]) == surface:
                    found = (length, eid, surface)
                    break
            if found is not None:
                matched.append((found[1], found[2]))
                i += found[0]
            else:
                i += 1
        return matched


def fuse_rrf(
    ranked_lists: Sequence[Sequence[int]],
    top_k: int,
    *,
    kappa: int = 60,
    weights: Sequence[float] | None = None,
) -> list[tuple[int, float]]:
    """Weighted Reciprocal Rank Fusion over integer item ID lists."""
    w_list = [1.0] * len(ranked_lists) if weights is None else list(weights)
    if len(w_list) != len(ranked_lists):
        raise ValueError("weights length must match ranked_lists length")
    scores: dict[int, float] = {}
    first_pos: dict[int, tuple[int, int]] = {}
    for li, (lst, weight) in enumerate(zip(ranked_lists, w_list, strict=True)):
        seen: set[int] = set()
        for rank, item_id in enumerate(lst, start=1):
            if item_id in seen:
                continue
            seen.add(item_id)
            scores[item_id] = scores.get(item_id, 0.0) + weight / (kappa + rank)
            first_pos.setdefault(item_id, (li, rank))
    ordered = sorted(scores, key=lambda idx: (-scores[idx], first_pos[idx]))[:top_k]
    return [(idx, scores[idx]) for idx in ordered]


def deduplicate_triples(triples: Iterable[Sequence[str]]) -> list[tuple[str, str, str]]:
    """Order-preserving deduplication by normalized triple text."""
    seen: set[tuple[str, str, str]] = set()
    out: list[tuple[str, str, str]] = []
    for tri in triples:
        norm = normalize_triple(tri)
        if norm not in seen:
            seen.add(norm)
            out.append((tri[0], tri[1], tri[2]))
    return out
