"""Unit & API tests for Hosted Connect, End-User Accounts, End-User OAuth, and App Branding."""

import base64
import json
import struct
import zlib
from datetime import timedelta
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

import pytest
from django.test import RequestFactory
from django.utils import timezone
from rest_framework.test import APIClient

from accounts.models import Organization, OrgApiKey, User
from accounts.models.organization_membership import OrganizationMembership
from agentcc.models import (
    AgentccEndUser,
    AgentccEndUserConnectLink,
    AgentccMCPConnectState,
    AgentccMCPCredential,
    AgentccOrgConfig,
)
from agentcc.services import (
    hosted_connect,
    hosted_connect_accounts,
)
from agentcc.services import (
    mcp_upstream_oauth as connect,
)
from agentcc.services import (
    mcp_upstream_tokens as tokens,
)
from agentcc.services.credential_manager import encrypt_token
from agentcc.views import hosted_connect_client
from agentcc.views.mcp_connect import _end_user_callback_page
from tfc.constants.levels import Level

pytestmark = pytest.mark.django_db

INTERNAL_SECRET = "hosted-connect-test-internal-secret-32chars!!"


def _make_png(width: int = 32, height: int = 32) -> bytes:
    """Create a minimal valid RGBA PNG of size width x height."""

    def _chunk(tag: bytes, data: bytes) -> bytes:
        crc = zlib.crc32(tag + data) & 0xFFFFFFFF
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", crc)

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 6, 0, 0, 0)
    raw = b"".join(b"\x00" + (b"\x5b\x3f\xd6\xff" * width) for _ in range(height))
    return (
        b"\x89PNG\r\n\x1a\n"
        + _chunk(b"IHDR", ihdr)
        + _chunk(b"IDAT", zlib.compress(raw))
        + _chunk(b"IEND", b"")
    )


def _jwt_with_claims(claims: dict) -> str:
    def _enc(obj: dict) -> str:
        return (
            base64.urlsafe_b64encode(
                json.dumps(obj, separators=(",", ":")).encode("utf-8")
            )
            .rstrip(b"=")
            .decode("ascii")
        )

    return f"{_enc({'alg': 'RS256', 'typ': 'JWT'})}.{_enc(claims)}.sig"


@pytest.fixture
def hosted_org(monkeypatch):
    monkeypatch.setenv("AGENTCC_HOSTED_CONNECT_PREVIEW", "true")
    monkeypatch.setenv("AGENTCC_MCP_DJANGO_SECRET", INTERNAL_SECRET)
    monkeypatch.setenv("AGENTCC_MCP_UPSTREAM_OAUTH_ENABLED", "true")

    org = Organization.objects.create(name="Acme Workspace", display_name="Acme App")
    owner = User.objects.create_user(
        email="owner@acme.test",
        password="test-password-123",
    )
    OrganizationMembership.objects.create(
        organization=org,
        user=owner,
        level=Level.OWNER,
    )
    raw_secret = "test-hosted-connect-secret-key-0123456789"
    api_key = OrgApiKey.objects.create(
        organization=org,
        user=owner,
        type="user",
        enabled=True,
        name="Backend Key",
        api_key="test-hosted-connect-api-key-0123456789",
        secret_key=raw_secret,
    )
    api_key._raw_secret = raw_secret  # type: ignore[attr-defined]
    AgentccOrgConfig.objects.create(
        organization=org,
        version=1,
        is_active=True,
        mcp={
            "servers": {
                "linear": {
                    "url": "https://mcp.linear.test/mcp",
                    "transport": "streamable_http",
                    "credential": {"mode": "per_user", "kind": "oauth"},
                }
            }
        },
    )
    return org, owner, api_key


def _auth_client(api_key: OrgApiKey) -> APIClient:
    client = APIClient()
    client.credentials(
        HTTP_X_API_KEY=api_key.api_key,
        HTTP_X_SECRET_KEY=api_key._raw_secret,  # type: ignore[attr-defined]
    )
    return client


