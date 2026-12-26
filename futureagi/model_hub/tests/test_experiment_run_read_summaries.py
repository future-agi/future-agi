"""Unit tests for uploaded-run quality pass rate vs completion rate in result_summaries."""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from model_hub.services import experiment_run_read


class _FakeQuerySet:
    def __init__(self, rows):
        self._rows = list(rows)

    def filter(self, **kwargs):
        return self

    def only(self, *fields):
        return self

    def order_by(self, *fields):
        return self

    def values_list(self, *fields):
        return list(self._rows)

    def __iter__(self):
        return iter(self._rows)


def _pass_fail_binding(metric_id: str) -> dict:
    return {
        "metric_id": metric_id,
        "evaluator_version_id": "v1",
        "output_type_normalized": "pass_fail",
    }


def _numeric_binding(
    metric_id: str, *, threshold: float, higher_is_better: bool = True
) -> dict:
    return {
        "metric_id": metric_id,
        "evaluator_version_id": "v1",
        "output_type_normalized": "numeric",
        "higher_is_better": higher_is_better,
        "pass_threshold": threshold,
    }


def test_item_pass_outcome_fails_when_pass_fail_score_is_zero():
    bindings = {"m1": _pass_fail_binding("m1")}
    done, ok, scored = experiment_run_read._item_pass_outcome(
        "completed",
        None,
        [{"metric_id": "m1", "value": 0, "status": "assessed"}],
        bindings,
    )
    assert (done, ok, scored) == (True, False, True)


def test_item_pass_outcome_handles_boolean_false_and_numeric_thresholds():
    bindings = {
        "m_bool": _pass_fail_binding("m_bool"),
        "m_num": _numeric_binding("m_num", threshold=0.8, higher_is_better=True),
    }
    assert experiment_run_read._item_pass_outcome(
        "completed",
        None,
        [{"metric_id": "m_bool", "value": False, "status": "assessed"}],
        bindings,
    ) == (True, False, True)
    assert experiment_run_read._item_pass_outcome(
        "completed",
        None,
        [{"metric_id": "m_num", "value": 0.65, "status": "assessed"}],
        bindings,
    ) == (True, False, True)
    assert experiment_run_read._item_pass_outcome(
        "completed",
        None,
        [{"metric_id": "m_num", "value": 0.9, "status": "assessed"}],
        bindings,
    ) == (True, True, True)


def test_item_pass_outcome_falls_back_to_completion_without_scores():
    assert experiment_run_read._item_pass_outcome("completed", None, [], {}) == (
        True,
        True,
        False,
    )
    assert experiment_run_read._item_pass_outcome(
        "failed", {"message": "boom"}, [], {}
    ) == (False, False, False)


def test_result_summaries_separates_quality_pass_rate_from_completion_rate():
    run_id = uuid.uuid4()
    fake_run = SimpleNamespace(
        id=run_id,
        evaluator_versions={
            "m1": {
                "metric_id": "m1",
                "evaluator_version_id": "v1",
                "output_type_normalized": "pass_fail",
            }
        },
    )
    rows = [
        (
            run_id,
            "completed",
            None,
            100.0,
            [{"metric_id": "m1", "value": 1, "status": "assessed"}],
        ),
        (
            run_id,
            "completed",
            None,
            200.0,
            [{"metric_id": "m1", "value": 0, "status": "assessed"}],
        ),
        (
            run_id,
            "completed",
            None,
            300.0,
            [{"metric_id": "m1", "value": 0, "status": "assessed"}],
        ),
    ]
    with (
        patch.object(
            experiment_run_read.ExperimentRun,
            "no_workspace_objects",
            _FakeQuerySet([fake_run]),
        ),
        patch.object(
            experiment_run_read.ExperimentRunItem,
            "no_workspace_objects",
            _FakeQuerySet(rows),
        ),
        patch.object(
            experiment_run_read,
            "_bindings",
            return_value={"m1": _pass_fail_binding("m1")},
        ),
    ):
        summaries = experiment_run_read.result_summaries([run_id])

    summary = summaries[run_id]
    assert summary["passed"] == 1
    assert summary["completed"] == 3
    assert summary["total"] == 3
    assert summary["pass_rate"] == pytest.approx(1 / 3)
    assert summary["completion_rate"] == pytest.approx(1.0)
    assert summary["scored"] is True
    assert summary["median_latency_ms"] == 200.0
