# ruff: noqa: F811 -- shared waitlist fixtures
"""Launch waitlist bypass matrix: every authenticated path refuses a gated org.

Every request authenticates for real (a session bearer or key headers), so the
auth class and the gate run.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from unittest.mock import patch

import pytest
import structlog
from django.urls import Resolver404, resolve
from rest_framework.test import APIClient
from structlog.testing import capture_logs

from accounts.authentication import APIKeyAuthentication
from accounts.models.organization import Organization
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.waitlist import WaitlistSettings
from accounts.models.workspace import Workspace
from accounts.tests.waitlist_fixtures import (  # noqa: F401
    gated_org,
    jwt_client,
    reset_waitlist_settings_cache,
    waitlist_on,
)
from accounts.waitlist import gate
from accounts.waitlist.gate import WAITLIST_OPEN_ROUTES
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles
from tfc.tests.sign_in import sign_in
from tfc.utils.error_codes import get_error_message

pytestmark = pytest.mark.django_db

PRODUCT_URL = "/model-hub/develops/get-datasets/"
MESSAGE = get_error_message("WAITLISTED")


def _is_waitlisted(response) -> bool:
    return response.status_code == 403 and response.data.get("code") == "waitlisted"


def _assert_waitlisted(response) -> None:
    assert response.status_code == 403, getattr(response, "data", response)
    assert response.data["code"] == "waitlisted"
    assert response.data["result"] == MESSAGE
    assert response.data["details"] == {"detail": [MESSAGE]}


def _key_client(key) -> APIClient:
    client = APIClient()
    client.credentials(HTTP_X_API_KEY=key.api_key, HTTP_X_SECRET_KEY=key.secret_key)
    return client


def _ungated_org_for(user) -> tuple[Organization, Workspace]:
    org = Organization.objects.create(name="Invited ungated org")
    OrganizationMembership.no_workspace_objects.create(
        user=user,
        organization=org,
        role=OrganizationRoles.MEMBER,
        level=Level.ADMIN,
        is_active=True,
    )
    workspace = Workspace.no_workspace_objects.create(
        name="Invited workspace",
        organization=org,
        is_default=True,
        is_active=True,
        created_by=user,
    )
    return org, workspace


class TestJwtAndKeys:
    def test_jwt_product_call_is_waitlisted(self, gated_org):
        client = jwt_client(gated_org.user, gated_org.organization)
        _assert_waitlisted(client.get(PRODUCT_URL))

    def test_refusal_log_keeps_the_token_of_a_link_out(self, gated_org, monkeypatch):
        # A fresh logger, so capture_logs sees its events.
        monkeypatch.setattr(gate, "logger", structlog.get_logger(gate.__name__))
        client = jwt_client(gated_org.user, gated_org.organization)
        with capture_logs() as events:
            _assert_waitlisted(client.get(f"/tracer/shared/{'s7' * 20}/"))
        refused = [e["path"] for e in events if e.get("reason") == "waitlisted"]
        assert refused == ["/tracer/shared/[token]/"]

    def test_disabled_system_key_is_waitlisted_not_401(self, gated_org):
        _assert_waitlisted(_key_client(gated_org.system_key).get(PRODUCT_URL))

    def test_enabled_system_key_is_still_waitlisted(self, gated_org):
        gated_org.system_key.enabled = True
        gated_org.system_key.save(update_fields=["enabled"])
        _assert_waitlisted(_key_client(gated_org.system_key).get(PRODUCT_URL))

    def test_refused_request_writes_no_workspace(self, gated_org):
        client = jwt_client(gated_org.user, gated_org.organization)
        before = Workspace.no_workspace_objects.filter(
            organization=gated_org.organization
        ).count()
        _assert_waitlisted(client.get(PRODUCT_URL))
        assert (
            Workspace.no_workspace_objects.filter(
                organization=gated_org.organization
            ).count()
            == before
        )

    def test_env_off_restores_todays_key_answer(self, gated_org, settings):
        settings.LAUNCH_WAITLIST_ENABLED = False
        response = _key_client(gated_org.system_key).get(PRODUCT_URL)
        assert response.status_code in (401, 403)
        assert response.data["code"] != "waitlisted"

    def test_env_off_opens_jwt(self, gated_org, settings):
        settings.LAUNCH_WAITLIST_ENABLED = False
        client = jwt_client(gated_org.user, gated_org.organization)
        assert not _is_waitlisted(client.get(PRODUCT_URL))

    def test_runtime_switch_off_opens_jwt(self, gated_org):
        row, _ = WaitlistSettings.objects.get_or_create(pk=1)
        row.enabled = False
        row.save()
        reset_waitlist_settings_cache()
        client = jwt_client(gated_org.user, gated_org.organization)
        assert not _is_waitlisted(client.get(PRODUCT_URL))

    def test_self_hosted_is_never_gated(self, gated_org, settings):
        settings.CLOUD_DEPLOYMENT = ""
        client = jwt_client(gated_org.user, gated_org.organization)
        assert not _is_waitlisted(client.get(PRODUCT_URL))

    def test_gate_is_per_org(self, gated_org):
        """A gated user invited into an ungated org works there; the gated org stays shut."""
        org, workspace = _ungated_org_for(gated_org.user)
        open_client = jwt_client(gated_org.user, org, workspace)
        assert not _is_waitlisted(open_client.get(PRODUCT_URL))
        gated_client = jwt_client(gated_org.user, gated_org.organization)
        _assert_waitlisted(gated_client.get(PRODUCT_URL))


def _set_runtime_switch(enabled: bool) -> None:
    WaitlistSettings.objects.filter(pk=1).update(enabled=enabled)
    reset_waitlist_settings_cache()


def _assert_answers(response) -> None:
    assert response.status_code == 200, getattr(response, "data", response)


def _warm_client(gated, path: str = "/accounts/waitlist/") -> APIClient:
    """A client whose session holds a saved scope for ``path``.

    The first request creates the default workspace, which outdates the scope it
    saved. The second one saves the scope that later requests reuse.
    """
    client = sign_in(gated.user, organization=gated.organization)
    for _ in range(2):
        _assert_answers(client.get(path))
    return client


@contextmanager
def _saved_scope_only() -> Iterator[None]:
    """Fail unless every request inside reuses the session's saved scope."""
    with patch.object(APIKeyAuthentication, "_resolve_workspace_access") as resolve_new:
        yield
    resolve_new.assert_not_called()


