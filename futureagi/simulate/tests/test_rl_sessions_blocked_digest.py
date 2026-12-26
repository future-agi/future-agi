# ruff: noqa: F811 -- imported pytest fixtures
"""Tests for blocked-digest refusal when opening RL sessions."""

from __future__ import annotations

import pytest

from omega_hub.services import blocklist
from simulate.models import (
    HarnessEnvironmentRelease,
    HarnessSuiteRelease,
    RlSession,
)
from simulate.services import rl_sessions
from simulate.services.hosted_harness import HostedHarnessError
from simulate.tests.test_rl_front_door import (
    BASE,
    ENV,
    STREAM,
    _content,
    _events,
    _key,
    authored,
    provider,  # noqa: F401 - pytest fixture
    trainer_client,
    versioning_on,  # noqa: F401 - pytest fixture
)
from tfc.middleware.workspace_context import clear_workspace_context

pytestmark = [pytest.mark.django_db, pytest.mark.usefixtures("provider")]

BLOCKED_DIGEST_ERROR_CODE = "release_digest_blocked"
BLOCK_CATEGORY = "security issue"
UNRELATED_DIGEST = "sha256:" + "9" * 64
READY_ENV_NAME = "blocked_check_ready"
READY_SUITE_NAME = "ready_base"
READY_ENV_DIGEST = "sha256:" + "1" * 64
READY_SUITE_DIGEST = "sha256:" + "2" * 64


@pytest.fixture
def rl_client(user, workspace):
    return trainer_client(user, workspace, "user")


@pytest.fixture
def ready_suite():
    clear_workspace_context()
    environment_release = HarnessEnvironmentRelease.no_workspace_objects.create(
        organization=None,
        workspace=None,
        digest=READY_ENV_DIGEST,
        name=READY_ENV_NAME,
        object_key="releases/ready-env",
        manifest={},
    )
    suite_release = HarnessSuiteRelease.no_workspace_objects.create(
        organization=None,
        workspace=None,
        digest=READY_SUITE_DIGEST,
        name=READY_SUITE_NAME,
        environment=environment_release,
        object_key="releases/ready-suite",
        manifest={
            "scenarios": [
                {"key": f"scenario-{index:02d}", "use_case": "support"}
                for index in range(20)
            ]
        },
    )
    assert environment_release.organization_id is None
    assert suite_release.organization_id is None
    return suite_release


def _post_create_session(client, deployment: str = ENV):
    return client.post(
        f"{BASE}/create_session",
        HTTP_X_DEPLOYMENT=deployment,
        **STREAM,
    )


def _extract_session_id(response) -> str:
    events = dict(_events(_content(response)))
    return events["task_id"]


def test_blocked_environment_digest_refuses_locked_session(
    rl_client, lock, user, provider
):
    playable = rl_sessions.Playable.of(lock)
    blocklist.add_bare(
        user,
        digest=playable.environment_release.digest,
        category=BLOCK_CATEGORY,
        note="Environment release blocked for malware.",
    )

    response = _post_create_session(rl_client)

    assert response.status_code == 403
    payload = response.json()
    assert payload["error"] == BLOCKED_DIGEST_ERROR_CODE
    assert payload["retryable"] is False
    assert RlSession.no_workspace_objects.count() == 0
    assert provider.server is None


def test_blocked_suite_digest_refuses_locked_session(rl_client, lock, user, provider):
    playable = rl_sessions.Playable.of(lock)
    blocklist.add_bare(
        user,
        digest=playable.suite_release.digest,
        category=BLOCK_CATEGORY,
        note="Suite release blocked for malware.",
    )

    response = _post_create_session(rl_client)

    assert response.status_code == 403
    payload = response.json()
    assert payload["error"] == BLOCKED_DIGEST_ERROR_CODE
    assert payload["retryable"] is False
    assert RlSession.no_workspace_objects.count() == 0
    assert provider.server is None


@pytest.mark.parametrize("blocked_part", ["environment", "suite"])
def test_blocked_ready_release_refuses_http_and_direct_session_open(
    rl_client, ready_suite, user, workspace, blocked_part
):
    target_digest = (
        ready_suite.environment.digest
        if blocked_part == "environment"
        else ready_suite.digest
    )
    blocklist.add_bare(
        user,
        digest=target_digest,
        category=BLOCK_CATEGORY,
        note=f"Blocked ready {blocked_part} release.",
    )

    deployment = rl_sessions.ready_name(ready_suite)
    response = _post_create_session(rl_client, deployment=deployment)

    assert response.status_code == 403
    assert response.json()["error"] == BLOCKED_DIGEST_ERROR_CODE
    assert RlSession.no_workspace_objects.count() == 0

    api_key = _key(workspace.organization, workspace, user)
    with pytest.raises(HostedHarnessError) as exc_info:
        rl_sessions.open_session_for(
            rl_sessions.Playable.of_release(ready_suite),
            organization=workspace.organization,
            api_key=api_key,
        )

    assert exc_info.value.code == BLOCKED_DIGEST_ERROR_CODE
    assert exc_info.value.status_code == 403
    assert exc_info.value.retryable is False
    assert RlSession.no_workspace_objects.count() == 0


