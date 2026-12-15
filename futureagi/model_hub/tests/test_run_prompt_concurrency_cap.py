"""Tests for bounded concurrency on run-prompt creation and execution."""

from __future__ import annotations

import pytest

from model_hub.constants import (
    DEFAULT_DATASET_COLUMN_CONCURRENCY,
    MAX_DATASET_COLUMN_CONCURRENCY,
)
from model_hub.serializers.run_prompt import LitellmSerializer
from model_hub.utils.column_concurrency import bounded_concurrency


def _base_payload(**overrides):
    payload = {
        "dataset_id": "ds-1",
        "model": "gpt-4o-mini",
        "name": "prompt-col",
        "messages": [{"role": "user", "content": "hello"}],
    }
    payload.update(overrides)
    return payload


@pytest.mark.parametrize("bad_concurrency", [0, -1, 11, 1000])
def test_litellm_serializer_rejects_out_of_range_concurrency(bad_concurrency):
    serializer = LitellmSerializer(data=_base_payload(concurrency=bad_concurrency))
    assert serializer.is_valid() is False
    assert "concurrency" in serializer.errors


@pytest.mark.parametrize("good_concurrency", [1, 5, MAX_DATASET_COLUMN_CONCURRENCY])
def test_litellm_serializer_accepts_in_range_concurrency(good_concurrency):
    serializer = LitellmSerializer(data=_base_payload(concurrency=good_concurrency))
    assert serializer.is_valid(), serializer.errors
    assert serializer.validated_data["concurrency"] == good_concurrency


def test_litellm_serializer_defaults_concurrency():
    serializer = LitellmSerializer(data=_base_payload())
    assert serializer.is_valid(), serializer.errors
    assert (
        serializer.validated_data["concurrency"] == DEFAULT_DATASET_COLUMN_CONCURRENCY
    )


def test_bounded_concurrency_clamps_stored_values():
    assert bounded_concurrency(0) == 1
    assert bounded_concurrency(-5) == 1
    assert bounded_concurrency(500) == MAX_DATASET_COLUMN_CONCURRENCY
    assert bounded_concurrency(None) == DEFAULT_DATASET_COLUMN_CONCURRENCY
