"""Tests for execution-scoped hosted runner submission tokens."""

from __future__ import annotations

import uuid
from types import SimpleNamespace

import pytest
from django.http import Http404
from django.test import override_settings
from rest_framework.exceptions import AuthenticationFailed
from rest_framework.test import APIRequestFactory

from accounts.models import Organization
from accounts.models.workspace import Workspace
from simulate.authentication import (
    EXECUTION_SUBMIT_TOKEN_PREFIX,
    ExecutionSubmitTokenAuthentication,
    ExecutionSubmitUser,
    InternalServiceAuthentication,
    mint_execution_submit_token,
    verify_execution_submit_token,
)
from simulate.models import CallExecution, RunTest, Scenarios, TestExecution
from simulate.temporal.activities.hosted_runner import _child_environment
from simulate.views.alk_simulate_ingestion import ALKSimulateIngestionViewSet


def test_mint_and_verify_execution_submit_token_roundtrip_and_refusals():
    exec_id = uuid.uuid4()
    org_id = uuid.uuid4()
    secret = "test-signing-secret-value"

    token = mint_execution_submit_token(
        exec_id, org_id, secret=secret, ttl_seconds=60, now=1000.0
    )
    assert token.startswith(EXECUTION_SUBMIT_TOKEN_PREFIX)
    assert secret not in token
    assert verify_execution_submit_token(token, secret=secret, now=1030.0) == (
        exec_id,
        org_id,
    )
    assert verify_execution_submit_token(token, secret=secret, now=1061.0) is None
    assert (
        verify_execution_submit_token(token, secret="other-secret", now=1030.0) is None
    )
    # Flip a non-trailing signature character so the decoded 32-byte digest always
    # changes (the final base64url char of a 32-byte digest has 2 unused low bits).
    tampered = token[:-2] + ("A" if token[-2] != "A" else "B") + token[-1]
    assert verify_execution_submit_token(tampered, secret=secret, now=1030.0) is None


def test_child_environment_mints_scoped_submit_token_instead_of_shared_secret(
    monkeypatch,
):
    exec_id = str(uuid.uuid4())
    org_id = str(uuid.uuid4())
    raw_secret = "shared-worker-internal-secret"
    monkeypatch.setenv("INTERNAL_API_SECRET", raw_secret)

    job = {
        "sink": {
            "api_url": "http://backend:8000",
            "test_execution_id": exec_id,
            "secret_refs": {
                "internal_api_secret": {
                    "manager": "env",
                    "purpose": "internal_api_secret",
                    "key": "INTERNAL_API_SECRET",
                }
            },
        },
        "metadata": {"organization_id": org_id},
    }

    child_env = _child_environment(job)
    submit_token = child_env.get("FI_INTERNAL_SUBMIT_SECRET", "")
    assert submit_token.startswith(EXECUTION_SUBMIT_TOKEN_PREFIX)
    assert submit_token != raw_secret
    assert "INTERNAL_API_SECRET" not in child_env
    assert verify_execution_submit_token(submit_token, secret=raw_secret) == (
        uuid.UUID(exec_id),
        uuid.UUID(org_id),
    )


def test_child_environment_omits_submit_secret_when_scope_ids_missing(monkeypatch):
    monkeypatch.setenv("INTERNAL_API_SECRET", "shared-worker-internal-secret")
    job = {
        "sink": {
            "api_url": "http://backend:8000",
            "secret_refs": {
                "internal_api_secret": {
                    "manager": "env",
                    "purpose": "internal_api_secret",
                    "key": "INTERNAL_API_SECRET",
                }
            },
        },
        "metadata": {},
    }

    child_env = _child_environment(job)
    assert "FI_INTERNAL_SUBMIT_SECRET" not in child_env


@override_settings(
    INTERNAL_API_SECRET="current-secret",
    INTERNAL_API_SECRET_PREVIOUS="previous-secret",
)
def test_execution_submit_token_auth_supports_rotation_and_rejects_invalid():
    factory = APIRequestFactory()
    auth = ExecutionSubmitTokenAuthentication()
    exec_id = uuid.uuid4()
    org_id = uuid.uuid4()

    prev_token = mint_execution_submit_token(exec_id, org_id, secret="previous-secret")
    req_prev = factory.post("/", HTTP_AUTHORIZATION=f"Bearer {prev_token}")
    user, cred = auth.authenticate(req_prev)
    assert isinstance(user, ExecutionSubmitUser)
    assert user.scoped_test_execution_id == exec_id
    assert user.scoped_organization_id == org_id
    assert cred is None

    req_bad = factory.post(
        "/", HTTP_AUTHORIZATION=f"Bearer {EXECUTION_SUBMIT_TOKEN_PREFIX}bad.sig"
    )
    with pytest.raises(AuthenticationFailed):
        auth.authenticate(req_bad)

    # Non-scoped bearer falls through to InternalServiceAuthentication.
    req_legacy = factory.post("/", HTTP_AUTHORIZATION="Bearer current-secret")
    assert auth.authenticate(req_legacy) is None
    legacy_user, _ = InternalServiceAuthentication().authenticate(req_legacy)
    assert legacy_user.is_internal_service is True


@pytest.mark.django_db
def test_ingestion_view_enforces_execution_and_organization_scope():
    org_a = Organization.objects.create(name="Scoped Token Org A")
    ws_a = Workspace.objects.create(name="Default", organization=org_a, is_default=True)
    rt_a = RunTest._base_manager.create(
        name="Run A", organization=org_a, workspace=ws_a
    )
    scenario_a = Scenarios._base_manager.create(
        name="Scoped Token Scenario A",
        source="test",
        organization=org_a,
        workspace=ws_a,
    )
    exec_a1 = TestExecution._base_manager.create(run_test=rt_a)
    exec_a2 = TestExecution._base_manager.create(run_test=rt_a)
    call_a1 = CallExecution._base_manager.create(
        test_execution=exec_a1, scenario=scenario_a
    )
    call_a2 = CallExecution._base_manager.create(
        test_execution=exec_a2, scenario=scenario_a
    )

    org_b = Organization.objects.create(name="Scoped Token Org B")
    ws_b = Workspace.objects.create(name="Default", organization=org_b, is_default=True)
    rt_b = RunTest._base_manager.create(
        name="Run B", organization=org_b, workspace=ws_b
    )
    exec_b1 = TestExecution._base_manager.create(run_test=rt_b)

    view = ALKSimulateIngestionViewSet()
    req = SimpleNamespace(
        user=ExecutionSubmitUser(exec_a1.id, org_a.id),
        organization=None,
        workspace=None,
    )

    resolved_exec, resolved_org = view._test_execution_or_404(exec_a1.id, req)
    assert resolved_exec.id == exec_a1.id
    assert resolved_org.id == org_a.id

    resolved_call, resolved_call_org = view._call_execution_or_404(call_a1.id, req)
    assert resolved_call.id == call_a1.id
    assert resolved_call_org.id == org_a.id

    with pytest.raises(Http404):
        view._test_execution_or_404(exec_a2.id, req)
    with pytest.raises(Http404):
        view._test_execution_or_404(exec_b1.id, req)
    with pytest.raises(Http404):
        view._call_execution_or_404(call_a2.id, req)
