"""Live PG16 tests for MCP partner vendor connections (Composio / Pipedream)."""

import json
import uuid
from unittest.mock import patch
from urllib.parse import urlencode

import pytest
from django.core.exceptions import ValidationError
from django.test import RequestFactory
from rest_framework.test import APIRequestFactory, force_authenticate

from accounts.models.organization import Organization
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import OrganizationRoles, User
from accounts.models.workspace import Workspace
from agentcc.models.mcp_credential import AgentccMCPCredential
from agentcc.models.mcp_vendor import (
    AgentccMCPVendorAudit,
    AgentccMCPVendorBinding,
    AgentccMCPVendorCleanup,
    AgentccMCPVendorConnection,
    AgentccMCPVendorReceipt,
)
from agentcc.models.org_config import AgentccOrgConfig
from agentcc.services import (
    mcp_safe_fetch,
    mcp_vendor_composio,
    mcp_vendor_connections,
    mcp_vendor_credentials,
    mcp_vendor_http,
)
from agentcc.services.credential_manager import encrypt_token
from agentcc.services.mcp_vendor_composio import Composio
from agentcc.services.mcp_vendor_http import VendorUnavailable
from agentcc.services.mcp_vendor_pipedream import Pipedream
from agentcc.views.mcp_internal_vendor_credentials import vendor_credential
from agentcc.views.mcp_vendor_connections import (
    VendorBindingDetailView,
    VendorBindingsView,
    VendorConnectionsView,
    VendorConnectView,
    vendor_connect_page,
)

pytestmark = pytest.mark.django_db

INTERNAL_SECRET = "s" * 40
SUBJECT_KEY = "k" * 40


class _StubFetchResponse:
    def __init__(self, status: int, payload: object) -> None:
        self.status = status
        self._payload = payload

    def json(self) -> object:
        return self._payload


def _make_org_user(name: str, *, role: str = OrganizationRoles.OWNER):
    org = Organization.objects.create(name=name)
    Workspace.objects.create(name=f"{name} WS", organization=org)
    user = User.objects.create_user(
        email=f"vendor-{uuid.uuid4().hex[:8]}@example.test",
        name=f"{name} User",
        organization=org,
        organization_role=role,
    )
    OrganizationMembership.no_workspace_objects.create(
        user=user, organization=org, role=role, is_active=True, deleted=False
    )
    return org, user


def _seed_server_and_credential(
    org: Organization,
    *,
    server_id: str = "slack-vendor",
    vendor: str = "pipedream",
    origin_url: str = "https://api.pipedream.com",
    secret_plain: str = '{"client_id":"cid","client_secret":"csec"}',
):
    AgentccOrgConfig.no_workspace_objects.create(
        organization=org,
        is_active=True,
        deleted=False,
        mcp={
            "servers": {
                server_id: {
                    "url": origin_url,
                    "credential": {"mode": "vendor_end_user", "vendor": vendor},
                }
            }
        },
    )
    return AgentccMCPCredential.objects.create(
        organization=org,
        server_id=server_id,
        scope="shared",
        kind="oauth_client" if vendor == "pipedream" else "api_key",
        status="active",
        origin=origin_url,
        encrypted_secret=encrypt_token(secret_plain),
    )


def _drf_req(method: str, path: str, *, user=None, org=None, data=None, query=None):
    factory = APIRequestFactory()
    fn = getattr(factory, method.lower())
    if query:
        req = fn(f"{path}?{urlencode(query)}")
    elif data is not None:
        req = fn(path, data=json.dumps(data), content_type="application/json")
    else:
        req = fn(path)
    if user is not None:
        force_authenticate(req, user=user)
    if org is not None:
        for attr, val in (("organization", org),):
            setattr(req, attr, val)
    return req


