"""Best-of writes refuse support sessions while reads remain available."""

import uuid
from unittest.mock import patch

import pytest
from django.urls import reverse
from rest_framework import status
from rest_framework.permissions import IsAuthenticated
from rest_framework.test import APIClient, APIRequestFactory

from accounts.authentication import bearer_is_support_session
from accounts.key_scopes import SCOPE_FULL
from accounts.models.user import OrgApiKey
from accounts.permissions import RefusesSupportSession
from accounts.services.sos_service import start_sos_session
from model_hub.models.best_of import DatasetBestOfResult
from model_hub.models.dataset_versions import DatasetVersion, DatasetVersionItem
from model_hub.models.develop_dataset import Dataset
from model_hub.models.experiments import ExperimentRun, ExperimentRunItem
from model_hub.services.experiment_run_creation import create_experiment_run
from model_hub.services.external_metrics import (
    ExternalMetricDefinition,
    create_or_reuse_external_metric,
)
from model_hub.views.best_of import DatasetBestOfView
from tfc.tests.sign_in import SignedInClient, sign_in

pytestmark = [
    pytest.mark.django_db,
    pytest.mark.usefixtures("urlconf_loaded_without_workspace_context"),
]


@pytest.fixture
def evidence(organization, workspace, user):
    dataset = Dataset.no_workspace_objects.create(
        name="Support-session comparison",
        organization=organization,
        workspace=workspace,
        user=user,
        column_order=[],
        column_config={},
    )
    version = DatasetVersion.no_workspace_objects.create(dataset=dataset)
    examples = [
        DatasetVersionItem.no_workspace_objects.create(
            dataset_version=version,
            example_id=uuid.UUID(int=n + 1),
            input={"case": n},
        )
        for n in range(2)
    ]
    metric = create_or_reuse_external_metric(
        dataset=dataset,
        user=user,
        definition=ExternalMetricDefinition(
            name="Support-session quality",
            output_type="numeric",
            source_hash="b" * 64,
            higher_is_better=True,
            pass_threshold=0.5,
        ),
    ).metric
    runs = []
    for values in ([0.9, 0.5], [0.1, 0.5]):
        run = create_experiment_run(
            run_id=uuid.uuid4(),
            dataset_version=version,
            created_by=user,
            task_kind="external",
            evaluator_metrics=[metric],
            expected_items=[(example.example_id, 1) for example in examples],
        )
        ExperimentRun.no_workspace_objects.filter(pk=run.id).update(status="completed")
        binding = run.evaluator_versions[0]
        for example, value in zip(examples, values, strict=True):
            ExperimentRunItem.no_workspace_objects.create(
                run=run,
                example_id=example.example_id,
                trial_number=1,
                status="completed",
                output={"answer": "stored"},
                score_refs=[
                    {
                        "metric_id": binding["metric_id"],
                        "evaluator_version_id": binding["evaluator_version_id"],
                        "status": "assessed",
                        "value": value,
                    }
                ],
            )
        runs.append(str(run.id))
    return dataset, runs, str(metric.id)


def _url(dataset):
    return reverse("dataset-best-of", kwargs={"dataset_id": dataset.id})


def _body(evidence):
    _, runs, metric = evidence
    return {"run_ids": runs, "eval_id": metric, "mode": "max_score"}


def _support_client(user, workspace):
    access = start_sos_session(user, source="best-of-tests")["access"]
    assert bearer_is_support_session(user, access) is True
    client = SignedInClient()
    client.credentials(
        HTTP_AUTHORIZATION=f"Bearer {access}",
        HTTP_X_ORGANIZATION_ID=str(workspace.organization_id),
        HTTP_X_WORKSPACE_ID=str(workspace.id),
    )
    return client


def _full_scope_api_key_client(user, organization, workspace):
    secret = f"secret_{uuid.uuid4().hex}"
    key = OrgApiKey.no_workspace_objects.create(
        name=f"best-of-{uuid.uuid4().hex[:8]}",
        api_key=f"key_{uuid.uuid4().hex}",
        secret_key=secret,
        organization=organization,
        workspace=None,
        type="user",
        user=user,
        scope=SCOPE_FULL,
        enabled=True,
    )
    client = APIClient()
    client.credentials(
        HTTP_X_API_KEY=key.api_key,
        HTTP_X_SECRET_KEY=secret,
        HTTP_X_ORGANIZATION_ID=str(organization.id),
        HTTP_X_WORKSPACE_ID=str(workspace.id),
    )
    return client


def _assert_support_refused(response):
    assert response.status_code == status.HTTP_403_FORBIDDEN, response.content
    body = response.json()
    assert body["code"] == "support_session"
    assert body["detail"] == RefusesSupportSession.message


def _stored_results():
    return list(
        DatasetBestOfResult.objects.order_by("pk").values(
            "id", "dataset_id", "summary", "payload"
        )
    )


def test_support_session_cannot_save_best_of_result(user, workspace, evidence):
    dataset, _, _ = evidence
    created = sign_in(user, workspace=workspace).post(
        _url(dataset), _body(evidence), format="json"
    )
    assert created.status_code == status.HTTP_201_CREATED, created.content
    before = _stored_results()
    support = _support_client(user, workspace)

    with patch("model_hub.views.best_of.create_result") as create_result:
        response = support.post(_url(dataset), _body(evidence), format="json")

    _assert_support_refused(response)
    create_result.assert_not_called()
    assert _stored_results() == before


def test_support_session_can_read_best_of_results(user, workspace, evidence):
    dataset, _, _ = evidence
    writer = sign_in(user, workspace=workspace)
    created = writer.post(_url(dataset), _body(evidence), format="json")
    assert created.status_code == status.HTTP_201_CREATED, created.content
    result_id = created.json()["result"]["id"]
    support = _support_client(user, workspace)

    get_response = support.get(_url(dataset), {"id": result_id})
    head_response = support.head(_url(dataset), {"id": result_id})
    options_response = support.options(_url(dataset))

    assert get_response.status_code == status.HTTP_200_OK, get_response.content
    assert head_response.status_code == status.HTTP_200_OK, head_response.content
    assert options_response.status_code == status.HTTP_200_OK, options_response.content


def test_signed_in_workspace_writer_can_save_best_of_result(user, workspace, evidence):
    dataset, _, _ = evidence
    response = sign_in(user, workspace=workspace).post(
        _url(dataset), _body(evidence), format="json"
    )

    assert response.status_code == status.HTTP_201_CREATED, response.content
    assert DatasetBestOfResult.objects.count() == 1


def test_full_scope_user_api_key_can_save_best_of_result(
    user, organization, workspace, evidence
):
    dataset, _, _ = evidence
    client = _full_scope_api_key_client(user, organization, workspace)

    response = client.post(_url(dataset), _body(evidence), format="json")

    assert response.status_code == status.HTTP_201_CREATED, response.content
    assert DatasetBestOfResult.objects.count() == 1


def test_best_of_permissions_refuse_only_unsafe_methods():
    factory = APIRequestFactory()
    view = DatasetBestOfView()

    view.request = None
    assert [type(permission) for permission in view.get_permissions()] == [
        IsAuthenticated
    ]

    for request in (factory.get("/best-of"), factory.head("/best-of")):
        view.request = request
        assert [type(permission) for permission in view.get_permissions()] == [
            IsAuthenticated
        ]

    view.request = factory.post("/best-of")
    assert [type(permission) for permission in view.get_permissions()] == [
        IsAuthenticated,
        RefusesSupportSession,
    ]
