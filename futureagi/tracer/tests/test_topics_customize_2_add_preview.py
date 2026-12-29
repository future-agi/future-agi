"""The add-a-topic preview's maths (tracer.services.topics.add_preview).

A sampled unit matches the new topic only when it is at least as close to
the seed as a unit must be to join any topic and closer to it than to every
existing topic. Each day's matches are scaled by the day's units over the
day's sample; the week is the last seven days. The seed blends the typed
texts with the units they match best, and texts embedded with another model
than the lens's units can't be compared.

The sample, the centroids, the embedding model and the store are stubbed
with tiny 3-d vectors.
"""

from __future__ import annotations

import sys
import types
from datetime import UTC, date, datetime, timedelta
from types import SimpleNamespace

import numpy as np
import pytest

from tracer.services.topics import add_preview, store

NOW = datetime(2026, 12, 9, 12, tzinfo=UTC)
TODAY = date(2026, 12, 9)
X, Y, Z = [1.0, 0.0, 0.0], [0.0, 1.0, 0.0], [0.0, 0.0, 1.0]


def _unit(vector):
    array = np.asarray(vector, dtype=float)
    return array / np.linalg.norm(array)


@pytest.fixture
def embedder(monkeypatch):
    """ee.agenthub.topics.embed with a fixed text vector and model."""
    module = types.ModuleType("ee.agenthub.topics.embed")
    module.ASSIGN_MIN_SIM = {"hash-v1": 0.30, "*": 0.55}
    module.calls = []
    module.vector = X
    module.model = "m1"

    def embed_texts(texts):
        module.calls.append(list(texts))
        return np.asarray([module.vector] * len(texts), dtype=float), module.model

    module.embed_texts = embed_texts
    monkeypatch.setitem(sys.modules, "ee.agenthub.topics.embed", module)
    package = sys.modules.get("ee.agenthub.topics")
    if package is not None:
        monkeypatch.setattr(package, "embed", module, raising=False)
    return module


def sample(rows, totals, model="m1"):
    """rows: (unit_id, day offset back from today, vector)."""
    built = [
        (
            unit_id,
            datetime.combine(
                TODAY - timedelta(days=back), datetime.min.time(), tzinfo=UTC
            )
            + timedelta(hours=1),
            list(vector),
            model,
        )
        for unit_id, back, vector in rows
    ]
    return add_preview.build_sample(
        built, {TODAY - timedelta(days=back): n for back, n in totals.items()}
    )


@pytest.fixture
def world(monkeypatch):
    """The topics units are in now, and their text."""
    state = SimpleNamespace(centroids={}, current={}, sample=None)

    def topic(pk, name, status="active"):
        return SimpleNamespace(id=pk, pk=pk, name=name, status=status, deleted=False)

    topics = {
        "t-orders": topic("t-orders", "Order status"),
        "t-billing": topic("t-billing", "Billing"),
        "t-hidden": topic("t-hidden", "Hidden", status="hidden"),
        "t-catchall": topic("t-catchall", "Other"),
        # Merged into a topic that is gone: resolve_topic returns it as is.
        "t-gone": topic("t-gone", "Gone", status="merged"),
    }
    monkeypatch.setattr(
        add_preview, "lens_centroids", lambda project, lens, model: state.centroids
    )
    monkeypatch.setattr(
        add_preview, "lens_sample", lambda *args, **kwargs: state.sample
    )
    monkeypatch.setattr(store, "resolve_topic", lambda topic: topic)
    monkeypatch.setattr(store, "catch_all_ids", lambda project, lens: ["t-catchall"])
    monkeypatch.setattr(
        store,
        "assignments",
        lambda project, lens, unit_ids=None, **kwargs: [
            SimpleNamespace(unit_id=u, topic=topics.get(state.current.get(u)))
            for u in unit_ids or []
        ],
    )
    monkeypatch.setattr(
        store,
        "facts",
        lambda project, unit=None, unit_ids=None, **kwargs: [
            SimpleNamespace(
                unit_id=u,
                quotes=[{"quote": f"quote {u}", "turn": 1}] if u != "u2" else [],
                summary=f"summary {u}",
            )
            for u in unit_ids or []
        ],
    )
    return state


def run(name="Price match", examples=()):
    config = SimpleNamespace(unit="sessions")
    return add_preview.preview(
        object(),
        config,
        "want",
        name=name,
        description="",
        examples=list(examples),
        now=NOW,
    )


def test_seed_texts_are_the_non_empty_trimmed_parts():
    assert add_preview.seed_texts(" Price  match ", "", ["", " Do you match? "]) == [
        "Price match",
        "Do you match?",
    ]


def test_a_sample_keeps_the_most_common_model():
    built = add_preview.build_sample(
        [
            ("a", NOW, X, "m1"),
            ("b", NOW, Y, "m1"),
            ("c", NOW, Z, "m2"),
            ("d", NOW, None, "m1"),
        ],
        {TODAY: 10},
    )
    assert built.unit_ids == ["a", "b"]
    assert built.embed_model == "m1"
    assert built.day_sampled == {TODAY: 2}
    assert built.day_totals == {TODAY: 10}
    assert np.allclose(np.linalg.norm(built.vectors, axis=1), 1.0)