def test_vendor_routes_return_404_when_disabled_by_default(settings):
    org, owner = _make_org_user("Default Off Org")
    settings.AGENTCC_MCP_DJANGO_SECRET = INTERNAL_SECRET

    assert mcp_vendor_credentials.enabled() is False

    resp_bind = VendorBindingsView.as_view()(
        _drf_req("post", "/agentcc/mcp/vendor-bindings/", user=owner, org=org, data={})
    )
    assert resp_bind.status_code == 404
    assert resp_bind["Cache-Control"] == "no-store"

    resp_conns = VendorConnectionsView.as_view()(
        _drf_req("get", "/agentcc/mcp/vendor-connections/", user=owner, org=org)
    )
    assert resp_conns.status_code == 404

    resp_connect = VendorConnectView.as_view()(
        _drf_req(
            "post",
            "/agentcc/mcp/vendor-connections/slack-vendor/connect/",
            user=owner,
            org=org,
            data={},
        ),
        server_id="slack-vendor",
    )
    assert resp_connect.status_code == 404

    req_page = RequestFactory().get(
        "/agentcc/mcp/vendor-connections/slack-vendor/start/"
    )
    assert vendor_connect_page(req_page, "slack-vendor").status_code == 404

    req_internal = RequestFactory().post(
        "/agentcc/mcp/vendors/internal/credential/",
        data=json.dumps(
            {
                "org_id": str(org.pk),
                "server_id": "slack-vendor",
                "vendor": "pipedream",
                "end_user": {"source": "member", "id": str(owner.pk)},
            }
        ),
        content_type="application/json",
        HTTP_X_AGENTCC_MCP_INTERNAL=INTERNAL_SECRET,
    )
    resp_internal = vendor_credential(req_internal)
    assert resp_internal.status_code == 404
    assert resp_internal["Cache-Control"] == "no-store"


def test_fernet_at_rest_rejects_plaintext_secrets_on_vendor_models():
    org, owner = _make_org_user("Fernet Org")
    cred = _seed_server_and_credential(org)

    binding = AgentccMCPVendorBinding(
        organization=org,
        server_id="slack-vendor",
        vendor="pipedream",
        credential=cred,
        project_id="proj_1",
        app_slug="slack",
        encrypted_bearer="plaintext-not-fernet",
    )
    with pytest.raises(ValidationError):
        binding.save()

    binding.encrypted_bearer = encrypt_token("secret-bearer")
    binding.save()

    conn = AgentccMCPVendorConnection(
        binding=binding,
        end_user_key="fau_abc",
        source="member",
        user=owner,
        encrypted_session="plaintext-session",
    )
    with pytest.raises(ValidationError):
        conn.save()

    conn.encrypted_session = encrypt_token("sess_1")
    conn.encrypted_endpoint = encrypt_token("https://backend.composio.dev/mcp/s1")
    conn.save()

    cleanup = AgentccMCPVendorCleanup(
        connection=conn,
        consent_generation=1,
        encrypted_session="plaintext-cleanup",
    )
    with pytest.raises(ValidationError):
        cleanup.save()


