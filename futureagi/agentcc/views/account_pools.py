"""Authenticated Django proxy views for Connected Accounts (`/agentcc/account-pools*`).

The browser authenticates to Django using its Future AGI JWT session. Django
verifies the user's session, organization/workspace membership, and live org
role (`admin` vs `member` from `may_change_gateway`), strips any client-supplied
spoofing headers, and forwards requests server-to-server to the Go AI Gateway's
admin-authenticated `/-/account-pools*` endpoints with `X-Gateway-Admin-Token`,
`X-Org-Id`, `X-Account-Pool-User-Id`, and `X-Account-Pool-Role`.

For browser OAuth2 PKCE redirects to `GET /agentcc/account-pools/oauth/callback`
(which carry no `Authorization` header), `POST /oauth/start` sets a short-lived
signed `HttpOnly; SameSite=Lax` cookie binding `(state, org_id, user_id)` so
the callback can verify CSRF state and live Django org membership securely.
"""

import hmac
import ipaddress
import re
from urllib.parse import urlparse

import structlog
from django.conf import settings
from django.core import signing
from django.http import HttpResponseRedirect
from rest_framework import status
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from agentcc.permissions import may_change_gateway
from agentcc.services import account_pool_persistence, gateway_client

logger = structlog.get_logger(__name__)

ACCOUNT_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,128}$")
OAUTH_COOKIE_NAME = "_fa_ap_oauth"
OAUTH_COOKIE_SALT = "agentcc.account_pools.oauth.v1"
OAUTH_COOKIE_MAX_AGE = 600  # 10 minutes, matching Go OAuthManager defaultStateTTL
OAUTH_RETURN_PATH = "/dashboard/gateway/accounts"

_LIST_QUERY_PARAMS = ("scope", "provider", "status")
_CALLBACK_QUERY_PARAMS = ("state", "code", "error")
_PASSTHROUGH_ERROR_STATUSES = frozenset({400, 403, 404, 409, 429, 502, 503, 504})
_ALLOWED_OAUTH_AUTH_TYPES = frozenset({"oauth", "oauth2", "oidc"})
_TEST_RUN_TIMEOUT = 20.0
_DEFAULT_TIMEOUT = 15.0


def _is_oauth_auth_type(raw_auth_type) -> bool:
    return str(raw_auth_type or "").strip().lower() in _ALLOWED_OAUTH_AUTH_TYPES


def _enrich_and_filter_accounts_response(resp, *, user_id: str, role: str) -> None:
    """Filter out legacy non-OAuth accounts and enrich owner email for authorized viewers."""
    if resp.status_code != status.HTTP_200_OK or not isinstance(resp.data, dict):
        return
    raw_accounts = resp.data.get("accounts")
    if not isinstance(raw_accounts, list):
        raw_accounts = resp.data.get("data")
    if not isinstance(raw_accounts, list):
        return

    filtered = [
        dict(acct)
        for acct in raw_accounts
        if isinstance(acct, dict) and _is_oauth_auth_type(acct.get("auth_type"))
    ]

    # Enrich missing owner email ONLY for workspace admins or the account's own user
    # (strictly preserving Red-Team F7 privacy for other non-admin workspace members).
    owner_ids_needed = {
        str(acct.get("owner_user_id") or "").strip()
        for acct in filtered
        if not str(acct.get("email") or "").strip()
        and str(acct.get("owner_user_id") or "").strip()
        and (role == "admin" or str(acct.get("owner_user_id") or "").strip() == user_id)
    }
    owner_emails: dict[str, str] = {}
    if owner_ids_needed:
        try:
            from accounts.models import User  # noqa: PLC0415

            for pk, email in User.objects.filter(pk__in=owner_ids_needed).values_list(
                "pk", "email"
            ):
                if email:
                    owner_emails[str(pk)] = str(email).strip()
        except Exception:
            owner_emails = {}

    for acct in filtered:
        if not str(acct.get("email") or "").strip():
            owner_pk = str(acct.get("owner_user_id") or "").strip()
            if owner_pk and owner_pk in owner_emails and (
                role == "admin" or owner_pk == user_id
            ):
                acct["email"] = owner_emails[owner_pk]

    if "accounts" in resp.data:
        resp.data["accounts"] = filtered
    if "data" in resp.data:
        resp.data["data"] = filtered


