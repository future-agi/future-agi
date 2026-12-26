"""The tag store matches a new tag to the nearest stored one by embedding."""

from unittest.mock import patch

import pytest

from ee.experiments.src.agent import tags

pytestmark = pytest.mark.requires_ee

VECTORS = {
    "polite": [1.0, 0.0, 0.0],
    "courteous": [0.9, 0.1, 0.0],
    "rude": [0.0, 1.0, 0.0],
    "verbose": [0.0, 0.0, 2.0],
}


def _embed(text):
    return VECTORS[text]


def test_empty_store_has_no_nearest_tag():
    assert tags.TagStore(_embed).nearest("polite") is None


def test_nearest_returns_closest_tag_with_its_sentiment():
    store = tags.TagStore(_embed)
    store.add("polite", "POSITIVE")
    store.add("rude", "NEGATIVE")

    document, sentiment, distance = store.nearest("courteous")

    assert (document, sentiment) == ("polite", "POSITIVE")
    assert distance < tags.SIMILAR_TAG_MAX_DISTANCE
    assert store.documents() == ["polite", "rude"]


def test_distance_ignores_vector_length():
    store = tags.TagStore(_embed)
    store.add("verbose", "NEGATIVE")

    assert store.nearest("verbose")[2] == pytest.approx(0.0)
    assert store.nearest("polite")[2] == pytest.approx(2.0)


def test_generate_tags_reuses_similar_tag_and_stores_new_one(monkeypatch):
    monkeypatch.setenv("OPENROUTER_API_KEY", "test-openrouter-key")
    with (
        patch.object(tags, "OpenAI"),
        patch.object(tags, "get_embedding_model", return_value=_embed),
    ):
        tagger = tags.Tags({"id": "metric", "eval_instructions": "Be polite."})
    tagger.add_tags(["POSITIVE:polite"])

    with patch.object(
        tagger,
        "_get_tags_from_reason",
        return_value=["NEGATIVE:courteous", "NEGATIVE:rude"],
    ):
        assert tagger.generate_tags("reason") == ["POSITIVE:polite", "NEGATIVE:rude"]
    assert tagger.get_existing_tags() == ["polite", "rude"]


def test_missing_embedding_model_fails_fast(monkeypatch):
    monkeypatch.setenv("OPENROUTER_API_KEY", "test-openrouter-key")
    with (
        patch.object(tags, "OpenAI"),
        patch.object(tags, "get_embedding_model", return_value=None),
        pytest.raises(ValueError, match="embeddings"),
    ):
        tags.Tags({"id": "metric", "eval_instructions": "Be polite."})
