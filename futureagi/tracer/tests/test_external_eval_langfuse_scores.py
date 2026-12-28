"""Tests for converting eval results into Langfuse score values."""

from __future__ import annotations

import pytest

from tracer.utils.external_eval import _process_results_langfuse


def test_process_results_langfuse_handles_choice_score_dicts():
    assert _process_results_langfuse({"score": 0.75, "choice": "joy"}) == 0.75
    assert _process_results_langfuse({"score": 1, "choices": ["joy"]}) == 1.0
    assert _process_results_langfuse({"choice": "neutral"}) == "neutral"
    assert _process_results_langfuse({"choices": ["joy", "calm"]}) == "joy, calm"


def test_process_results_langfuse_handles_pass_fail_labels_and_numbers():
    assert _process_results_langfuse("Passed") == 1
    assert _process_results_langfuse("Failed") == 0
    assert _process_results_langfuse("helpful") == "helpful"
    assert _process_results_langfuse(["a", "b"]) == "a, b"
    assert _process_results_langfuse(0.5) == 0.5
    assert _process_results_langfuse(True) == 1.0


@pytest.mark.parametrize("bad_value", ["N/A", "n/a", "", "   ", None, {}, []])
def test_process_results_langfuse_rejects_unscorable_values(bad_value):
    with pytest.raises(ValueError):
        _process_results_langfuse(bad_value)