def _pool_error(http_status, code, message, extra=None):
    payload = {
        "error": {
            "code": code,
            "message": message,
            "type": "account_pool_error",
        }
    }
    if extra:
        payload.update(extra)
    resp = Response(payload, status=http_status)
    resp["Cache-Control"] = "no-store"
    return resp


def _safe_gateway_error(http_status, body):
    """Map an upstream Go Gateway error response without leaking internals or
    triggering browser session logout on a gateway-side 401."""
    if http_status == status.HTTP_401_UNAUTHORIZED:
        return _pool_error(
            status.HTTP_502_BAD_GATEWAY,
            "gateway_auth_error",
            "Connected Accounts gateway authentication failed. Contact your administrator.",
        )
    if (
        http_status in _PASSTHROUGH_ERROR_STATUSES
        and isinstance(body, dict)
        and isinstance(body.get("error"), dict)
        and body["error"].get("type") == "account_pool_error"
    ):
        resp = Response(body, status=http_status)
        resp["Cache-Control"] = "no-store"
        return resp
    if http_status == status.HTTP_503_SERVICE_UNAVAILABLE:
        return _pool_error(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            "pool_unavailable",
            "Connected Accounts are temporarily unavailable.",
        )
    if http_status == status.HTTP_504_GATEWAY_TIMEOUT:
        return _pool_error(
            status.HTTP_504_GATEWAY_TIMEOUT,
            "timeout",
            "Connected Accounts request timed out.",
        )
    return _pool_error(
        status.HTTP_502_BAD_GATEWAY,
        "gateway_error",
        "Connected Accounts gateway request failed.",
    )


def _verified_caller_context(request):
    """Verify the authenticated Django user, org/workspace context, and live org role.

    Returns ``((org_id, user_id, role), None)`` on success, or ``(None, Response)`` on refusal.
    """
    user = getattr(request, "user", None)
    if user is None or not getattr(user, "is_authenticated", False):
        return None, _pool_error(
            status.HTTP_401_UNAUTHORIZED,
            "unauthorized",
            "Authentication required.",
        )
    org = getattr(request, "organization", None)
    if org is None or getattr(org, "id", None) is None:
        return None, _pool_error(
            status.HTTP_400_BAD_REQUEST,
            "invalid_request",
            "Organization context is required.",
        )
    workspace = getattr(request, "workspace", None)
    if workspace is not None:
        ws_org_id = getattr(workspace, "organization_id", None)
        if ws_org_id is not None and str(ws_org_id) != str(org.id):
            return None, _pool_error(
                status.HTTP_400_BAD_REQUEST,
                "invalid_request",
                "Organization and workspace context mismatch.",
            )
    get_level = getattr(user, "get_membership_level", None)
    if callable(get_level):
        level = get_level(org)
        if level is None:
            return None, _pool_error(
                status.HTTP_403_FORBIDDEN,
                "forbidden",
                "You are not a member of this organization.",
            )
    user_id = getattr(user, "pk", None) or getattr(user, "id", None)
    if not user_id:
        return None, _pool_error(
            status.HTTP_401_UNAUTHORIZED,
            "unauthorized",
            "Authenticated user identity is required.",
        )
    role = "admin" if may_change_gateway(user, org) else "member"
    return (str(org.id), str(user_id), role), None


def _proxy_headers(org_id, user_id, role):
    return {
        "X-Org-Id": org_id,
        "X-Account-Pool-User-Id": user_id,
        "X-Account-Pool-Role": role,
    }


def _forward_to_gateway(
    method,
    gateway_path,
    *,
    org_id,
    user_id,
    role,
    params=None,
    json_body=None,
    timeout=_DEFAULT_TIMEOUT,
):
    client = gateway_client.get_gateway_client()
    try:
        gw_status, body = client.account_pools_request(
            method,
            gateway_path,
            headers=_proxy_headers(org_id, user_id, role),
            params=params,
            json_body=json_body,
            timeout=timeout,
        )
    except gateway_client.GatewayClientError as exc:
        if exc.status_code == status.HTTP_504_GATEWAY_TIMEOUT:
            return _pool_error(
                status.HTTP_504_GATEWAY_TIMEOUT,
                "timeout",
                "Connected Accounts gateway request timed out.",
            )
        return _pool_error(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            "pool_unavailable",
            "Connected Accounts gateway is temporarily unavailable.",
        )
    except Exception:
        logger.exception("account_pools_proxy_failed", path=gateway_path, method=method)
        return _pool_error(
            status.HTTP_502_BAD_GATEWAY,
            "gateway_error",
            "Connected Accounts gateway request failed.",
        )

    if 200 <= gw_status < 300:
        if not isinstance(body, (dict, list)):
            return _pool_error(
                status.HTTP_502_BAD_GATEWAY,
                "invalid_gateway_response",
                "Connected Accounts gateway returned an unexpected response.",
            )
        resp = Response(body, status=gw_status)
        resp["Cache-Control"] = "no-store"
        return resp
    return _safe_gateway_error(gw_status, body)


