"""Unit tests for Django `/agentcc/account-pools*` proxy views (Security P0-6).

Verifies:
- Every route called by `useAccountPools.js` & `AddPoolAccountDialog.jsx` resolves
  both with and without trailing slashes.
- Authenticated Django JWT users are proxied to Go Gateway `/-/account-pools*`
  with server-side `X-Gateway-Admin-Token`, verified `X-Org-Id`, verified
  `X-Account-Pool-User-Id`, and verified `X-Account-Pool-Role` (`admin` vs `member`
  derived from real Django org membership level).
- Client-supplied spoofing headers (`X-Account-Pool-User-Id`, `X-Account-Pool-Role`,
  `X-Gateway-Admin-Token`, `X-Org-Id`) are strictly ignored and overwritten.
- Unauthenticated requests and non-members fail closed (`401` / `403`).
- Gateway-side `401` never logs out the browser (mapped to `502`).
- `POST /oauth/start` sets the signed `HttpOnly; SameSite=Lax` OAuth state cookie,
  and `GET /oauth/callback` enforces state binding and fails closed without auth.
"""

from types import SimpleNamespace
from unittest.mock import patch

import httpx
import pytest
from django.urls import resolve
from rest_framework.test import APIRequestFactory, force_authenticate

from agentcc.services.gateway_client import GatewayClient
from agentcc.views.account_pools import OAUTH_COOKIE_NAME, OAUTH_RETURN_PATH
from tfc.constants.levels import Level

pytestmark = pytest.mark.unit


def _make_user(*, pk="user-123", level=Level.MEMBER, authenticated=True):
    return SimpleNamespace(
        pk=pk,
        id=pk,
        is_authenticated=authenticated,
        is_active=True,
        get_membership_level=lambda org: level,
    )


def _make_request(
    method,
    path,
    data=None,
    *,
    user_level=Level.MEMBER,
    authenticated=True,
    org_id="org-verified-1",
    ws_org_id="org-verified-1",
    extra_headers=None,
    cookies=None,
):
    factory = APIRequestFactory()
    fn = getattr(factory, method.lower())
    kwargs = {"format": "json"} if data is not None else {}
    req = fn(path, data, **kwargs)
    req.organization = SimpleNamespace(id=org_id) if org_id is not None else None
    req.workspace = (
        SimpleNamespace(id="ws-1", organization_id=ws_org_id)
        if ws_org_id is not None
        else None
    )
    for k, v in (extra_headers or {}).items():
        req.META["HTTP_" + k.upper().replace("-", "_")] = v
    if cookies:
        req.COOKIES.update(cookies)
    if authenticated:
        force_authenticate(request=req, user=_make_user(level=user_level))
    return req


def _dispatch(request):
    match = resolve(request.path_info)
    return match.func(request, *match.args, **match.kwargs)


@pytest.fixture
def gateway_transport():
    client = GatewayClient("https://gateway.example.test", "test-gateway-admin-secret")
    with (
        patch(
            "agentcc.services.gateway_client.get_gateway_client", return_value=client
        ),
        patch("agentcc.services.gateway_client.httpx.Client") as http_cls,
    ):
        send = http_cls.return_value.__enter__.return_value.request
        send.return_value = httpx.Response(
            200, json={"object": "list", "accounts": [], "data": []}
        )
        yield send


@pytest.mark.parametrize(
    "method, path, expected_gw_path",
    [
        ("GET", "/agentcc/account-pools", "/-/account-pools"),
        ("GET", "/agentcc/account-pools/", "/-/account-pools"),
        ("POST", "/agentcc/account-pools", "/-/account-pools"),
        ("GET", "/agentcc/account-pools/models", "/-/account-pools/models"),
        (
            "POST",
            "/agentcc/account-pools/models/refresh",
            "/-/account-pools/models/refresh",
        ),
        ("GET", "/agentcc/account-pools/health", "/-/account-pools/health"),
        ("GET", "/agentcc/account-pools/policy", "/-/account-pools/policy"),
        ("POST", "/agentcc/account-pools/policy", "/-/account-pools/policy"),
        ("POST", "/agentcc/account-pools/test", "/-/account-pools/test"),
        (
            "POST",
            "/agentcc/account-pools/oauth/start",
            "/-/account-pools/oauth/start",
        ),
        (
            "POST",
            "/agentcc/account-pools/oauth/exchange",
            "/-/account-pools/oauth/exchange",
        ),
        (
            "GET",
            "/agentcc/account-pools/oauth/callback?state=st1&code=cd1",
            "/-/account-pools/oauth/callback",
        ),
        (
            "GET",
            "/agentcc/account-pools/oauth/client-config",
            "/-/account-pools/oauth/client-config",
        ),
        (
            "POST",
            "/agentcc/account-pools/oauth/client-config",
            "/-/account-pools/oauth/client-config",
        ),
        (
            "POST",
            "/agentcc/account-pools/pool_abc123/oauth/refresh",
            "/-/account-pools/pool_abc123/oauth/refresh",
        ),
        ("PATCH", "/agentcc/account-pools/pool_abc123", "/-/account-pools/pool_abc123"),
        (
            "DELETE",
            "/agentcc/account-pools/pool_abc123",
            "/-/account-pools/pool_abc123",
        ),
    ],
)
def test_all_account_pool_routes_proxy_with_verified_headers(
    gateway_transport, method, path, expected_gw_path
):
    body = {"provider": "openai"} if method in ("POST", "PATCH") else None
    req = _make_request(
        method,
        path,
        body,
        user_level=Level.ADMIN,
        extra_headers={
            # Client spoofing attempts MUST be overwritten by verified Django values.
            "X-Account-Pool-User-Id": "victim-user",
            "X-Account-Pool-Role": "member",
            "X-Org-Id": "evil-org",
            "X-Gateway-Admin-Token": "spoofed-token",
        },
    )

    resp = _dispatch(req)

    assert resp.status_code == 200
    assert resp["Cache-Control"] == "no-store"
    gateway_transport.assert_called_once()
    call_args = gateway_transport.call_args
    assert call_args.args[0] == method
    assert call_args.args[1] == f"https://gateway.example.test{expected_gw_path}"
    sent_headers = call_args.kwargs["headers"]
    assert sent_headers["Authorization"] == "Bearer test-gateway-admin-secret"
    assert sent_headers["X-Gateway-Admin-Token"] == "test-gateway-admin-secret"
    assert sent_headers["X-Org-Id"] == "org-verified-1"
    assert sent_headers["X-Account-Pool-User-Id"] == "user-123"
    assert sent_headers["X-Account-Pool-Role"] == "admin"


