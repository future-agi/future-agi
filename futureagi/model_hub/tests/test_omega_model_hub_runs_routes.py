"""Regression tests for ported Omega 1.0 datasets & experiments run/execution routes."""

from __future__ import annotations

import uuid
from unittest.mock import patch

import pytest
from django.urls import resolve
from rest_framework.test import APIClient

PORTED_RUNS_AND_EXECUTION_ROUTES = [
    "/model-hub/datasets/{u}/execute-code/",
    "/model-hub/datasets/{u}/experiment-runs/",
    "/model-hub/datasets/{u}/trace-runs/",
    "/model-hub/datasets/{u}/quick-tests/",
    "/model-hub/datasets/{u}/result-reviews/",
    "/model-hub/annotation-queues/{u}/invites/",
    "/model-hub/annotation-queues/{u}/invites/{u}/",
    "/model-hub/review-links/tok-sample/",
    "/model-hub/review-links/tok-sample/items/{u}/",
    "/model-hub/version-evaluations/",
    "/model-hub/version-evaluations/endpoint-origin/",
    "/model-hub/version-evaluations/ev_123/",
    "/model-hub/version-evaluations/ev_123/verdicts/",
    "/model-hub/version-evaluations/ev_123/cancel/",
    "/model-hub/experiment-runs/",
    "/model-hub/experiment-runs/{u}/evaluate/",
    "/model-hub/experiment-runs/{u}/results/",
    "/model-hub/experiment-runs/{u}/",
    "/model-hub/experiment-runs/{u}/items/",
    "/model-hub/experiment-runs/{u}/traces/",
    "/model-hub/experiments/v2/{u}/runs/",
    "/model-hub/experiments/v2/{u}/runs/{u}/session/",
    "/model-hub/experiments/v2/{u}/runs/{u}/record/",
    "/model-hub/experiments/v2/carry-over-preview/",
    "/model-hub/experiments/v2/{u}/resume/",
    "/model-hub/experiments/v2/{u}/run-control/",
]


def test_all_ported_runs_and_execution_routes_resolve() -> None:
    u = str(uuid.uuid4())
    for template in PORTED_RUNS_AND_EXECUTION_ROUTES:
        match = resolve(template.format(u=u))
        assert match.func is not None


@pytest.mark.parametrize(
    "method,template",
    [
        ("get", "/model-hub/datasets/{u}/experiment-runs/"),
        ("post", "/model-hub/datasets/{u}/execute-code/"),
        ("post", "/model-hub/datasets/{u}/trace-runs/"),
        ("post", "/model-hub/datasets/{u}/quick-tests/"),
        ("get", "/model-hub/datasets/{u}/result-reviews/"),
        ("post", "/model-hub/datasets/{u}/result-reviews/"),
        ("post", "/model-hub/version-evaluations/"),
        ("get", "/model-hub/version-evaluations/ev_123/"),
        ("get", "/model-hub/version-evaluations/ev_123/verdicts/"),
        ("post", "/model-hub/version-evaluations/ev_123/cancel/"),
        ("get", "/model-hub/version-evaluations/endpoint-origin/"),
        ("put", "/model-hub/version-evaluations/endpoint-origin/"),
        ("post", "/model-hub/experiment-runs/"),
        ("get", "/model-hub/experiment-runs/{u}/"),
        ("get", "/model-hub/experiment-runs/{u}/items/"),
        ("get", "/model-hub/experiment-runs/{u}/results/"),
        ("get", "/model-hub/experiment-runs/{u}/traces/"),
        ("post", "/model-hub/experiments/v2/carry-over-preview/"),
        ("post", "/model-hub/experiments/v2/{u}/resume/"),
        ("get", "/model-hub/experiments/v2/{u}/run-control/"),
        ("post", "/model-hub/experiments/v2/{u}/run-control/"),
        ("get", "/model-hub/experiments/v2/{u}/runs/"),
        ("post", "/model-hub/experiments/v2/{u}/runs/{u}/record/"),
    ],
)
def test_private_routes_require_authentication(method: str, template: str) -> None:
    client = APIClient()
    url = template.format(u=str(uuid.uuid4()))
    resp = getattr(client, method)(url, data={}, format="json")
    assert resp.status_code in (401, 403), (url, resp.status_code)


def test_execute_code_view_uses_sandboxed_column_code_and_throttle() -> None:
    from model_hub.throttles import CodeColumnThrottle
    from model_hub.views.execute_code import SandboxedExecutePythonCodeView

    assert SandboxedExecutePythonCodeView.platform_throttle is CodeColumnThrottle
    assert SandboxedExecutePythonCodeView.always_runs_code is True
    with patch(
        "model_hub.views.execute_code.column_code.run_row", return_value=("ok", None)
    ) as run_row:
        view = SandboxedExecutePythonCodeView()
        res = view._execute_python_code(object(), "result = 1")
        assert res == ("ok", None)
        run_row.assert_called_once()


def test_execute_code_route_refuses_when_disabled() -> None:
    from model_hub.views.utils.disabled_code import code_refusal_applies

    with patch(
        "model_hub.views.utils.disabled_code.custom_code_columns_enabled",
        return_value=False,
    ):
        assert code_refusal_applies("execute_code") is True


def test_carry_over_preview_serializer_validates_without_name() -> None:
    from model_hub.serializers.experiments import ExperimentCarryOverPreviewSerializer

    ser = ExperimentCarryOverPreviewSerializer(
        data={
            "dataset_id": str(uuid.uuid4()),
            "carry_over_from_experiment_id": str(uuid.uuid4()),
            "experiment_type": "prompt",
        }
    )
    assert "carry_over_from_experiment_id" in ser.fields
    assert ser.fields["name"].required is False


def test_version_evaluation_digest_and_origin_helpers_importable() -> None:
    from model_hub.services import version_evaluation_digest, version_evaluation_origin
    from model_hub.tasks import run_version_evaluation

    assert version_evaluation_digest is not None
    assert version_evaluation_origin is not None
    assert run_version_evaluation is not None


def test_dataset_runs_query_serializer_bounds() -> None:
    from model_hub.serializers.dataset_runs import DatasetRunsQuerySerializer

    ok = DatasetRunsQuerySerializer(data={"limit": 50, "offset": 0})
    assert ok.is_valid(), ok.errors
    bad = DatasetRunsQuerySerializer(data={"limit": 500})
    assert not bad.is_valid()