def _json_body(request):
    data = request.data
    if isinstance(data, dict):
        return data
    return {}


class _AccountPoolsBaseView(APIView):
    permission_classes = [IsAuthenticated]

    def _proxy(
        self,
        request,
        method,
        gateway_path,
        *,
        params=None,
        json_body=None,
        timeout=_DEFAULT_TIMEOUT,
    ):
        caller, err_resp = _verified_caller_context(request)
        if err_resp is not None:
            return err_resp
        org_id, user_id, role = caller
        return _forward_to_gateway(
            method,
            gateway_path,
            org_id=org_id,
            user_id=user_id,
            role=role,
            params=params,
            json_body=json_body,
            timeout=timeout,
        )


_BLOCKED_BASE_URL_HOSTS = frozenset(
    {
        "localhost",
        "localhost.localdomain",
        "metadata.google.internal",
        "metadata",
        "instance-data",
    }
)


def _validate_account_pool_base_url(raw_url: str) -> str | None:
    """Validate that a Connected Account base_url uses public HTTPS only.

    Returns an error message string if invalid/unsafe, or None when valid.
    """
    parsed = urlparse(raw_url)
    if parsed.scheme.lower() != "https":
        return "base_url must use the https scheme."
    host = (parsed.hostname or "").strip().lower().rstrip(".")
    if not host:
        return "base_url must include a valid hostname."
    if host in _BLOCKED_BASE_URL_HOSTS or host.endswith(".local") or host.endswith(".internal"):
        return "base_url host is not allowed."
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        ip = None
    if ip is not None and (
        ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_multicast
        or ip.is_reserved
        or ip.is_unspecified
    ):
        return "base_url must not point to a private, loopback, or metadata IP address."
    return None


class AccountPoolsCollectionView(_AccountPoolsBaseView):
    """GET/POST /agentcc/account-pools"""

    def get(self, request):
        params = {
            k: request.query_params.get(k)
            for k in _LIST_QUERY_PARAMS
            if request.query_params.get(k)
        }
        caller, err_resp = _verified_caller_context(request)
        if err_resp is not None:
            return err_resp
        org_id, user_id, role = caller
        resp = _forward_to_gateway(
            "GET",
            "/-/account-pools",
            org_id=org_id,
            user_id=user_id,
            role=role,
            params=params or None,
        )
        if (
            resp.status_code == status.HTTP_200_OK
            and not params
            and account_pool_persistence.maybe_rehydrate_on_read(
                org_id, gateway_body=resp.data
            )
        ):
            resp = _forward_to_gateway(
                "GET",
                "/-/account-pools",
                org_id=org_id,
                user_id=user_id,
                role=role,
                params=None,
            )
        _enrich_and_filter_accounts_response(resp, user_id=user_id, role=role)
        return resp

    def post(self, request):
        caller, err_resp = _verified_caller_context(request)
        if err_resp is not None:
            return err_resp
        org_id, user_id, role = caller
        body = _json_body(request)
        if str(body.get("api_key") or "").strip() or not _is_oauth_auth_type(
            body.get("auth_type")
        ):
            return _pool_error(
                status.HTTP_400_BAD_REQUEST,
                "oauth_only_required",
                "Connected Accounts only supports OAuth subscriptions; manage API keys on Gateway Providers.",
            )
        if "base_url" in body and body.get("base_url") is not None:
            raw_base = str(body.get("base_url") or "").strip()
            if raw_base:
                base_err = _validate_account_pool_base_url(raw_base)
                return _pool_error(
                    status.HTTP_400_BAD_REQUEST,
                    "invalid_request",
                    base_err or "base_url override is not allowed for OAuth accounts.",
                )
        resp = _forward_to_gateway(
            "POST",
            "/-/account-pools",
            org_id=org_id,
            user_id=user_id,
            role=role,
            json_body=body,
        )
        if 200 <= resp.status_code < 300:
            account_pool_persistence.record_account_created(
                org_id, user_id, body, resp.data
            )
        return resp


