"""Tests for amor.text: normalization, precision alias guards, surface matching, and RRF."""
from __future__ import annotations

import numpy as np
import pytest

from amor.text import (
    SurfaceEntityMatcher,
    acronym,
    filter_alias_map,
    fuse_rrf,
    is_passive_relation,
    is_valid_alias_pair,
    minmax_normalize,
    normalize_text,
    normalize_triple,
    parse_json_object,
)


def test_normalization_and_passive_detection():
    assert normalize_text("  Alice's Adventures, in Wonderland! ") == "alice s adventures in wonderland"
    assert normalize_triple(["US", "was authored by", "John Doe"]) == ("us", "was authored by", "john doe")
    assert is_passive_relation("was authored by") is True
    assert is_passive_relation("created by") is True
    assert is_passive_relation("is author of") is False
    assert acronym("United States of America") == "usa"
    assert acronym("New York City") == "nyc"
    assert acronym("Paris") == ""


def test_precision_alias_guards():
    # Legitimate aliases pass
    assert is_valid_alias_pair("us", "united states") is True
    assert is_valid_alias_pair("1 june 1952", "june 1 1952") is True
    assert is_valid_alias_pair("a frisbee", "frisbee") is True
    assert is_valid_alias_pair("alice in wonderland", "alice s adventures in wonderland") is True
    assert is_valid_alias_pair("13th century", "thirteenth century") is True

    # Distinct years / numerals rejected
    assert is_valid_alias_pair("2011 world judo championships", "2017 world judo championships") is False
    # Distinct 2-token people sharing last name rejected
    assert is_valid_alias_pair("alice coltrane", "john coltrane") is False
    assert is_valid_alias_pair("george bush", "jeb bush") is False
    # Identical strings rejected as redundant
    assert is_valid_alias_pair("paris", "paris") is False

    cleaned = filter_alias_map({
        "alice coltrane": "john coltrane",
        "2011 world judo championships": "2017 world judo championships",
        "us": "united states",
        "a frisbee": "frisbee",
    })
    assert cleaned == {"us": "united states", "a frisbee": "frisbee"}


def test_surface_entity_matcher_longest_span_and_aliases():
    ent_to_id = {
        "united states": 0,
        "new york": 1,
        "new york city": 2,
        "1995": 3,
        "film": 4,
        "hub entity": 5,
    }
    doc_freq = np.array([2.0, 2.0, 1.0, 1.0, 1.0, 50.0])
    matcher = SurfaceEntityMatcher(ent_to_id, doc_freq, entity_aliases={"usa": "united states"}, max_doc_freq=10)
    matches = matcher.match("Which 1995 film from USA was shot in New York City with hub entity?")
    # Expect longest match 'new york city' (id=2), alias 'usa' (id=0), skipping digit '1995', stopword 'film', high-df 'hub entity'
    assert matches == [(0, "usa"), (2, "new york city")]


def test_parse_json_object_and_rrf():
    assert parse_json_object('```json\n{"decision": "SUPERSEDES"}\n```') == {"decision": "SUPERSEDES"}
    assert parse_json_object('Note: {"a": 1} done.') == {"a": 1}
    assert parse_json_object("no json here") is None

    fused = fuse_rrf([[10, 20, 30], [20, 40, 10]], top_k=3, kappa=60, weights=[1.2, 1.0])
    # 20: 1.2/62 + 1.0/61 = 0.03575; 10: 1.2/61 + 1.0/63 = 0.03555; 30: 1.2/63 = 0.01905 > 40: 1.0/62 = 0.01613
    assert [idx for idx, _ in fused] == [20, 10, 30]
    np.testing.assert_allclose(minmax_normalize(np.array([5.0, 5.0])), [0.0, 0.0])
    np.testing.assert_allclose(minmax_normalize(np.array([2.0, 6.0, 10.0])), [0.0, 0.5, 1.0])
    with pytest.raises(ValueError):
        normalize_triple(["only", "two"])