@pytest.mark.django_db(transaction=True)
class TestSavedScope:
    """A session saves its scope on commit, so these tests commit for real."""

    def test_open_route_does_not_open_the_product(self, gated_org):
        client = _warm_client(gated_org)
        with _saved_scope_only():
            _assert_waitlisted(client.get(PRODUCT_URL))
            _assert_answers(client.get("/accounts/waitlist/"))
            _assert_waitlisted(client.get(PRODUCT_URL))

    @pytest.mark.parametrize(
        "path",
        ["/accounts/waitlist/", "/accounts/onboarding/", "/accounts/user-info/"],
    )
    def test_open_route_still_answers(self, gated_org, path):
        client = _warm_client(gated_org, path)
        with _saved_scope_only():
            _assert_answers(client.get(path))

    def test_sharing_a_post_still_reaches_its_own_checks(self, gated_org):
        client = _warm_client(gated_org)
        with _saved_scope_only():
            response = client.post("/accounts/waitlist/post/", {}, format="json")
        assert response.status_code == 400
        assert "url" in response.data["details"]

    def test_switching_on_shuts_a_session_opened_while_off(self, gated_org):
        _set_runtime_switch(False)
        client = _warm_client(gated_org, PRODUCT_URL)
        with _saved_scope_only():
            _assert_answers(client.get(PRODUCT_URL))
        _set_runtime_switch(True)
        with _saved_scope_only():
            _assert_waitlisted(client.get(PRODUCT_URL))

    @pytest.mark.parametrize(
        "name,value", [("LAUNCH_WAITLIST_ENABLED", False), ("CLOUD_DEPLOYMENT", "")]
    )
    def test_waitlist_off_opens_the_product(self, gated_org, settings, name, value):
        client = _warm_client(gated_org)
        setattr(settings, name, value)
        with _saved_scope_only():
            _assert_answers(client.get(PRODUCT_URL))

    def test_admission_opens_a_running_session(self, gated_org):
        client = _warm_client(gated_org)
        _assert_waitlisted(client.get(PRODUCT_URL))
        Organization.objects.filter(pk=gated_org.organization.pk).update(
            waitlist_gated=False
        )
        _assert_answers(client.get(PRODUCT_URL))
        # The scope saved since then holds the admitted organization, so the
        # gate stops reading the waitlist for this session.
        with (
            _saved_scope_only(),
            patch("accounts.waitlist.gate.WaitlistSettings.load") as load,
        ):
            _assert_answers(client.get(PRODUCT_URL))
        load.assert_not_called()