class AccountPoolsDetailView(_AccountPoolsBaseView):
    """PATCH/DELETE /agentcc/account-pools/<account_id>"""

    def _validate_id(self, account_id):
        if not account_id or not ACCOUNT_ID_RE.fullmatch(account_id):
            return _pool_error(
                status.HTTP_400_BAD_REQUEST,
                "invalid_request",
                "Invalid account id.",
            )
        return None

    def patch(self, request, account_id):
        if err := self._validate_id(account_id):
            return err
        caller, err_resp = _verified_caller_context(request)
        if err_resp is not None:
            return err_resp
        org_id, user_id, role = caller
        body = _json_body(request)

        # Defense-in-depth (RT-01 + OAuth-only): Connected Accounts never accepts
        # API keys or custom base_url overrides. Preserve owner-only 403 before
        # returning 400 on base_url repoint attempts.
        if "base_url" in body and body.get("base_url") is not None:
            new_base = str(body.get("base_url") or "").strip()
            if new_base:
                base_err = _validate_account_pool_base_url(new_base)
                if base_err:
                    return _pool_error(
                        status.HTTP_400_BAD_REQUEST,
                        "invalid_request",
                        base_err,
                    )
            stored = account_pool_persistence.lookup_account_owner_and_base_url(
                org_id, account_id
            )
            stored_owner, stored_base = stored if stored is not None else ("", None)
            is_changing = stored_base is None or new_base != stored_base.strip()
            if is_changing:
                if stored_owner and stored_owner != user_id:
                    logger.warning(
                        "account_pool_base_url_repoint_denied",
                        org_id=org_id,
                        account_id=account_id,
                        actor_user_id=user_id,
                    )
                    return _pool_error(
                        status.HTTP_403_FORBIDDEN,
                        "forbidden",
                        "Only the account owner may change base_url.",
                    )
                return _pool_error(
                    status.HTTP_400_BAD_REQUEST,
                    "invalid_request",
                    "base_url override is not allowed for OAuth accounts.",
                )

        if "api_key" in body and body.get("api_key") is not None:
            return _pool_error(
                status.HTTP_400_BAD_REQUEST,
                "oauth_only_required",
                "API keys are not supported on Connected Accounts; manage API keys on Gateway Providers.",
            )

        resp = _forward_to_gateway(
            "PATCH",
            f"/-/account-pools/{account_id}",
            org_id=org_id,
            user_id=user_id,
            role=role,
            json_body=body,
        )
        if 200 <= resp.status_code < 300:
            account_pool_persistence.record_account_updated(
                org_id, account_id, body, resp.data
            )
        return resp

    def delete(self, request, account_id):
        if err := self._validate_id(account_id):
            return err
        caller, err_resp = _verified_caller_context(request)
        if err_resp is not None:
            return err_resp
        org_id, user_id, role = caller
        resp = _forward_to_gateway(
            "DELETE",
            f"/-/account-pools/{account_id}",
            org_id=org_id,
            user_id=user_id,
            role=role,
        )
        if 200 <= resp.status_code < 300:
            account_pool_persistence.record_account_deleted(org_id, account_id)
        return resp


class AccountPoolsModelsView(_AccountPoolsBaseView):
    """GET /agentcc/account-pools/models"""

    def get(self, request):
        return self._proxy(request, "GET", "/-/account-pools/models")


class AccountPoolsModelsRefreshView(_AccountPoolsBaseView):
    """POST /agentcc/account-pools/models/refresh"""

    def post(self, request):
        return self._proxy(
            request, "POST", "/-/account-pools/models/refresh", json_body={}
        )


class AccountPoolsHealthView(_AccountPoolsBaseView):
    """GET /agentcc/account-pools/health"""

    def get(self, request):
        return self._proxy(request, "GET", "/-/account-pools/health")


