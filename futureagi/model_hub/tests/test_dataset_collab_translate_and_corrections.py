"""PG16 tests for dataset translate and review corrections routes."""

import uuid
from unittest.mock import patch

import pytest
from django.urls import reverse
from rest_framework import status
from rest_framework.test import APIClient

from accounts.models import Organization, User
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.workspace import Workspace, WorkspaceMembership
from agentic_eval.core_evals.run_prompt.litellm_models import LiteLLMModelManager
from model_hub.models.api_key import ApiKey
from model_hub.models.choices import (
    DatasetSourceChoices,
    DataTypeChoices,
    SourceChoices,
)
from model_hub.models.dataset_collab_translate import DatasetTranslation
from model_hub.models.dataset_versions import DatasetVersion
from model_hub.models.develop_dataset import Cell, Column, Dataset, Row
from tfc.constants.levels import Level
from tfc.middleware.workspace_context import set_workspace_context


def _make_tenant(prefix: str):
    org = Organization.objects.create(name=f"{prefix} Org")
    owner = User.objects.create_user(
        email=f"{prefix.lower()}-owner-{uuid.uuid4().hex[:8]}@example.com",
        password="testpassword123",
        name=f"{prefix} Owner",
        organization=org,
    )
    viewer = User.objects.create_user(
        email=f"{prefix.lower()}-viewer-{uuid.uuid4().hex[:8]}@example.com",
        password="testpassword123",
        name=f"{prefix} Viewer",
        organization=org,
    )
    workspace = Workspace.objects.create(
        name=f"{prefix} Workspace",
        organization=org,
        is_default=True,
        created_by=owner,
    )
    OrganizationMembership.no_workspace_objects.get_or_create(
        user=owner,
        organization=org,
        defaults={"level": Level.OWNER, "is_active": True},
    )
    OrganizationMembership.no_workspace_objects.get_or_create(
        user=viewer,
        organization=org,
        defaults={"level": Level.MEMBER, "is_active": True},
    )
    WorkspaceMembership.no_workspace_objects.get_or_create(
        user=owner,
        workspace=workspace,
        defaults={"level": Level.WORKSPACE_ADMIN, "is_active": True},
    )
    WorkspaceMembership.no_workspace_objects.get_or_create(
        user=viewer,
        workspace=workspace,
        defaults={"level": Level.VIEWER, "is_active": True},
    )
    return org, workspace, owner, viewer


def _auth_client(user, workspace):
    from conftest import WorkspaceAwareAPIClient

    client = WorkspaceAwareAPIClient()
    client.force_authenticate(user=user)
    client.set_workspace(workspace)
    set_workspace_context(workspace=workspace, organization=user.organization)
    return client


def _make_dataset(org, workspace, owner):
    set_workspace_context(workspace=workspace, organization=org)
    dataset = Dataset.objects.create(
        name="Collab Dataset",
        organization=org,
        workspace=workspace,
        user=owner,
        source=DatasetSourceChoices.BUILD.value,
        column_order=[],
        column_config={},
    )
    col = Column.objects.create(
        name="prompt",
        dataset=dataset,
        data_type=DataTypeChoices.TEXT.value,
        source=SourceChoices.OTHERS.value,
    )
    dataset.column_order = [str(col.id)]
    dataset.save(update_fields=["column_order"])
    row = Row.objects.create(dataset=dataset, order=0)
    cell = Cell.objects.create(
        dataset=dataset,
        column=col,
        row=row,
        value="Hola, donde esta mi pedido por favor gracias",
    )
    return dataset, col, row, cell


@pytest.mark.django_db
def test_the_translation_model_is_found_without_asking_for_every_model(
    django_assert_max_num_queries,
):
    """The catalog has thousands of models, and every open dataset asks this."""
    org, workspace, owner, _ = _make_tenant("TranslateModel")
    dataset, _, row, _ = _make_dataset(org, workspace, owner)
    client = _auth_client(owner, workspace)
    url = reverse("dataset-collab-translate", kwargs={"dataset_id": dataset.id})
    managed = "model_hub.services.model_route.managed_model_names"

    with patch(managed, return_value=frozenset()), django_assert_max_num_queries(60):
        without_key = client.get(url, {"row_id": str(row.id)})
    assert without_key.status_code == status.HTTP_200_OK, without_key.content
    assert without_key.json()["result"]["model"] is None

    ApiKey.objects.create(
        organization=org, workspace=workspace, provider="anthropic", key="sk-own-key"
    )
    with patch(managed, return_value=frozenset()), django_assert_max_num_queries(80):
        with_key = client.get(url, {"row_id": str(row.id)})
    assert with_key.status_code == status.HTTP_200_OK, with_key.content
    name = with_key.json()["result"]["model"]
    assert LiteLLMModelManager(model_name=name).get_provider(name) == "anthropic"