def test_hosted_connect_settings_and_app_branding(hosted_org):
    org, _owner, api_key = hosted_org
    client = _auth_client(api_key)

    # Initial GET returns empty defaults
    resp = client.get("/agentcc/hosted-connect-settings/")
    assert resp.status_code == 200
    body = resp.json()["result"]
    assert body["return_origins"] == []
    assert body["app"] == {
        "website": None,
        "terms_url": None,
        "privacy_url": None,
        "has_logo": False,
    }

    png_b64 = base64.b64encode(_make_png(32, 32)).decode("ascii")
    put_resp = client.put(
        "/agentcc/hosted-connect-settings/",
        data={
            "return_origins": ["https://app.acme.test"],
            "app": {
                "website": "https://acme.test",
                "terms_url": "https://acme.test/terms",
                "privacy_url": "https://acme.test/privacy",
                "logo_png": png_b64,
            },
        },
        format="json",
    )
    assert put_resp.status_code == 200
    result = put_resp.json()["result"]
    assert result["return_origins"] == ["https://app.acme.test"]
    assert result["app"]["website"] == "https://acme.test"
    assert result["app"]["terms_url"] == "https://acme.test/terms"
    assert result["app"]["privacy_url"] == "https://acme.test/privacy"
    assert result["app"]["has_logo"] is True

    # App client metadata, software statement, logo URL, and mark URL
    meta = connect.app_client_metadata(org, scopes=("read", "write"))
    assert meta["client_name"] == "Acme App"
    assert meta["client_uri"] == "https://acme.test"
    assert meta["tos_uri"] == "https://acme.test/terms"
    assert meta["policy_uri"] == "https://acme.test/privacy"
    assert meta["scope"] == "read write"
    assert meta["redirect_uris"] == [connect.hosted_callback_url()]
    assert meta["software_id"] == connect.app_software_id(org)
    assert meta["software_statement"].count(".") == 2

    cimd_url = connect.app_client_metadata_url(org, scopes=("read",))
    signed_client = cimd_url.rsplit("/", 1)[-1].removesuffix(".json")
    doc = connect.app_client_document(signed_client)
    assert doc is not None
    assert doc["client_id"] == cimd_url
    assert doc["client_name"] == "Acme App"

    # hosted_connect_client views serve document, logo, and monogram SVG
    rf = RequestFactory()
    doc_resp = hosted_connect_client.app_client_document(
        rf.get(f"/connect/clients/{signed_client}.json"), signed_client
    )
    assert doc_resp.status_code == 200
    assert json.loads(doc_resp.content)["client_id"] == cimd_url

    logo_url = connect.app_logo_url(org)
    assert logo_url is not None
    signed_logo = logo_url.rsplit("/", 1)[-1].removesuffix(".png")
    logo_resp = hosted_connect_client.app_logo(
        rf.get(f"/connect/app-logo/{signed_logo}.png"), signed_logo
    )
    assert logo_resp.status_code == 200
    assert logo_resp["Content-Type"] == "image/png"
    assert logo_resp.content.startswith(b"\x89PNG\r\n\x1a\n")

    mark_url = connect.app_mark_url(org)
    signed_mark = mark_url.rsplit("/", 1)[-1].removesuffix(".svg")
    mark_resp = hosted_connect_client.app_mark(
        rf.get(f"/connect/app-mark/{signed_mark}.svg"), signed_mark
    )
    assert mark_resp.status_code == 200
    assert mark_resp["Content-Type"] == "image/svg+xml"
    assert "AA" in mark_resp.content.decode("utf-8")

    # Invalid signed tokens return 404
    assert (
        hosted_connect_client.app_logo(
            rf.get("/connect/app-logo/tampered.png"), "tampered"
        ).status_code
        == 404
    )
    assert (
        hosted_connect_client.app_mark(
            rf.get("/connect/app-mark/tampered.svg"), "tampered"
        ).status_code
        == 404
    )
    assert (
        hosted_connect_client.app_client_document(
            rf.get("/connect/clients/tampered.json"), "tampered"
        ).status_code
        == 404
    )


