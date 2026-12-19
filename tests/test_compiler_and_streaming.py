"""Tests for amor.compiler: relation canonicalization guards, conflict retention, streaming ingest, and persistence."""
from __future__ import annotations

import json
from typing import Mapping, Sequence

import numpy as np

from amor.compiler import MemoryCompiler, load_compiled_memory, save_compiled_memory
from amor.types import FactTriple, Record


class HashEmbedder:
    """Deterministic unit-norm bag-of-tokens embedder for fast CPU tests."""

    def __init__(self, dim: int = 64) -> None:
        self.dim = dim

    def encode(self, texts: Sequence[str]) -> np.ndarray:
        out = np.zeros((len(texts), self.dim), dtype=np.float32)
        for i, txt in enumerate(texts):
            for tok in txt.casefold().replace("(", " ").replace(")", " ").replace(",", " ").split():
                h = sum((k + 1) * ord(ch) for k, ch in enumerate(tok)) % self.dim
                out[i, h] += 1.0
            norm = float(np.linalg.norm(out[i]))
            if norm > 0:
                out[i] /= norm
        return out


class RuleCompleter:
    """Deterministic chat completer exercising the real MemoryCompiler LLM seam."""

    def complete_batch(
        self,
        messages_list: Sequence[Sequence[Mapping[str, str]]],
        *,
        max_tokens: int = 1024,
        temperature: float = 0.0,
    ) -> tuple[list[str], int, int]:
        outputs = []
        for msgs in messages_list:
            sys_txt = msgs[0]["content"]
            payload = json.loads(msgs[1]["content"])
            if "relation schema" in sys_txt:
                rels = []
                for row in payload:
                    lbl = row["label"]
                    if lbl in ("said", "spoke at"):
                        rels.append(dict(id=row["id"], canonical=lbl, cardinality="multiple", role="discourse"))
                    elif lbl == "was authored by":
                        # Deliberately propose an invalid active merge to test the passive hard guard!
                        rels.append(dict(id=row["id"], canonical="is author of", cardinality="single", role="content"))
                    elif lbl in ("capital is", "capital"):
                        rels.append(dict(id=row["id"], canonical="capital", cardinality="single", role="content"))
                    elif lbl == "likes":
                        rels.append(dict(id=row["id"], canonical="likes", cardinality="multiple", role="content"))
                    else:
                        rels.append(dict(id=row["id"], canonical=lbl, cardinality="multiple", role="content"))
                outputs.append(json.dumps(dict(relations=rels)))
            elif "resolve entity aliases" in sys_txt:
                ea, eb = payload["entity_a"], payload["entity_b"]
                # Propose both valid ('us'/'united states') and invalid ('alice coltrane'/'john coltrane') merges
                if {ea, eb} in ({"us", "united states"}, {"alice coltrane", "john coltrane"}):
                    outputs.append(json.dumps(dict(decision="SAME")))
                else:
                    outputs.append(json.dumps(dict(decision="DIFFERENT")))
            elif "factual memory store" in sys_txt:
                rel = payload["relation"]
                if rel == "capital":
                    outputs.append(json.dumps(dict(decision="SUPERSEDES", reason="single capital updated")))
                else:
                    outputs.append(json.dumps(dict(decision="COEXISTS", reason="multiple hobbies coexist")))
            else:
                outputs.append("{}")
        return outputs, len(messages_list) * 50, len(messages_list) * 15


