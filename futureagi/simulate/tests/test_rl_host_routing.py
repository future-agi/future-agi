"""Tests for host-based RL root URL routing (RL_API_HOSTS)."""

import pytest
from django.conf import settings
from django.test import RequestFactory, override_settings
from django.urls import resolve

from accounts.tests.test_rbac_regressions import _make_workspace_user
from simulate.models import HarnessEnvironmentRelease, HarnessSuiteRelease
from simulate.services import harness_releases
from simulate.services.rl_sessions import rl_api_base_url
from simulate.tests.test_rl_front_door import _Client, published_lock, trainer_client
from simulate.tests.test_rl_ready_releases import _manifest
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles
from tfc.middleware.rl_host_routing import apply_rl_api_hosts, parse_rl_api_hosts
from tfc.settings.settings import MIDDLEWARE as DEPLOYED_MIDDLEWARE

pytestmark = pytest.mark.django_db


@pytest.fixture(autouse=True)
def versioning_on(settings):
    settings.HARNESS_VERSIONING_ENABLED = True


@pytest.fixture(autouse=True)
def rl_routing_middleware(settings):
    mw = list(settings.MIDDLEWARE)
    rl_mw = "tfc.middleware.rl_host_routing.RlHostRoutingMiddleware"
    if rl_mw not in mw:
        common_idx = mw.index("django.middleware.common.CommonMiddleware")
        mw.insert(common_idx, rl_mw)
        settings.MIDDLEWARE = mw


def test_middleware_placed_before_common_middleware():
    mw = list(DEPLOYED_MIDDLEWARE)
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
    apply_rl_api_hosts(["rl.example.com", "rl2.example.com."], allowed, csrf)
    assert allowed == ["api.example.com", "rl.example.com", "rl2.example.com"]
    assert "https://rl.example.com" in csrf
    assert "http://rl.example.com" in csrf
    assert "https://rl2.example.com" in csrf


@pytest.mark.parametrize(
    "bad_host",
    ["*", "*.example.com", ".example.com", "rl.example.com:9000"],
)
def test_rl_api_hosts_rejects_wildcards_leading_dots_and_ports(bad_host):
    with pytest.raises(ValueError):
        parse_rl_api_hosts([bad_host])
    with pytest.raises(ValueError):
        apply_rl_api_hosts([bad_host], ["api.example.com"], [])


def test_apply_rl_api_hosts_keeps_wildcard_allowed_hosts():
    allowed = ["*"]
    csrf = []
    apply_rl_api_hosts(["rl.example.com"], allowed, csrf)
    assert allowed == ["*"]
    assert csrf == ["https://rl.example.com", "http://rl.example.com"]


def test_default_empty_rl_api_hosts_leaves_root_unrouted(
    user, workspace, storage, monkeypatch
):
    published_lock(user, workspace, storage, monkeypatch)
    client = trainer_client(user, workspace)

    with override_settings(RL_API_HOSTS=[]):
        assert client.post("/create_session", data={}, format="json").status_code == 404
        assert client.get("/simulate/api/rl/v1/list_environments").status_code == 200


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
    assert anon.post(
        "/create_session",
        data={"env_name": "retail"},
        format="json",
        HTTP_HOST="rl.example.com",
    ).status_code in (401, 403)
    assert bad_key.post(
        "/create_session",
        data={"env_name": "retail"},
        format="json",
        HTTP_HOST="rl.example.com",
    ).status_code in (401, 403)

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
    for root_path, prefixed_path in (
        ("/create_session", "/simulate/api/rl/v1/create_session"),
        ("/training_runs/finish", "/simulate/api/rl/v1/training_runs/finish"),
    ):
        root_match = resolve(root_path, urlconf="simulate.rl_root_urls")
        prefixed_match = resolve(prefixed_path)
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
    assert (
        authed.get("/list_environments", HTTP_HOST="api.example.com").status_code == 404
    )
    assert (
        authed.get(
            "/simulate/api/rl/v1/list_environments", HTTP_HOST="api.example.com"
        ).status_code
        == 200
    )

    # Disallowed host is still rejected
    assert (
        authed.get("/list_environments", HTTP_HOST="evil.example.com").status_code
        == 400
    )


