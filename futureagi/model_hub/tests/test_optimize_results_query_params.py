import re
import uuid
from contextlib import contextmanager
from datetime import UTC, datetime
from unittest.mock import patch

import pytest
from rest_framework import status

from model_hub.models.ai_model import AIModel
from model_hub.models.metric import Metric
from model_hub.models.optimize_dataset import OptimizeDataset
from model_hub.views import optimize_dataset
from model_hub.views.optimize_dataset import (
    RightAnswerResultsView,
    TemplateExploreView,
    TemplateResultsView,
)

QUOTED_MODEL_ID = "model-a') OR OrgID != ('"
QUOTED_VERSION = "v1' OR 1=1 OR ModelVersion = '"
QUOTED_START_DATE = "2026-03-04 00:00:00') OR ('1'='1"
QUOTED_END_DATE = "2026-03-18 00:00:00\\') UNION SELECT 1 --"
QUOTED_OPTIMIZATION_ID = "optim') OR ('1'='1"
QUOTED_METRIC_ID = "metric' OR '1'='1"
SYNTHETIC_ORG_ID = "00000000-0000-4000-8000-0000000000aa"
TRAINING_CODE = 1

PLACEHOLDER = re.compile(r"%\((\w+)\)s")

QUOTED_VALUES = (
    QUOTED_MODEL_ID,
    QUOTED_VERSION,
    QUOTED_START_DATE,
    QUOTED_END_DATE,
    SYNTHETIC_ORG_ID,
)


def _assert_placeholders_match(query, params):
    # A mock client never substitutes, so check the placeholder set here:
    # a missing key would only fail at ClickHouse time.
    assert set(PLACEHOLDER.findall(query)) == set(params)
    assert "%" not in PLACEHOLDER.sub("", query)


def _assert_scope_bound(query, params, *, model_id, org_id, version):
    assert "AIModel = %(model_id)s" in query
    assert "OrgID = %(org_id)s" in query
    assert "ModelVersion = %(version)s" in query
    assert "Environment = %(environment)s" in query
    assert params["model_id"] == model_id
    assert params["org_id"] == org_id
    assert params["version"] == version
    assert params["environment"] == TRAINING_CODE
    assert type(params["environment"]) is int


def _page_query(view_cls, **overrides):
    kwargs = {
        "model_id": QUOTED_MODEL_ID,
        "environment": TRAINING_CODE,
        "version": QUOTED_VERSION,
        "start_date": QUOTED_START_DATE,
        "end_date": QUOTED_END_DATE,
        "limit": 25,
        "offset": 50,
        "org_id": SYNTHETIC_ORG_ID,
    }
    kwargs.update(overrides)
    return view_cls().construct_query(**kwargs)


def _count_query(view_cls):
    return view_cls().construct_count_query(
        QUOTED_MODEL_ID,
        TRAINING_CODE,
        QUOTED_VERSION,
        QUOTED_START_DATE,
        QUOTED_END_DATE,
        org_id=SYNTHETIC_ORG_ID,
    )


@pytest.mark.parametrize("view_cls", [RightAnswerResultsView, TemplateExploreView])
def test_page_query_binds_every_value(view_cls):
    query, params = _page_query(view_cls)

    for value in QUOTED_VALUES:
        assert value not in query
    _assert_scope_bound(
        query,
        params,
        model_id=QUOTED_MODEL_ID,
        org_id=SYNTHETIC_ORG_ID,
        version=QUOTED_VERSION,
    )
    assert "toDateTime(%(start_date)s)" in query
    assert "toDateTime(%(end_date)s)" in query
    assert "LIMIT %(limit)s OFFSET %(offset)s" in query
    assert params["start_date"] == QUOTED_START_DATE
    assert params["end_date"] == QUOTED_END_DATE
    assert params["limit"] == 25
    assert params["offset"] == 50
    _assert_placeholders_match(query, params)


@pytest.mark.parametrize("view_cls", [RightAnswerResultsView, TemplateExploreView])
def test_count_query_binds_every_value(view_cls):
    query, params = _count_query(view_cls)

    for value in QUOTED_VALUES:
        assert value not in query
    _assert_scope_bound(
        query,
        params,
        model_id=QUOTED_MODEL_ID,
        org_id=SYNTHETIC_ORG_ID,
        version=QUOTED_VERSION,
    )
    assert "COUNT(*)" in query
    assert params["start_date"] == QUOTED_START_DATE
    assert params["end_date"] == QUOTED_END_DATE
    _assert_placeholders_match(query, params)