class AccountPoolsPolicyView(_AccountPoolsBaseView):
    """GET/POST /agentcc/account-pools/policy"""

    def get(self, request):
        caller, err_resp = _verified_caller_context(request)
        if err_resp is not None:
            return err_resp
        org_id, user_id, role = caller
        resp = _forward_to_gateway(
            "GET",
            "/-/account-pools/policy",
            org_id=org_id,
            user_id=user_id,
            role=role,
        )
        if (
            resp.status_code == status.HTTP_200_OK
            and isinstance(resp.data, dict)
            and account_pool_persistence.maybe_rehydrate_on_read(
                org_id, gateway_body={"policy": resp.data}
            )
        ):
            resp = _forward_to_gateway(
                "GET",
                "/-/account-pools/policy",
                org_id=org_id,
                user_id=user_id,
                role=role,
            )
        return resp

    def post(self, request):
        caller, err_resp = _verified_caller_context(request)
        if err_resp is not None:
            return err_resp
        org_id, user_id, role = caller
        body = _json_body(request)
        resp = _forward_to_gateway(
            "POST",
            "/-/account-pools/policy",
            org_id=org_id,
            user_id=user_id,
            role=role,
            json_body=body,
        )
        if 200 <= resp.status_code < 300:
            account_pool_persistence.record_policy_updated(org_id, body, resp.data)
        return resp


class AccountPoolsTestView(_AccountPoolsBaseView):
    """POST /agentcc/account-pools/test"""

    def post(self, request):
        return self._proxy(
            request,
            "POST",
            "/-/account-pools/test",
            json_body=_json_body(request),
            timeout=_TEST_RUN_TIMEOUT,
        )


class AccountPoolsOAuthClientConfigView(_AccountPoolsBaseView):
    """GET/POST /agentcc/account-pools/oauth/client-config"""

    def get(self, request):
        caller, err_resp = _verified_caller_context(request)
        if err_resp is not None:
            return err_resp
        org_id, user_id, role = caller
        resp = _forward_to_gateway(
            "GET",
            "/-/account-pools/oauth/client-config",
            org_id=org_id,
            user_id=user_id,
            role=role,
        )
        if (
            resp.status_code == status.HTTP_200_OK
            and account_pool_persistence.maybe_rehydrate_on_read(
                org_id, gateway_body=resp.data
            )
        ):
            resp = _forward_to_gateway(
                "GET",
                "/-/account-pools/oauth/client-config",
                org_id=org_id,
                user_id=user_id,
                role=role,
            )
        return resp

    def post(self, request):
        caller, err_resp = _verified_caller_context(request)
        if err_resp is not None:
            return err_resp
        org_id, user_id, role = caller
        body = _json_body(request)
        resp = _forward_to_gateway(
            "POST",
            "/-/account-pools/oauth/client-config",
            org_id=org_id,
            user_id=user_id,
            role=role,
            json_body=body,
        )
        if 200 <= resp.status_code < 300:
            account_pool_persistence.record_oauth_client_config(org_id, body)
        return resp


class AccountPoolsOAuthRefreshView(_AccountPoolsBaseView):
    """POST /agentcc/account-pools/<account_id>/oauth/refresh"""

    def post(self, request, account_id):
        if not account_id or not ACCOUNT_ID_RE.fullmatch(account_id):
            return _pool_error(
                status.HTTP_400_BAD_REQUEST,
                "invalid_request",
                "Invalid account id.",
            )
        return self._proxy(
            request,
            "POST",
            f"/-/account-pools/{account_id}/oauth/refresh",
            json_body={},
        )


class AccountPoolsOAuthStartView(_AccountPoolsBaseView):
    """POST /agentcc/account-pools/oauth/start"""

    def post(self, request):
        caller, err_resp = _verified_caller_context(request)
        if err_resp is not None:
            return err_resp
        org_id, user_id, role = caller
        resp = _forward_to_gateway(
            "POST",
            "/-/account-pools/oauth/start",
            org_id=org_id,
            user_id=user_id,
            role=role,
            json_body=_json_body(request),
        )
        if resp.status_code == status.HTTP_200_OK and isinstance(resp.data, dict):
            oauth_state = resp.data.get("state")
            if isinstance(oauth_state, str) and oauth_state:
                signer = signing.TimestampSigner(salt=OAUTH_COOKIE_SALT)
                cookie_val = signer.sign_object(
                    {
                        "state": oauth_state,
                        "org_id": org_id,
                        "user_id": user_id,
                    }
                )
                resp.set_cookie(
                    OAUTH_COOKIE_NAME,
                    cookie_val,
                    max_age=OAUTH_COOKIE_MAX_AGE,
                    path="/agentcc/account-pools/oauth/callback",
                    httponly=True,
                    secure=request.is_secure() or not getattr(settings, "DEBUG", False),
                    samesite="Lax",
                )
        return resp