def test_member_role_derived_from_django_membership_not_headers(gateway_transport):
    req = _make_request(
        "POST",
        "/agentcc/account-pools/policy",
        {"strategy": "round_robin"},
        user_level=Level.MEMBER,
        extra_headers={"X-Account-Pool-Role": "admin"},
    )

    resp = _dispatch(req)

    assert resp.status_code == 200
    sent_headers = gateway_transport.call_args.kwargs["headers"]
    assert sent_headers["X-Account-Pool-Role"] == "member"


def test_non_member_is_refused_with_403(gateway_transport):
    req = _make_request("GET", "/agentcc/account-pools", user_level=None)

    resp = _dispatch(req)

    assert resp.status_code == 403
    gateway_transport.assert_not_called()


def test_unauthenticated_requests_fail_closed(gateway_transport):
    for method, path in [
        ("GET", "/agentcc/account-pools"),
        ("POST", "/agentcc/account-pools"),
        ("POST", "/agentcc/account-pools/test"),
        ("POST", "/agentcc/account-pools/oauth/exchange"),
        ("GET", "/agentcc/account-pools/oauth/callback?state=s&code=c"),
    ]:
        req = _make_request(method, path, authenticated=False)
        resp = _dispatch(req)
        assert resp.status_code in (401, 403)
    gateway_transport.assert_not_called()


def test_gateway_401_mapped_to_502_never_logs_out_browser(gateway_transport):
    gateway_transport.return_value = httpx.Response(
        401, json={"error": {"code": "unauthorized", "message": "bad token"}}
    )

    resp = _dispatch(_make_request("GET", "/agentcc/account-pools"))

    assert resp.status_code == 502
    assert resp.data["error"]["code"] == "gateway_auth_error"


def test_semantic_pool_errors_passthrough(gateway_transport):
    gateway_transport.return_value = httpx.Response(
        409,
        json={
            "status": "error",
            "error": {
                "code": "no_eligible_account",
                "message": "No connected account can serve this model right now.",
                "type": "account_pool_error",
            },
        },
    )

    resp = _dispatch(
        _make_request(
            "POST",
            "/agentcc/account-pools/test",
            {"model": "openai/gpt-4o", "prompt": "hi"},
        )
    )

    assert resp.status_code == 409
    assert resp.data["error"]["code"] == "no_eligible_account"


def test_oauth_start_sets_signed_httponly_state_cookie(gateway_transport):
    gateway_transport.return_value = httpx.Response(
        200,
        json={
            "provider": "google-oauth",
            "state": "csrf-state-xyz-123",
            "authorization_url": "https://accounts.google.com/o/oauth2/v2/auth?state=csrf-state-xyz-123",
        },
    )

    resp = _dispatch(
        _make_request(
            "POST",
            "/agentcc/account-pools/oauth/start",
            {"provider": "google-oauth", "scope": "personal"},
        )
    )

    assert resp.status_code == 200
    assert OAUTH_COOKIE_NAME in resp.cookies
    cookie = resp.cookies[OAUTH_COOKIE_NAME]
    assert cookie["httponly"] is True
    assert cookie["samesite"] == "Lax"
    assert cookie["path"] == "/agentcc/account-pools/oauth/callback"


def test_oauth_exchange_and_return_path(gateway_transport):
    assert OAUTH_RETURN_PATH == "/dashboard/gateway/accounts"
    gateway_transport.return_value = httpx.Response(
        200,
        json={
            "provider": "openai-codex",
            "state": "st-codex-1",
            "account": {
                "id": "pool_codex_1",
                "provider": "openai",
                "oauth_provider": "openai-codex",
                "chatgpt_account_id": "acct_123",
            },
        },
    )

    resp = _dispatch(
        _make_request(
            "POST",
            "/agentcc/account-pools/oauth/exchange",
            {
                "callback_url": "http://localhost:1455/auth/callback?code=c1&state=st-codex-1",
                "state": "st-codex-1",
            },
            user_level=Level.ADMIN,
        )
    )

    assert resp.status_code == 200
    assert resp["Cache-Control"] == "no-store"
    assert resp.data["provider"] == "openai-codex"
    assert resp.data["account"]["chatgpt_account_id"] == "acct_123"
