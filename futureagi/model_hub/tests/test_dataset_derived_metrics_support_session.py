"""Support sessions can read a dataset's run metrics but not change them."""

import uuid

import pytest
from rest_framework import status
from rest_framework.permissions import IsAuthenticated
from rest_framework.test import APIRequestFactory

from accounts.authentication import bearer_is_support_session
from accounts.models.user import OrgApiKey
from accounts.permissions import RefusesSupportSession
from accounts.services.sos_service import start_sos_session
from model_hub.models.dataset_versions import DatasetVersion, DatasetVersionItem
from model_hub.models.derived_metrics import DatasetDerivedMetrics
from model_hub.models.develop_dataset import Dataset
from model_hub.models.experiments import ExperimentRunItem
from model_hub.services.experiment_run_creation import create_experiment_run
from model_hub.services.external_metrics import (
    ExternalMetricDefinition,
    create_or_reuse_external_metric,
)
from model_hub.views.derived_metrics import DatasetDerivedMetricsView
from tfc.tests.sign_in import SignedInClient, sign_in

pytestmark = [
    pytest.mark.django_db,
    pytest.mark.api,
    pytest.mark.usefixtures("urlconf_loaded_without_workspace_context"),
]

SAVED = {
    "id": "metric-one",
    "name": "overall",
    "formula": "quality",
    "format": "number",
    "higher_is_better": True,
}
REPLACEMENT = {
    "id": "metric-two",
    "name": "coverage",
    "formula": "rows",
    "format": "number",
    "higher_is_better": False,
}

every_change = pytest.mark.parametrize(
    "metrics", [[REPLACEMENT], []], ids=["replace", "clear"]
)


@pytest.fixture
def dataset(organization, workspace, user):
    """A dataset with one saved run metric."""
    dataset = Dataset.no_workspace_objects.create(
        name="Run metrics",
        organization=organization,
        workspace=workspace,
        user=user,
        column_order=[],
        column_config={},
    )
    DatasetDerivedMetrics.objects.create(dataset=dataset, metrics=[SAVED])
    return dataset


@pytest.fixture
def run(dataset, user):
    """A run over two examples, the first of them scored 1.0 for quality."""
    version = DatasetVersion.no_workspace_objects.create(dataset=dataset)
    examples = [
        DatasetVersionItem.no_workspace_objects.create(
            dataset_version=version, input={"case": index}
        )
        for index in range(2)
    ]
    quality = create_or_reuse_external_metric(
        dataset=dataset,
        user=user,
        definition=ExternalMetricDefinition(
            name="Quality",
            output_type="numeric",
            source_hash="a" * 64,
            pass_threshold=0.5,
        ),
    ).metric
    run = create_experiment_run(
        run_id=uuid.uuid4(),
        dataset_version=version,
        created_by=user,
        task_kind="external",
        evaluator_metrics=[quality],
        expected_items=[(example.example_id, 1) for example in examples],
    )
    [pin] = run.evaluator_versions
    ExperimentRunItem.no_workspace_objects.create(
        run=run,
        example_id=examples[0].example_id,
        trial_number=1,
        status="completed",
        score_refs=[
            {
                "metric_id": str(quality.id),
                "evaluator_version_id": pin["evaluator_version_id"],
                "status": "assessed",
                "value": 1.0,
            }
        ],
    )
    return run


def _support_client(user, workspace):
    access = start_sos_session(user, source="test")["access"]
    assert bearer_is_support_session(user, access) is True
    client = SignedInClient()
    client.credentials(
        HTTP_AUTHORIZATION=f"Bearer {access}",
        HTTP_X_ORGANIZATION_ID=str(workspace.organization_id),
        HTTP_X_WORKSPACE_ID=str(workspace.id),
    )
    return client


def _api_key_client(user, workspace):
    key = OrgApiKey.no_workspace_objects.create(
        name="Run metrics key",
        organization=workspace.organization,
        workspace=workspace,
        type="user",
        scope="full",
        user=user,
    )
    client = SignedInClient()
    client.credentials(HTTP_X_API_KEY=key.api_key, HTTP_X_SECRET_KEY=key.secret_key)
    return client


def _url(dataset):
    return f"/model-hub/datasets/{dataset.id}/derived-metrics/"


def _saved_rows():
    """Every stored list of run metrics, by dataset."""
    rows = DatasetDerivedMetrics.objects.order_by("pk")
    return list(rows.values("dataset_id", "metrics"))