@pytest.mark.parametrize("view_cls", [RightAnswerResultsView, TemplateExploreView])
@pytest.mark.parametrize(
    ("limit", "offset", "expected_limit", "expected_offset"),
    [
        (-5, -20, 0, 0),
        ("7", "14", 7, 14),
        ("7 OR 1=1", "0; DROP TABLE events", 10, 0),
        (None, None, 10, 0),
        (True, False, 10, 0),
    ],
)
def test_page_query_coerces_limit_and_offset_to_ints(
    view_cls, limit, offset, expected_limit, expected_offset
):
    query, params = _page_query(view_cls, limit=limit, offset=offset)

    assert params["limit"] == expected_limit
    assert params["offset"] == expected_offset
    assert type(params["limit"]) is int
    assert type(params["offset"]) is int
    assert "OR 1=1" not in query
    assert "DROP" not in query
    _assert_placeholders_match(query, params)


def test_template_results_static_query_binds_every_value():
    query, params = TemplateResultsView().construct_query(
        QUOTED_MODEL_ID,
        QUOTED_OPTIMIZATION_ID,
        TRAINING_CODE,
        QUOTED_VERSION,
        QUOTED_METRIC_ID,
        org_id=SYNTHETIC_ORG_ID,
    )

    for value in (*QUOTED_VALUES, QUOTED_OPTIMIZATION_ID, QUOTED_METRIC_ID):
        assert value not in query
    _assert_scope_bound(
        query,
        params,
        model_id=QUOTED_MODEL_ID,
        org_id=SYNTHETIC_ORG_ID,
        version=QUOTED_VERSION,
    )
    prefix = f"optimized_{QUOTED_OPTIMIZATION_ID}_{QUOTED_METRIC_ID}"
    for i in range(5):
        assert params[f"score_key_{i}"] == f"{prefix}_{i}_score"
    assert params["original_key"] == f"{prefix}_original"
    _assert_placeholders_match(query, params)


@pytest.mark.parametrize("num_templates", [1, 3, "2"])
def test_template_results_dynamic_query_binds_every_value(num_templates):
    query, params = TemplateResultsView().construct_dynamic_query(
        QUOTED_MODEL_ID,
        QUOTED_OPTIMIZATION_ID,
        TRAINING_CODE,
        QUOTED_VERSION,
        QUOTED_METRIC_ID,
        num_templates,
        org_id=SYNTHETIC_ORG_ID,
    )

    for value in (*QUOTED_VALUES, QUOTED_OPTIMIZATION_ID, QUOTED_METRIC_ID):
        assert value not in query
    _assert_scope_bound(
        query,
        params,
        model_id=QUOTED_MODEL_ID,
        org_id=SYNTHETIC_ORG_ID,
        version=QUOTED_VERSION,
    )
    prefix = f"optimized_{QUOTED_OPTIMIZATION_ID}_{QUOTED_METRIC_ID}"
    for i in range(int(num_templates)):
        assert params[f"score_key_{i}"] == f"{prefix}_{i}_score"
    assert f"score_key_{int(num_templates)}" not in params
    assert params["original_key"] == f"{prefix}_original"
    _assert_placeholders_match(query, params)


# --- View-level tests -------------------------------------------------------


def _fake_execute_read(query, params=None):
    if "COUNT(*)" in query:
        return [(0,)]
    return []


@contextmanager
def _patched_clickhouse():
    with patch.object(optimize_dataset, "ClickHouseClientSingleton") as client_cls:
        client = client_cls.return_value
        client.execute_read.side_effect = _fake_execute_read
        yield client


def _make_model(organization, workspace):
    return AIModel.all_objects.create(
        user_model_id=f"optimize-results-params-{uuid.uuid4()}",
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        organization=organization,
        workspace=workspace,
    )


def _make_metric(model):
    return Metric.objects.create(
        name=f"Metric {uuid.uuid4()}",
        text_prompt="Score the output.",
        criteria_breakdown=["Score the output."],
        model=model,
        metric_type=Metric.MetricTypes.WHOLE_USER_OUTPUT,
        evaluation_type=Metric.EvalMetricTypes.EVAL_PROMPT_TEMPLATE,
    )


def _make_run(model, organization, workspace, *, environment, version):
    # Created through the ORM to mimic rows saved before request validation.
    run = OptimizeDataset.no_workspace_objects.create(
        name="Optimize results params run",
        optimize_type=OptimizeDataset.OptimizeType.TEMPLATE,
        status=OptimizeDataset.StatusType.COMPLETED,
        environment=environment,
        version=version,
        start_date=datetime(2026, 3, 4, 12, 0, tzinfo=UTC),
        end_date=datetime(2026, 3, 18, 12, 0, tzinfo=UTC),
        organization=organization,
        workspace=workspace,
        model=model,
        optimized_k_prompts=["Optimized prompt A", "Optimized prompt B"],
    )
    run.metrics.set([_make_metric(model)])
    return run


