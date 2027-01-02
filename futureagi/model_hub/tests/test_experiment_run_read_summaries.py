"""Unit tests for uploaded-run quality pass rate vs completion rate in result_summaries."""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from model_hub.models.develop_dataset import Row
from model_hub.models.evals_metric import UserEvalMetric
from model_hub.services import experiment_run_read
from model_hub.tests.recorded_experiments import make_code_eval, make_dataset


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


def _uploaded_run_summary(client, dataset, *, metric=None, items):
    """The summary the run page reads after ``items`` are uploaded to a new run."""
    row_ids = (
        Row.no_workspace_objects.filter(dataset=dataset)
        .order_by("order")
        .values_list("id", flat=True)
    )
    run_id = str(uuid.uuid4())
    created = client.post(
        "/model-hub/experiment-runs/",
        {
            "run_id": run_id,
            "dataset_id": str(dataset.id),
            "expected_items": [{"example_id": str(row_id)} for row_id in row_ids],
            "evaluator_metric_ids": [str(metric.id)] if metric else [],
        },
        format="json",
    )
    assert created.status_code == 200, created.data
    results = []
    for row_id, (item, score) in zip(row_ids, items, strict=True):
        result = {"example_id": str(row_id), "receipt_key": f"row-{row_id}", **item}
        if score is not None:
            (pin,) = created.data["result"]["evaluator_bindings"]
            result["score_refs"] = [
                {
                    "metric_id": str(pin["metric_id"]),
                    "evaluator_version_id": str(pin["evaluator_version_id"]),
                    "status": "assessed",
                    "value": score,
                }
            ]
        results.append(result)
    uploaded = client.post(
        f"/model-hub/experiment-runs/{run_id}/results/",
        {"items": results},
        format="json",
    )
    assert uploaded.status_code == 200, uploaded.data

    response = client.get(f"/model-hub/experiment-runs/{run_id}/")
    assert response.status_code == 200, response.data
    return response.json()["result"]["summary"]


@pytest.mark.django_db
def test_run_read_says_an_uploaded_run_without_evals_is_unscored(
    auth_client, organization, workspace, user
):
    summary = _uploaded_run_summary(
        auth_client,
        make_dataset(organization, workspace, user),
        items=[
            ({"status": "completed", "output": "a1", "latency_ms": 100}, None),
            ({"status": "failed", "error": {"message": "boom"}}, None),
        ],
    )
    assert summary == {
        "passed": 1,
        "completed": 1,
        "total": 2,
        "pass_rate": 0.5,
        "completion_rate": 0.5,
        "scored": False,
        "median_latency_ms": 100.0,
    }


@pytest.mark.django_db
def test_run_read_separates_the_pass_rate_of_a_scored_run_from_its_completion(
    auth_client, organization, workspace, user
):
    dataset = make_dataset(organization, workspace, user)
    metric = UserEvalMetric.no_workspace_objects.create(
        name="Correct",
        template=make_code_eval(
            organization, workspace, output_type_normalized="pass_fail"
        ),
        dataset=dataset,
        organization=organization,
        workspace=workspace,
        user=user,
        config={"mapping": {"output": "output", "expected": dataset.column_order[1]}},
    )
    summary = _uploaded_run_summary(
        auth_client,
        dataset,
        metric=metric,
        items=[
            ({"status": "completed", "output": "a1"}, 1),
            ({"status": "completed", "output": "wrong"}, 0),
        ],
    )
    assert summary == {
        "passed": 1,
        "completed": 2,
        "total": 2,
        "pass_rate": 0.5,
        "completion_rate": 1.0,
        "scored": True,
        "median_latency_ms": None,
    }


