"""Suggesting how a topic splits (ee.agenthub.topics.split_suggest).

A topic whose units sit in two or more subtopics splits along them with no
naming call. Otherwise its units are grouped by k-means on their vectors;
well-separated groups are named once each and their units ordered nearest
the group's middle first. Too few units, or groups that aren't separated,
suggest nothing. Names are distinct and never the topic's own.

The store and the namer are stubbed; vectors are small synthetic blobs.
"""

from __future__ import annotations

from types import SimpleNamespace

import numpy as np
import pytest

from ee.agenthub.topics import split_suggest

TOPIC = SimpleNamespace(
    id="t1", project_id="p1", lens="want", name="Refunds", description="Money back"
)


class Store:
    def __init__(self, monkeypatch, facts=(), assignments=()):
        self.facts_list = list(facts)
        self.rows = list(assignments)
        monkeypatch.setattr(split_suggest.store, "facts", self.facts)
        monkeypatch.setattr(split_suggest.store, "assignments", self.assignments)
        monkeypatch.setattr(
            split_suggest.store, "unit_ids_for_topic", self.unit_ids_for_topic
        )

    def facts(self, project, *, unit=None, window=None, unit_ids=None):
        return [f for f in self.facts_list if unit_ids is None or f.unit_id in unit_ids]

    def assignments(
        self,
        project,
        lens,
        *,
        window=None,
        topic_ids=None,
        unit_ids=None,
        include_other=True,
    ):
        return list(self.rows)

    def unit_ids_for_topic(self, project, lens, topic_id, *, window, limit=10000):
        return [f.unit_id for f in self.facts_list][:limit], False


class Namer:
    def __init__(self, monkeypatch, names=None):
        self.calls = []
        self.names = names
        monkeypatch.setattr(split_suggest.naming, "name_group", self)

    def __call__(self, inside, outside, *, context, spend):
        self.calls.append({"inside": inside, "outside": outside, "context": context})
        if self.names is not None:
            return self.names[len(self.calls) - 1], "", "keywords"
        # Name a group after its most common label.
        labels = [text.split(".")[0] for text in inside]
        return max(set(labels), key=labels.count), "", "keywords"


@pytest.fixture(autouse=True)
def quiet(monkeypatch):
    monkeypatch.setattr(split_suggest, "_children", lambda topic: [])
    monkeypatch.setattr(split_suggest, "_config", lambda project: None)


def _blobs(sizes, noise=0.05, model="m1", seed=0):
    rng = np.random.default_rng(seed)
    centers = np.eye(3)
    facts = []
    for blob, size in enumerate(sizes):
        for i in range(size):
            vector = centers[blob] + rng.normal(0, noise, 3)
            facts.append(
                SimpleNamespace(
                    unit_id=f"b{blob}-{i:03d}",
                    embeddings={"want": vector.tolist()},
                    embed_model=model,
                    lens_readings={
                        "want": {"label": f"Label {blob}", "answer": f"Answer {i}"}
                    },
                )
            )
    return facts


def test_subtopics_split_without_naming(monkeypatch):
    late = SimpleNamespace(id="s1", name="Late refunds")
    lost = SimpleNamespace(id="s2", name="Lost refunds")
    empty = SimpleNamespace(id="s3", name="Nobody here")
    monkeypatch.setattr(split_suggest, "_children", lambda topic: [late, lost, empty])
    rows = [SimpleNamespace(unit_id=f"u{i}", sub_topic_id="s2") for i in range(3)]
    rows.append(SimpleNamespace(unit_id="u9", sub_topic_id="s1"))
    rows.append(SimpleNamespace(unit_id="u10", sub_topic_id=None))
    Store(monkeypatch, assignments=rows)
    namer = Namer(monkeypatch)

    parts = split_suggest.propose_split(object(), TOPIC, spend=None)

    assert parts == [
        {
            "name": "Lost refunds",
            "unit_ids": ["u0", "u1", "u2"],
            "sessions": 3,
            "from": "subtopic",
        },
        {"name": "Late refunds", "unit_ids": ["u9"], "sessions": 1, "from": "subtopic"},
    ]
    assert namer.calls == []