@pytest.mark.django_db
def test_dataset_translate_get_post_cache_and_tenancy():
    org_a, ws_a, owner_a, viewer_a = _make_tenant("TranslateA")
    org_b, ws_b, owner_b, _ = _make_tenant("TranslateB")
    dataset, col, row, cell = _make_dataset(org_a, ws_a, owner_a)

    url = reverse("dataset-collab-translate", kwargs={"dataset_id": dataset.id})

    # Unauthenticated -> 401
    assert APIClient().get(url).status_code == status.HTTP_401_UNAUTHORIZED

    # Cross-org -> 404
    client_b = _auth_client(owner_b, ws_b)
    assert client_b.get(url).status_code == status.HTTP_404_NOT_FOUND

    # Owner GET returns language metadata & row fields
    client_a = _auth_client(owner_a, ws_a)
    with patch(
        "model_hub.services.dataset_collab_translate.model_for",
        return_value="gpt-4o-mini",
    ):
        info = client_a.get(url, {"row_id": str(row.id)})
    assert info.status_code == status.HTTP_200_OK, info.content
    result = info.json()["result"]
    assert result["row_id"] == str(row.id)
    assert len(result["fields"]) == 1
    assert result["fields"][0]["column_id"] == str(col.id)
    assert result["fields"][0]["language"] == "es"

    # Viewer cannot POST translate (write guard -> 403)
    viewer_client = _auth_client(viewer_a, ws_a)
    denied = viewer_client.post(
        url,
        {"row_id": str(row.id), "column_ids": [str(col.id)], "target": "en"},
        format="json",
    )
    assert denied.status_code == status.HTTP_403_FORBIDDEN

    # Owner POST translates, caches, and does not mutate source cell
    with (
        patch(
            "model_hub.services.dataset_collab_translate.model_for",
            return_value="gpt-4o-mini",
        ),
        patch(
            "model_hub.services.dataset_collab_translate.run_translation",
            return_value=(
                {str(col.id): "Hello, where is my order please thanks"},
                0.0002,
            ),
        ) as invoke_mock,
    ):
        first = client_a.post(
            url,
            {"row_id": str(row.id), "column_ids": [str(col.id)], "target": "en"},
            format="json",
        )
        assert first.status_code == status.HTTP_200_OK, first.content
        first_res = first.json()["result"]
        assert first_res["target"] == "en"
        assert first_res["translations"][0]["cached"] is False
        assert first_res["translations"][0]["text"].startswith("Hello")
        assert invoke_mock.call_count == 1
        assert DatasetTranslation.objects.filter(dataset=dataset).count() == 1

        # Second call hits cache without invoking LLM
        second = client_a.post(
            url,
            {"row_id": str(row.id), "column_ids": [str(col.id)], "target": "en"},
            format="json",
        )
        assert second.status_code == status.HTTP_200_OK, second.content
        assert second.json()["result"]["translations"][0]["cached"] is True
        assert invoke_mock.call_count == 1

    # Source cell was never mutated
    cell.refresh_from_db()
    assert cell.value == "Hola, donde esta mi pedido por favor gracias"


@pytest.mark.django_db
def test_dataset_corrections_propose_list_apply_dismiss_and_tenancy():
    org_a, ws_a, owner_a, viewer_a = _make_tenant("CorrectionA")
    org_b, ws_b, owner_b, _ = _make_tenant("CorrectionB")
    dataset, col, row, cell = _make_dataset(org_a, ws_a, owner_a)

    list_url = reverse("dataset-corrections", kwargs={"dataset_id": dataset.id})

    # Unauthenticated -> 401
    assert APIClient().get(list_url).status_code == status.HTTP_401_UNAUTHORIZED

    # Cross-org -> 404
    client_b = _auth_client(owner_b, ws_b)
    assert client_b.get(list_url).status_code == status.HTTP_404_NOT_FOUND

    # Viewer can propose a correction, but cannot decide it
    viewer_client = _auth_client(viewer_a, ws_a)
    proposed = viewer_client.post(
        list_url,
        {
            "row_id": str(row.id),
            "column_id": str(col.id),
            "value": "Where is my order?",
            "reason": "Normalize expected text to English",
        },
        format="json",
    )
    assert proposed.status_code == status.HTTP_201_CREATED, proposed.content
    correction = proposed.json()["result"]
    assert correction["status"] == "suggested"
    assert correction["before"] == cell.value
    assert correction["after"] == "Where is my order?"
    assert correction["stale"] is False

    # Viewer GET lists the correction with can_apply=False
    listed_viewer = viewer_client.get(list_url)
    assert listed_viewer.status_code == status.HTTP_200_OK
    assert listed_viewer.json()["result"]["can_apply"] is False
    assert listed_viewer.json()["result"]["total"] == 1

    detail_url = reverse(
        "dataset-correction",
        kwargs={"dataset_id": dataset.id, "correction_id": correction["id"]},
    )

    # Non-owner cannot apply -> 403
    denied = viewer_client.patch(detail_url, {"status": "applied"}, format="json")
    assert denied.status_code == status.HTTP_403_FORBIDDEN

    # Owner applies -> cell updated + DatasetVersion created
    owner_client = _auth_client(owner_a, ws_a)
    applied = owner_client.patch(detail_url, {"status": "applied"}, format="json")
    assert applied.status_code == status.HTTP_200_OK, applied.content
    applied_res = applied.json()["result"]
    assert applied_res["status"] == "applied"
    assert applied_res["in_dataset"] is True
    assert applied_res["applied_version"] == 1

    cell.refresh_from_db()
    assert cell.value == "Where is my order?"
    assert DatasetVersion.objects.filter(dataset=dataset, deleted=False).count() == 1

    # Flipping already-applied correction to dismissed -> 409
    flip = owner_client.patch(detail_url, {"status": "dismissed"}, format="json")
    assert flip.status_code == status.HTTP_409_CONFLICT

    # Proposing a second correction and dismissing it
    second = owner_client.post(
        list_url,
        {
            "row_id": str(row.id),
            "column_id": str(col.id),
            "value": "Alternative phrasing",
            "reason": "Try another wording",
        },
        format="json",
    )
    assert second.status_code == status.HTTP_201_CREATED
    second_url = reverse(
        "dataset-correction",
        kwargs={
            "dataset_id": dataset.id,
            "correction_id": second.json()["result"]["id"],
        },
    )
    dismissed = owner_client.patch(second_url, {"status": "dismissed"}, format="json")
    assert dismissed.status_code == status.HTTP_200_OK
    assert dismissed.json()["result"]["status"] == "dismissed"
