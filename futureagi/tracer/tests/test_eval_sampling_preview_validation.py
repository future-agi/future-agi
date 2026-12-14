"""Regression tests for POST /tracer/eval-task/sampling_preview/ input validation and edge cases."""

import uuid
from datetime import timedelta

import pytest
from django.core.cache import cache
from django.utils import timezone
from rest_framework.test import APIClient

from accounts.models import Organization, User
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.workspace import Workspace
from tracer.models.project import Project

pytestmark = [pytest.mark.django_db, pytest.mark.integration]

PREVIEW_URL = "/tracer/eval-task/sampling_preview/"


@pytest.fixture
def sampling_client():
    org = Organization.objects.create(
        name=f"Sampling Validation Org {uuid.uuid4().hex[:6]}"
    )
    user = User.objects.create_user(
        email=f"sampling-val-{uuid.uuid4().hex[:6]}@example.com",
        password="testpassword123",
        name="Sampling Validation User",
        organization=org,
    )
    OrganizationMembership.no_workspace_objects.create(
        user=user, organization=org, is_active=True
    )
    ws = Workspace.objects.create(
        name="Default Workspace",
        organization=org,
        is_default=True,
        created_by=user,
    )
    project = Project.objects.create(
        name=f"Sampling Validation Proj {uuid.uuid4().hex[:6]}",
        organization=org,
        workspace=ws,
        model_type="GenerativeLLM",
        trace_type="observe",
    )
    client = APIClient()
    client.force_authenticate(user=user)
    client.credentials(HTTP_X_WORKSPACE_ID=str(ws.id))
    cache.clear()
    return client, project


def _base_policy():
    now = timezone.now()
    return {
        "version": 1,
        "sampling_unit": "trace",
        "mode": "closed",
        "window": {
            "start": (now - timedelta(hours=1)).isoformat(),
            "end": (now - timedelta(minutes=1)).isoformat(),
        },
        "default": {"target_n": 2},
    }


@pytest.mark.parametrize(
    "extra",
    [
        {},
        {"filters": None},
        {"filters": {}},
        {"filters": {"filters": []}},
        {"row_type": "spans", "filters": {}, "evals": []},
    ],
)
def test_sampling_preview_valid_edge_cases_return_200(sampling_client, extra):
    client, project = sampling_client
    cache.clear()
    response = client.post(
        PREVIEW_URL,
        {"project": str(project.id), "sampling_policy": _base_policy(), **extra},
        format="json",
    )
    assert response.status_code == 200, response.data
    assert response.data["status"] is True
    assert "strata" in response.data["result"]


@pytest.mark.parametrize(
    "filter_item",
    [
        {
            "column_id": "nonexistent_column_xyz",
            "filter_config": {
                "col_type": "NORMAL",
                "filter_type": "text",
                "filter_op": "equals",
                "filter_value": "abc",
            },
        },
        {
            "column_id": "not-a-uuid",
            "filter_config": {
                "col_type": "ANNOTATION",
                "filter_type": "text",
                "filter_op": "equals",
                "filter_value": "good",
            },
        },
        {
            "column_id": "not-a-uuid**thumbs_up",
            "filter_config": {
                "col_type": "ANNOTATION",
                "filter_type": "thumbs",
                "filter_op": "equals",
                "filter_value": True,
            },
        },
        {
            "column_id": "latency_ms",
            "filter_config": {
                "col_type": "NORMAL",
                "filter_type": "number",
                "filter_op": "greater_than",
                "filter_value": "not-a-number",
            },
        },
        {
            "column_id": "trace_session_id",
            "filter_config": {
                "col_type": "NORMAL",
                "filter_type": "text",
                "filter_op": "equals",
                "filter_value": "not-a-uuid",
            },
        },
    ],
)
def test_sampling_preview_invalid_filter_inputs_return_400_not_500(
    sampling_client, filter_item
):
    client, project = sampling_client
    cache.clear()
    response = client.post(
        PREVIEW_URL,
        {
            "project": str(project.id),
            "row_type": "spans",
            "sampling_policy": _base_policy(),
            "filters": {"filters": [filter_item]},
        },
        format="json",
    )
    assert response.status_code == 400, response.data


def test_sampling_preview_invalid_policy_returns_400(sampling_client):
    client, project = sampling_client
    cache.clear()
    policy = _base_policy()
    policy["sampling_unit"] = "invalid_unit"
    response = client.post(
        PREVIEW_URL,
        {"project": str(project.id), "sampling_policy": policy},
        format="json",
    )
    assert response.status_code == 400, response.data
