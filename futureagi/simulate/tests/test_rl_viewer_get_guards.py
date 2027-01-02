"""Read-only workspace API keys cannot start or extend RL sessions on GET routes."""

from __future__ import annotations

from datetime import timedelta

import pytest
from django.core.cache import cache
from django.test import override_settings
from django.utils import timezone

from accounts.tests.test_rbac_regressions import _make_workspace_user
from simulate.models import RlSession
from simulate.services import rl_built
from simulate.tests.test_rl_front_door import (
    BASE,
    ENV,
    _open,
    authored,
    published_lock,
    trainer_client,
)
from simulate.tests.test_rl_front_door import provider as _front_door_provider
from simulate.tests.test_rl_ors_compat import _install_sandbox_tools
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles

provider = _front_door_provider

pytestmark = pytest.mark.django_db


@pytest.fixture(autouse=True)
def versioning_on(settings):
    settings.HARNESS_VERSIONING_ENABLED = True
    cache.clear()


@pytest.fixture
def viewer_trainer(workspace):
    viewer_user = _make_workspace_user(
        workspace.organization,
        workspace,
        org_role=OrganizationRoles.MEMBER_VIEW_ONLY,
        org_level=Level.VIEWER,
        ws_role=OrganizationRoles.WORKSPACE_VIEWER,
        ws_level=Level.WORKSPACE_VIEWER,
        prefix="rl-get-viewer",
    )
    return trainer_client(viewer_user, workspace)


@pytest.fixture
def member_trainer(user, workspace):
    return trainer_client(user, workspace)


def test_viewer_get_tools_cold_cache_returns_403_without_starting_sandbox(
    user, workspace, storage, monkeypatch, provider, viewer_trainer
):
    published_lock(user, workspace, storage, monkeypatch)
    _install_sandbox_tools(monkeypatch, env_name=ENV, include_speech=True)

    resp = viewer_trainer.get(f"{BASE}/{ENV}/tools")

    assert resp.status_code == 403, resp.content
    assert resp.json()["code"] == "viewer_read_only"
    assert len(provider.servers) == 0
    assert RlSession.no_workspace_objects.count() == 0


def test_viewer_get_tools_cached_returns_200(
    user, workspace, storage, monkeypatch, provider, member_trainer, viewer_trainer
):
    published_lock(user, workspace, storage, monkeypatch)
    _install_sandbox_tools(monkeypatch, env_name=ENV, include_speech=True)

    cold = member_trainer.get(f"{BASE}/{ENV}/tools")
    assert cold.status_code == 503, cold.content
    warmed = member_trainer.get(f"{BASE}/{ENV}/tools")
    assert warmed.status_code == 200, warmed.content
    servers_after_warm = len(provider.servers)

    viewer_ors = viewer_trainer.get(f"{BASE}/{ENV}/tools")
    viewer_openai = viewer_trainer.get(f"{BASE}/{ENV}/tools", {"format": "openai"})

    assert viewer_ors.status_code == 200, viewer_ors.content
    assert viewer_ors.json() == warmed.json()
    assert viewer_openai.status_code == 200, viewer_openai.content
    assert len(provider.servers) == servers_after_warm


def test_viewer_get_tools_built_lock_cached_returns_200(
    user, workspace, storage, viewer_trainer, monkeypatch
):
    lock = published_lock(user, workspace, storage, monkeypatch)
    authored(lock, "built-viewer-tools")
    monkeypatch.setattr(rl_built, "refusal", lambda _lock: None)
    monkeypatch.setattr(rl_built, "unserved", lambda _lock: {})
    monkeypatch.setattr(
        rl_built,
        "published_tools",
        lambda _lock: {
            "tools": [
                {
                    "name": "orders.get",
                    "description": "Look up an order",
                    "input_schema": {"type": "object", "properties": {}},
                }
            ],
            "speech_tool": None,
        },
    )

    resp = viewer_trainer.get(f"{BASE}/built-viewer-tools/tools")

    assert resp.status_code == 200, resp.content
    tool_names = [t["name"] for t in resp.json()["tools"]]
    assert "orders.get" in tool_names