def test_a_unit_matches_only_when_close_and_nearer_than_any_topic(embedder, world):
    world.sample = sample(
        [
            # Close to the seed and to no topic: matches.
            ("u1", 0, [1.0, 0.1, 0.0]),
            # Close to the seed but nearer an existing topic: stays.
            ("u2", 0, [0.8, 0.6, 0.0]),
            # Too far from the seed.
            ("u3", 0, [0.2, 1.0, 0.0]),
        ],
        {0: 3},
    )
    world.centroids = {"t-orders": _unit([0.6, 0.8, 0.0])}

    result = run()

    assert [example["unit_id"] for example in result["examples"]] == ["u1"]
    assert result["weekly_matches"] == 1


def test_counts_are_scaled_by_each_days_sample(embedder, world):
    world.sample = sample(
        [
            ("u1", 0, X),
            ("u2", 0, X),
            ("u3", 0, Y),
            ("u4", 0, Y),
            ("u5", 3, X),
            ("u6", 3, Z),
            ("u7", 10, X),
        ],
        # Today 100 units with 4 sampled (×25); 3 days ago 10 with 2 (×5);
        # 10 days ago 1 with 1.
        {0: 100, 3: 10, 10: 1},
    )

    result = run()

    daily = {entry["date"]: entry["sessions"] for entry in result["daily"]}
    assert len(result["daily"]) == 14
    assert result["daily"][0]["date"] == TODAY - timedelta(days=13)
    assert result["daily"][-1]["date"] == TODAY
    assert daily[TODAY] == 50
    assert daily[TODAY - timedelta(days=3)] == 5
    assert daily[TODAY - timedelta(days=10)] == 1
    # The week is the last seven days only.
    assert result["weekly_matches"] == 55


def test_sorted_today_groups_by_current_topic_with_other(embedder, world):
    world.sample = sample(
        [("u1", 0, X), ("u2", 0, X), ("u3", 1, X), ("u4", 2, X)], {0: 2, 1: 1, 2: 1}
    )
    world.current = {"u1": "t-orders", "u2": "t-orders", "u3": "t-billing"}

    result = run()

    assert result["sorted_today"] == [
        {"topic_id": "t-orders", "name": "Order status", "sessions": 2},
        {"topic_id": "t-billing", "name": "Billing", "sessions": 1},
        {"topic_id": None, "name": "Other", "sessions": 1},
    ]
    shown = {example["unit_id"]: example for example in result["examples"]}
    assert shown["u1"]["from_topic"] == {"id": "t-orders", "name": "Order status"}
    assert shown["u4"]["from_topic"] is None
    assert shown["u1"]["excerpt"] == "quote u1"
    # No quote: the summary stands in.
    assert shown["u2"]["excerpt"] == "summary u2"


def test_hidden_gone_and_catch_all_topics_count_as_other(embedder, world):
    world.sample = sample([(f"u{i}", 0, X) for i in range(1, 6)], {0: 5})
    world.current = {
        "u1": "t-orders",
        "u2": "t-hidden",
        "u3": "t-catchall",
        "u4": "t-gone",
    }

    result = run()

    assert result["sorted_today"] == [
        {"topic_id": "t-orders", "name": "Order status", "sessions": 1},
        {"topic_id": None, "name": "Other", "sessions": 4},
    ]
    shown = {example["unit_id"]: example for example in result["examples"]}
    assert shown["u1"]["from_topic"] == {"id": "t-orders", "name": "Order status"}
    for unit_id in ("u2", "u3", "u4", "u5"):
        assert shown[unit_id]["from_topic"] is None


def test_texts_from_another_model_cannot_be_compared(embedder, world):
    world.sample = sample([("u1", 0, X)], {0: 1}, model="m2")
    with pytest.raises(add_preview.PreviewUnavailable):
        run()


def test_an_empty_sample_cannot_be_compared(embedder, world):
    world.sample = add_preview.Sample()
    with pytest.raises(add_preview.PreviewUnavailable):
        run()


def test_the_seed_blends_with_its_nearest_units_when_there_are_five(embedder):
    near = [[1.0, 0.0, 0.3 + 0.01 * i] for i in range(5)]
    five = sample([(f"u{i}", 0, v) for i, v in enumerate(near)], {0: 5})
    four = sample([(f"u{i}", 0, v) for i, v in enumerate(near[:4])], {0: 4})

    blended = add_preview.text_seed(["Price match"], five)
    plain = add_preview.text_seed(["Price match"], four)

    assert np.allclose(plain, X)
    expected = _unit(0.5 * np.asarray(X) + 0.5 * five.vectors.mean(axis=0))
    assert np.allclose(blended, expected)
    assert not np.allclose(blended, X)