def test_compile_guards_conflict_retention_and_roundtrip(tmp_path):
    records = [
        Record("r0", "Caroline said hello. Caroline likes hiking. Capital of Arcadia is Oldtown.", 0, "2024-01-01"),
        Record("r1", "Caroline likes painting. Capital of Arcadia is Newtown.", 1, "2024-06-01"),
        Record("r2", "Book X was authored by Alice Coltrane. John Coltrane played in US and United States.", 2, "2024-07-01"),
    ]
    raw_facts = [
        FactTriple("Caroline", "said", "hello", "r0"),
        FactTriple("Caroline", "likes", "hiking", "r0"),
        FactTriple("Arcadia", "capital is", "Oldtown", "r0"),
        FactTriple("Caroline", "likes", "painting", "r1"),
        FactTriple("Arcadia", "capital", "Newtown", "r1"),
        FactTriple("Book X", "was authored by", "Alice Coltrane", "r2"),
        FactTriple("John Coltrane", "played in", "US", "r2"),
        FactTriple("John Coltrane", "played in", "United States", "r2"),
    ]

    compiler = MemoryCompiler(embedder=HashEmbedder(), completer=RuleCompleter())
    compiled = compiler.compile(records, raw_facts, retention_policy="conflict_verified")

    # 1. Discourse triple dropped
    assert compiled.stats["discourse_dropped"] == 1
    assert all(f.relation != "said" for f in compiled.retained_facts)

    # 2. Passive/active direction guard prevented collapsing 'was authored by' -> 'is author of'
    assert compiled.relation_schema["was authored by"].canonical == "was authored by"

    # 3. Conflict-verified retention:
    #    - 'likes' COEXISTS: BOTH hiking (r0) and painting (r1) retained!
    likes_objs = {f.obj for f in compiled.retained_facts if f.relation == "likes"}
    assert likes_objs == {"hiking", "painting"}
    #    - 'capital' SUPERSEDES: Oldtown (r0) replaced by Newtown (r1) with explicit SupersessionPointer!
    cap_facts = [f for f in compiled.retained_facts if f.subject == "Arcadia"]
    assert len(cap_facts) == 1 and cap_facts[0].obj == "Newtown"
    assert len(compiled.supersessions) == 1
    assert compiled.supersessions[0].old_record_id == "r0"
    assert compiled.supersessions[0].target_record_ids == ("r1",)

    # 4. Alias precision guard allowed 'us' -> 'united states' and BLOCKED 'alice coltrane' <-> 'john coltrane'
    assert compiled.entity_aliases.get("us") == "united states"
    assert "alice coltrane" not in compiled.entity_aliases
    assert "john coltrane" not in compiled.entity_aliases

    # 5. Save & reload roundtrip preserves all structures identically
    save_compiled_memory(compiled, tmp_path / "mem")
    reloaded = load_compiled_memory(tmp_path / "mem")
    assert len(reloaded.records) == len(compiled.records)
    assert len(reloaded.retained_facts) == len(compiled.retained_facts)
    assert len(reloaded.supersessions) == 1
    assert reloaded.entity_aliases == compiled.entity_aliases


def test_streaming_ingest_updates_only_colliding_slot():
    records = [
        Record("r0", "Arcadia capital is Oldtown. Caroline likes hiking.", 0, "2024-01-01"),
        Record("r1", "Caroline likes painting.", 1, "2024-02-01"),
    ]
    facts = [
        FactTriple("Arcadia", "capital", "Oldtown", "r0"),
        FactTriple("Caroline", "likes", "hiking", "r0"),
        FactTriple("Caroline", "likes", "painting", "r1"),
    ]
    compiler = MemoryCompiler(embedder=HashEmbedder(), completer=RuleCompleter())
    base = compiler.compile(records, facts, retention_policy="conflict_verified")
    assert any(f.obj == "Oldtown" for f in base.retained_facts)

    # Stream new record updating Arcadia's capital to Metropolis
    new_rec = [Record("r2", "Arcadia capital is Metropolis.", 2, "2024-09-01")]
    new_facts = [FactTriple("Arcadia", "capital", "Metropolis", "r2")]
    updated, inc_stats = compiler.ingest_batch(base, new_rec, new_facts, retention_policy="conflict_verified")

    assert inc_stats["touched_slots"] == 1
    assert inc_stats["superseded_existing_slots"] == 1
    cap_objs = {f.obj for f in updated.retained_facts if f.subject == "Arcadia"}
    assert cap_objs == {"Metropolis"}
    # Untouched coexisting facts preserved completely
    assert {f.obj for f in updated.retained_facts if f.subject == "Caroline"} == {"hiking", "painting"}
    assert len(updated.supersessions) == 1
    assert updated.supersessions[0].target_record_ids == ("r2",)
