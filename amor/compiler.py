"""Offline & streaming memory compiler for AMOR v2.

Handles:
  1. Direction- and polarity-preserving relation canonicalization + discourse filtering.
  2. Precision-guarded entity alias resolution.
  3. Conflict-verified fact retention (SUPERSEDES / COEXISTS / REDUNDANT) with explicit
     SupersessionPointers (replacing blanket keep-last).
  4. Chronological streaming continual updates (`ingest_batch`) touching only colliding slots.
"""
from __future__ import annotations

from collections import defaultdict
import json
import math
from pathlib import Path
from time import perf_counter
from typing import Mapping, Sequence

import numpy as np

from amor.text import (
    acronym,
    deduplicate_triples,
    filter_alias_map,
    is_passive_relation,
    is_valid_alias_pair,
    normalize_text,
    normalize_triple,
    parse_json_object,
)
from amor.types import (
    AMORConfig,
    ChatCompleter,
    CompiledMemory,
    Embedder,
    FactTriple,
    Record,
    RelationSpec,
    SupersessionPointer,
)

RELATION_SCHEMA_PROMPT = """You organize a knowledge graph relation schema from relation labels and example (subject, relation, object) triples.
For EVERY input id, return exactly one JSON object inside {"relations": [...]}:
{"id": int, "canonical": "concise relation in exact subject->object direction", "cardinality": "single" or "multiple", "role": "content" or "discourse"}.

Strict rules:
1. Preserve exact subject->object argument direction! NEVER assign the same canonical name to active vs passive voice or inverse relations (e.g., "is the author of" != "was authored by"; "parent of" != "child of").
2. Preserve polarity and negation! NEVER merge antonyms (e.g., "allow" != "forbids").
3. Preserve semantic distinction! NEVER merge merely related predicates (e.g., "educated at" != "is located in"; "birth date" != "birth place").
4. Use identical concise canonical wording ONLY for true direction-preserving synonyms (e.g., "born in" and "place of birth is").
5. cardinality="single" means a subject holds at most one value at a given state so a newer conflicting assertion replaces the older one (e.g., capital, current leader, primary language written in, residence, occupation, birth date). cardinality="multiple" means multiple values naturally coexist across records (e.g., films directed, awards won, places visited, hobbies/likes, friends, events attended). When uncertain, use "multiple".
6. role="discourse" ONLY for conversational bookkeeping links stating a speaker talked/said/replied/spoke at a time (e.g., "said", "spoke at", "said to", "asked"). All factual assertions about people, preferences, events, or entities are role="content".

Output ONLY valid JSON: {"relations": [...]}. No other text."""

CONFLICT_VERIFICATION_PROMPT = """You maintain a factual memory store. Given a subject, a canonical relation, and two assertions extracted from earlier vs. later records (with source positions and optional timestamps), decide whether the later assertion REPLACES/SUPERSEDES the earlier one or COEXISTS with it.

Rules:
- Return "SUPERSEDES" when the two values are mutually exclusive for the same state/attribute or represent a factual update/correction (e.g., language a text was written in changed from Sanskrit to English; country's prime minister changed; a person moved to a new city; a corrected factual attribute).
- Return "COEXISTS" when both assertions can simultaneously be true (e.g., a person likes both hiking and painting; a director made two different films; a person visited two cities; a person has two friends/awards; distinct events at different times).
- If the earlier and later assertions state the same value with minor rewording, return "REDUNDANT".

Return ONLY valid JSON: {"decision": "SUPERSEDES" | "COEXISTS" | "REDUNDANT", "reason": "short phrase"}."""

ENTITY_ALIAS_PROMPT = """You resolve entity aliases for a sparse entity-indexed memory graph.
Given two normalized entity names and one example triple for each, decide whether they refer to the EXACT SAME real-world entity (e.g., "us" and "united states", "nyc" and "new york city", "jfk" and "john f kennedy").

Strict rules:
- Return "SAME" ONLY when you are highly confident both strings denote the exact same entity (acronyms, abbreviations, spelling variants, full name vs shortened name of the same entity).
- Return "DIFFERENT" if they are distinct entities, different people with the same last name, events in different years, a part vs whole, a person vs their work/organization, or if uncertain. Precision is critical: do NOT merge distinct entities.

Return ONLY valid JSON: {"decision": "SAME" | "DIFFERENT"}."""