def test_binding_lifecycle_tenancy_and_disable_only_immutability(settings):
    settings.AGENTCC_MCP_VENDORS_ENABLED = True
    org_a, owner_a = _make_org_user("Org A")
    org_b, owner_b = _make_org_user("Org B")
    cred_a = _seed_server_and_credential(org_a)
    cred_b = _seed_server_and_credential(org_b)

    # Cross-org credential is refused with 404.
    resp_cross = VendorBindingsView.as_view()(
        _drf_req(
            "post",
            "/agentcc/mcp/vendor-bindings/",
            user=owner_a,
            org=org_a,
            data={
                "server_id": "slack-vendor",
                "vendor": "pipedream",
                "credential_id": str(cred_b.pk),
                "project_id": "proj_1",
                "app_slug": "slack",
                "enabled": True,
            },
        )
    )
    assert resp_cross.status_code == 404

    # Valid Pipedream binding creation.
    resp_create = VendorBindingsView.as_view()(
        _drf_req(
            "post",
            "/agentcc/mcp/vendor-bindings/",
            user=owner_a,
            org=org_a,
            data={
                "server_id": "slack-vendor",
                "vendor": "pipedream",
                "credential_id": str(cred_a.pk),
                "project_id": "proj_1",
                "app_slug": "slack",
                "enabled": True,
            },
        )
    )
    assert resp_create.status_code == 201
    binding_id = uuid.UUID(resp_create.data["id"])
    assert "encrypted_bearer" not in resp_create.data

    # Org B cannot access or disable Org A's binding.
    resp_other = VendorBindingDetailView.as_view()(
        _drf_req(
            "patch",
            f"/agentcc/mcp/vendor-bindings/{binding_id}/",
            user=owner_b,
            org=org_b,
            data={"enabled": False},
        ),
        binding_id=binding_id,
    )
    assert resp_other.status_code == 404

    # PATCH refuses anything other than {"enabled": False}.
    resp_bad_patch = VendorBindingDetailView.as_view()(
        _drf_req(
            "patch",
            f"/agentcc/mcp/vendor-bindings/{binding_id}/",
            user=owner_a,
            org=org_a,
            data={"enabled": True},
        ),
        binding_id=binding_id,
    )
    assert resp_bad_patch.status_code == 400
    assert resp_bad_patch.data["error"] == "disable_only"

    # PATCH {"enabled": False} disables cleanly, then DELETE removes it.
    resp_disable = VendorBindingDetailView.as_view()(
        _drf_req(
            "patch",
            f"/agentcc/mcp/vendor-bindings/{binding_id}/",
            user=owner_a,
            org=org_a,
            data={"enabled": False},
        ),
        binding_id=binding_id,
    )
    assert resp_disable.status_code == 200
    assert resp_disable.data == {"id": str(binding_id), "enabled": False}

    resp_del = VendorBindingDetailView.as_view()(
        _drf_req(
            "delete",
            f"/agentcc/mcp/vendor-bindings/{binding_id}/",
            user=owner_a,
            org=org_a,
        ),
        binding_id=binding_id,
    )
    assert resp_del.status_code == 204
    assert not AgentccMCPVendorBinding.objects.filter(pk=binding_id).exists()


def test_ssrf_safe_http_and_composio_pipedream_guards():
    with patch.object(
        mcp_safe_fetch, "fetch", return_value=_StubFetchResponse(200, {"ok": True})
    ) as mocked_fetch:
        resp = mcp_vendor_http.fetch("https://api.pipedream.com", "/v1/ping")
        assert resp.status == 200
        _, kwargs = mocked_fetch.call_args
        assert kwargs["allow_redirects"] is False
        assert kwargs["timeout"] == 5
        assert kwargs["max_bytes"] == 64 * 1024

    # Non-allowlisted connect link host or HTTP scheme is refused.
    with pytest.raises(VendorUnavailable):
        mcp_vendor_http.connect_link(
            "https://evil.example/connect",
            Pipedream.CONNECT_HOSTS
            if hasattr(Pipedream, "CONNECT_HOSTS")
            else frozenset({"connect.pipedream.com"}),
        )
    with pytest.raises(VendorUnavailable):
        mcp_vendor_http.connect_link(
            "http://connect.pipedream.com/link", frozenset({"connect.pipedream.com"})
        )

    # Composio rejects meta tools (COMPOSIO_*) and cleans up the minted session.
    composio = Composio("cmp-key")
    responses = [
        _StubFetchResponse(
            201,
            {
                "session_id": "sess_123",
                "mcp": {"url": "https://backend.composio.dev/mcp/sess_123"},
            },
        ),
        _StubFetchResponse(200, {"items": [{"slug": "COMPOSIO_SEARCH_TOOLS"}]}),
        _StubFetchResponse(200, {}),
    ]
    with patch.object(
        mcp_vendor_composio, "fetch", side_effect=responses
    ) as composio_fetch:
        with pytest.raises(VendorUnavailable):
            composio.create("fau_user", ["github"], {"github": ["GITHUB_GET_ISSUE"]})
    assert composio_fetch.call_count == 3
    last_args, last_kwargs = composio_fetch.call_args_list[-1]
    assert last_kwargs["method"] == "DELETE"
    assert last_args[1] == "/api/v3.1/tool_router/session/sess_123"


