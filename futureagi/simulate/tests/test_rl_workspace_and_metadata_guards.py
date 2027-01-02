"""Workspace scoping, published release immutability, and website job metadata/DNS guards."""

from __future__ import annotations

import hashlib
import socket
from unittest.mock import patch

import pytest
from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction
from rest_framework import serializers as drf_serializers

from accounts.models.user import OrgApiKey
from accounts.models.workspace import Workspace, WorkspaceMembership
from simulate.models import (
    EvidenceImport,
    HarnessEnvironmentRelease,
    HarnessSuiteRelease,
    HostedHarnessJob,
    RlEvaluation,
    RlSession,
    RlTrainingRun,
)
from simulate.models.harness_release import ReleaseVisibility
from simulate.serializers.harness_job import HarnessJobCreateSerializer
from simulate.services import (
    evidence_import,
    harness_releases,
    rl_test_trials,
    url_gym,
)
from simulate.services.hosted_harness import HostedHarnessError
from simulate.tests.hosted_job_payloads import hosted_job_payload
from simulate.tests.test_harness_catalogue import _system_release_context
from simulate.tests.test_harness_scenario_amend import SUITE, _job
from simulate.tests.test_rl_front_door import (
    BASE,
    STREAM,
    _Client,
    _content,
    _events,
)
from simulate.tests.test_rl_front_door import provider as _front_door_provider
from simulate.tests.test_rl_ready_releases import READY
from simulate.tests.test_rl_ready_releases import ready as _ready_fixture
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles

provider = _front_door_provider
ready = _ready_fixture

pytestmark = pytest.mark.django_db

_PUBLIC_IP_ADDRINFO = [
    (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 0))
]


def _second_workspace(organization, user, name: str = "Workspace Two") -> Workspace:
    ws = Workspace.objects.create(
        organization=organization,
        name=name,
        created_by=user,
    )
    WorkspaceMembership.no_workspace_objects.create(
        user=user,
        workspace=ws,
        role=OrganizationRoles.WORKSPACE_ADMIN,
        level=Level.WORKSPACE_ADMIN,
        is_active=True,
    )
    return ws


def _org_wide_client(user, organization) -> tuple[_Client, OrgApiKey]:
    key = OrgApiKey.no_workspace_objects.create(
        organization=organization,
        workspace=None,
        user=user,
        type="user",
        enabled=True,
    )
    OrgApiKey.no_workspace_objects.filter(id=key.id).update(workspace=None)
    key.refresh_from_db()
    client = _Client()
    client.credentials(HTTP_X_API_KEY=f"{key.api_key}:{key.secret_key}")
    return client, key


def _bound_client(user, workspace) -> tuple[_Client, OrgApiKey]:
    key = OrgApiKey.no_workspace_objects.create(
        organization=workspace.organization,
        workspace=workspace,
        user=user,
        type="user",
        enabled=True,
    )
    client = _Client()
    client.credentials(HTTP_X_API_KEY=f"{key.api_key}:{key.secret_key}")
    return client, key


# ---------------------------------------------------------------------------
# X-Workspace-Id respected when org-wide key opens ready RL session
# ---------------------------------------------------------------------------


def test_org_wide_key_with_workspace_header_opens_and_reads_ready_session(
    settings, user, workspace, ready, provider
):
    settings.HARNESS_VERSIONING_ENABLED = True
    ws2 = _second_workspace(workspace.organization, user)
    client, _ = _org_wide_client(user, workspace.organization)

    opened = client.post(
        f"{BASE}/create_session",
        {},
        format="json",
        HTTP_X_DEPLOYMENT=READY,
        HTTP_X_WORKSPACE_ID=str(ws2.id),
        HTTP_X_FI_TRAINING_RUN="ws2-run",
        **STREAM,
    )
    assert opened.status_code == 200, _content(opened)
    sid = dict(_events(_content(opened)))["task_id"]

    session = RlSession.no_workspace_objects.get(id=sid)
    assert session.workspace_id == ws2.id

    run = RlTrainingRun.no_workspace_objects.get(name="ws2-run")
    assert run.workspace_id == ws2.id

    # Follow-up read in the same workspace succeeds; another workspace returns 404.
    read_same = client.get(
        f"{BASE}/sessions/{sid}",
        HTTP_X_WORKSPACE_ID=str(ws2.id),
    )
    assert read_same.status_code == 200, read_same.content

    read_other = client.get(
        f"{BASE}/sessions/{sid}",
        HTTP_X_WORKSPACE_ID=str(workspace.id),
    )
    assert read_other.status_code == 404, read_other.content

    finished = client.post(
        f"{BASE}/training_runs/finish",
        {"training_run": "ws2-run", "env_name": READY},
        format="json",
        HTTP_X_WORKSPACE_ID=str(ws2.id),
    )
    assert finished.status_code == 200, finished.content


