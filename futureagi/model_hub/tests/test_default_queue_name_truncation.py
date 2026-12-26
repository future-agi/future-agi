"""Tests for default annotation queue name length handling."""

import pytest

from model_hub.utils.annotation_queue_helpers import (
    _DEFAULT_QUEUE_NAME_MAX_LENGTH,
    default_queue_name,
)


@pytest.mark.unit
def test_default_queue_name_truncates_long_scope_names_to_255_chars():
    long_name = "P" * 255
    result = default_queue_name(long_name)

    assert len(result) == _DEFAULT_QUEUE_NAME_MAX_LENGTH
    assert result.startswith("Default - ")
    assert result == f"Default - {long_name}"[:255]


@pytest.mark.unit
def test_default_queue_name_preserves_short_scope_names():
    short_name = "Observe Project"
    assert default_queue_name(short_name) == "Default - Observe Project"
