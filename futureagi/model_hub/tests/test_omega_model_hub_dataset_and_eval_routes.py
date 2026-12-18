"""Regression tests for ported Omega 1.0 dataset views, schema, comments & eval routes."""

from __future__ import annotations

import uuid

import pytest
from django.urls import resolve
from rest_framework.test import APIClient

PORTED_DATASET_AND_EVAL_ROUTES = [
    "/model-hub/r4/endpoints/test/",
    "/model-hub/r4/mcp/list-tools/",
    "/model-hub/r4/mcp/call/",
    "/model-hub/develops/{u}/user-evals/{u}/status/",
    "/model-hub/eval-templates/{u}/versions/compare/",
    "/model-hub/datasets/{u}/experiment-trend/",
    "/model-hub/datasets/{u}/external-metrics/",
    "/model-hub/r4/runs/{u}/paths/",
    "/model-hub/r4/datasets/{u}/voice-summary/",
    "/model-hub/r3/saved-views/",
    "/model-hub/r3/saved-views/{u}/",
    "/model-hub/datasets/{u}/schema/",
    "/model-hub/eval-mapping-preview/",
    "/model-hub/datasets/{u}/rows/{u}/",
    "/model-hub/datasets/{u}/comments/",
    "/model-hub/datasets/{u}/rows/{u}/comments/",
    "/model-hub/datasets/{u}/rows/{u}/comments/{u}/",
]


def test_all_ported_dataset_and_eval_routes_resolve() -> None:
    u = str(uuid.uuid4())
    for template in PORTED_DATASET_AND_EVAL_ROUTES:
        match = resolve(template.format(u=u))
        assert match.func is not None


@pytest.mark.parametrize(
    "method,template",
    [
        ("post", "/model-hub/r4/endpoints/test/"),
        ("post", "/model-hub/r4/mcp/list-tools/"),
        ("post", "/model-hub/r4/mcp/call/"),
        ("get", "/model-hub/develops/{u}/user-evals/{u}/status/"),
        ("get", "/model-hub/eval-templates/{u}/versions/compare/"),
        ("get", "/model-hub/datasets/{u}/experiment-trend/"),
        ("get", "/model-hub/datasets/{u}/external-metrics/"),
        ("get", "/model-hub/r4/runs/{u}/paths/"),
        ("get", "/model-hub/r4/datasets/{u}/voice-summary/"),
        ("get", "/model-hub/r3/saved-views/"),
        ("get", "/model-hub/datasets/{u}/schema/"),
        ("post", "/model-hub/eval-mapping-preview/"),
        ("get", "/model-hub/datasets/{u}/rows/{u}/"),
        ("get", "/model-hub/datasets/{u}/comments/"),
    ],
)
def test_private_dataset_and_eval_routes_require_auth(
    method: str, template: str
) -> None:
    client = APIClient()
    url = template.format(u=str(uuid.uuid4()))
    resp = getattr(client, method)(url, data={}, format="json")
    assert resp.status_code in (401, 403), (url, resp.status_code)


def test_schedule_dispatch_task_and_scoring_validators_importable() -> None:
    from model_hub.services.experiment_schedules import run_schedule_tick
    from model_hub.tasks import dispatch_experiment_schedules
    from model_hub.utils.scoring import (
        ChoiceScoreOverrideError,
        validate_choice_score_override,
    )

    assert callable(run_schedule_tick)
    assert callable(dispatch_experiment_schedules)
    assert issubclass(ChoiceScoreOverrideError, ValueError)
    assert callable(validate_choice_score_override)