@pytest.mark.parametrize(
    "route",
    ["create_session", "runs", "evaluations", "training_runs/finish", "create"],
)
@override_settings(
    ALLOWED_HOSTS=["api.example.com", "rl.example.com"],
    RL_API_HOSTS=["rl.example.com"],
)
def test_viewer_write_on_rl_host_returns_viewer_read_only(
    workspace, storage, monkeypatch, route
):
    published_lock(
        _make_workspace_user(
            workspace.organization,
            workspace,
            org_role=OrganizationRoles.ADMIN,
            org_level=Level.ADMIN,
            ws_role=OrganizationRoles.WORKSPACE_ADMIN,
            ws_level=Level.WORKSPACE_ADMIN,
            prefix="rl-admin",
        ),
        workspace,
        storage,
        monkeypatch,
    )
    viewer_user = _make_workspace_user(
        workspace.organization,
        workspace,
        org_role=OrganizationRoles.MEMBER_VIEW_ONLY,
        org_level=Level.VIEWER,
        ws_role=OrganizationRoles.WORKSPACE_VIEWER,
        ws_level=Level.WORKSPACE_VIEWER,
        prefix="rl-viewer",
    )
    viewer = trainer_client(viewer_user, workspace)

    api_resp = viewer.post(
        f"/simulate/api/rl/v1/{route}",
        data={},
        format="json",
        HTTP_HOST="api.example.com",
        HTTP_X_DEPLOYMENT="retail",
    )
    rl_resp = viewer.post(
        f"/{route}",
        data={},
        format="json",
        HTTP_HOST="rl.example.com",
        HTTP_X_DEPLOYMENT="retail",
    )

    assert api_resp.status_code == 403
    assert rl_resp.status_code == 403
    assert api_resp.json()["code"] == "viewer_read_only"
    assert rl_resp.json()["code"] == "viewer_read_only"
    assert rl_resp.json() == api_resp.json()


@override_settings(
    ALLOWED_HOSTS=["api.example.com", "rl.example.com", "rl.localhost", "localhost"],
)
def test_rl_access_base_url_uses_rl_host_when_configured(
    user, workspace, storage, monkeypatch
):
    from django.test import RequestFactory

    lock = published_lock(user, workspace, storage, monkeypatch)
    authed = _Client()
    authed.force_authenticate(user=user)
    ws_header = {"HTTP_X_WORKSPACE_ID": str(workspace.id)}

    with override_settings(RL_API_HOSTS=[]):
        resp_default = authed.get(
            f"/simulate/api/rl-access/{lock.environment_id}/",
            HTTP_HOST="api.example.com",
            **ws_header,
        )
        assert resp_default.status_code == 200
        body_default = resp_default.json()
        body_default = body_default.get("result", body_default)
        assert (
            body_default["lock"]["base_url"]
            == "http://api.example.com/simulate/api/rl/v1"
        )

    with override_settings(RL_API_HOSTS=["rl.example.com"]):
        resp_rl = authed.get(
            f"/simulate/api/rl-access/{lock.environment_id}/",
            HTTP_HOST="api.example.com",
            **ws_header,
        )
        assert resp_rl.status_code == 200
        body_rl = resp_rl.json()
        body_rl = body_rl.get("result", body_rl)
        assert body_rl["lock"]["base_url"] == "http://rl.example.com"

    with override_settings(RL_API_HOSTS=["rl.localhost"]):
        req = RequestFactory().get("/", HTTP_HOST="localhost:8000")
        assert rl_api_base_url(req) == "http://rl.localhost:8000"


@pytest.fixture
def ready_suite(monkeypatch):
    archives = {
        "ready/env": b"environment release archive",
        "ready/suite": b"suite release archive",
    }
    monkeypatch.setattr(harness_releases, "_download", archives.__getitem__)
    environment = HarnessEnvironmentRelease.no_workspace_objects.create(
        organization=None,
        digest="sha256:" + "1" * 64,
        name="retail",
        object_key="ready/env",
        manifest={},
    )
    suite = HarnessSuiteRelease.no_workspace_objects.create(
        organization=None,
        digest="sha256:" + "2" * 64,
        name="retail_base",
        environment=environment,
        object_key="ready/suite",
        manifest=_manifest(20),
    )
    HarnessEnvironmentRelease.no_workspace_objects.filter(id=environment.id).update(
        organization=None
    )
    HarnessSuiteRelease.no_workspace_objects.filter(id=suite.id).update(
        organization=None
    )
    return HarnessSuiteRelease.no_workspace_objects.select_related("environment").get(
        id=suite.id
    )