def test_three_separated_groups_make_three_named_parts(monkeypatch):
    facts = _blobs([60, 60, 60])
    Store(monkeypatch, facts=facts)
    namer = Namer(monkeypatch)

    parts = split_suggest.propose_split(object(), TOPIC, spend=None)

    assert len(parts) == 3
    assert len(namer.calls) == 3
    assert {part["from"] for part in parts} == {"cluster"}
    assert sorted(part["name"] for part in parts) == ["Label 0", "Label 1", "Label 2"]
    vectors = {f.unit_id: np.asarray(f.embeddings["want"]) for f in facts}
    for part in parts:
        blob = part["name"].split()[-1]
        assert part["sessions"] == 60
        assert set(part["unit_ids"]) == {f"b{blob}-{i:03d}" for i in range(60)}
        unit = np.asarray(
            [vectors[u] / np.linalg.norm(vectors[u]) for u in part["unit_ids"]]
        )
        middle = unit.mean(axis=0)
        sims = unit @ middle
        # Nearest the group's middle first.
        assert all(sims[i] >= sims[i + 1] - 1e-9 for i in range(len(sims) - 1))
    assert "Topic being split: Refunds. Money back" in namer.calls[0]["context"]


def test_too_few_units_suggest_nothing(monkeypatch):
    Store(monkeypatch, facts=_blobs([13, 13, 13]))
    namer = Namer(monkeypatch)
    assert split_suggest.propose_split(object(), TOPIC, spend=None) == []
    assert namer.calls == []


def test_one_blob_suggests_nothing(monkeypatch):
    facts = _blobs([80], noise=0.0)
    Store(monkeypatch, facts=facts)
    namer = Namer(monkeypatch)
    assert split_suggest.propose_split(object(), TOPIC, spend=None) == []
    assert namer.calls == []


def test_groups_that_are_not_separated_suggest_nothing(monkeypatch):
    Store(monkeypatch, facts=_blobs([60, 60]))
    monkeypatch.setattr(split_suggest, "_silhouette", lambda vectors, labels: 0.01)
    namer = Namer(monkeypatch)
    assert split_suggest.propose_split(object(), TOPIC, spend=None) == []
    assert namer.calls == []


def test_units_of_another_model_are_left_out(monkeypatch):
    facts = _blobs([60, 60]) + _blobs([30], model="m2", seed=1)
    for fact in facts[-30:]:
        fact.unit_id = f"other-{fact.unit_id}"
    Store(monkeypatch, facts=facts)
    Namer(monkeypatch)
    parts = split_suggest.propose_split(object(), TOPIC, spend=None)
    units = {u for part in parts for u in part["unit_ids"]}
    assert len(units) == 120
    assert not any(u.startswith("other-") for u in units)


def test_names_are_distinct_and_never_the_topics_own(monkeypatch):
    assert split_suggest._distinct_names(
        ["refunds", "Status", "status", "Status"], "Refunds"
    ) == ["refunds · part 1", "Status", "status 2", "Status 3"]
    Store(monkeypatch, facts=_blobs([60, 60, 60]))
    Namer(monkeypatch, names=["Refunds", "Same", "same"])
    names = [
        part["name"]
        for part in split_suggest.propose_split(object(), TOPIC, spend=None)
    ]
    assert names == ["Refunds · part 1", "Same", "same 2"]


def test_the_suggestion_is_the_same_every_time(monkeypatch):
    Store(monkeypatch, facts=_blobs([60, 50, 40]))
    Namer(monkeypatch)
    first = split_suggest.propose_split(object(), TOPIC, spend=None)
    second = split_suggest.propose_split(object(), TOPIC, spend=None)
    assert first == second
    assert [part["sessions"] for part in first] == [60, 50, 40]