@pytest.mark.django_db
def test_run_read_has_null_rates_before_any_result(
    auth_client, organization, workspace, user
):
    dataset = make_dataset(organization, workspace, user)
    row = Row.no_workspace_objects.filter(dataset=dataset).first()
    run_id = str(uuid.uuid4())
    created = auth_client.post(
        "/model-hub/experiment-runs/",
        {
            "run_id": run_id,
            "dataset_id": str(dataset.id),
            "expected_items": [{"example_id": str(row.id)}],
        },
        format="json",
    )
    assert created.status_code == 200, created.data

    response = auth_client.get(f"/model-hub/experiment-runs/{run_id}/")

    assert response.status_code == 200, response.data
    assert response.json()["result"]["summary"] == {
        "passed": 0,
        "completed": 0,
        "total": 0,
        "pass_rate": None,
        "completion_rate": None,
        "scored": False,
        "median_latency_ms": None,
    }


@pytest.mark.django_db
def test_results_catalog_hides_completion_as_success_rate_when_evaluators_unscored(
    auth_client, organization, workspace, user
):
    from model_hub.models.experiments import ExperimentRun
    from model_hub.services import results_catalog

    dataset = make_dataset(organization, workspace, user)
    # Continuous metric with threshold but no declared higher_is_better direction:
    # scores are recorded (0.05, 0.11) without pass/fail verdicts -> scored=False.
    metric = UserEvalMetric.no_workspace_objects.create(
        name="FuzzyMatch",
        template=make_code_eval(
            organization, workspace, output_type_normalized="percentage"
        ),
        dataset=dataset,
        organization=organization,
        workspace=workspace,
        user=user,
        config={"mapping": {"output": "output", "expected": dataset.column_order[1]}},
    )
    row_ids = list(
        Row.no_workspace_objects.filter(dataset=dataset)
        .order_by("order")
        .values_list("id", flat=True)
    )
    run_id = str(uuid.uuid4())
    created = auth_client.post(
        "/model-hub/experiment-runs/",
        {
            "run_id": run_id,
            "dataset_id": str(dataset.id),
            "expected_items": [{"example_id": str(rid)} for rid in row_ids],
            "evaluator_metric_ids": [str(metric.id)],
        },
        format="json",
    )
    assert created.status_code == 200, created.data
    (pin,) = created.data["result"]["evaluator_bindings"]
    uploaded = auth_client.post(
        f"/model-hub/experiment-runs/{run_id}/results/",
        {
            "items": [
                {
                    "example_id": str(rid),
                    "receipt_key": f"r-{rid}",
                    "status": "completed",
                    "output": "wrong",
                    "latency_ms": 120.0,
                    "score_refs": [
                        {
                            "metric_id": str(pin["metric_id"]),
                            "evaluator_version_id": str(pin["evaluator_version_id"]),
                            "status": "assessed",
                            "value": 0.05,
                        }
                    ],
                }
                for rid in row_ids
            ]
        },
        format="json",
    )
    assert uploaded.status_code == 200, uploaded.data

    run = ExperimentRun.no_workspace_objects.select_related(
        "dataset_version__dataset", "experiment"
    ).get(pk=run_id)
    projected = results_catalog.project_run(run)
    assert projected["success_rate"] is None
    assert projected["latency_p50_ms"] == 120.0

    # An evaluator-less uploaded run still reports its uploaded completion count.
    plain_id = str(uuid.uuid4())
    created_plain = auth_client.post(
        "/model-hub/experiment-runs/",
        {
            "run_id": plain_id,
            "dataset_id": str(dataset.id),
            "expected_items": [{"example_id": str(rid)} for rid in row_ids],
        },
        format="json",
    )
    assert created_plain.status_code == 200, created_plain.data
    uploaded_plain = auth_client.post(
        f"/model-hub/experiment-runs/{plain_id}/results/",
        {
            "items": [
                {
                    "example_id": str(rid),
                    "receipt_key": f"p-{rid}",
                    "status": "completed",
                    "output": "ok",
                }
                for rid in row_ids
            ]
        },
        format="json",
    )
    assert uploaded_plain.status_code == 200, uploaded_plain.data
    plain_run = ExperimentRun.no_workspace_objects.select_related(
        "dataset_version__dataset", "experiment"
    ).get(pk=plain_id)
    assert results_catalog.project_run(plain_run)["success_rate"] == {
        "passed": len(row_ids),
        "total": len(row_ids),
    }