def test_end_to_end_connect_jit_issue_disconnect_and_member_isolation(settings):
    settings.AGENTCC_MCP_VENDORS_ENABLED = True
    settings.AGENTCC_MCP_DJANGO_SECRET = INTERNAL_SECRET
    settings.AGENTCC_MCP_VENDOR_SUBJECT_KEY = SUBJECT_KEY

    org, owner = _make_org_user("Live Partner Org", role=OrganizationRoles.OWNER)
    member = User.objects.create_user(
        email=f"member-{uuid.uuid4().hex[:8]}@example.test",
        name="Regular Member",
        organization=org,
        organization_role=OrganizationRoles.MEMBER,
    )
    OrganizationMembership.no_workspace_objects.create(
        user=member,
        organization=org,
        role=OrganizationRoles.MEMBER,
        is_active=True,
        deleted=False,
    )
    cred = _seed_server_and_credential(org)
    binding = AgentccMCPVendorBinding.objects.create(
        organization=org,
        server_id="slack-vendor",
        vendor="pipedream",
        credential=cred,
        project_id="proj_1",
        environment="development",
        app_slug="slack",
        enabled=True,
    )

    # 1. Member starts connect flow (Pipedream OAuth bearer + connect link).
    def fake_fetch(url, **kwargs):
        if url.endswith("/v1/oauth/token"):
            return _StubFetchResponse(200, {"access_token": "pd-bearer-token"})
        if url.endswith("/tokens"):
            return _StubFetchResponse(
                201, {"connect_link_url": "https://connect.pipedream.com/tok_1"}
            )
        if "/accounts?" in url:
            subj = mcp_vendor_credentials.subject_key(org.pk, "member", str(member.pk))
            return _StubFetchResponse(
                200,
                {
                    "data": [
                        {
                            "id": "apn_acc1",
                            "external_id": subj,
                            "app": {"name_slug": "slack"},
                            "healthy": True,
                            "dead": False,
                        }
                    ],
                    "page_info": {"total_count": 1, "count": 1},
                },
            )
        if url.endswith("/accounts/apn_acc1"):
            return _StubFetchResponse(204, {})
        raise AssertionError(f"Unexpected URL: {url}")

    with patch.object(mcp_safe_fetch, "fetch", side_effect=fake_fetch):
        resp_connect = VendorConnectView.as_view()(
            _drf_req(
                "post",
                "/agentcc/mcp/vendor-connections/slack-vendor/connect/",
                user=member,
                org=org,
                data={},
            ),
            server_id="slack-vendor",
        )
        assert resp_connect.status_code == 200
        assert resp_connect.data["connect_url"] == "https://connect.pipedream.com/tok_1"

        # Bearer cached encrypted at rest on binding.
        binding.refresh_from_db()
        assert binding.encrypted_bearer is not None
        assert binding.encrypted_bearer.startswith("enc::")

        # 2. Internal gateway credential endpoint issues JIT credential & logs pseudonymous audit.
        req_internal = RequestFactory().post(
            "/agentcc/mcp/vendors/internal/credential/",
            data=json.dumps(
                {
                    "org_id": str(org.pk),
                    "server_id": "slack-vendor",
                    "vendor": "pipedream",
                    "end_user": {"source": "member", "id": str(member.pk)},
                }
            ),
            content_type="application/json",
            HTTP_X_AGENTCC_MCP_INTERNAL=INTERNAL_SECRET,
        )
        resp_jit = vendor_credential(req_internal)
        assert resp_jit.status_code == 200
        assert resp_jit["Cache-Control"] == "no-store"
        body = json.loads(resp_jit.content)
        assert body["vendor"] == "pipedream"
        assert body["account_id"] == "apn_acc1"
        assert body["access_token"] == "pd-bearer-token"

        audit_row = AgentccMCPVendorAudit.objects.get(
            organization_id=org.pk, server_id="slack-vendor"
        )
        assert audit_row.outcome == "issued"
        assert len(audit_row.end_user_hash) == 16

        # 3. Non-admin member cannot query another user's connections.
        resp_forbidden = VendorConnectionsView.as_view()(
            _drf_req(
                "get",
                "/agentcc/mcp/vendor-connections/",
                user=member,
                org=org,
                query={"user_id": str(owner.pk)},
            )
        )
        assert resp_forbidden.status_code == 403

        # 4. Member sees their own active connection (no secrets exposed) and can disconnect it.
        resp_list = VendorConnectionsView.as_view()(
            _drf_req("get", "/agentcc/mcp/vendor-connections/", user=member, org=org)
        )
        assert resp_list.status_code == 200
        assert len(resp_list.data["connections"]) == 1
        assert resp_list.data["connections"][0]["status"] == "active"
        assert "access_token" not in json.dumps(resp_list.data)

        with patch.object(mcp_vendor_connections, "purge_gateway", return_value=True):
            resp_disc = VendorConnectionsView.as_view()(
                _drf_req(
                    "delete",
                    "/agentcc/mcp/vendor-connections/",
                    user=member,
                    org=org,
                    query={"server_id": "slack-vendor"},
                )
            )
        assert resp_disc.status_code == 200
        assert resp_disc.data["connections"][0]["status"] == "revoked"
        assert resp_disc.data["connections"][0]["gateway_purge_pending"] is False
        assert AgentccMCPVendorReceipt.objects.filter(
            organization_id=org.pk, step="gateway_purge", outcome="confirmed"
        ).exists()


