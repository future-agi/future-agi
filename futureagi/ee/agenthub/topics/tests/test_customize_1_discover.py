"""Discovery with the no-provider fallbacks (CONTRACT C3), kept readings and
the project's unit (C2).

Embeddings come from ``embed.embed_texts`` (serving, a provider, or the
fixed hashing vectoriser), so serving being down no longer stops discovery;
only a failed ``embed_texts`` does. Reading goes through ``read.read_unit``,
whose basic fallback is kept per unit. Groups named by their words stay
flat. ``keep=True`` returns the readings and vectors per lens; ``unit``
picks sessions or traces; ``unit_ids`` replaces the sample.

The 500-session world of ``test_discover`` stubs the sample, text, models
and retention; the topics-2 modules are stubbed here."""

import sys
import types

import numpy as np
import pytest

from ee.agenthub.insights import clustering, units
from ee.agenthub.topics import discover, summarise
from ee.agenthub.topics.tests.test_discover import (
    LENSES,
    PROJECT,
    SESSION_IDS,
    World,
    _embedding,
    _lens,
    _run,
    _theme,
)

pytestmark = pytest.mark.unit

PACKAGE = "ee.agenthub.topics"


def install(monkeypatch, name, **attrs):
    module = types.ModuleType(f"{PACKAGE}.{name}")
    for key, value in attrs.items():
        setattr(module, key, value)
    monkeypatch.setitem(sys.modules, module.__name__, module)
    monkeypatch.setattr(sys.modules[PACKAGE], name, module, raising=False)
    return module


def remove(monkeypatch, name):
    monkeypatch.setitem(sys.modules, f"{PACKAGE}.{name}", None)
    monkeypatch.delattr(sys.modules[PACKAGE], name, raising=False)


def hashed(texts):
    return np.asarray([_embedding(text) for text in texts]), "hash-v1"


@pytest.fixture
def world(monkeypatch):
    # Serving is down for every test here.
    found = World(monkeypatch, serving=False)
    install(monkeypatch, "embed", embed_texts=hashed)
    remove(monkeypatch, "read")
    remove(monkeypatch, "naming")
    return found


def test_serving_down_still_finds_topics(world):
    result = _run(sample_size=120)

    assert result["embed_model"] == "hash-v1"
    assert _lens(result, "want")
    assert result["unit"] == "sessions"
    assert sorted(world.prompts) == list(range(120))


def test_a_failed_embedding_is_embeddings_unavailable(world, monkeypatch):
    def broken(texts):
        raise RuntimeError("every path failed")

    install(monkeypatch, "embed", embed_texts=broken)

    with pytest.raises(discover.EmbeddingsUnavailable):
        _run(sample_size=60)


def test_a_wrong_shape_is_embeddings_unavailable(world, monkeypatch):
    install(
        monkeypatch,
        "embed",
        embed_texts=lambda texts: (np.ones((len(texts) - 1, 4)), "hash-v1"),
    )

    with pytest.raises(discover.EmbeddingsUnavailable):
        _run(sample_size=60)


def test_kept_readings_and_vectors(world):
    result = _run(sample_size=120, keep=True)

    ids = set(SESSION_IDS[:120])
    assert set(result["readings"]) == ids
    reading = result["readings"]["s001"]
    assert reading["reading_mode"] == "model"
    assert "summary" in reading
    assert set(result["vectors"]) == {"want", "short", "feel", "c_plan"}
    assert set(result["vectors"]["want"]) == ids
    # A list lens is embedded too when kept, so its topics get centroids.
    assert set(result["vectors"]["c_plan"]) == ids
    vector = np.asarray(result["vectors"]["want"]["s001"])
    assert np.linalg.norm(vector) == pytest.approx(1.0)
    assert all(topic["named_by"] == "model" for topic in result["topics"])


def test_nothing_is_kept_without_keep(world):
    result = _run(sample_size=60)

    assert "readings" not in result
    assert "vectors" not in result
    assert all("named_by" not in topic for topic in result["topics"])


def test_basic_readings_are_kept_as_basic(world, monkeypatch):
    def read_unit(content, lenses, *, agent_description, redact_pii, **kwargs):
        reading = summarise.summarise(
            content,
            lenses,
            agent_description=agent_description,
            redact_pii=redact_pii,
            spend=kwargs["spend"],
        )
        assert kwargs["reading_model"] == "thorough"
        return reading, "basic"

    install(monkeypatch, "read", read_unit=read_unit)

    result = _run(sample_size=60, keep=True, reading_model="thorough")

    assert {r["reading_mode"] for r in result["readings"].values()} == {"basic"}


def test_traces_are_counted_and_loaded_as_traces(world, monkeypatch):
    loaded = []

    def load_traces(project_id, trace_ids, **kwargs):
        loaded.append(list(trace_ids))
        return world.load_sessions(project_id, trace_ids)

    monkeypatch.setattr(units, "load_traces", load_traces)

    _run(lenses=[LENSES[3]], sample_size=60, unit="traces")

    assert [unit for _, unit, _ in world.counted] == ["traces"]
    assert [unit for _, unit, *_ in world.picked] == ["traces"]
    assert loaded and loaded[0] == SESSION_IDS[:60]


def test_no_unit_reads_the_projects_unit(world, monkeypatch):
    from tracer.services.topics import setup_preview

    asked = []

    def unit_for_id(project_id):
        asked.append(project_id)
        return "traces"

    monkeypatch.setattr(setup_preview, "unit_for_id", unit_for_id)
    monkeypatch.setattr(
        units, "load_traces", lambda p, ids, **k: world.load_sessions(p, ids)
    )

    result = _run(lenses=[LENSES[3]], sample_size=30)

    assert asked == [PROJECT]
    assert result["unit"] == "traces"
    assert [unit for _, unit, _ in world.counted] == ["traces"]


def test_given_units_replace_the_sample(world):
    result = _run(
        lenses=[LENSES[3]], unit_ids=["s010", "s011", "s010", "s012"], sample_size=2
    )

    assert world.picked == []
    assert world.loaded == [["s010", "s011"]]
    assert result["sampled"] == 2
    # The scope is still counted.
    assert len(world.counted) == 1


def test_groups_named_by_their_words_stay_flat(world, monkeypatch):
    def name_group(inside, outside, *, context, spend):
        return _theme("\n".join(inside)).capitalize(), "", "keywords"

    def never(*args, **kwargs):
        raise AssertionError("organise needs the model")

    install(monkeypatch, "naming", name_group=name_group)
    monkeypatch.setattr(clustering, "organise", never)

    result = _run(sample_size=200, keep=True)

    want = _lens(result, "want")
    assert want
    assert all(topic["subtopics"] == [] for topic in want)
    assert all(topic["named_by"] == "keywords" for topic in want)


def test_an_organise_failure_keeps_the_groups_flat(world, monkeypatch):
    def fails(*args, **kwargs):
        raise discover.InsightModelError("down", unavailable=True)

    monkeypatch.setattr(clustering, "organise", fails)

    result = _run(sample_size=200)

    assert all(topic["subtopics"] == [] for topic in _lens(result, "want"))