def test_hosted_connect_link_mint_open_confirm_and_continue_flow(hosted_org):
    org, _owner, api_key = hosted_org
    client = _auth_client(api_key)
    hosted_connect.set_return_origins(org, ["https://app.acme.test"])

    mint_resp = client.post(
        "/agentcc/connect-links/",
        data={
            "external_user_id": "eu-42",
            "server_id": "linear",
            "return_url": "https://app.acme.test/integrations/return",
        },
        format="json",
    )
    assert mint_resp.status_code == 201
    minted = mint_resp.json()["result"]
    link_id = minted["link_id"]
    parsed = urlsplit(minted["url"])
    sealed_link = parse_qs(parsed.query)[hosted_connect.LINK_PARAM][0]

    # Browser opens start page (GET) -> returns HTML interstitial (does not spend link)
    browser = APIClient()
    start_get = browser.get(
        f"/agentcc/hosted-connect/{org.pk}/start/",
        {hosted_connect.LINK_PARAM: sealed_link},
    )
    assert start_get.status_code == 200
    assert b"Acme App" in start_get.content

    # Browser submits start form (POST) -> sets browser cookie and redirects with #connect_proof=...
    start_post = browser.post(
        f"/agentcc/hosted-connect/{org.pk}/start/",
        {hosted_connect.LINK_PARAM: sealed_link},
    )
    assert start_post.status_code == 303
    location = start_post["Location"]
    assert location.startswith("https://app.acme.test/integrations/return#")
    frag = parse_qs(urlsplit(location).fragment)
    proof = frag["connect_proof"][0]
    assert frag["link_id"][0] == link_id

    # Backend confirms link with wrong user -> 403/404 refused
    bad_confirm = client.post(
        f"/agentcc/connect-links/{link_id}/confirm/",
        data={"external_user_id": "other-user", "connect_proof": proof},
        format="json",
    )
    assert bad_confirm.status_code == 404

    # Backend confirms link with right user + proof -> 200
    confirm_resp = client.post(
        f"/agentcc/connect-links/{link_id}/confirm/",
        data={"external_user_id": "eu-42", "connect_proof": proof},
        format="json",
    )
    assert confirm_resp.status_code == 200
    assert confirm_resp.json()["result"] == {"confirmed": True}

    # Browser GETs continue page -> renders consent/continue interstitial
    cont_get = browser.get(f"/agentcc/hosted-connect/{org.pk}/{link_id}/continue/")
    assert cont_get.status_code == 200
    assert b"Acme App" in cont_get.content

    # Browser POSTs continue -> calls connect.start_end_user and redirects to vendor
    fake_start = connect.StartResult(
        authorize_url="https://vendor.linear.test/oauth/authorize?state=abc",
        cookie_name="__Host-agentcc_mcp_connect",
        cookie_value="cookie-val",
        max_age=600,
        connect_id="conn-1",
    )
    with patch.object(connect, "start_end_user", return_value=fake_start) as mock_start:
        cont_post = browser.post(
            f"/agentcc/hosted-connect/{org.pk}/{link_id}/continue/"
        )
    assert cont_post.status_code in (302, 303)
    assert cont_post["Location"] == fake_start.authorize_url
    assert mock_start.called


def test_end_user_oauth_complete_tokens_and_accounts_revoke(hosted_org):
    org, _owner, api_key = hosted_org
    hosted_connect.set_return_origins(org, ["https://app.acme.test"])

    end_user = AgentccEndUser.objects.create(organization=org, external_user_id="eu-99")
    now = timezone.now()
    link = AgentccEndUserConnectLink.objects.create(
        organization=org,
        end_user=end_user,
        server_id="linear",
        return_url="https://app.acme.test/return",
        expires_at=now + timedelta(minutes=10),
        used_at=now,
        confirmed_at=now,
    )

    # Create a pending end-user connect state
    state_val = "end-user-state-secret"
    cookie_val = "end-user-cookie-secret"
    state_row = AgentccMCPConnectState.objects.create(
        organization=org,
        user=None,
        end_user=end_user,
        link=link,
        server_id="linear",
        state_hash=connect._hash(state_val),
        cookie_hash=connect._hash(cookie_val),
        individual_authenticated=False,
        cancellation_generation=0,
        encrypted_verifier=encrypt_token("pkce-verifier"),
        issuer="https://auth.linear.test",
        token_endpoint="https://auth.linear.test/token",
        redirect_uri=connect.hosted_callback_url(),
        resource="https://mcp.linear.test/mcp",
        origin=connect.origin_of("https://mcp.linear.test/mcp"),
        client_id="client-1",
        client_kind=AgentccMCPConnectState.ClientKind.CIMD,
        client_auth="none",
        mode=AgentccMCPConnectState.Mode.END_USER,
        scopes=["read"],
        expires_at=now + timedelta(minutes=5),
    )

    id_tok = _jwt_with_claims(
        {
            "iss": "https://auth.linear.test",
            "aud": "client-1",
            "email": "sam@example.test",
        }
    )
    fake_tokens = connect._Tokens(
        access=connect.Sealed("eu-access-token"),
        refresh=connect.Sealed("eu-refresh-token"),
        expires_at=now + timedelta(hours=1),
        scopes=("read",),
        id_token=connect.Sealed(id_tok),
    )

    with (
        patch.object(connect, "_exchange_code", return_value=(fake_tokens, "ok")),
        patch.object(connect.gateway_credentials, "purge", return_value=True),
    ):
        result = connect.complete(
            {"state": state_val, "code": "auth-code-123"},
            {connect.cookie_name(state_val): cookie_val},
        )

    assert result.ok is True
    assert result.reason == "connected"
    assert result.end_user_org == "Acme App"
    assert result.end_user_account == "s***@example.test"
    assert result.return_to == "https://app.acme.test/"

    # End-user callback HTML page renders masked account and app return link
    html_resp = _end_user_callback_page(result, 200)
    assert html_resp.status_code == 200
    body_text = html_resp.content.decode("utf-8")
    assert "s***@example.test" in body_text
    assert "Acme App" in body_text

    # Internal token endpoint logic serves the end user's token
    req_body = {"org_id": str(org.pk), "end_user": "eu-99", "server_id": "linear"}
    assert tokens.valid_request(req_body) is True
    assert (
        tokens.valid_request({**req_body, "user_id": "1"}) is False
    )  # mutually exclusive

    answer = tokens.answer_request(req_body)
    assert answer.access is not None
    assert answer.access.reveal() == "eu-access-token"
    assert answer.outcome == "ok"

    # Unknown end user gets no_credential with no connect_hint
    missing_answer = tokens.end_user_token(str(org.pk), "eu-unknown", "linear")
    assert missing_answer.outcome == "no_credential"
    assert "connect_hint" not in missing_answer.body()

    # Accounts API lists and revokes end-user connections
    api_client = _auth_client(api_key)
    list_resp = api_client.get("/agentcc/end-users/accounts/")
    assert list_resp.status_code == 200
    listed = list_resp.json()["result"]
    assert listed["count"] == 1
    cred_id = listed["results"][0]["id"]
    assert listed["results"][0]["external_user_id"] == "eu-99"
    assert listed["results"][0]["server_id"] == "linear"

    user_list = api_client.get("/agentcc/end-users/eu-99/accounts/")
    assert user_list.status_code == 200
    assert user_list.json()["result"]["count"] == 1

    with patch.object(
        hosted_connect_accounts.cleanup, "finish", return_value=(True, True, False)
    ):
        del_resp = api_client.delete(f"/agentcc/end-users/accounts/{cred_id}/")
    assert del_resp.status_code == 200
    assert del_resp.json()["result"]["revoked"] == 1

    # After revoke, token fetch returns no_credential and list is empty
    after_revoke = tokens.end_user_token(str(org.pk), "eu-99", "linear")
    assert after_revoke.outcome == "no_credential"
    after_list = api_client.get("/agentcc/end-users/accounts/").json()["result"]
    assert after_list["count"] == 1
    assert after_list["results"][0]["status"] == "revoked"
    other_srv = api_client.get(
        "/agentcc/end-users/accounts/", {"server_id": "nonexistent"}
    ).json()["result"]
    assert other_srv["count"] == 0
    assert AgentccMCPCredential.objects.filter(
        pk=cred_id, status=AgentccMCPCredential.Status.REVOKED
    ).exists()
    assert not AgentccMCPConnectState.objects.filter(pk=state_row.pk).exists()