def _cluster_indices(vectors: np.ndarray, batch_size: int = 32) -> np.ndarray:
    """Group embedding rows into coherent batches of size <= batch_size."""
    n = len(vectors)
    if n <= batch_size:
        return np.zeros(n, dtype=int)
    n_clusters = max(1, math.ceil(n / batch_size))
    try:
        from sklearn.cluster import BisectingKMeans

        return BisectingKMeans(n_clusters=n_clusters, random_state=42).fit_predict(vectors)
    except ImportError:
        return np.arange(n, dtype=int) // batch_size


class MemoryCompiler:
    """Deep module compiling raw extracted triples into clean, conflict-verified AMOR v2 memory.

    Accepts optional `embedder` and `completer` adapters at the seam. When `completer` is None,
    operates deterministically (preserving raw relations and applying cardinality-only retention),
    enabling fast offline tests and low-cost streaming updates.
    """

    def __init__(
        self,
        *,
        embedder: Embedder | None = None,
        completer: ChatCompleter | None = None,
        config: AMORConfig | None = None,
    ) -> None:
        self.embedder = embedder
        self.completer = completer
        self.config = config or AMORConfig()

    def compile(
        self,
        records: Sequence[Record],
        raw_facts: Sequence[FactTriple],
        *,
        retention_policy: str = "conflict_verified",
        relation_schema: Mapping[str, RelationSpec] | None = None,
        entity_aliases: Mapping[str, str] | None = None,
    ) -> CompiledMemory:
        """Compile raw records & extracted triples into an immutable `CompiledMemory`."""
        if retention_policy not in ("conflict_verified", "cardinality_only", "keep_all"):
            raise ValueError(f"Unsupported retention_policy {retention_policy!r}")

        t_start = perf_counter()
        ordered_records = tuple(sorted(records, key=lambda r: r.position))
        record_map = {r.record_id: r for r in ordered_records}

        # Collect examples for relations & entities
        rel_examples: dict[str, list[list[str]]] = defaultdict(list)
        ent_example: dict[str, list[str]] = {}
        for fact in raw_facts:
            if fact.record_id not in record_map:
                raise ValueError(f"Fact references unknown record_id {fact.record_id!r}")
            s, r, o = normalize_triple(fact.as_list())
            if len(rel_examples[r]) < 2 and fact.as_list() not in rel_examples[r]:
                rel_examples[r].append(fact.as_list())
            ent_example.setdefault(s, fact.as_list())
            ent_example.setdefault(o, fact.as_list())

        tokens = dict(schema_in=0, schema_out=0, alias_in=0, alias_out=0, conflict_in=0, conflict_out=0)

        # 1. Direction- & polarity-preserving relation schema
        t_s = perf_counter()
        if relation_schema is not None:
            schema = {normalize_text(k): v for k, v in relation_schema.items()}
        else:
            schema, s_in, s_out = self._build_relation_schema(rel_examples)
            tokens["schema_in"], tokens["schema_out"] = s_in, s_out
        schema_sec = perf_counter() - t_s

        # 2. Precision-guarded entity alias map
        t_a = perf_counter()
        if entity_aliases is not None:
            aliases = filter_alias_map(entity_aliases)
        else:
            aliases, a_in, a_out = self._build_entity_aliases(ent_example)
            tokens["alias_in"], tokens["alias_out"] = a_in, a_out
        alias_sec = perf_counter() - t_a

        # 3. Discourse filtering + Conflict-verified fact retention + Supersession pointers
        t_c = perf_counter()
        retained, supersessions, conflict_stats, c_in, c_out = self._resolve_facts(
            ordered_records, raw_facts, schema, aliases, retention_policy=retention_policy
        )
        tokens["conflict_in"], tokens["conflict_out"] = c_in, c_out
        conflict_sec = perf_counter() - t_c

        stats = dict(
            raw_triples=len(raw_facts),
            discourse_dropped=conflict_stats["discourse_dropped"],
            retained_triples=len(retained),
            supersession_count=len(supersessions),
            unique_raw_relations=len(rel_examples),
            unique_canonical_relations=len({spec.canonical for spec in schema.values()}),
            alias_merged_entities=len(aliases),
            conflict_pairs_checked=conflict_stats["pairs_checked"],
            conflict_decisions=conflict_stats["decisions"],
            tokens=tokens,
            seconds=dict(
                schema=round(schema_sec, 3),
                alias=round(alias_sec, 3),
                conflict=round(conflict_sec, 3),
                total=round(perf_counter() - t_start, 3),
            ),
        )
        return CompiledMemory(
            records=ordered_records,
            raw_facts=tuple(raw_facts),
            retained_facts=tuple(retained),
            relation_schema=schema,
            entity_aliases=aliases,
            supersessions=tuple(supersessions),
            stats=stats,
        )

    def ingest_batch(
        self,
        existing: CompiledMemory,
        new_records: Sequence[Record],
        new_facts: Sequence[FactTriple],
        *,
        retention_policy: str = "conflict_verified",
    ) -> tuple[CompiledMemory, dict]:
        """Incrementally ingest a chronological stream batch, checking ONLY newly colliding slots."""
        t0 = perf_counter()
        existing_ids = {r.record_id for r in existing.records}
        for rec in new_records:
            if rec.record_id in existing_ids:
                raise ValueError(f"Duplicate record_id during streaming ingest: {rec.record_id!r}")

        all_records = tuple(sorted(list(existing.records) + list(new_records), key=lambda r: r.position))
        record_map = {r.record_id: r for r in all_records}

        # Reuse existing relation schema for known relations; classify only unseen labels
        schema = dict(existing.relation_schema)
        unseen_rels: dict[str, list[list[str]]] = defaultdict(list)
        for fact in new_facts:
            if fact.record_id not in record_map:
                raise ValueError(f"New fact references unknown record_id {fact.record_id!r}")
            _, r, _ = normalize_triple(fact.as_list())
            if r not in schema and len(unseen_rels[r]) < 2:
                unseen_rels[r].append(fact.as_list())
        if unseen_rels:
            new_schema, _, _ = self._build_relation_schema(unseen_rels)
            schema.update(new_schema)

        aliases = dict(existing.entity_aliases)

        # Index existing retained facts by canonical slot (cs, cr)
        existing_by_slot: dict[tuple[str, str], dict[str, list[FactTriple]]] = defaultdict(lambda: defaultdict(list))
        for fact in existing.retained_facts:
            cs, cr, _, role = self._canon(fact, schema, aliases)
            if role != "discourse":
                existing_by_slot[(cs, cr)][fact.record_id].append(fact)

        # Group new content facts by canonical slot
        new_by_slot: dict[tuple[str, str], dict[str, list[FactTriple]]] = defaultdict(lambda: defaultdict(list))
        discourse_dropped = 0
        for fact in new_facts:
            cs, cr, _, role = self._canon(fact, schema, aliases)
            if role == "discourse":
                discourse_dropped += 1
                continue
            new_by_slot[(cs, cr)][fact.record_id].append(fact)

        # Resolve ONLY the slots touched by the new batch!
        touched_slots = set(new_by_slot.keys())
        conflict_queries = []
        conflict_meta = []
        superseded_existing: set[tuple[tuple[str, str], str]] = set()
        new_supersessions: list[SupersessionPointer] = list(existing.supersessions)

        for slot in sorted(touched_slots):
            prev_recs = existing_by_slot.get(slot)
            if not prev_recs:
                continue
            new_recs = new_by_slot[slot]
            latest_rid = max(new_recs.keys(), key=lambda rid: self._order_key(record_map[rid]))
            latest_facts = new_recs[latest_rid]
            latest_objs = sorted({self._canon(f, schema, aliases)[2] for f in latest_facts})
            card = schema.get(normalize_text(latest_facts[0].relation), RelationSpec(slot[1])).cardinality

            for old_rid, old_facts in prev_recs.items():
                old_objs = sorted({self._canon(f, schema, aliases)[2] for f in old_facts})
                if old_objs == latest_objs:
                    continue
                if retention_policy == "keep_all":
                    continue
                if retention_policy == "cardinality_only" or self.completer is None:
                    if card == "single":
                        superseded_existing.add((slot, old_rid))
                        for f in old_facts:
                            new_supersessions.append(
                                SupersessionPointer(old_rid, f, slot[0], slot[1], (latest_rid,))
                            )
                else:
                    payload = self._conflict_payload(
                        slot[0], slot[1], card, record_map[old_rid], old_objs, old_facts[0],
                        record_map[latest_rid], latest_objs, latest_facts[0],
                    )
                    conflict_queries.append([
                        {"role": "system", "content": CONFLICT_VERIFICATION_PROMPT},
                        {"role": "user", "content": json.dumps(payload, ensure_ascii=False)},
                    ])
                    conflict_meta.append((slot, old_rid, old_facts, latest_rid, card))

        if conflict_queries and self.completer is not None:
            resps, _, _ = self.completer.complete_batch(conflict_queries, max_tokens=96)
            for (slot, old_rid, old_facts, latest_rid, card), resp in zip(conflict_meta, resps, strict=True):
                obj = parse_json_object(resp)
                dec = (
                    obj.get("decision")
                    if obj and obj.get("decision") in ("SUPERSEDES", "COEXISTS", "REDUNDANT")
                    else ("SUPERSEDES" if card == "single" else "COEXISTS")
                )
                if dec == "SUPERSEDES":
                    superseded_existing.add((slot, old_rid))
                    for f in old_facts:
                        new_supersessions.append(
                            SupersessionPointer(old_rid, f, slot[0], slot[1], (latest_rid,))
                        )

        # Build updated retained fact list
        updated_retained: list[FactTriple] = []
        for fact in existing.retained_facts:
            cs, cr, _, role = self._canon(fact, schema, aliases)
            if role == "discourse":
                continue
            if ((cs, cr), fact.record_id) not in superseded_existing:
                updated_retained.append(fact)

        # Deduplicate & append new non-discourse facts (resolving intra-batch collisions via latest)
        for slot, by_rec in new_by_slot.items():
            for rid, flist in by_rec.items():
                for s, r, o in deduplicate_triples(f.as_list() for f in flist):
                    updated_retained.append(FactTriple(s, r, o, rid))

        inc_ms = (perf_counter() - t0) * 1000.0
        inc_stats = dict(
            batch_records=len(new_records),
            batch_facts=len(new_facts),
            touched_slots=len(touched_slots),
            conflict_checks=len(conflict_queries),
            superseded_existing_slots=len(superseded_existing),
            discourse_dropped=discourse_dropped,
            incremental_ms=round(inc_ms, 3),
        )
        updated = CompiledMemory(
            records=all_records,
            raw_facts=existing.raw_facts + tuple(new_facts),
            retained_facts=tuple(updated_retained),
            relation_schema=schema,
            entity_aliases=aliases,
            supersessions=tuple(new_supersessions),
            stats={**existing.stats, "last_stream_batch": inc_stats},
        )
        return updated, inc_stats

    def _canon(
        self,
        fact: FactTriple,
        schema: Mapping[str, RelationSpec],
        aliases: Mapping[str, str],
    ) -> tuple[str, str, str, str]:
        s, r, o = normalize_triple(fact.as_list())
        spec = schema.get(r)
        cr = spec.canonical if spec else r
        role = spec.role if spec else "content"
        return aliases.get(s, s), cr, aliases.get(o, o), role

    @staticmethod
    def _order_key(rec: Record) -> tuple[str, int]:
        return (rec.timestamp if rec.timestamp is not None else "", rec.position)

    @staticmethod
    def _conflict_payload(
        cs: str,
        cr: str,
        card: str,
        old_rec: Record,
        old_objs: list[str],
        old_fact: FactTriple,
        new_rec: Record,
        new_objs: list[str],
        new_fact: FactTriple,
    ) -> dict:
        return dict(
            subject=cs,
            relation=cr,
            schema_cardinality=card,
            earlier=dict(
                position=old_rec.position,
                timestamp=old_rec.timestamp,
                objects=old_objs,
                example_triple=old_fact.as_list(),
            ),
            later=dict(
                position=new_rec.position,
                timestamp=new_rec.timestamp,
                objects=new_objs,
                example_triple=new_fact.as_list(),
            ),
        )

    def _build_relation_schema(
        self, rel_examples: Mapping[str, list[list[str]]]
    ) -> tuple[dict[str, RelationSpec], int, int]:
        g_rels = sorted(rel_examples.keys())
        if not g_rels:
            return {}, 0, 0
        if self.completer is None:
            return {r: RelationSpec(canonical=r, cardinality="multiple", role="content") for r in g_rels}, 0, 0

        rel_records = [dict(id=i, label=r, examples=rel_examples[r]) for i, r in enumerate(g_rels)]
        rel_vecs = self.embedder.encode(g_rels) if self.embedder is not None else None
        clabels = _cluster_indices(rel_vecs, batch_size=32) if rel_vecs is not None else np.arange(len(g_rels)) // 32

        clusters: dict[int, list[dict]] = defaultdict(list)
        for rec, cl in zip(rel_records, clabels, strict=True):
            clusters[int(cl)].append(rec)

        batches = [rows[i : i + 32] for rows in clusters.values() for i in range(0, len(rows), 32)]
        msgs = [
            [
                {"role": "system", "content": RELATION_SCHEMA_PROMPT},
                {"role": "user", "content": json.dumps(batch, ensure_ascii=False)},
            ]
            for batch in batches
        ]
        resps, in_tok, out_tok = self.completer.complete_batch(msgs, max_tokens=2048)

        raw_schema: dict[str, RelationSpec] = {}
        for batch, resp in zip(batches, resps, strict=True):
            obj = parse_json_object(resp)
            by_id = {}
            if obj and isinstance(obj.get("relations"), list):
                for item in obj["relations"]:
                    if isinstance(item, dict) and isinstance(item.get("id"), int):
                        by_id[item["id"]] = item
            for row in batch:
                item = by_id.get(row["id"])
                if item and isinstance(item.get("canonical"), str) and item["canonical"].strip():
                    can = normalize_text(item["canonical"])
                    card = item["cardinality"] if item.get("cardinality") in ("single", "multiple") else "multiple"
                    role = item["role"] if item.get("role") in ("content", "discourse") else "content"
                else:
                    can, card, role = row["label"], "multiple", "content"
                # Hard passive/active directionality guard
                if is_passive_relation(row["label"]) != is_passive_relation(can):
                    can = row["label"]
                raw_schema[row["label"]] = RelationSpec(canonical=can, cardinality=card, role=role)

        # Centroid cosine guard preventing semantic drift inside canonical groups
        if rel_vecs is None:
            return raw_schema, in_tok, out_tok

        can_members: dict[str, list[str]] = defaultdict(list)
        for r, spec in raw_schema.items():
            can_members[spec.canonical].append(r)
        rel_to_idx = {r: i for i, r in enumerate(g_rels)}
        final_schema: dict[str, RelationSpec] = {}
        min_cos = self.config.relation_centroid_min_cos

        for can, members in can_members.items():
            if len(members) == 1:
                r = members[0]
                final_schema[r] = raw_schema[r]
                continue
            sub_v = rel_vecs[[rel_to_idx[r] for r in members]]
            centroid = sub_v.mean(axis=0)
            centroid /= max(1e-8, float(np.linalg.norm(centroid)))
            sims = sub_v @ centroid
            tight = [r for r, sc in zip(members, sims, strict=True) if float(sc) >= min_cos]
            if len(tight) >= 2:
                cards = [raw_schema[r].cardinality for r in tight]
                roles = [raw_schema[r].role for r in tight]
                grp_card = "single" if cards.count("single") > len(cards) / 2 else "multiple"
                grp_role = "discourse" if all(x == "discourse" for x in roles) else "content"
                for r in tight:
                    final_schema[r] = RelationSpec(canonical=can, cardinality=grp_card, role=grp_role)
            for r in members:
                if r not in final_schema:
                    spec = raw_schema[r]
                    final_schema[r] = RelationSpec(canonical=r, cardinality=spec.cardinality, role=spec.role)
        return final_schema, in_tok, out_tok

    def _build_entity_aliases(
        self, ent_example: Mapping[str, list[str]]
    ) -> tuple[dict[str, str], int, int]:
        g_ents = sorted(e for e in ent_example.keys() if e)
        if len(g_ents) < 2 or self.completer is None or self.embedder is None:
            return {}, 0, 0

        cand_pairs: dict[tuple[str, str], float] = {}
        acro_map: dict[str, list[str]] = defaultdict(list)
        for e in g_ents:
            ac = acronym(e)
            if len(ac) >= 2:
                acro_map[ac].append(e)
        ent_set = set(g_ents)
        for ac, fulls in acro_map.items():
            if ac in ent_set:
                for full in fulls:
                    if is_valid_alias_pair(ac, full):
                        pair = (ac, full) if ac < full else (full, ac)
                        cand_pairs[pair] = 0.95

        ent_vecs = self.embedder.encode(g_ents)
        n = len(g_ents)
        bs = 1024
        k_top = min(6, n)
        min_cos = self.config.alias_candidate_min_cos
        for start in range(0, n, bs):
            end = min(n, start + bs)
            sims = ent_vecs[start:end] @ ent_vecs.T
            top_idx = np.argpartition(-sims, kth=k_top - 1, axis=1)[:, :k_top]
            for r_off in range(end - start):
                i = start + r_off
                ei = g_ents[i]
                for j in top_idx[r_off]:
                    j = int(j)
                    sc = float(sims[r_off, j])
                    if j == i or sc < min_cos:
                        continue
                    ej = g_ents[j]
                    if not is_valid_alias_pair(ei, ej):
                        continue
                    pair = (ei, ej) if ei < ej else (ej, ei)
                    cand_pairs[pair] = max(cand_pairs.get(pair, 0.0), sc)

        sorted_pairs = sorted(cand_pairs.items(), key=lambda kv: -kv[1])[: self.config.alias_max_candidates]
        if not sorted_pairs:
            return {}, 0, 0

        msgs = [
            [
                {"role": "system", "content": ENTITY_ALIAS_PROMPT},
                {
                    "role": "user",
                    "content": json.dumps(
                        dict(
                            entity_a=ea,
                            example_a=ent_example[ea],
                            entity_b=eb,
                            example_b=ent_example[eb],
                        ),
                        ensure_ascii=False,
                    ),
                },
            ]
            for (ea, eb), _ in sorted_pairs
        ]
        resps, in_tok, out_tok = self.completer.complete_batch(msgs, max_tokens=64)

        adj: dict[str, list[str]] = defaultdict(list)
        for ((ea, eb), _), resp in zip(sorted_pairs, resps, strict=True):
            obj = parse_json_object(resp)
            if obj and obj.get("decision") == "SAME" and is_valid_alias_pair(ea, eb):
                adj[ea].append(eb)
                adj[eb].append(ea)

        alias_map: dict[str, str] = {}
        visited: set[str] = set()
        for e in sorted(adj.keys()):
            if e in visited:
                continue
            comp: list[str] = []
            stack = [e]
            visited.add(e)
            while stack:
                cur = stack.pop()
                comp.append(cur)
                for nb in adj[cur]:
                    if nb not in visited:
                        visited.add(nb)
                        stack.append(nb)
            if len(comp) <= self.config.alias_max_cluster_size:
                rep = max(comp, key=lambda s: (len(s), s))
                for m in comp:
                    if is_valid_alias_pair(m, rep):
                        alias_map[m] = rep
        return alias_map, in_tok, out_tok

    def _resolve_facts(
        self,
        ordered_records: Sequence[Record],
        raw_facts: Sequence[FactTriple],
        schema: Mapping[str, RelationSpec],
        aliases: Mapping[str, str],
        *,
        retention_policy: str,
    ) -> tuple[list[FactTriple], list[SupersessionPointer], dict, int, int]:
        record_map = {r.record_id: r for r in ordered_records}
        slots: dict[tuple[str, str], dict[tuple[tuple[str, int], str], list[tuple[FactTriple, str, str]]]] = defaultdict(
            lambda: defaultdict(list)
        )
        discourse_dropped = 0
        for fact in raw_facts:
            cs, cr, co, role = self._canon(fact, schema, aliases)
            if role == "discourse":
                discourse_dropped += 1
                continue
            rec = record_map[fact.record_id]
            card = schema.get(normalize_text(fact.relation), RelationSpec(cr)).cardinality
            slots[(cs, cr)][(self._order_key(rec), fact.record_id)].append((fact, co, card))

        conflict_queries = []
        conflict_meta = []
        superseded: dict[tuple[tuple[str, str], tuple[tuple[str, int], str]], str] = {}
        decisions: dict[str, int] = defaultdict(int)

        if retention_policy != "keep_all":
            for (cs, cr), by_rec in slots.items():
                if len(by_rec) <= 1:
                    continue
                rec_keys_sorted = sorted(by_rec.keys())
                all_objs = {co for entries in by_rec.values() for _, co, _ in entries}
                if len(all_objs) <= 1:
                    continue
                latest_k = rec_keys_sorted[-1]
                latest_entries = by_rec[latest_k]
                latest_objs = sorted({co for _, co, _ in latest_entries})
                card = latest_entries[0][2]

                for earlier_k in rec_keys_sorted[:-1]:
                    earlier_entries = by_rec[earlier_k]
                    earlier_objs = sorted({co for _, co, _ in earlier_entries})
                    if earlier_objs == latest_objs:
                        continue
                    if retention_policy == "cardinality_only" or self.completer is None:
                        if card == "single":
                            superseded[((cs, cr), earlier_k)] = latest_k[1]
                            decisions["SUPERSEDES"] += 1
                        else:
                            decisions["COEXISTS"] += 1
                    else:
                        payload = self._conflict_payload(
                            cs, cr, card,
                            record_map[earlier_k[1]], earlier_objs, earlier_entries[0][0],
                            record_map[latest_k[1]], latest_objs, latest_entries[0][0],
                        )
                        conflict_queries.append([
                            {"role": "system", "content": CONFLICT_VERIFICATION_PROMPT},
                            {"role": "user", "content": json.dumps(payload, ensure_ascii=False)},
                        ])
                        conflict_meta.append(((cs, cr), earlier_k, latest_k[1], card))

        in_tok = out_tok = 0
        if conflict_queries and self.completer is not None:
            resps, in_tok, out_tok = self.completer.complete_batch(conflict_queries, max_tokens=96)
            for (slot, earlier_k, latest_rid, card), resp in zip(conflict_meta, resps, strict=True):
                obj = parse_json_object(resp)
                dec = (
                    obj.get("decision")
                    if obj and obj.get("decision") in ("SUPERSEDES", "COEXISTS", "REDUNDANT")
                    else ("SUPERSEDES" if card == "single" else "COEXISTS")
                )
                decisions[dec] += 1
                if dec == "SUPERSEDES":
                    superseded[(slot, earlier_k)] = latest_rid

        retained_by_rec: dict[str, list[FactTriple]] = defaultdict(list)
        supersessions: list[SupersessionPointer] = []
        for (cs, cr), by_rec in slots.items():
            for rk, entries in by_rec.items():
                rid = rk[1]
                target_rid = superseded.get(((cs, cr), rk))
                if target_rid is not None:
                    for fact, _, _ in entries:
                        supersessions.append(SupersessionPointer(rid, fact, cs, cr, (target_rid,)))
                else:
                    for fact, _, _ in entries:
                        retained_by_rec[rid].append(fact)

        retained_flat: list[FactTriple] = []
        for rec in ordered_records:
            for s, r, o in deduplicate_triples(f.as_list() for f in retained_by_rec.get(rec.record_id, ())):
                retained_flat.append(FactTriple(s, r, o, rec.record_id))

        return (
            retained_flat,
            supersessions,
            dict(discourse_dropped=discourse_dropped, pairs_checked=len(conflict_queries), decisions=dict(decisions)),
            in_tok,
            out_tok,
        )