def test_internal_credential_refuses_bad_secret_and_admin_token_reuse(settings):
    settings.AGENTCC_MCP_VENDORS_ENABLED = True
    settings.AGENTCC_MCP_DJANGO_SECRET = INTERNAL_SECRET

    # Missing header -> 401
    req_none = RequestFactory().post(
        "/agentcc/mcp/vendors/internal/credential/",
        data="{}",
        content_type="application/json",
    )
    assert vendor_credential(req_none).status_code == 401

    # Secret equal to AGENTCC_ADMIN_TOKEN -> refused with 401 (never interchangeable).
    with patch.object(
        mcp_vendor_credentials.gateway_client, "AGENTCC_ADMIN_TOKEN", INTERNAL_SECRET
    ):
        req_same = RequestFactory().post(
            "/agentcc/mcp/vendors/internal/credential/",
            data="{}",
            content_type="application/json",
            HTTP_X_AGENTCC_MCP_INTERNAL=INTERNAL_SECRET,
        )
        assert vendor_credential(req_same).status_code == 401


def test_composio_connect_jit_issue_and_disconnect_encrypts_session_and_endpoint(
    settings,
):
    settings.AGENTCC_MCP_VENDORS_ENABLED = True
    settings.AGENTCC_MCP_DJANGO_SECRET = INTERNAL_SECRET
    settings.AGENTCC_MCP_VENDOR_SUBJECT_KEY = SUBJECT_KEY

    org, owner = _make_org_user("Composio Org")
    cred = _seed_server_and_credential(
        org,
        server_id="github-composio",
        vendor="composio",
        origin_url="https://backend.composio.dev",
        secret_plain="cmp-api-secret",
    )
    AgentccMCPVendorBinding.objects.create(
        organization=org,
        server_id="github-composio",
        vendor="composio",
        credential=cred,
        toolkits=["github"],
        tools={"github": ["GITHUB_GET_ISSUE"]},
        enabled=True,
    )

    def fake_fetch(url, **kwargs):
        method = kwargs.get("method", "GET")
        if url.endswith("/tool_router/session") and method == "POST":
            return _StubFetchResponse(
                201,
                {
                    "session_id": "sess_gh1",
                    "mcp": {"url": "https://backend.composio.dev/mcp/sess_gh1"},
                },
            )
        if url.endswith("/tool_router/session/sess_gh1/tools?limit=1000"):
            return _StubFetchResponse(200, {"items": [{"slug": "GITHUB_GET_ISSUE"}]})
        if url.endswith("/tool_router/session/sess_gh1/link"):
            return _StubFetchResponse(
                201,
                {
                    "connected_account_id": "ca_gh1",
                    "redirect_url": "https://connect.composio.dev/link/1",
                },
            )
        if url.endswith("/tool_router/session/sess_gh1") and method == "PATCH":
            return _StubFetchResponse(200, {"ok": True})
        if "/tool_router/session/sess_gh1/toolkits?" in url:
            return _StubFetchResponse(
                200,
                {
                    "items": [
                        {
                            "slug": "github",
                            "enabled": True,
                            "connected_account": {"id": "ca_gh1", "status": "ACTIVE"},
                        }
                    ]
                },
            )
        if url.endswith("/connected_accounts/ca_gh1/revoke"):
            return _StubFetchResponse(
                200,
                {"revoked_tokens": ["t1"], "connected_account": {"status": "REVOKED"}},
            )
        if url.endswith("/connected_accounts/ca_gh1") and method == "DELETE":
            return _StubFetchResponse(204, {})
        if url.endswith("/tool_router/session/sess_gh1") and method == "DELETE":
            return _StubFetchResponse(200, {})
        raise AssertionError(f"Unexpected Composio URL {method} {url}")

    with patch.object(mcp_safe_fetch, "fetch", side_effect=fake_fetch):
        resp_conn = VendorConnectView.as_view()(
            _drf_req(
                "post",
                "/agentcc/mcp/vendor-connections/github-composio/connect/",
                user=owner,
                org=org,
                data={},
            ),
            server_id="github-composio",
        )
        assert resp_conn.status_code == 200
        assert resp_conn.data["connect_url"] == "https://connect.composio.dev/link/1"

        conn = AgentccMCPVendorConnection.objects.get(
            binding__organization=org, binding__server_id="github-composio"
        )
        assert conn.encrypted_session and conn.encrypted_session.startswith("enc::")
        assert conn.encrypted_endpoint and conn.encrypted_endpoint.startswith("enc::")

        req_internal = RequestFactory().post(
            "/agentcc/mcp/vendors/internal/credential/",
            data=json.dumps(
                {
                    "org_id": str(org.pk),
                    "server_id": "github-composio",
                    "vendor": "composio",
                    "end_user": {"source": "member", "id": str(owner.pk)},
                }
            ),
            content_type="application/json",
            HTTP_X_AGENTCC_MCP_INTERNAL=INTERNAL_SECRET,
        )
        resp_jit = vendor_credential(req_internal)
        assert resp_jit.status_code == 200
        body = json.loads(resp_jit.content)
        assert body["vendor"] == "composio"
        assert body["endpoint"] == "https://backend.composio.dev/mcp/sess_gh1"

        with patch.object(mcp_vendor_connections, "purge_gateway", return_value=True):
            disconnected = mcp_vendor_connections.disconnect(conn.pk)
        assert disconnected.status == "revoked"
        assert disconnected.vendor_revoke_pending is False
        assert disconnected.encrypted_session is None
        assert disconnected.encrypted_endpoint is None


def test_membership_deactivation_signal_schedules_offboard(settings):
    settings.AGENTCC_MCP_VENDORS_ENABLED = True
    org, user = _make_org_user("Signal Org")
    membership = OrganizationMembership.no_workspace_objects.get(
        user=user, organization=org
    )
    with patch("django.db.transaction.on_commit") as mocked_commit:
        membership.is_active = False
        membership.save(update_fields=["is_active"])
    assert mocked_commit.called