def test_viewer_get_tools_with_session_id_refused_without_booting_or_extending(
    user, workspace, storage, monkeypatch, provider, member_trainer, viewer_trainer
):
    published_lock(user, workspace, storage, monkeypatch)
    _install_sandbox_tools(monkeypatch, env_name=ENV, include_speech=True)

    sid = _open(member_trainer)
    past = timezone.now() - timedelta(seconds=60)
    deadline = timezone.now() + timedelta(seconds=120)
    RlSession.no_workspace_objects.filter(id=sid).update(
        last_seen_at=past, expires_at=deadline
    )

    resp = viewer_trainer.get(f"{BASE}/{ENV}/tools", HTTP_X_SESSION_ID=sid)

    assert resp.status_code == 403, resp.content
    assert resp.json()["code"] == "viewer_read_only"
    assert len(provider.servers) == 0
    session = RlSession.no_workspace_objects.get(id=sid)
    assert session.state == RlSession.State.OPEN
    assert session.last_seen_at == past
    assert session.expires_at == deadline


@pytest.mark.parametrize(
    "path",
    [
        f"{BASE}/{ENV}/splits",
        f"{BASE}/{ENV}/num_tasks",
        f"{BASE}/{ENV}/task_groups",
        f"{BASE}/{ENV}/prompt",
        f"{BASE}/{ENV}/task_tools",
    ],
)
def test_viewer_get_with_session_id_refused_without_extending(
    user,
    workspace,
    storage,
    monkeypatch,
    provider,
    member_trainer,
    viewer_trainer,
    path,
):
    published_lock(user, workspace, storage, monkeypatch)
    sid = _open(member_trainer)
    past = timezone.now() - timedelta(seconds=60)
    deadline = timezone.now() + timedelta(seconds=120)
    RlSession.no_workspace_objects.filter(id=sid).update(
        last_seen_at=past, expires_at=deadline
    )

    resp = viewer_trainer.get(path, HTTP_X_SESSION_ID=sid)

    assert resp.status_code == 403, resp.content
    assert resp.json()["code"] == "viewer_read_only"
    session = RlSession.no_workspace_objects.get(id=sid)
    assert session.last_seen_at == past
    assert session.expires_at == deadline


def test_viewer_stateless_reads_still_succeed(
    user, workspace, storage, monkeypatch, viewer_trainer
):
    published_lock(user, workspace, storage, monkeypatch)

    for path in (
        f"{BASE}/list_environments",
        f"{BASE}/check_key",
        f"{BASE}/{ENV}/splits",
        f"{BASE}/{ENV}/num_tasks",
        f"{BASE}/{ENV}/task_groups",
        f"{BASE}/sessions",
    ):
        resp = viewer_trainer.get(path)
        assert resp.status_code == 200, (path, resp.content)


@override_settings(
    ALLOWED_HOSTS=["api.example.com", "rl.example.com"],
    RL_API_HOSTS=["rl.example.com"],
)
def test_viewer_get_tools_cold_cache_on_rl_host_returns_403(
    settings, user, workspace, storage, monkeypatch, provider, viewer_trainer
):
    mw = list(settings.MIDDLEWARE)
    rl_mw = "tfc.middleware.rl_host_routing.RlHostRoutingMiddleware"
    if rl_mw not in mw:
        mw.insert(mw.index("django.middleware.common.CommonMiddleware"), rl_mw)
        settings.MIDDLEWARE = mw
    published_lock(user, workspace, storage, monkeypatch)
    _install_sandbox_tools(monkeypatch, env_name=ENV, include_speech=True)

    resp = viewer_trainer.get(f"/{ENV}/tools", HTTP_HOST="rl.example.com")

    assert resp.status_code == 403, resp.content
    assert resp.json()["code"] == "viewer_read_only"
    assert len(provider.servers) == 0


def test_member_still_extends_session_with_get(
    user, workspace, storage, monkeypatch, provider, member_trainer
):
    published_lock(user, workspace, storage, monkeypatch)
    sid = _open(member_trainer)
    past = timezone.now() - timedelta(seconds=60)
    RlSession.no_workspace_objects.filter(id=sid).update(last_seen_at=past)

    resp = member_trainer.get(f"{BASE}/{ENV}/splits", HTTP_X_SESSION_ID=sid)

    assert resp.status_code == 200, resp.content
    session = RlSession.no_workspace_objects.get(id=sid)
    assert session.last_seen_at > past
