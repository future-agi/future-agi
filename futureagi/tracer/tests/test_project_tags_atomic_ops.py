"""Unit and DB-backed API tests for atomic add/remove project tag updates."""

from __future__ import annotations

import json
import uuid

import pytest
from django.db import connection
from rest_framework.test import APIClient

from accounts.models.user import OrgApiKey
from tfc.middleware.workspace_context import clear_workspace_context
from tracer.models.project import Project
from tracer.utils.project_tags import EXISTING_TAGS_NOT_LIST, apply_project_tag_ops


@pytest.fixture
def tag_endpoint(organization, workspace, user, settings):
    assert connection.vendor == "postgresql"
    settings.DEBUG = False
    settings.DEBUG_PROPAGATE_EXCEPTIONS = False
    project = Project.objects.create(
        name="Atomic tags project",
        organization=organization,
        workspace=workspace,
        model_type="GenerativeLLM",
        trace_type="observe",
        tags=["alpha", "beta"],
    )
    key = OrgApiKey.objects.create(
        name="Atomic tags key",
        organization=organization,
        workspace=workspace,
        user=user,
        type="user",
        enabled=True,
        api_key=uuid.uuid4().hex,
        secret_key=uuid.uuid4().hex,
    )
    client = APIClient(raise_request_exception=False)
    client.credentials(
        HTTP_X_API_KEY=key.api_key,
        HTTP_X_SECRET_KEY=key.secret_key,
        HTTP_X_WORKSPACE_ID=str(workspace.id),
    )
    clear_workspace_context()
    return client, project, f"/tracer/project/{project.id}/tags/"


def test_apply_project_tag_ops_preserves_order_removes_and_deduplicates() -> None:
    result = apply_project_tag_ops(
        ["alpha", "beta", "gamma"],
        add=["beta", "delta", "delta"],
        remove=["alpha"],
    )
    assert result == ["beta", "gamma", "delta"]


def test_apply_project_tag_ops_distinguishes_booleans_from_numbers() -> None:
    result = apply_project_tag_ops(
        [1, True, 0, False, {"a": 1}, {"a": True}, [1], [True]],
        add=[1, 0, {"a": 1}, [1]],
        remove=[True, {"a": True}, [True]],
    )
    assert result == [1, 0, False, {"a": 1}, [1]]
    assert apply_project_tag_ops(
        [1, 0, {"a": 1}, [1]],
        add=[True, False, {"a": True}, [True]],
    ) == [1, 0, {"a": 1}, [1], True, False, {"a": True}, [True]]


def test_apply_project_tag_ops_rejects_non_list_existing_tags() -> None:
    with pytest.raises(ValueError, match=EXISTING_TAGS_NOT_LIST):
        apply_project_tag_ops({"env": "prod"}, add=["x"])


@pytest.mark.django_db
@pytest.mark.integration
@pytest.mark.api
def test_patch_tags_add_and_remove_persist_atomically(tag_endpoint) -> None:
    client, project, tags_url = tag_endpoint

    add_resp = client.patch(
        tags_url,
        data=json.dumps({"add": ["beta", "gamma", "gamma"]}),
        content_type="application/json",
    )
    assert add_resp.status_code == 200, add_resp.content[:300]
    assert add_resp.json()["result"]["tags"] == ["alpha", "beta", "gamma"]
    project.refresh_from_db()
    assert project.tags == ["alpha", "beta", "gamma"]

    remove_resp = client.patch(
        tags_url,
        data=json.dumps({"remove": ["alpha"], "add": ["delta"]}),
        content_type="application/json",
    )
    assert remove_resp.status_code == 200, remove_resp.content[:300]
    assert remove_resp.json()["result"]["tags"] == ["beta", "gamma", "delta"]
    project.refresh_from_db()
    assert project.tags == ["beta", "gamma", "delta"]


@pytest.mark.django_db
@pytest.mark.integration
@pytest.mark.api
def test_patch_tags_rejects_mixed_tags_and_ops_payload(tag_endpoint) -> None:
    client, project, tags_url = tag_endpoint

    resp = client.patch(
        tags_url,
        data=json.dumps({"tags": ["full"], "add": ["extra"]}),
        content_type="application/json",
    )
    assert resp.status_code == 400
    project.refresh_from_db()
    assert project.tags == ["alpha", "beta"]


@pytest.mark.django_db
@pytest.mark.integration
@pytest.mark.api
def test_patch_tags_add_rejects_non_list_stored_tags_without_overwriting(
    tag_endpoint,
) -> None:
    client, project, tags_url = tag_endpoint
    Project.no_workspace_objects.filter(pk=project.pk).update(tags={"env": "prod"})

    resp = client.patch(
        tags_url,
        data=json.dumps({"add": ["x"]}),
        content_type="application/json",
    )
    assert resp.status_code == 400
    body = resp.json()
    assert EXISTING_TAGS_NOT_LIST in body["message"]
    assert EXISTING_TAGS_NOT_LIST in body["detail"]
    project.refresh_from_db()
    assert project.tags == {"env": "prod"}
