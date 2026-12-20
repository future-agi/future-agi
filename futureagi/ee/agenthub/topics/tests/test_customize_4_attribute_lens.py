"""Groupings split by an attribute (New grouping's attribute picks).

Such a grouping is a list lens with ``attribute``: ``resolve_lenses`` keeps
the key, each unit's label is its stored value when that is one of the
lens's labels (else Other), whatever a reading said, and discovery groups by
those labels without embedding them. A new grouping of only such lenses is
sorted with no model."""

from __future__ import annotations

import pytest

from ee.agenthub.topics import attribute_lens, discover, summarise

LENS = {
    "id": "repo-language",
    "question": "Which Repo language is it?",
    "mode": "list",
    "labels": ["python", "go"],
    "attribute": "repo_language",
}


def test_a_list_lens_keeps_the_attribute_it_splits_by():
    (resolved,) = summarise.resolve_lenses([LENS])
    assert resolved["attribute"] == "repo_language"
    assert resolved["labels"] == ["python", "go"]
    # A grouping that finds its own groups is never split by an attribute.
    (auto,) = summarise.resolve_lenses([{**LENS, "mode": "auto", "labels": []}])
    assert "attribute" not in auto
    (plain,) = summarise.resolve_lenses([{**LENS, "attribute": "  "}])
    assert "attribute" not in plain


def test_each_unit_is_labelled_by_its_stored_value():
    resolved = summarise.resolve_lenses(["want", LENS])
    readings = {
        "u1": {"lenses": {"repo-language": {"answer": "x", "label": "go"}}},
        "u2": {"lenses": {}},
        "u3": {"lenses": {}},
        "u4": {},
    }
    attrs = {
        "u1": {"repo_language": "Python"},
        "u2": {"repo_language": "rust"},
        "u3": {"other": 1},
        "u4": {"repo_language": "  go "},
    }

    attribute_lens.apply(readings, resolved, attrs)

    # The stored value wins over what a reading said, matched in any case.
    assert readings["u1"]["lenses"]["repo-language"] == {
        "answer": "Python",
        "label": "python",
    }
    # A value outside the groups, or none, goes to Other.
    assert readings["u2"]["lenses"]["repo-language"] == {
        "answer": "rust",
        "label": "Other",
    }
    assert readings["u3"]["lenses"]["repo-language"] == {
        "answer": "",
        "label": "Other",
    }
    assert readings["u4"]["lenses"]["repo-language"]["label"] == "go"
    # Only attribute lenses are touched.
    assert "want" not in readings["u1"]["lenses"]


def test_only_attribute_lenses_need_no_reading():
    resolved = summarise.resolve_lenses([LENS])
    assert attribute_lens.only(resolved)
    assert not attribute_lens.only(summarise.resolve_lenses(["want", LENS]))
    assert not attribute_lens.only([])


def test_discovery_groups_an_attribute_lens_by_value_without_embedding(
    monkeypatch,
):
    def never(*args, **kwargs):
        raise AssertionError("an attribute grouping is never embedded")

    monkeypatch.setattr(discover, "_vectors", never)
    (lens,) = summarise.resolve_lenses([LENS])
    readings = {
        "u1": {"lenses": {lens["id"]: {"label": "python"}}, "outcome": "resolved"},
        "u2": {"lenses": {lens["id"]: {"label": "python"}}, "outcome": "unclear"},
        "u3": {"lenses": {lens["id"]: {"label": "go"}}, "outcome": "resolved"},
        "u4": {"lenses": {lens["id"]: {"label": "Other"}}, "outcome": "resolved"},
    }

    topics, vectors, embed_model = discover._lens_topics(
        lens,
        readings,
        agent_description="",
        naming_language="",
        spend=None,
        keep=True,
        basic_only=True,
    )

    assert [(t["name"], t["sessions"]) for t in topics] == [
        ("python", 2),
        ("go", 1),
        ("Other", 1),
    ]
    assert topics[0]["session_ids"] == ["u1", "u2"]
    assert vectors == {}
    assert embed_model == ""


def test_discovery_finds_one_topic_per_stored_value(monkeypatch):
    """The first sort of a new attribute grouping: whatever the model
    answered for it, each unit lands in the topic of its stored value."""
    from ee.agenthub.topics.tests.test_discover import (
        SESSION_IDS,
        World,
        _lens,
        _run,
    )

    monkeypatch.setattr(discover, "_reader", lambda: None)
    World(monkeypatch)
    lens = {**LENS, "id": "plan", "labels": ["pro", "free"], "attribute": "plan"}
    # Not the model's own pattern (it answers by case number modulo 3).
    plans = {
        sid: {"plan": "pro" if index % 2 else "free"}
        for index, sid in enumerate(SESSION_IDS)
    }
    asked = []

    def stored(project_id, unit, unit_ids, window=None):
        asked.append(len(unit_ids))
        return {unit_id: plans[unit_id] for unit_id in unit_ids}

    monkeypatch.setattr(attribute_lens, "stored_attrs", stored)

    result = _run(lenses=[lens], sample_size=40, keep=True)

    topics = _lens(result, "plan")
    assert sorted(t["name"] for t in topics) == ["free", "pro"]
    for topic in topics:
        assert {plans[sid]["plan"] for sid in topic["session_ids"]} == {topic["name"]}
    assert sum(t["sessions"] for t in topics) == result["summarised"]
    assert asked == [result["summarised"]]
    # Sorted by label: no vectors, so no centroids, for this grouping.
    assert result["vectors"]["plan"] == {}
    some = next(iter(result["readings"]))
    assert result["readings"][some]["lenses"]["plan"]["label"] == plans[some]["plan"]


@pytest.mark.django_db
def test_a_new_attribute_grouping_is_sorted_without_a_model():
    from tfc.temporal.topics import enable

    assert enable._attribute_only([LENS])
    assert not enable._attribute_only(["want", LENS])
    assert not enable._attribute_only([{**LENS, "attribute": ""}])