def test_result_summaries_excludes_unscored_completions_from_mixed_scored_pass_rate():
    run_id = uuid.uuid4()
    fake_run = SimpleNamespace(
        id=run_id,
        evaluator_versions=[_pass_fail_binding("m1")],
    )
    rows = [
        (
            run_id,
            "completed",
            None,
            100.0,
            [{"metric_id": "m1", "value": 0, "status": "assessed"}],
        ),
        (run_id, "completed", None, 200.0, []),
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
        summary = experiment_run_read.result_summaries([run_id])[run_id]

    assert summary["passed"] == 0
    assert summary["pass_rate"] == 0.0
    assert summary["completed"] == 2
    assert summary["total"] == 2
    assert summary["scored"] is True


@pytest.mark.django_db
def test_results_runs_list_matches_project_run_and_detail_for_mixed_items(
    auth_client, organization, workspace, user
):
    from model_hub.models.experiments import ExperimentRun
    from model_hub.services import results_catalog

    dataset = make_dataset(organization, workspace, user)
    metric = UserEvalMetric.no_workspace_objects.create(
        name="PassFailCheck",
        template=make_code_eval(
            organization, workspace, output_type_normalized="pass_fail"
        ),
        dataset=dataset,
        organization=organization,
        workspace=workspace,
        user=user,
        config={"mapping": {"output": "output", "expected": dataset.column_order[1]}},
    )
    row_ids = list(
        Row.no_workspace_objects.filter(dataset=dataset)
        .order_by("order")
        .values_list("id", flat=True)
    )[:2]
    run_id = str(uuid.uuid4())
    created = auth_client.post(
        "/model-hub/experiment-runs/",
        {
            "run_id": run_id,
            "dataset_id": str(dataset.id),
            "expected_items": [{"example_id": str(rid)} for rid in row_ids],
            "evaluator_metric_ids": [str(metric.id)],
        },
        format="json",
    )
    assert created.status_code == 200, created.data
    (pin,) = created.data["result"]["evaluator_bindings"]
    uploaded = auth_client.post(
        f"/model-hub/experiment-runs/{run_id}/results/",
        {
            "items": [
                {
                    "example_id": str(row_ids[0]),
                    "receipt_key": f"m-0-{row_ids[0]}",
                    "status": "completed",
                    "output": "ok",
                    "score_refs": [
                        {
                            "metric_id": str(pin["metric_id"]),
                            "evaluator_version_id": str(pin["evaluator_version_id"]),
                            "status": "assessed",
                            "value": 1,
                        }
                    ],
                },
                {
                    "example_id": str(row_ids[1]),
                    "receipt_key": f"m-1-{row_ids[1]}",
                    "status": "completed",
                    "output": "ok-unscored",
                },
            ]
        },
        format="json",
    )
    assert uploaded.status_code == 200, uploaded.data

    run = ExperimentRun.no_workspace_objects.select_related(
        "dataset_version__dataset", "experiment"
    ).get(pk=run_id)
    single = results_catalog.project_run(run)
    listed = auth_client.get(f"/model-hub/datasets/{dataset.id}/runs/")
    assert listed.status_code == 200, listed.data
    entry = next(r for r in listed.data["result"]["results"] if r["run_id"] == run_id)
    detail = auth_client.get(f"/model-hub/experiment-runs/{run_id}/")
    assert detail.status_code == 200, detail.data
    summary = detail.json()["result"]["summary"]
    assert single["success_rate"] == {"passed": 1, "total": 2}
    assert entry["success_rate"] == single["success_rate"]
    assert summary["passed"] == 1
    assert summary["total"] == 2
    assert summary["completed"] == 2
    assert summary["pass_rate"] == 0.5
    assert summary["scored"] is True