@override_settings(
    ALLOWED_HOSTS=["api.example.com", "rl.example.com"],
)
def test_ready_rl_access_base_url_uses_rl_host_when_configured(
    user, workspace, ready_suite
):
    authed = _Client()
    authed.force_authenticate(user=user)
    ws_header = {"HTTP_X_WORKSPACE_ID": str(workspace.id)}

    with override_settings(RL_API_HOSTS=[]):
        resp_default = authed.get(
            f"/simulate/api/rl-access/ready/{ready_suite.id}/",
            HTTP_HOST="api.example.com",
            **ws_header,
        )
        assert resp_default.status_code == 200
        body_default = resp_default.json()
        body_default = body_default.get("result", body_default)
        assert body_default["base_url"] == "http://api.example.com/simulate/api/rl/v1"

    with override_settings(RL_API_HOSTS=["rl.example.com"]):
        resp_rl = authed.get(
            f"/simulate/api/rl-access/ready/{ready_suite.id}/",
            HTTP_HOST="api.example.com",
            **ws_header,
        )
        assert resp_rl.status_code == 200
        body_rl = resp_rl.json()
        body_rl = body_rl.get("result", body_rl)
        assert body_rl["base_url"] == "http://rl.example.com"


def test_rl_api_base_url_uses_base_url_scheme_behind_proxy():
    from django.test import RequestFactory

    with override_settings(
        BASE_URL="https://api.futureagi.com",
        RL_API_HOSTS=["rl.futureagi.com"],
    ):
        req = RequestFactory().get("/", HTTP_HOST="api.futureagi.com", secure=False)
        assert req.scheme == "http"
        assert rl_api_base_url(req) == "https://rl.futureagi.com"


@pytest.mark.parametrize(
    "base_url, host, forwarded, expected",
    [
        # The deployed shape: TLS ends at the load balancer and the proxy behind it
        # forwards plain http, on BASE_URL's own host: BASE_URL's scheme.
        (
            "https://api.example.com",
            "api.example.com",
            "http",
            "https://api.example.com/simulate/api/rl/v1",
        ),
        (
            "https://api.example.com",
            "api.example.com:8443",
            None,
            "https://api.example.com:8443/simulate/api/rl/v1",
        ),
        # Another host behind a proxy that says https: https.
        (
            "https://api.example.com",
            "rl.example.net",
            "https, http",
            "https://rl.example.net/simulate/api/rl/v1",
        ),
        # Another host (a LAN address) without a proxy saying https: the request's own
        # scheme, so a plain-http server is never handed an https address.
        (
            "https://api.example.com",
            "10.0.0.5:8000",
            None,
            "http://10.0.0.5:8000/simulate/api/rl/v1",
        ),
        (
            "https://api.example.com",
            "10.0.0.5:8000",
            "http",
            "http://10.0.0.5:8000/simulate/api/rl/v1",
        ),
        (
            "https://api.example.com",
            "10.0.0.5:8000",
            "ftp",
            "http://10.0.0.5:8000/simulate/api/rl/v1",
        ),
        (
            "http://localhost:8000",
            "localhost:8000",
            None,
            "http://localhost:8000/simulate/api/rl/v1",
        ),
    ],
)
def test_rl_api_base_url_without_rl_host_uses_the_callers_scheme(
    base_url, host, forwarded, expected
):
    """With no RL host configured the address stays on the request's host: BASE_URL's
    scheme on BASE_URL's own host, else https only when a proxy says so, else the
    request's own scheme."""
    extra = {"HTTP_X_FORWARDED_PROTO": forwarded} if forwarded else {}
    with override_settings(
        BASE_URL=base_url, RL_API_HOSTS=[], ALLOWED_HOSTS=[host.split(":")[0]]
    ):
        req = RequestFactory().get("/", HTTP_HOST=host, secure=False, **extra)
        assert req.scheme == "http"
        assert rl_api_base_url(req) == expected