BLOCKED = [
    ("post", "/accounts/key/generate_secret_key/"),
    ("post", "/accounts/key/enable_key/"),
    ("get", "/accounts/keys/"),
    ("post", "/accounts/organization/invite/"),
    ("post", "/accounts/organization/invite/resend/"),
    ("post", "/accounts/organization/invite/cancel/"),
    ("post", "/accounts/workspace/invite/"),
    ("post", "/accounts/team/users/"),
    ("get", "/accounts/team/users/"),
    ("post", "/accounts/workspaces/"),
    ("post", "/accounts/organizations/new/"),
    ("post", "/accounts/organizations/create/"),
    ("get", "/accounts/organizations/"),
    ("post", "/accounts/organizations/switch/"),
    ("post", "/accounts/workspace/switch/"),
    ("post", "/accounts/organizations/update/"),
    ("post", "/agentcc/api-keys/"),
]


class TestBlockedActions:
    @pytest.mark.parametrize("method,path", BLOCKED)
    def test_blocked_while_gated(self, gated_org, method, path):
        client = jwt_client(gated_org.user, gated_org.organization)
        _assert_waitlisted(getattr(client, method)(path, {}, format="json"))

    def test_gateway_holds_no_key_for_a_gated_org(self, gated_org):
        from agentcc.services.auth_bridge import gateway_loadable_keys

        client = jwt_client(gated_org.user, gated_org.organization)
        _assert_waitlisted(
            client.post("/agentcc/api-keys/", {"name": "k"}, format="json")
        )
        assert not gateway_loadable_keys(gated_org.organization).exists()

    @pytest.mark.parametrize(
        "field,value",
        [
            ("status", "granted"),
            ("fit_score", 99),
            ("granted_at", "2026-01-01T00:00:00Z"),
            ("rejection_reason", "other"),
            ("waitlist_gated", False),
        ],
    )
    def test_onboarding_rejects_self_promotion_fields(self, gated_org, field, value):
        client = jwt_client(gated_org.user, gated_org.organization)
        body = {"role": "ML Engineer", "goals": [], field: value}
        response = client.post("/accounts/onboarding/", body, format="json")
        assert response.status_code == 400
        assert response.data["details"][field] == ["Unknown field."]
        assert Organization.objects.get(pk=gated_org.organization.pk).waitlist_gated

    @pytest.mark.parametrize("field", ["status", "fit_score", "waitlist_gated"])
    def test_waitlist_post_rejects_self_promotion_fields(self, gated_org, field):
        try:
            resolve("/accounts/waitlist/post/")
        except Resolver404:
            pytest.skip("waitlist views are routed by the product API package")
        client = jwt_client(gated_org.user, gated_org.organization)
        body = {"url": "https://x.com/a/status/1", field: "granted"}
        response = client.post("/accounts/waitlist/post/", body, format="json")
        assert response.status_code == 400
        assert response.data["details"][field] == ["Unknown field."]


def _open_path(route: str) -> str:
    return "/" + route.replace("<uidb64>", "MQ").replace("<token>", "abc-123")


class TestOpenRoutes:
    @pytest.mark.parametrize("route", sorted(WAITLIST_OPEN_ROUTES))
    def test_open_route_is_not_waitlisted(self, gated_org, route):
        path = _open_path(route)
        try:
            resolve(path)
        except Resolver404:
            if route.startswith("accounts/waitlist/"):
                pytest.skip("waitlist views are routed by the product API package")
            raise
        client = jwt_client(gated_org.user, gated_org.organization)
        assert not _is_waitlisted(client.get(path))

    def test_script_prefix_cannot_open_a_product_route(self, gated_org):
        client = jwt_client(gated_org.user, gated_org.organization)
        response = client.get(
            PRODUCT_URL, SCRIPT_NAME="/accounts/password-reset-confirm/MQ/abc-123"
        )
        _assert_waitlisted(response)

    def test_allow_any_view_still_refuses_a_gated_bearer(self, gated_org):
        client = jwt_client(gated_org.user, gated_org.organization)
        _assert_waitlisted(client.get("/mcp/oauth/authorize/"))

    def test_allow_any_view_without_bearer_is_unchanged(self, gated_org):
        assert not _is_waitlisted(APIClient().get("/mcp/oauth/authorize/"))


class TestHostUpdateAuthentication:
    def test_gated_bearer_is_refused(self, gated_org):
        client = jwt_client(gated_org.user, gated_org.organization)
        # The view maps every denial to its own closed error code.
        assert client.get("/api/host-update-status/").status_code == 403

    def test_env_off_is_not_refused(self, gated_org, settings):
        settings.LAUNCH_WAITLIST_ENABLED = False
        client = jwt_client(gated_org.user, gated_org.organization)
        assert client.get("/api/host-update-status/").status_code != 403
