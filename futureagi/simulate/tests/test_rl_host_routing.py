"""Tests for host-based RL root URL routing (RL_API_HOSTS)."""

import pytest
from django.conf import settings
from django.test import override_settings
from django.urls import resolve

from simulate.tests.test_rl_front_door import _Client, published_lock, trainer_client
from tfc.middleware.rl_host_routing import apply_rl_api_hosts

pytestmark = pytest.mark.django_db


@pytest.fixture(autouse=True)
def versioning_on(settings):
    settings.HARNESS_VERSIONING_ENABLED = True


def test_middleware_placed_before_common_middleware():
    mw = list(settings.MIDDLEWARE)
    rl_idx = mw.index("tfc.middleware.rl_host_routing.RlHostRoutingMiddleware")
    common_idx = mw.index("django.middleware.common.CommonMiddleware")
    assert rl_idx < common_idx


def test_rl_api_hosts_default_empty():
    assert settings.RL_API_HOSTS == []


def test_apply_rl_api_hosts_empty_noop():
    allowed = ["api.example.com"]
    csrf = ["https://api.example.com"]
    apply_rl_api_hosts([], allowed, csrf)
    assert allowed == ["api.example.com"]
    assert csrf == ["https://api.example.com"]


def test_apply_rl_api_hosts_extends_restricted_allowed_hosts_and_csrf():
    allowed = ["api.example.com"]
    csrf = ["https://api.example.com"]
    apply_rl_api_hosts(["rl.example.com", "*.wildcard.example.com", "*"], allowed, csrf)
    assert allowed == ["api.example.com", "rl.example.com", "*.wildcard.example.com"]
    assert "*" not in allowed
    assert "https://rl.example.com" in csrf
    assert "http://rl.example.com" in csrf
    assert all("*" not in origin for origin in csrf)


def test_apply_rl_api_hosts_keeps_wildcard_allowed_hosts():
    allowed = ["*"]
    csrf = []
    apply_rl_api_hosts(["rl.example.com"], allowed, csrf)
    assert allowed == ["*"]
    assert csrf == ["https://rl.example.com", "http://rl.example.com"]


def test_default_empty_rl_api_hosts_leaves_root_unrouted(user, workspace, storage, monkeypatch):
    published_lock(user, workspace, storage, monkeypatch)
    client = trainer_client(user, workspace)

    with override_settings(RL_API_HOSTS=[]):
        assert client.post("/create_session", data={}, format="json").status_code == 404
        assert (
            client.get("/simulate/api/rl/v1/list_environments").status_code == 200
        )


@override_settings(
    ALLOWED_HOSTS=["api.example.com", "rl.example.com"],
    RL_API_HOSTS=["rl.example.com"],
)
def test_rl_host_routes_root_urls_with_same_auth_and_throttles(
    user, workspace, storage, monkeypatch
):
    published_lock(user, workspace, storage, monkeypatch)
    authed = trainer_client(user, workspace)
    anon = _Client()
    bad_key = _Client()
    bad_key.credentials(HTTP_X_API_KEY="invalid:secret")

    # Unauthenticated / invalid key rejected with same 401/403 as /simulate/api/rl/v1/
    assert (
        anon.post(
            "/create_session",
            data={"env_name": "retail"},
            format="json",
            HTTP_HOST="rl.example.com",
        ).status_code
        in (401, 403)
    )
    assert (
        bad_key.post(
            "/create_session",
            data={"env_name": "retail"},
            format="json",
            HTTP_HOST="rl.example.com",
        ).status_code
        in (401, 403)
    )

    # Authenticated RL root routes succeed (including host with port and mixed case)
    envs_resp = authed.get("/list_environments", HTTP_HOST="RL.EXAMPLE.COM:8000")
    assert envs_resp.status_code == 200
    assert "retail" in envs_resp.json()

    tasks_resp = authed.post(
        "/retail/tasks",
        data={"split": "train"},
        format="json",
        HTTP_HOST="rl.example.com",
    )
    assert tasks_resp.status_code == 200
    assert "tasks" in tasks_resp.json()

    create_resp = authed.post(
        "/create_session",
        data={},
        format="json",
        HTTP_HOST="rl.example.com",
        HTTP_X_DEPLOYMENT="retail",
        HTTP_ACCEPT="text/event-stream",
    )
    assert create_resp.status_code == 200

    # Same view classes and throttle_classes as /simulate/api/rl/v1/
    root_match = resolve("/create_session", urlconf="simulate.rl_root_urls")
    prefixed_match = resolve("/simulate/api/rl/v1/create_session")
    assert root_match.func.view_class is prefixed_match.func.view_class
    assert (
        root_match.func.view_class.throttle_classes
        == prefixed_match.func.view_class.throttle_classes
    )


@override_settings(
    ALLOWED_HOSTS=["api.example.com", "rl.example.com"],
    RL_API_HOSTS=["rl.example.com"],
)
def test_non_rl_paths_return_404_on_rl_host_and_normal_host_unaffected(
    user, workspace, storage, monkeypatch
):
    published_lock(user, workspace, storage, monkeypatch)
    authed = trainer_client(user, workspace)

    # Non-RL paths must 404 on the RL host
    for path in (
        "/accounts/login/",
        "/accounts/profile/",
        "/admin/",
        "/api/",
        "/simulate/api/rl/v1/list_environments",
    ):
        assert authed.get(path, HTTP_HOST="rl.example.com").status_code == 404

    # Normal API host keeps normal routing and does not serve RL root routes
    assert authed.get("/list_environments", HTTP_HOST="api.example.com").status_code == 404
    assert (
        authed.get(
            "/simulate/api/rl/v1/list_environments", HTTP_HOST="api.example.com"
        ).status_code
        == 200
    )

    # Disallowed host is still rejected
    assert authed.get("/list_environments", HTTP_HOST="evil.example.com").status_code == 400