def _result(response):
    assert response.status_code == status.HTTP_200_OK, response.content
    assert response.json()["status"] is True
    return response.json()["result"]


def _assert_support_refused(response):
    assert response.status_code == status.HTTP_403_FORBIDDEN, response.content
    body = response.json()
    assert body["code"] == "support_session"
    assert body["detail"] == RefusesSupportSession.message


@every_change
def test_support_session_cannot_change_run_metrics(user, workspace, dataset, metrics):
    client = _support_client(user, workspace)

    response = client.put(_url(dataset), {"metrics": metrics}, format="json")

    _assert_support_refused(response)
    assert _saved_rows() == [{"dataset_id": dataset.pk, "metrics": [SAVED]}]


def test_support_session_cannot_add_the_first_run_metrics(user, workspace, dataset):
    DatasetDerivedMetrics.objects.all().delete()
    client = _support_client(user, workspace)

    response = client.put(_url(dataset), {"metrics": [REPLACEMENT]}, format="json")

    _assert_support_refused(response)
    assert _saved_rows() == []


@pytest.mark.parametrize("method", ["post", "patch", "delete"])
def test_support_session_is_refused_on_unsupported_writes(
    user, workspace, dataset, method
):
    client = _support_client(user, workspace)

    response = getattr(client, method)(_url(dataset), {"metrics": []}, format="json")

    _assert_support_refused(response)
    assert _saved_rows() == [{"dataset_id": dataset.pk, "metrics": [SAVED]}]


def test_support_session_can_read_run_metrics(user, workspace, dataset, run):
    client = _support_client(user, workspace)
    value = {"value": 1.0, "parts": {"quality": 1.0}}

    saved = client.get(_url(dataset))
    values = client.get(_url(dataset), {"runs": str(run.id)})

    assert _result(saved) == {"metrics": [SAVED]}
    assert _result(values) == {
        "metrics": [SAVED],
        "values": {str(run.id): {"metric-one": value}},
        "errors": {},
    }


def test_support_session_can_preview_a_formula(user, workspace, dataset, run):
    client = _support_client(user, workspace)
    formula = "quality + rows"
    value = {"value": 3.0, "parts": {"quality": 1.0, "rows": 2}}

    response = client.get(_url(dataset), {"runs": str(run.id), "formula": formula})

    assert _result(response) == {
        "metrics": [
            {"id": "draft", "name": "draft", "formula": formula, "format": "number"}
        ],
        "values": {str(run.id): {"draft": value}},
        "errors": {},
    }
    assert _saved_rows() == [{"dataset_id": dataset.pk, "metrics": [SAVED]}]


@pytest.mark.parametrize("method", ["head", "options"])
def test_support_session_keeps_other_safe_methods(user, workspace, dataset, method):
    client = _support_client(user, workspace)

    response = getattr(client, method)(_url(dataset))

    assert response.status_code == status.HTTP_200_OK, response.content


@every_change
@pytest.mark.parametrize("caller", ["signed-in", "api-key"])
def test_writer_can_change_run_metrics(user, workspace, dataset, caller, metrics):
    if caller == "api-key":
        client = _api_key_client(user, workspace)
    else:
        client = sign_in(user, workspace=workspace)

    response = client.put(_url(dataset), {"metrics": metrics}, format="json")

    assert _result(response) == {"metrics": metrics}
    assert _saved_rows() == [{"dataset_id": dataset.pk, "metrics": metrics}]
    assert _result(client.get(_url(dataset))) == {"metrics": metrics}


def test_permissions_without_a_request():
    view = DatasetDerivedMetricsView()
    assert [type(p) for p in view.get_permissions()] == [IsAuthenticated]

    view.request = None
    assert [type(p) for p in view.get_permissions()] == [IsAuthenticated]


@pytest.mark.parametrize(
    "method,expected",
    [
        ("GET", [IsAuthenticated]),
        ("HEAD", [IsAuthenticated]),
        ("OPTIONS", [IsAuthenticated]),
        ("PUT", [IsAuthenticated, RefusesSupportSession]),
    ],
)
def test_permissions_by_method(method, expected):
    view = DatasetDerivedMetricsView()
    view.request = APIRequestFactory().generic(method, "/")

    assert [type(p) for p in view.get_permissions()] == expected