@pytest.mark.parametrize("private_publish_enabled", [False, True])
def test_unblocked_release_opens_session_regardless_of_flag(
    rl_client, lock, user, settings, private_publish_enabled
):
    settings.ENV_HUB_PRIVATE_PUBLISH = private_publish_enabled
    blocklist.add_bare(
        user,
        digest=UNRELATED_DIGEST,
        category=BLOCK_CATEGORY,
        note="Unrelated blocked release.",
    )

    response = _post_create_session(rl_client)

    assert response.status_code == 200, _content(response)
    session_id = _extract_session_id(response)
    assert RlSession.no_workspace_objects.filter(id=session_id).exists()


@pytest.mark.parametrize("private_publish_enabled", [False, True])
def test_blocked_digest_refused_with_private_publish_flag_on_or_off(
    rl_client, lock, user, settings, private_publish_enabled
):
    settings.ENV_HUB_PRIVATE_PUBLISH = private_publish_enabled
    playable = rl_sessions.Playable.of(lock)
    blocklist.add_bare(
        user,
        digest=playable.environment_release.digest,
        category=BLOCK_CATEGORY,
        note="Must remain blocked even if publish flag is toggled off.",
    )

    response = _post_create_session(rl_client)

    assert response.status_code == 403
    assert response.json()["error"] == BLOCKED_DIGEST_ERROR_CODE
    assert RlSession.no_workspace_objects.count() == 0


def test_lifted_block_allows_session_to_open(rl_client, lock, user):
    playable = rl_sessions.Playable.of(lock)
    block_row = blocklist.add_bare(
        user,
        digest=playable.suite_release.digest,
        category=BLOCK_CATEGORY,
        note="Temporarily blocked.",
    )

    blocked_response = _post_create_session(rl_client)
    assert blocked_response.status_code == 403
    assert blocked_response.json()["error"] == BLOCKED_DIGEST_ERROR_CODE

    blocklist.lift(user, block_row.pk)

    allowed_response = _post_create_session(rl_client)
    assert allowed_response.status_code == 200, _content(allowed_response)
    session_id = _extract_session_id(allowed_response)
    assert RlSession.no_workspace_objects.filter(id=session_id).exists()


def test_authored_lock_without_sealed_releases_skips_blocklist(
    lock, user, workspace, monkeypatch
):
    built_lock = authored(lock, "authored-chat-env")
    seen_digests: list[str | None] = []

    def spy_is_blocked(digest=None, bundle_sha256=None):
        seen_digests.append(digest)
        return False

    monkeypatch.setattr(blocklist, "is_blocked", spy_is_blocked)
    api_key = _key(workspace.organization, workspace, user)

    session = rl_sessions.open_session_for(
        rl_sessions.Playable.of(built_lock),
        organization=workspace.organization,
        api_key=api_key,
    )

    assert session.id is not None
    assert seen_digests == []


def test_blocklist_check_delegates_to_omega_hub_and_short_circuits(
    lock, user, workspace, monkeypatch
):
    playable = rl_sessions.Playable.of(lock)
    env_digest = playable.environment_release.digest
    suite_digest = playable.suite_release.digest
    checked_digests: list[str | None] = []
    real_is_blocked = blocklist.is_blocked

    def spy_is_blocked(digest=None, bundle_sha256=None):
        checked_digests.append(digest)
        return real_is_blocked(digest=digest, bundle_sha256=bundle_sha256)

    monkeypatch.setattr(blocklist, "is_blocked", spy_is_blocked)
    api_key = _key(workspace.organization, workspace, user)

    session = rl_sessions.open_session_for(
        playable,
        organization=workspace.organization,
        api_key=api_key,
    )
    assert session.id is not None
    assert checked_digests == [env_digest, suite_digest]

    checked_digests.clear()
    blocklist.add_bare(
        user,
        digest=env_digest,
        category=BLOCK_CATEGORY,
        note="Short-circuit check on blocked environment digest.",
    )

    with pytest.raises(HostedHarnessError) as exc_info:
        rl_sessions.open_session_for(
            playable,
            organization=workspace.organization,
            api_key=api_key,
        )

    assert exc_info.value.code == BLOCKED_DIGEST_ERROR_CODE
    assert checked_digests == [env_digest]


def test_blocklist_lookup_failure_fails_closed(lock, user, workspace, monkeypatch):
    def failing_is_blocked(digest=None, bundle_sha256=None):
        raise RuntimeError("blocklist query failed")

    monkeypatch.setattr(blocklist, "is_blocked", failing_is_blocked)
    api_key = _key(workspace.organization, workspace, user)

    with pytest.raises(RuntimeError, match="blocklist query failed"):
        rl_sessions.open_session_for(
            rl_sessions.Playable.of(lock),
            organization=workspace.organization,
            api_key=api_key,
        )

    assert RlSession.no_workspace_objects.count() == 0
