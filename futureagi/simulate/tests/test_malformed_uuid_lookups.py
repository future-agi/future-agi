"""Regression tests for non-UUID path IDs on agent-fix and harness-job lookups."""

from __future__ import annotations

from datetime import timedelta
from unittest.mock import patch
from uuid import uuid4

import pytest
from django.test import override_settings
from django.utils import timezone

from simulate.models import AgentDefinition, AgentFixRun, AgentVersion
from simulate.services.hosted_harness import create_hosted_job, hash_secret
from simulate.tests.test_harness_provider import _v1_payload

pytestmark = pytest.mark.django_db

MALFORMED_UUID = "not-a-uuid"
MALFORMED_36_CHAR_UUID = "-" * 36


@pytest.fixture(autouse=True)
def entitled():
    with (
        patch("simulate.views.agent_fix.check_ee_feature"),
        patch("simulate.views.agent_fix_issue.check_ee_feature"),
    ):
        yield


def _create_fix_run(user, workspace, *, token: str | None = None) -> AgentFixRun:
    definition = AgentDefinition.objects.create(
        agent_name="Support agent",
        agent_type=AgentDefinition.AgentTypeChoices.VOICE,
        contact_number="+12345678901",
        inbound=True,
        description="support",
        provider="vapi",
        organization=user.organization,
        workspace=workspace,
        languages=["en"],
    )
    version = AgentVersion.no_workspace_objects.create(
        agent_definition=definition,
        organization=user.organization,
        workspace=workspace,
        description="v1",
        commit_message="v1",
        status=AgentVersion.StatusChoices.ACTIVE,
    )
    env_job, _ = create_hosted_job(
        user.organization,
        _v1_payload(),
        idempotency_key=f"malformed-uuid-env-{uuid4()}",
        workspace=workspace,
    )
    return AgentFixRun.no_workspace_objects.create(
        organization=user.organization,
        workspace=workspace,
        environment=env_job,
        base_agent_version=version,
        request={},
        token_hash=hash_secret(token) if token is not None else "",
        token_expires_at=(
            timezone.now() + timedelta(hours=1) if token is not None else None
        ),
    )


@override_settings(AGENT_FIX_OUTSIDE_ATTEMPTS_ENABLED=True)
@pytest.mark.parametrize(
    ("method", "path", "payload"),
    [
        ("get", f"/simulate/api/agent-fix-runs/{MALFORMED_UUID}/", None),
        ("get", f"/simulate/api/agent-fix-runs/{MALFORMED_UUID}/verdict/", None),
        ("post", f"/simulate/api/agent-fix-runs/{MALFORMED_UUID}/retry/", {}),
        ("post", f"/simulate/api/agent-fix-runs/{MALFORMED_UUID}/stop/", {}),
        ("post", f"/simulate/api/agent-fix-runs/{MALFORMED_UUID}/notify/", {}),
        (
            "post",
            f"/simulate/api/agent-fix-runs/{MALFORMED_UUID}/continue/",
            {"extra_minutes": 5},
        ),
        ("post", f"/simulate/api/agent-fix-runs/{MALFORMED_UUID}/recheck/", {}),
        (
            "post",
            f"/simulate/api/agent-fix-runs/{MALFORMED_UUID}/disposition/",
            {"closed_as": "dismissed"},
        ),
        ("get", f"/simulate/api/agent-fix-runs/{MALFORMED_UUID}/logs/", None),
    ],
)
def test_agent_fix_run_malformed_id_returns_404(auth_client, method, path, payload):
    call = getattr(auth_client, method)
    response = call(path, payload, format="json") if payload is not None else call(path)

    assert response.status_code == 404
    assert response.json()["error"] == "not_found"


@pytest.mark.parametrize(
    ("method", "suffix", "payload"),
    [
        ("get", "patch", None),
        ("post", "make-default", {}),
        ("post", "pull-request", {}),
    ],
)
def test_agent_fix_candidate_malformed_id_returns_404(
    auth_client, user, workspace, method, suffix, payload
):
    fix_run = _create_fix_run(user, workspace)
    path = (
        f"/simulate/api/agent-fix-runs/{fix_run.id}"
        f"/candidates/{MALFORMED_36_CHAR_UUID}/{suffix}/"
    )
    call = getattr(auth_client, method)
    response = call(path, payload, format="json") if payload is not None else call(path)

    assert response.status_code == 404
    assert response.json()["error"] == "not_found"


def test_agent_fix_engine_check_run_malformed_id_returns_404(
    api_client, user, workspace
):
    token = "engine-malformed-uuid-token"
    fix_run = _create_fix_run(user, workspace, token=token)

    response = api_client.get(
        f"/simulate/api/agent-fix-engine/{fix_run.id}"
        f"/check-runs/{MALFORMED_36_CHAR_UUID}/",
        HTTP_AUTHORIZATION=f"Bearer {token}",
    )

    assert response.status_code == 404
    assert response.json()["error"] == "not_found"


def test_agent_fix_engine_unauthenticated_malformed_id_returns_401(api_client):
    response = api_client.get(f"/simulate/api/agent-fix-engine/{MALFORMED_UUID}/brief/")

    assert response.status_code == 401


@pytest.mark.parametrize(
    ("method", "path", "payload"),
    [
        ("get", f"/simulate/api/agent-fix-issues/{MALFORMED_UUID}/", None),
        ("post", f"/simulate/api/agent-fix-issues/{MALFORMED_UUID}/stop/", {}),
        (
            "post",
            f"/simulate/api/agent-fix-issues/{MALFORMED_UUID}/run/",
            {
                "case_ids": [str(uuid4())],
                "surfaces": ["prompt"],
                "budget_credits": 100,
            },
        ),
    ],
)
def test_agent_fix_issue_malformed_id_returns_404(auth_client, method, path, payload):
    call = getattr(auth_client, method)
    response = call(path, payload, format="json") if payload is not None else call(path)

    assert response.status_code == 404
    assert response.json()["error"] == "not_found"


@override_settings(HARNESS_PROVIDER="hosted")
@pytest.mark.parametrize(
    ("method", "path", "payload"),
    [
        ("get", f"/simulate/api/harness-jobs/{MALFORMED_UUID}/", None),
        ("get", f"/simulate/api/harness-jobs/{MALFORMED_UUID}/scenarios/", None),
        (
            "get",
            f"/simulate/api/harness-jobs/{MALFORMED_UUID}/scenarios/coverage/",
            None,
        ),
        ("get", f"/simulate/api/harness-jobs/{MALFORMED_UUID}/logs/", None),
        (
            "post",
            f"/simulate/api/harness-jobs/{MALFORMED_UUID}/extend/",
            {"count": 1},
        ),
    ],
)
def test_harness_job_malformed_id_returns_404(auth_client, method, path, payload):
    call = getattr(auth_client, method)
    response = call(path, payload, format="json") if payload is not None else call(path)

    assert response.status_code == 404