def test_hosted_mode_vendor_server_error_sets_end_user_retry(hosted_org):
    """Hosted end-user callback errors still attach end_user_retry when link is open."""
    from django.urls import reverse

    org, _owner, _api_key = hosted_org
    end_user = AgentccEndUser.objects.create(
        organization=org, external_user_id="eu-err"
    )
    now = timezone.now()
    link_cookie = "hosted-link-browser-cookie"
    link = AgentccEndUserConnectLink.objects.create(
        organization=org,
        end_user=end_user,
        server_id="linear",
        return_url="https://app.acme.test/return",
        expires_at=now + timedelta(minutes=10),
        used_at=now,
        confirmed_at=now,
        browser_hash=hosted_connect._hash(link_cookie),
    )

    state_val = "end-user-err-state"
    cookie_val = "end-user-err-cookie"
    AgentccMCPConnectState.objects.create(
        organization=org,
        user=None,
        end_user=end_user,
        link=link,
        server_id="linear",
        state_hash=connect._hash(state_val),
        cookie_hash=connect._hash(cookie_val),
        individual_authenticated=False,
        cancellation_generation=0,
        encrypted_verifier=encrypt_token("pkce-verifier"),
        issuer="https://auth.linear.test",
        token_endpoint="https://auth.linear.test/token",
        redirect_uri=connect.hosted_callback_url(),
        resource="https://mcp.linear.test/mcp",
        origin=connect.origin_of("https://mcp.linear.test/mcp"),
        client_id="client-1",
        client_kind=AgentccMCPConnectState.ClientKind.CIMD,
        client_auth="none",
        mode=AgentccMCPConnectState.Mode.END_USER,
        scopes=["read"],
        expires_at=now + timedelta(minutes=5),
    )

    result = connect.complete(
        {"state": state_val, "error": "server_error"},
        {
            connect.cookie_name(state_val): cookie_val,
            hosted_connect.cookie_name(link): link_cookie,
        },
    )

    expected_retry = reverse(
        "agentcc-hosted-connect-continue",
        kwargs={"org_id": str(org.pk), "link_id": str(link.pk)},
    )
    assert result.ok is False
    assert result.reason == "denied"
    assert result.end_user_retry == expected_retry