def save_compiled_memory(memory: CompiledMemory, directory: str | Path) -> Path:
    """Persist a `CompiledMemory` bundle cleanly as JSON artifacts."""
    out = Path(directory)
    out.mkdir(parents=True, exist_ok=True)
    records_payload = [
        dict(
            record_id=r.record_id,
            text=r.text,
            position=r.position,
            timestamp=r.timestamp,
            window_neighbors=list(r.window_neighbors),
            metadata=r.metadata,
        )
        for r in memory.records
    ]
    raw_by_rec: dict[str, list[list[str]]] = defaultdict(list)
    for f in memory.raw_facts:
        raw_by_rec[f.record_id].append(f.as_list())
    ret_by_rec: dict[str, list[list[str]]] = {r.record_id: [] for r in memory.records}
    for f in memory.retained_facts:
        ret_by_rec[f.record_id].append(f.as_list())

    schema_payload = {
        r: dict(canonical=s.canonical, cardinality=s.cardinality, role=s.role)
        for r, s in memory.relation_schema.items()
    }
    sup_payload = [
        dict(
            old_record_id=sp.old_record_id,
            old_triple=sp.old_triple.as_list(),
            canonical_subject=sp.canonical_subject,
            canonical_relation=sp.canonical_relation,
            target_record_ids=list(sp.target_record_ids),
        )
        for sp in memory.supersessions
    ]

    (out / "records.json").write_text(json.dumps(records_payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    (out / "raw_facts.json").write_text(json.dumps(raw_by_rec, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    (out / "retained_facts.json").write_text(json.dumps(ret_by_rec, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    (out / "relation_schema.json").write_text(json.dumps(schema_payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    (out / "entity_aliases.json").write_text(json.dumps(dict(canonical_map=memory.entity_aliases), ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    (out / "supersessions.json").write_text(json.dumps(sup_payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    (out / "stats.json").write_text(json.dumps(memory.stats, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return out


def load_compiled_memory(directory: str | Path) -> CompiledMemory:
    """Load a `CompiledMemory` previously written by `save_compiled_memory`."""
    d = Path(directory)
    records_raw = json.loads((d / "records.json").read_text(encoding="utf-8"))
    records = tuple(
        Record(
            record_id=r["record_id"],
            text=r["text"],
            position=int(r["position"]),
            timestamp=r.get("timestamp"),
            window_neighbors=tuple(r.get("window_neighbors") or ()),
            metadata=dict(r.get("metadata") or {}),
        )
        for r in records_raw
    )
    raw_by_rec = json.loads((d / "raw_facts.json").read_text(encoding="utf-8"))
    ret_by_rec = json.loads((d / "retained_facts.json").read_text(encoding="utf-8"))
    raw_facts = tuple(FactTriple(t[0], t[1], t[2], rid) for rid, ts in raw_by_rec.items() for t in ts)
    retained_facts = tuple(FactTriple(t[0], t[1], t[2], rid) for rid, ts in ret_by_rec.items() for t in ts)

    schema_raw = json.loads((d / "relation_schema.json").read_text(encoding="utf-8"))
    schema = {
        normalize_text(r): RelationSpec(canonical=m["canonical"], cardinality=m["cardinality"], role=m["role"])
        for r, m in schema_raw.items()
    }
    aliases_raw = json.loads((d / "entity_aliases.json").read_text(encoding="utf-8"))
    aliases = filter_alias_map(aliases_raw.get("canonical_map", aliases_raw))

    sup_path = d / "supersessions.json"
    supersessions: tuple[SupersessionPointer, ...] = ()
    if sup_path.exists():
        sup_raw = json.loads(sup_path.read_text(encoding="utf-8"))
        supersessions = tuple(
            SupersessionPointer(
                old_record_id=s["old_record_id"],
                old_triple=FactTriple(s["old_triple"][0], s["old_triple"][1], s["old_triple"][2], s["old_record_id"]),
                canonical_subject=s["canonical_subject"],
                canonical_relation=s["canonical_relation"],
                target_record_ids=tuple(s["target_record_ids"]),
            )
            for s in sup_raw
        )
    stats_path = d / "stats.json"
    stats = json.loads(stats_path.read_text(encoding="utf-8")) if stats_path.exists() else {}
    return CompiledMemory(
        records=records,
        raw_facts=raw_facts,
        retained_facts=retained_facts,
        relation_schema=schema,
        entity_aliases=aliases,
        supersessions=supersessions,
        stats=stats,
    )
