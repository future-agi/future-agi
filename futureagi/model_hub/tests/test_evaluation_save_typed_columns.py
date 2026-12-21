"""Unit tests for typed output column population in Evaluation.save()."""

from __future__ import annotations

from unittest.mock import patch

import pytest

from model_hub.models.evaluation import Evaluation

pytestmark = pytest.mark.unit


def _save_unsaved(value) -> Evaluation:
    ev = Evaluation(value=value)
    with patch("django.db.models.Model.save", return_value=None):
        ev.save()
    return ev


def test_dict_choice_score_populates_float_and_str_list() -> None:
    ev = _save_unsaved({"score": 0.7, "choice": "Good"})
    assert ev.output_float == 0.7
    assert ev.output_str_list == ["Good"]
    assert ev.output_bool is None
    assert ev.output_str == str({"score": 0.7, "choice": "Good"})


def test_dict_multi_choice_score_populates_all_choices_and_score() -> None:
    ev = _save_unsaved({"score": 0.85, "choices": ["Accurate", "Concise"]})
    assert ev.output_float == 0.85
    assert ev.output_str_list == ["Accurate", "Concise"]
    assert ev.output_bool is None


def test_dict_pass_fail_choice_and_passed_flag_populate_bool() -> None:
    ev_passed = _save_unsaved({"score": 1.0, "choice": "Passed"})
    assert ev_passed.output_float == 1.0
    assert ev_passed.output_bool is True
    assert ev_passed.output_str_list == ["Passed"]

    ev_explicit = _save_unsaved({"score": 0.2, "passed": False, "choice": "Poor"})
    assert ev_explicit.output_float == 0.2
    assert ev_explicit.output_bool is False
    assert ev_explicit.output_str_list == ["Poor"]


def test_dict_bool_score_is_not_coerced_to_float() -> None:
    ev = _save_unsaved({"score": True, "choice": "Yes"})
    assert ev.output_float is None
    assert ev.output_str_list == ["Yes"]


def test_existing_scalar_and_list_dispatches_unchanged() -> None:
    assert _save_unsaved(True).output_bool is True
    assert _save_unsaved("Failed").output_bool is False
    assert _save_unsaved(["Passed"]).output_bool is True
    assert _save_unsaved(0.9).output_float == 0.9
    assert _save_unsaved(["A", "B"]).output_str_list == ["A", "B"]
    assert _save_unsaved("plain text").output_str == "plain text"