def _path(kind, model, run):
    return f"/model-hub/optimize-dataset/{model.id}/{kind}/{run.id}/"


PAGED_KINDS = ["right-answers", "prompt-template-explore"]
PAGE_PAYLOAD = {"page": 1, "limit": 10}


@pytest.mark.django_db
@pytest.mark.parametrize("kind", PAGED_KINDS)
def test_paged_views_bind_stored_values_and_org(
    auth_client, organization, workspace, kind
):
    model = _make_model(organization, workspace)
    run = _make_run(
        model,
        organization,
        workspace,
        environment=OptimizeDataset.EnvTypes.TRAINING,
        version=QUOTED_VERSION,
    )

    with _patched_clickhouse() as client:
        response = auth_client.post(
            _path(kind, model, run), PAGE_PAYLOAD, format="json"
        )

    assert response.status_code == status.HTTP_200_OK
    assert response.json()["count"] == 0
    assert client.execute_read.call_count == 2
    for call in client.execute_read.call_args_list:
        assert len(call.args) == 2
        query, params = call.args
        assert QUOTED_VERSION not in query
        assert str(organization.id) not in query
        _assert_scope_bound(
            query,
            params,
            model_id=str(model.id),
            org_id=str(model.organization_id),
            version=QUOTED_VERSION,
        )
        assert params["org_id"] == str(organization.id)
        assert params["start_date"] == "2026-03-04 12:00:00"
        assert params["end_date"] == "2026-03-18 12:00:00"
        _assert_placeholders_match(query, params)


@pytest.mark.django_db
def test_template_results_view_binds_stored_values_and_org(
    auth_client, organization, workspace
):
    model = _make_model(organization, workspace)
    run = _make_run(
        model,
        organization,
        workspace,
        environment=OptimizeDataset.EnvTypes.TRAINING,
        version=QUOTED_VERSION,
    )
    metric = run.metrics.get()

    with _patched_clickhouse() as client:
        response = auth_client.post(
            _path("prompt-template-result", model, run), {}, format="json"
        )

    assert response.status_code == status.HTTP_200_OK
    assert response.json()["results"] == []
    client.execute_read.assert_called_once()
    assert len(client.execute_read.call_args.args) == 2
    query, params = client.execute_read.call_args.args
    assert QUOTED_VERSION not in query
    assert str(run.id) not in query
    assert str(metric.id) not in query
    _assert_scope_bound(
        query,
        params,
        model_id=str(model.id),
        org_id=str(model.organization_id),
        version=QUOTED_VERSION,
    )
    assert params["org_id"] == str(organization.id)
    prefix = f"optimized_{run.id}_{metric.id}"
    assert params["score_key_0"] == f"{prefix}_0_score"
    assert params["score_key_1"] == f"{prefix}_1_score"
    assert params["original_key"] == f"{prefix}_original"
    _assert_placeholders_match(query, params)


UNKNOWN_ENVIRONMENTS = ["Training' OR '1'='1", "Staging", "", "5", "1 OR 1=1"]


@pytest.mark.django_db
@pytest.mark.parametrize("kind", PAGED_KINDS)
@pytest.mark.parametrize("environment", UNKNOWN_ENVIRONMENTS)
def test_paged_views_skip_clickhouse_for_unknown_environment(
    auth_client, organization, workspace, kind, environment
):
    model = _make_model(organization, workspace)
    run = _make_run(
        model, organization, workspace, environment=environment, version="v1"
    )

    with _patched_clickhouse() as client:
        response = auth_client.post(
            _path(kind, model, run), PAGE_PAYLOAD, format="json"
        )

    client.execute_read.assert_not_called()
    assert response.status_code == status.HTTP_200_OK
    body = response.json()
    assert body["results"] == []
    assert body["count"] == 0
    assert body["total_pages"] == 0
    assert body["current_page"] == 1
    assert body["next"] is False
    assert body["previous"] is False


@pytest.mark.django_db
@pytest.mark.parametrize("environment", UNKNOWN_ENVIRONMENTS)
def test_template_results_view_skips_clickhouse_for_unknown_environment(
    auth_client, organization, workspace, environment
):
    model = _make_model(organization, workspace)
    run = _make_run(
        model, organization, workspace, environment=environment, version="v1"
    )

    with _patched_clickhouse() as client:
        response = auth_client.post(
            _path("prompt-template-result", model, run), {}, format="json"
        )

    client.execute_read.assert_not_called()
    assert response.status_code == status.HTTP_200_OK
    assert response.json()["results"] == []
    assert response.json()["k_prompts"] == run.optimized_k_prompts