class AccountPoolOAuthExchangeView(_AccountPoolsBaseView):
    """POST /agentcc/account-pools/oauth/exchange

    Completes a PKCE OAuth flow (e.g., official OpenAI Codex localhost:1455
    callback paste or explicit `{state, code}`) via the Go Gateway.
    """

    def post(self, request):
        caller, err_resp = _verified_caller_context(request)
        if err_resp is not None:
            return err_resp
        org_id, user_id, role = caller
        resp = _forward_to_gateway(
            "POST",
            "/-/account-pools/oauth/exchange",
            org_id=org_id,
            user_id=user_id,
            role=role,
            json_body=_json_body(request),
        )
        if 200 <= resp.status_code < 300:
            account_pool_persistence.record_account_created(
                org_id, user_id, {}, resp.data
            )
        return resp


def _resolve_oauth_cookie_caller(request, state_param):
    """Verify the signed browser OAuth callback cookie and live Django DB membership."""
    raw_cookie = request.COOKIES.get(OAUTH_COOKIE_NAME, "")
    if not raw_cookie or not state_param:
        return None
    signer = signing.TimestampSigner(salt=OAUTH_COOKIE_SALT)
    try:
        payload = signer.unsign_object(raw_cookie, max_age=OAUTH_COOKIE_MAX_AGE)
    except (signing.BadSignature, signing.SignatureExpired, ValueError, TypeError):
        return None
    if not isinstance(payload, dict):
        return None
    expected_state = payload.get("state")
    org_id = payload.get("org_id")
    user_id = payload.get("user_id")
    if (
        not isinstance(expected_state, str)
        or not isinstance(org_id, str)
        or not isinstance(user_id, str)
        or not hmac.compare_digest(expected_state, state_param)
    ):
        return None

    from accounts.models import Organization, User  # noqa: PLC0415

    user = User.objects.filter(pk=user_id, is_active=True).first()
    org = Organization.objects.filter(pk=org_id).first()
    if user is None or org is None:
        return None
    if user.get_membership_level(org) is None:
        return None
    role = "admin" if may_change_gateway(user, org) else "member"
    return str(org.id), str(user.pk), role


class AccountPoolsOAuthCallbackView(APIView):
    """GET /agentcc/account-pools/oauth/callback

    Accepts either:
    1. An authenticated JWT request (returns JSON directly), OR
    2. A browser OAuth provider redirect carrying the signed `_fa_ap_oauth` cookie
       bound to `state` (re-verifies live DB org membership, exchanges the code
       via Go Gateway, clears the cookie, and redirects back to the UI).
    Always fails closed with 401 when neither verified identity is present.
    """

    permission_classes = [AllowAny]

    def get(self, request):
        params = {
            k: request.query_params.get(k)
            for k in _CALLBACK_QUERY_PARAMS
            if request.query_params.get(k)
        }
        is_browser_redirect = (
            not request.headers.get("Authorization")
            and "text/html" in request.headers.get("Accept", "")
            and "application/json" not in request.headers.get("Accept", "")
        )

        if getattr(getattr(request, "user", None), "is_authenticated", False):
            caller, err_resp = _verified_caller_context(request)
            if err_resp is not None:
                return err_resp
            org_id, user_id, role = caller
        else:
            cookie_caller = _resolve_oauth_cookie_caller(
                request, params.get("state", "")
            )
            if cookie_caller is None:
                return _pool_error(
                    status.HTTP_401_UNAUTHORIZED,
                    "unauthorized",
                    "Authentication or valid OAuth session cookie is required.",
                )
            org_id, user_id, role = cookie_caller

        resp = _forward_to_gateway(
            "GET",
            "/-/account-pools/oauth/callback",
            org_id=org_id,
            user_id=user_id,
            role=role,
            params=params or None,
        )
        if 200 <= resp.status_code < 300:
            account_pool_persistence.record_account_created(
                org_id, user_id, {}, resp.data
            )

        if is_browser_redirect:
            outcome = "connected" if resp.status_code == status.HTTP_200_OK else "error"
            sep = "&" if "?" in OAUTH_RETURN_PATH else "?"
            redirect_resp = HttpResponseRedirect(
                f"{OAUTH_RETURN_PATH}{sep}oauth={outcome}"
            )
            redirect_resp["Cache-Control"] = "no-store"
            redirect_resp["Referrer-Policy"] = "no-referrer"
            redirect_resp.delete_cookie(
                OAUTH_COOKIE_NAME, path="/agentcc/account-pools/oauth/callback"
            )
            return redirect_resp

        resp.delete_cookie(
            OAUTH_COOKIE_NAME, path="/agentcc/account-pools/oauth/callback"
        )
        return resp