def test_workspace_bound_key_keeps_its_own_workspace_for_ready_session(
    settings, user, workspace, ready, provider
):
    settings.HARNESS_VERSIONING_ENABLED = True
    client, _ = _bound_client(user, workspace)

    opened = client.post(
        f"{BASE}/create_session",
        {},
        format="json",
        HTTP_X_DEPLOYMENT=READY,
        **STREAM,
    )
    assert opened.status_code == 200, _content(opened)
    sid = dict(_events(_content(opened)))["task_id"]

    session = RlSession.no_workspace_objects.get(id=sid)
    assert session.workspace_id == workspace.id


# ---------------------------------------------------------------------------
# Re-sealing a published environment release keeps its workspace
# ---------------------------------------------------------------------------


def test_published_release_keeps_workspace_on_reseal_and_direct_save(
    organization, user, workspace
):
    ws2 = _second_workspace(organization, user)
    env_digest = "sha256:" + hashlib.sha256(b"pub-env").hexdigest()
    suite_digest = "sha256:" + hashlib.sha256(b"pub-suite").hexdigest()
    with _system_release_context(organization):
        env_rel = HarnessEnvironmentRelease.no_workspace_objects.create(
            organization=organization,
            workspace=workspace,
            digest=env_digest,
            name="pub-env",
            object_key="harness-releases/test/pub-env.tar.gz",
            manifest={"name": "pub-env", "digest": env_digest},
            tools=[],
            policy={"rules": []},
        )
        suite_rel = HarnessSuiteRelease.no_workspace_objects.create(
            organization=organization,
            workspace=workspace,
            environment=env_rel,
            digest=suite_digest,
            name="pub-suite",
            object_key="harness-releases/test/pub-suite.tar.gz",
            manifest={"name": "pub-suite", "digest": suite_digest},
        )
    env_rel.visibility = ReleaseVisibility.ORGANIZATION
    env_rel.save(update_fields=["visibility", "updated_at"])

    # Direct save clearing workspace on a published release is refused.
    env_rel.workspace = None
    with pytest.raises(ValidationError):
        env_rel.save(update_fields=["workspace", "updated_at"])

    env_rel.refresh_from_db()
    assert env_rel.workspace_id == workspace.id

    # Re-sealing the same digest from another workspace preserves the published workspace
    # and keeps its base suite visible in the second workspace.
    after = harness_releases._shared_with(env_rel, ws2)
    after.refresh_from_db()
    assert after.workspace_id == workspace.id
    assert harness_releases.visible_suite(organization, suite_rel.id, ws2) == suite_rel


# ---------------------------------------------------------------------------
# Environments without a workspace follow default workspace setting
# ---------------------------------------------------------------------------


def test_workspace_less_environment_follows_default_workspace_production_setting(
    user, workspace
):
    workspace.is_default = True
    workspace.allow_production_scenarios = False
    workspace.save(update_fields=["is_default", "allow_production_scenarios"])

    env = _job(user, workspace, SUITE)
    HostedHarnessJob.no_workspace_objects.filter(id=env.id).update(workspace=None)
    env.refresh_from_db()
    assert env.workspace is None

    assert evidence_import.effective_production_scenarios_allowed(env) is False
    with pytest.raises(HostedHarnessError) as exc_info:
        evidence_import.require_production_scenarios_allowed(
            env, source_kind=EvidenceImport.SourceKind.SESSION
        )
    assert exc_info.value.status_code == 403
    assert exc_info.value.code == "production_scenarios_disabled"

    workspace.allow_production_scenarios = True
    workspace.save(update_fields=["allow_production_scenarios"])
    assert evidence_import.effective_production_scenarios_allowed(env) is True
    evidence_import.require_production_scenarios_allowed(
        env, source_kind=EvidenceImport.SourceKind.SESSION
    )


# ---------------------------------------------------------------------------
# RlEvaluation idempotency key is unique per workspace
# ---------------------------------------------------------------------------


def test_rl_evaluation_idempotency_key_is_scoped_per_workspace(
    settings, user, workspace, ready, monkeypatch
):
    settings.HARNESS_VERSIONING_ENABLED = True
    settings.RL_TEST_EVALUATION_AUTHORED_POLICY_ONLY = True
    monkeypatch.setattr(rl_test_trials, "_kick", lambda _eval_id: None)
    monkeypatch.setattr(rl_test_trials, "_dispatch", lambda _t, _c: None)
    monkeypatch.setattr(
        "tfc.utils.ssrf_guard.socket.getaddrinfo",
        lambda *_a, **_kw: _PUBLIC_IP_ADDRINFO,
    )

    ws2 = _second_workspace(workspace.organization, user)
    client, _ = _org_wide_client(user, workspace.organization)

    body_ws1 = {
        "env_name": READY,
        "mode": "policy_only",
        "checkpoint_id": "ckpt-ws1",
        "trials": 1,
        "policy": {
            "base_url": "https://checkpoint.example.com/v1",
            "api_key": "sk-test-1",
            "model": "model-a",
        },
    }
    body_ws2 = {
        **body_ws1,
        "checkpoint_id": "ckpt-ws2",
    }

    r1 = client.post(
        f"{BASE}/evaluations",
        body_ws1,
        format="json",
        HTTP_X_WORKSPACE_ID=str(workspace.id),
        HTTP_IDEMPOTENCY_KEY="shared-key-1",
    )
    assert r1.status_code == 202, r1.content

    # Same idempotency key in a second workspace is accepted (not 409).
    r2 = client.post(
        f"{BASE}/evaluations",
        body_ws2,
        format="json",
        HTTP_X_WORKSPACE_ID=str(ws2.id),
        HTTP_IDEMPOTENCY_KEY="shared-key-1",
    )
    assert r2.status_code == 202, r2.content
    assert r1.json()["evaluation_id"] != r2.json()["evaluation_id"]

    # Same idempotency key in workspace 1 with the same payload replays (200).
    replay = client.post(
        f"{BASE}/evaluations",
        body_ws1,
        format="json",
        HTTP_X_WORKSPACE_ID=str(workspace.id),
        HTTP_IDEMPOTENCY_KEY="shared-key-1",
    )
    assert replay.status_code == 200, replay.content
    assert replay.json()["evaluation_id"] == r1.json()["evaluation_id"]

    # Same idempotency key in workspace 1 with a different payload still returns 409.
    conflict = client.post(
        f"{BASE}/evaluations",
        {**body_ws1, "checkpoint_id": "ckpt-different"},
        format="json",
        HTTP_X_WORKSPACE_ID=str(workspace.id),
        HTTP_IDEMPOTENCY_KEY="shared-key-1",
    )
    assert conflict.status_code == 409, conflict.content
    assert conflict.json()["error"] == "idempotency_key_reused"

    # Two workspace-less rows with the same (organization, idempotency_key) still collide.
    RlEvaluation.no_workspace_objects.create(
        organization=workspace.organization,
        workspace=None,
        mode=RlEvaluation.Mode.POLICY_ONLY,
        checkpoint_id="ckpt-null-1",
        env_name=READY,
        target_key=f"release:{ready.id}",
        policy_base_url="https://checkpoint.example.com/v1",
        trials=1,
        test_tasks=1,
        total=1,
        idempotency_key="null-ws-key",
        request_digest="a" * 64,
    )
    with pytest.raises(IntegrityError):
        with transaction.atomic():
            RlEvaluation.no_workspace_objects.create(
                organization=workspace.organization,
                workspace=None,
                mode=RlEvaluation.Mode.POLICY_ONLY,
                checkpoint_id="ckpt-null-2",
                env_name=READY,
                target_key=f"release:{ready.id}",
                policy_base_url="https://checkpoint.example.com/v1",
                trials=1,
                test_tasks=1,
                total=1,
                idempotency_key="null-ws-key",
                request_digest="b" * 64,
            )


# ---------------------------------------------------------------------------
# metadata.url_gym is reserved on job creation
# ---------------------------------------------------------------------------


def test_harness_job_create_rejects_caller_supplied_url_gym_metadata():
    payload = hosted_job_payload()
    payload["metadata"] = {
        "url_gym": {
            "track": "replay",
            "target_url": "https://example.com/",
        }
    }
    serializer = HarnessJobCreateSerializer(data=payload)
    assert not serializer.is_valid()
    assert "metadata" in serializer.errors


# ---------------------------------------------------------------------------
# Website validation resolves each host once with a shared deadline
# ---------------------------------------------------------------------------


def test_website_validation_resolves_each_host_once_with_deadline():
    website = {
        "url": "https://docs.example.com/",
        "authorization_attested": True,
        "extra_origins": [
            "https://api.example.com",
            "cdn.example.com",
        ],
    }
    seen_deadlines: list[float | None] = []
    real_assert_public = url_gym.assert_url_host_public

    def spy_assert_public(target_url: str, *, deadline: float | None = None) -> None:
        seen_deadlines.append(deadline)
        return real_assert_public(target_url, deadline=deadline)

    with (
        patch(
            "tfc.utils.ssrf_guard.socket.getaddrinfo",
            return_value=_PUBLIC_IP_ADDRINFO,
        ) as mock_dns,
        patch(
            "simulate.services.url_gym.assert_url_host_public",
            side_effect=spy_assert_public,
        ),
    ):
        url_gym.validate_website_source(website)

    # One DNS lookup per host (3 hosts total, not 6).
    assert mock_dns.call_count == 3
    # Every lookup receives a shared finite monotonic deadline.
    assert len(seen_deadlines) == 3
    assert all(isinstance(d, float) for d in seen_deadlines)
    assert len(set(seen_deadlines)) == 1


def test_website_validation_handles_dns_timeout_and_internal_names():
    website = {
        "url": "https://docs.example.com/",
        "authorization_attested": True,
    }
    with (
        patch(
            "simulate.services.url_gym.assert_url_host_public",
            side_effect=TimeoutError("URL fetch deadline exceeded."),
        ),
        pytest.raises(drf_serializers.ValidationError) as exc_info,
    ):
        url_gym.validate_website_source(website)
    assert "url" in exc_info.value.detail

    internal_website = {
        "url": "https://service.internal/",
        "authorization_attested": True,
    }
    with pytest.raises(drf_serializers.ValidationError) as exc_info:
        url_gym.validate_website_source(internal_website)
    assert "url" in exc_info.value.detail
