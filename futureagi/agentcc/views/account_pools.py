"""OAuth-only Connected Accounts proxy & Codex OAuth views (`/agentcc/account-pools*`)."""

import hmac
import json
import re
from typing import Any, Literal
from urllib.parse import urlsplit
from uuid import UUID

import structlog
from django.conf import settings
from django.core import signing
from django.core.exceptions import ValidationError
from django.db import DatabaseError
from django.http import HttpResponseRedirect, JsonResponse
from django.views.decorators.csrf import csrf_exempt
from drf_yasg.utils import swagger_auto_schema
from rest_framework import status
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.renderers import JSONRenderer
from rest_framework.response import Response
from rest_framework.views import APIView

from accounts.permissions import refuse_support_session
from accounts.utils import get_request_organization
from agentcc import permissions as agentcc_perms
from agentcc.admin_token import insecure_admin_token_allowed, usable_admin_token
from agentcc.permissions import RefusesSupportWritesMixin
from agentcc.serializers.account_pools import (
    AccountPoolCreateRequestSerializer,
    AccountPoolLimitResetConsumeRequestSerializer,
    AccountPoolLimitResetResultSerializer,
    AccountPoolLimitResetStatusSerializer,
    AccountPoolMutationResponseSerializer,
    AccountPoolOAuthCallbackQuerySerializer,
    AccountPoolOAuthCallbackResponseSerializer,
    AccountPoolOAuthClientConfigListResponseSerializer,
    AccountPoolOAuthClientConfigRequestSerializer,
    AccountPoolOAuthClientConfigResponseSerializer,
    AccountPoolOAuthExchangeRequestSerializer,
    AccountPoolOAuthStartRequestSerializer,
    AccountPoolOAuthStartResponseSerializer,
    AccountPoolPolicyRequestSerializer,
    AccountPoolPolicyResponseSerializer,
    AccountPoolRefreshResponseSerializer,
    AccountPoolsHealthResponseSerializer,
    AccountPoolsListResponseSerializer,
    AccountPoolsModelsRefreshResponseSerializer,
    AccountPoolsModelsResponseSerializer,
    AccountPoolTestRequestSerializer,
    AccountPoolTestResponseSerializer,
    AccountPoolUpdateRequestSerializer,
    AccountPoolUsageSnapshotSerializer,
)
from agentcc.serializers.contracts import AgentccEmptyRequestSerializer
from agentcc.services import gateway_client
from agentcc.services.account_pool_persistence import (
    CODEX_SHARING_POLICY_KEY,
    export_internal_rehydration_state,
    gateway_policy_payload,
    get_persisted_pool_policy,
    list_persisted_accounts,
    list_persisted_oauth_client_configs,
    persist_account_record,
    persist_oauth_client_config,
    persist_pool_policy,
    rehydrate_oauth_configs_to_gateway,
    rehydrate_org_accounts_to_gateway,
    rehydrate_org_policy_to_gateway,
    soft_delete_persisted_account,
    strip_polluted_fallback_user_models,
    update_persisted_account,
)
from agentcc.services.gateway_client import GatewayClientError
from tfc.constants.levels import Level
from tfc.utils.api_contracts import validated_request

logger = structlog.get_logger(__name__)

_SAFE_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,128}$")
_OAUTH_AUTH_TYPES = frozenset({"oauth", "oauth2", "oauth_pkce", "oidc"})
CODEX_OAUTH_DEFAULTS = {
    "provider": "openai-codex",
    "auth_url": "https://auth.openai.com/oauth/authorize",
    "token_url": "https://auth.openai.com/oauth/token",
    "scopes": ["openid", "profile", "email", "offline_access"],
}
_CODEX_PROVIDERS = frozenset({"codex", "openai-codex", "chatgpt"})
_NON_OAUTH_CREDENTIAL_KEYS = frozenset(
    {"api_key", "apikey", "key", "secret_key", "client_secret"}
)
_OAUTH_TOKEN_KEYS = ("access_token", "refresh_token")
OAUTH_COOKIE_NAME = "_fa_ap_oauth"
OAUTH_COOKIE_SALT = "agentcc.account_pools.oauth.v1"
OAUTH_COOKIE_MAX_AGE = 600
OAUTH_RETURN_PATH = "/dashboard/gateway/accounts"

# A row refresh renews the sign-in and then asks the provider twice.
ACCOUNT_REFRESH_TIMEOUT_SEC = 30.0
# The gateway waits up to 25 seconds for the provider, after reading its credits.
LIMIT_RESET_CONSUME_TIMEOUT_SEC = 40.0
_LIMIT_RESET_OUTCOMES = frozenset(
    {
        "reset",
        "already_redeemed",
        "nothing_to_reset",
        "no_credit",
        "refused",
        "reauth_required",
        "unconfirmed",
    }
)
# Codes of a 503 that say the provider was not asked.
_LIMIT_RESET_NOT_SENT = frozenset({"gateway_unavailable", "reset_not_started"})
_LIMIT_RESET_FIELDS = (
    "supported",
    "state",
    "can_reset",
    "available_count",
    "next_expires_at",
    "next_available_at",
    "synced_at",
)
# A credit's ID stays on the server.
_LIMIT_RESET_CREDIT_FIELDS = ("type", "status", "granted_at", "expires_at", "title")


def _pool_error(http_status, code, message):
    resp = Response(
        {
            "type": "api_error",
            "code": code,
            "detail": message,
            "error": {"code": code, "message": message},
        },
        status=http_status,
    )
    resp["X-Content-Type-Options"] = "nosniff"
    return resp


def _verified_caller_context(request):
    user = getattr(request, "user", None)
    if user is None or not getattr(user, "is_authenticated", False):
        return None, _pool_error(
            status.HTTP_401_UNAUTHORIZED, "unauthorized", "Authentication required."
        )
    org = get_request_organization(request)
    if org is None:
        return None, _pool_error(
            status.HTTP_403_FORBIDDEN,
            "missing_organization",
            "Active organization context is required.",
        )
    # The same level the other gateway settings read: the active membership's
    # level, or for an account from before memberships, its organization role.
    level = user.get_membership_level(org) or 0
    return (str(org.id), str(user.id), _pool_role(level)), None


def _pool_role(level):
    """The account-pool role the gateway is told for an organization level:
    "owner" or "admin" for an organization Owner or Admin, else "member". A
    workspace role string such as "workspace_admin" reads as an organization
    Member (OrganizationMembership.level_or_legacy)."""
    if level >= Level.OWNER:
        return "owner"
    if level >= Level.ADMIN:
        return "admin"
    return "member"


def _proxy_headers(org_id, user_id, role):
    return {
        "X-Org-ID": str(org_id),
        "X-User-ID": str(user_id),
        "X-User-Role": str(role),
        "X-Account-Pool-User-Id": str(user_id),
        "X-Account-Pool-Role": str(role),
    }


def _is_codex_provider(provider):
    return str(provider or "").strip().lower() in _CODEX_PROVIDERS


def _credentials_have_api_key(creds):
    return isinstance(creds, dict) and any(
        str(k).strip().lower() in _NON_OAUTH_CREDENTIAL_KEYS and v
        for k, v in creds.items()
    )


def _payload_has_api_key(data):
    """Detect non-OAuth API-key fields at top-level or nested under credentials."""
    if not isinstance(data, dict):
        return False
    return _credentials_have_api_key(data) or _credentials_have_api_key(
        data.get("credentials")
    )


def _normalize_oauth_create_credentials(data):
    """Merge nested and flat OAuth token spellings into the gateway payload."""
    payload = dict(data or {})
    nested = payload.get("credentials")
    creds = dict(nested) if isinstance(nested, dict) else {}
    for target, names in (
        ("access_token", ("oauth_access_token", "access_token")),
        ("refresh_token", ("oauth_refresh_token", "refresh_token")),
    ):
        if not creds.get(target):
            for name in names:
                if payload.get(name):
                    creds[target] = payload[name]
                    break
    payload["credentials"] = creds
    if creds.get("access_token"):
        payload["oauth_access_token"] = creds["access_token"]
    if creds.get("refresh_token"):
        payload["oauth_refresh_token"] = creds["refresh_token"]
    return payload


def _oauth_create_error(data):
    """Return an error Response when a create payload is not a real OAuth account."""
    auth_type = str(data.get("auth_type") or "").strip().lower()
    creds = data.get("credentials")
    if auth_type not in _OAUTH_AUTH_TYPES or _payload_has_api_key(data):
        return _pool_error(
            status.HTTP_400_BAD_REQUEST,
            "oauth_only_required",
            "Connected Accounts supports OAuth connections only. Configure API keys under Gateway Providers.",
        )
    if not str(data.get("provider") or "").strip():
        return _pool_error(
            status.HTTP_400_BAD_REQUEST,
            "invalid_request",
            "provider is required.",
        )
    if not (
        isinstance(creds, dict)
        and any(str(creds.get(k) or "").strip() for k in _OAUTH_TOKEN_KEYS)
    ):
        return _pool_error(
            status.HTTP_400_BAD_REQUEST,
            "oauth_credentials_required",
            "An OAuth access or refresh token is required. Use Connect OAuth Account to sign in.",
        )
    return None


def _oauth_patch_error(patch_data):
    if (
        "auth_type" in patch_data
        and str(patch_data["auth_type"]).strip().lower() not in _OAUTH_AUTH_TYPES
    ) or _payload_has_api_key(patch_data):
        return _pool_error(
            status.HTTP_400_BAD_REQUEST,
            "oauth_only_required",
            "Connected Accounts supports OAuth connections only.",
        )
    return None


def _is_oauth_listing(account):
    """Hide legacy pooled accounts that are explicitly not OAuth."""
    if not isinstance(account, dict):
        return False
    auth_type = str(account.get("auth_type") or "").strip().lower()
    return not auth_type or auth_type in _OAUTH_AUTH_TYPES


def _oauth_only(accounts):
    return [a for a in accounts if _is_oauth_listing(a)]


def _reported_model_fields(acc):
    """What the gateway said about an account's models, for the saved record.

    It names ``user_models`` only when a person chose them. Its ``models`` can be
    the fallback list of a new account, so that is never taken for a choice.
    """
    user_models = acc.get("user_models")
    return {
        "user_models": user_models if isinstance(user_models, list) else [],
        "discovered_models": None,
        "models_verified": None,
        **_discovery_patch(acc),
    }


def _discovery_patch(acc):
    """The discovery result in a gateway answer; {} when it has none."""
    patch: dict[str, Any] = {}
    if isinstance(acc.get("discovered_models"), list):
        patch["discovered_models"] = acc["discovered_models"]
    if isinstance(acc.get("models_verified"), bool):
        patch["models_verified"] = acc["models_verified"]
    return patch


def _attach_model_metadata(accounts, persisted):
    """Merge separate user-chosen vs discovered model stores and explicit verification state.

    An account that only the saved records know carries its own ``user_models``.
    One the gateway answered for has none unless it says so: the saved ones are
    not put back, as a refresh may have replaced them. A polluted historical
    fallback list in ``user_models`` is treated as ``[]`` so stale defaults are
    never returned to the UI as explicit pins.
    """
    by_id = {str(p.get("id")): p for p in (persisted or []) if isinstance(p, dict)}
    out = []
    for acc in accounts:
        if not isinstance(acc, dict):
            continue
        p = by_id.get(str(acc.get("id")), {})
        provider = acc.get("provider") or p.get("provider") or ""
        oauth_provider = acc.get("oauth_provider") or p.get("oauth_provider") or ""
        raw_user_models = (
            list(acc["user_models"]) if isinstance(acc.get("user_models"), list) else []
        )
        user_models = strip_polluted_fallback_user_models(
            provider, oauth_provider, raw_user_models
        )
        polluted_user_models = bool(raw_user_models) and not user_models
        raw_discovered = acc.get("discovered_models")
        if not isinstance(raw_discovered, list):
            raw_discovered = p.get("discovered_models")
        discovered_models = (
            list(raw_discovered) if isinstance(raw_discovered, list) else []
        )
        gw_models = list(acc.get("models") or [])
        if not discovered_models and gw_models and not user_models:
            discovered_models = gw_models
        effective_sources = (
            [*user_models, *discovered_models]
            if polluted_user_models and discovered_models
            else [*user_models, *discovered_models, *gw_models]
        )
        merged = []
        seen = set()
        for m in effective_sources:
            s = str(m or "").strip()
            if s and s not in seen:
                seen.add(s)
                merged.append(s)
        verified = bool(
            acc.get("models_verified")
            if "models_verified" in acc
            else p.get("models_verified", False)
        )
        out.append(
            {
                **acc,
                "models": merged,
                "user_models": user_models,
                "discovered_models": discovered_models,
                "models_verified": verified,
                "models_status": "verified" if verified else "unverified",
            }
        )
    return out


def _enrich_owner_names(org_id, accounts):
    """Add owner_name/owner_email so the UI never has to print raw user UUIDs."""
    from agentcc.views.account_pool_analytics import _resolve_users

    owners = _resolve_users(
        org_id,
        [str(a.get("owner_user_id") or "") for a in accounts if isinstance(a, dict)],
    )
    out = []
    for a in accounts:
        if not isinstance(a, dict):
            continue
        owner = owners.get(str(a.get("owner_user_id") or ""), {})
        out.append(
            {
                **a,
                "owner_name": owner.get("name", ""),
                "owner_email": owner.get("email", ""),
            }
        )
    return out


def _account_scope(scope):
    """The scope sent to the gateway: a blank or missing scope is "personal".
    The gateway reads a blank scope as "workspace_pool", so it is never sent
    blank."""
    return str(scope or "").strip().lower() or "personal"


def _codex_workspace_sharing_error(org_id, provider, scope):
    """Block sharing one personal Codex (ChatGPT) login org-wide until an admin opts in."""
    if not _is_codex_provider(provider):
        return None
    if _account_scope(scope) == "personal":
        return None
    if get_persisted_pool_policy(org_id).get(CODEX_SHARING_POLICY_KEY) is True:
        return None
    return _pool_error(
        status.HTTP_403_FORBIDDEN,
        "codex_workspace_sharing_disabled",
        "Sharing a personal ChatGPT/Codex subscription with the whole workspace is "
        "disabled. An organization admin must enable it in the pool policy first, "
        "or connect the account with personal scope.",
    )


def _strip_raw_gateway_prefix(message):
    text = str(message or "").strip()
    lowered = text.lower()
    for prefix in ("invalid input:", "unsupported provider:"):
        if lowered.startswith(prefix):
            cleaned = text[len(prefix) :].strip()
            if cleaned:
                return cleaned[0].upper() + cleaned[1:]
    return text


def _friendly_oauth_start_error(gw_status, body):
    """Replace raw gateway sign-in errors with actionable, coded messages."""
    code = ""
    message = ""
    if isinstance(body, dict):
        err = body.get("error")
        if isinstance(err, dict):
            code = str(err.get("code") or "").strip().lower()
            message = str(err.get("message") or "")
        else:
            message = str(err or "")
    lowered = message.lower()
    if code == "oauth_redirect_requires_https" or (
        "redirect_uri" in lowered and ("https" in lowered or "public host" in lowered)
    ):
        return _pool_error(
            status.HTTP_400_BAD_REQUEST,
            "oauth_redirect_requires_https",
            "Browser sign-in needs this app to be served over HTTPS on a public "
            "hostname (or localhost). Open the dashboard through its HTTPS URL, "
            "or use the workspace OAuth client settings to register an HTTPS redirect URI.",
        )
    if code == "oauth_client_not_configured" or (
        "client" in lowered
        and (
            "not configured" in lowered
            or "no oauth client" in lowered
            or "missing" in lowered
        )
    ):
        return _pool_error(
            status.HTTP_400_BAD_REQUEST,
            "oauth_client_not_configured",
            "No OAuth client app is configured for this provider yet. An admin "
            "needs to register an OAuth app and add its client ID and secret below.",
        )
    if lowered.startswith("invalid input:") or lowered.startswith(
        "unsupported provider:"
    ):
        return _pool_error(
            status.HTTP_400_BAD_REQUEST,
            code or "invalid_request",
            _strip_raw_gateway_prefix(message),
        )
    return None


def _friendly_oauth_exchange_error(gw_status, body):
    """Translate raw gateway OAuth callback/exchange errors into user-readable copy."""
    code = ""
    message = ""
    if isinstance(body, dict):
        err = body.get("error")
        if isinstance(err, dict):
            code = str(err.get("code") or "").strip().lower()
            message = str(err.get("message") or "")
        else:
            message = str(err or "")
    lowered = message.lower()
    if code == "oauth_expired_token":
        return _pool_error(
            status.HTTP_400_BAD_REQUEST,
            "oauth_expired_token",
            "This device sign-in code expired. Start sign-in again to get a new code.",
        )
    if code == "oauth_access_denied":
        return _pool_error(
            status.HTTP_400_BAD_REQUEST,
            "oauth_access_denied",
            "Authorization was cancelled at the provider.",
        )
    if (
        "invalid_oauth_state" in code
        or "state" in lowered
        and ("expired" in lowered or "invalid" in lowered or "mismatch" in lowered)
    ):
        return _pool_error(
            status.HTTP_400_BAD_REQUEST,
            "invalid_oauth_state",
            "This sign-in session expired or did not match. Start Connect OAuth Account again.",
        )
    if lowered.startswith("invalid input:") or lowered.startswith(
        "unsupported provider:"
    ):
        return _pool_error(
            status.HTTP_400_BAD_REQUEST,
            code or "invalid_request",
            _strip_raw_gateway_prefix(message),
        )
    return None


def _merge_oauth_client_configs(gateway_configs, persisted_configs):
    """Merge gateway and durable Postgres OAuth client configs without exposing secrets."""
    merged = {}
    for src in (persisted_configs or (), gateway_configs or ()):
        if not isinstance(src, list):
            continue
        for item in src:
            if not isinstance(item, dict):
                continue
            prov = str(item.get("provider") or "").strip().lower()
            client_id = str(item.get("client_id") or "").strip()
            if not prov or not client_id:
                continue
            has_secret = bool(item.get("has_client_secret") or item.get("has_secret"))
            merged[prov] = {
                "provider": prov,
                "client_id": client_id,
                "redirect_uri": str(item.get("redirect_uri") or "").strip(),
                "configured": True,
                "has_secret": has_secret,
                "has_client_secret": has_secret,
            }
    return list(merged.values())


def _reconnect_required_error(gw_status, body):
    text = json.dumps(body, default=str).lower() if body else ""
    if gw_status == status.HTTP_401_UNAUTHORIZED or any(
        marker in text for marker in ("invalid_grant", "revoked", "token_expired")
    ):
        return _pool_error(
            status.HTTP_401_UNAUTHORIZED,
            "oauth_reconnect_required",
            "This account's OAuth sign-in was rejected or has expired. "
            "Disconnect it and reconnect with OAuth; changing API keys will not help.",
        )
    return None


def _refused_account_action(gw_status, body):
    """The answer for a new account action the gateway refused, or None.

    A lost sign-in of the account is a 409 here: the browser reads a 401 as its
    own session having ended.
    """
    if gw_status < status.HTTP_400_BAD_REQUEST:
        return None
    reconnect = _reconnect_required_error(gw_status, body)
    if reconnect is not None:
        reconnect.status_code = status.HTTP_409_CONFLICT
        return reconnect
    return Response(body or {}, status=gw_status)


def _forward_gateway(
    method,
    path,
    caller,
    *,
    params=None,
    json_body=None,
    timeout=20.0,
    extra_headers=None,
):
    try:
        client = gateway_client.get_gateway_client()
        headers = _proxy_headers(*caller)
        if extra_headers:
            headers.update(extra_headers)
        return client.account_pools_request(
            method,
            path,
            headers=headers,
            params=params,
            json_body=json_body,
            timeout=timeout,
        )
    except GatewayClientError as exc:
        return exc.status_code, {"error": {"code": exc.error_code, "message": str(exc)}}


class AccountPoolsCollectionView(RefusesSupportWritesMixin, APIView):
    """GET/POST /agentcc/account-pools[/] — OAuth-only Connected Accounts."""

    permission_classes = [IsAuthenticated]

    @validated_request(
        responses={200: AccountPoolsListResponseSerializer},
    )
    def get(self, request):
        caller, err = _verified_caller_context(request)
        if err is not None:
            return err
        org_id, user_id, role = caller
        gw_status, body = _forward_gateway("GET", "/-/account-pools", caller)
        persisted = list_persisted_accounts(org_id, caller_user_id=user_id, role=role)
        try:
            persisted_oauth_configs = list_persisted_oauth_client_configs(org_id)
        except (
            DatabaseError,
            ValidationError,
            RuntimeError,
            ValueError,
            TypeError,
        ):
            logger.warning("account_pool_oauth_configs_read_failed", org_id=org_id)
            persisted_oauth_configs = []
        if gw_status == status.HTTP_200_OK and isinstance(body, dict):
            merged_oauth_configs = _merge_oauth_client_configs(
                body.get("oauth_client_configs"), persisted_oauth_configs
            )
            raw_accounts = body.get("accounts")
            gateway_accounts = _oauth_only(
                raw_accounts if isinstance(raw_accounts, list) else []
            )
            gateway_ids = {str(a.get("id")) for a in gateway_accounts}
            missing = [a for a in persisted if str(a.get("id")) not in gateway_ids]
            if missing or (isinstance(raw_accounts, list) and not raw_accounts):
                if role in ("admin", "owner"):
                    headers = _proxy_headers(*caller)
                    try:
                        client = gateway_client.get_gateway_client()
                        rehydrate_oauth_configs_to_gateway(client, org_id, headers)
                        rehydrate_org_policy_to_gateway(client, org_id, headers)
                        rehydrate_org_accounts_to_gateway(
                            client, org_id, headers, existing_ids=gateway_ids
                        )
                    except (GatewayClientError, OSError):
                        logger.warning("account_pool_rehydrate_error", org_id=org_id)
            if missing:
                return Response(
                    {
                        **body,
                        "accounts": _attach_model_metadata(
                            _enrich_owner_names(
                                org_id,
                                _oauth_only(gateway_accounts + missing),
                            ),
                            persisted,
                        ),
                        "oauth_client_configs": merged_oauth_configs,
                        "rehydrated": role in ("admin", "owner"),
                    }
                )
            return Response(
                {
                    **body,
                    "accounts": _attach_model_metadata(
                        _enrich_owner_names(org_id, gateway_accounts),
                        persisted,
                    ),
                    "oauth_client_configs": merged_oauth_configs,
                },
                status=gw_status,
            )
        return Response(
            {
                "accounts": _attach_model_metadata(
                    _enrich_owner_names(org_id, _oauth_only(persisted)),
                    persisted,
                ),
                "oauth_client_configs": persisted_oauth_configs,
                "source": "persisted",
            }
        )

    @validated_request(
        request_serializer=AccountPoolCreateRequestSerializer,
        responses={200: AccountPoolMutationResponseSerializer},
    )
    def post(self, request):
        caller, err = _verified_caller_context(request)
        if err is not None:
            return err
        org_id, user_id, _ = caller
        data = request.data if isinstance(request.data, dict) else {}
        data = _normalize_oauth_create_credentials(data)
        invalid = _oauth_create_error(data)
        if invalid is not None:
            return invalid
        payload = dict(data)
        payload["auth_type"] = str(data["auth_type"]).strip().lower()
        # Ownership is always the verified caller, never a client-supplied id.
        payload["owner_user_id"] = user_id
        payload["scope"] = _account_scope(payload.get("scope"))
        # Either field can name a Codex login, and the gateway stores it under
        # "openai": the sharing rule is checked before that rewrite.
        codex = next(
            (
                name
                for name in (payload.get("provider"), payload.get("oauth_provider"))
                if _is_codex_provider(name)
            ),
            None,
        )
        blocked = _codex_workspace_sharing_error(org_id, codex, payload["scope"])
        if blocked is not None:
            return blocked
        if codex is not None:
            payload["provider"] = "openai"
            payload.setdefault("oauth_provider", "openai-codex")
        gw_status, body = _forward_gateway(
            "POST", "/-/account-pools", caller, json_body=payload
        )
        if 200 <= gw_status < 300 and isinstance(body, dict):
            raw_acc = body.get("account")
            acc: dict[str, Any] = raw_acc if isinstance(raw_acc, dict) else body
            acc_id = str(acc.get("id") or payload.get("id") or "").strip()
            if acc_id:
                explicit_models = (
                    payload.get("user_models")
                    if isinstance(payload.get("user_models"), list)
                    else payload.get("models")
                )
                persist_account_record(
                    org_id,
                    acc_id,
                    owner_user_id=user_id,
                    provider=acc.get("provider") or payload.get("provider", ""),
                    label=acc.get("label") or payload.get("label", ""),
                    auth_type=payload["auth_type"],
                    scope=acc.get("scope") or payload.get("scope", "personal"),
                    credentials=payload.get("credentials"),
                    models_list=acc.get("models") or payload.get("models"),
                    **{
                        **_reported_model_fields(acc),
                        "user_models": explicit_models
                        if isinstance(explicit_models, list)
                        else [],
                    },
                    oauth_provider=acc.get("oauth_provider")
                    or payload.get("oauth_provider", ""),
                )
        return Response(body or {}, status=gw_status)


class AccountPoolsUsageView(APIView):
    """Proxy one pooled account usage snapshot to the gateway."""

    permission_classes = [IsAuthenticated]

    @swagger_auto_schema(responses={200: AccountPoolUsageSnapshotSerializer})
    def get(self, request, account_id):
        if not _SAFE_ID_RE.fullmatch(str(account_id)):
            return _pool_error(
                status.HTTP_400_BAD_REQUEST, "invalid_account_id", "Invalid account ID."
            )
        caller, err = _verified_caller_context(request)
        if err is not None:
            return err
        code, body = _forward_gateway(
            "GET", f"/-/account-pools/{account_id}/usage", caller
        )
        return Response(body or {}, status=code)


class AccountPoolsUsageRefreshView(RefusesSupportWritesMixin, APIView):
    """Proxy one pooled account usage refresh to the gateway."""

    permission_classes = [IsAuthenticated]

    @validated_request(
        request_serializer=AgentccEmptyRequestSerializer,
        responses={200: AccountPoolUsageSnapshotSerializer},
    )
    def post(self, request, account_id):
        if not _SAFE_ID_RE.fullmatch(str(account_id)):
            return _pool_error(
                status.HTTP_400_BAD_REQUEST, "invalid_account_id", "Invalid account ID."
            )
        caller, err = _verified_caller_context(request)
        if err is not None:
            return err
        code, body = _forward_gateway(
            "POST", f"/-/account-pools/{account_id}/usage/refresh", caller
        )
        return Response(body or {}, status=code)


class AccountPoolsDetailView(RefusesSupportWritesMixin, APIView):
    """PATCH/DELETE /agentcc/account-pools/<account_id>[/]"""

    permission_classes = [IsAuthenticated]

    @validated_request(
        request_serializer=AccountPoolUpdateRequestSerializer,
        responses={200: AccountPoolMutationResponseSerializer},
    )
    def patch(self, request, account_id):
        caller, err = _verified_caller_context(request)
        if err is not None:
            return err
        if not _SAFE_ID_RE.fullmatch(account_id):
            return _pool_error(
                status.HTTP_400_BAD_REQUEST, "invalid_account_id", "Invalid account ID."
            )
        patch_data = request.data if isinstance(request.data, dict) else {}
        invalid = _oauth_patch_error(patch_data)
        if invalid is not None:
            return invalid
        if "scope" in patch_data:
            existing = next(
                (
                    a
                    for a in list_persisted_accounts(caller[0], role="admin")
                    if a["id"] == account_id
                ),
                None,
            )
            blocked = _codex_workspace_sharing_error(
                caller[0],
                (existing or {}).get("provider") or patch_data.get("provider"),
                patch_data["scope"],
            )
            if blocked is not None:
                return blocked
        gw_status, body = _forward_gateway(
            "PATCH", f"/-/account-pools/{account_id}", caller, json_body=patch_data
        )
        if 200 <= gw_status < 300:
            # Here `models` is the list a person chose. What was discovered is
            # the gateway's to say.
            saved = {
                k: v
                for k, v in patch_data.items()
                if k not in ("models", "discovered_models", "models_verified")
            }
            if isinstance(patch_data.get("models"), list):
                saved.setdefault("user_models", patch_data["models"])
            update_persisted_account(caller[0], account_id, saved)
        return Response(body or {}, status=gw_status)

    @validated_request(
        responses={200: AccountPoolMutationResponseSerializer},
    )
    def delete(self, request, account_id):
        caller, err = _verified_caller_context(request)
        if err is not None:
            return err
        if not _SAFE_ID_RE.fullmatch(account_id):
            return _pool_error(
                status.HTTP_400_BAD_REQUEST, "invalid_account_id", "Invalid account ID."
            )
        gw_status, body = _forward_gateway(
            "DELETE", f"/-/account-pools/{account_id}", caller
        )
        if 200 <= gw_status < 300 or gw_status == status.HTTP_404_NOT_FOUND:
            disconnected = soft_delete_persisted_account(
                caller[0], account_id, caller_user_id=caller[1], role=caller[2]
            )
            if gw_status == status.HTTP_404_NOT_FOUND and disconnected:
                # The gateway had lost it already. Here it was still connected,
                # and this request has disconnected it.
                return Response({"id": account_id, "status": "deleted"})
        return Response(body or {}, status=gw_status)


class AccountPoolsHealthView(APIView):
    permission_classes = [IsAuthenticated]

    @validated_request(
        responses={200: AccountPoolsHealthResponseSerializer},
    )
    def get(self, request):
        caller, err = _verified_caller_context(request)
        if err is not None:
            return err
        gw_status, body = _forward_gateway("GET", "/-/account-pools/health", caller)
        if isinstance(body, dict) and isinstance(body.get("accounts"), list):
            body = {**body, "accounts": _oauth_only(body["accounts"])}
        return Response(body or {}, status=gw_status)


class AccountPoolsPolicyView(RefusesSupportWritesMixin, APIView):
    permission_classes = [IsAuthenticated]

    @validated_request(
        responses={200: AccountPoolPolicyResponseSerializer},
    )
    def get(self, request):
        caller, err = _verified_caller_context(request)
        if err is not None:
            return err
        org_id, _, role = caller
        gw_status, body = _forward_gateway("GET", "/-/account-pools/policy", caller)
        stored = get_persisted_pool_policy(org_id)
        codex_sharing = {
            CODEX_SHARING_POLICY_KEY: stored.get(CODEX_SHARING_POLICY_KEY) is True
        }
        if not 200 <= gw_status < 300:
            # Gateway unreachable or restarted: serve the durable admin choice.
            if stored:
                return Response(
                    {
                        **gateway_policy_payload(stored),
                        **codex_sharing,
                        "source": "persisted",
                    }
                )
            return Response(body or {}, status=gw_status)
        current = body if isinstance(body, dict) else {}
        # The gateway takes a policy change only from an organization Owner or
        # Admin, so only their reads replay the saved policy to it.
        if role in ("admin", "owner"):
            rehydrate_org_policy_to_gateway(
                gateway_client.get_gateway_client(),
                org_id,
                _proxy_headers(*caller),
                current,
            )
        # Every role is shown the saved values over the gateway's own.
        return Response(
            {**current, **gateway_policy_payload(stored), **codex_sharing},
            status=gw_status,
        )

    def _update_policy(self, request):
        caller, err = _verified_caller_context(request)
        if err is not None:
            return err
        org_id, _, role = caller
        data = dict(request.data) if isinstance(request.data, dict) else {}
        local_only = {}
        if CODEX_SHARING_POLICY_KEY in data:
            if role not in ("admin", "owner"):
                return _pool_error(
                    status.HTTP_403_FORBIDDEN,
                    "admin_required",
                    "Only organization admins can change the Connected Accounts policy.",
                )
            local_only[CODEX_SHARING_POLICY_KEY] = bool(
                data.pop(CODEX_SHARING_POLICY_KEY)
            )
        if data or not local_only:
            gw_status, body = _forward_gateway(
                "POST", "/-/account-pools/policy", caller, json_body=data
            )
        else:
            gw_status, body = status.HTTP_200_OK, {}
        if 200 <= gw_status < 300:
            persist_pool_policy(org_id, {**data, **local_only})
            body = {**(body if isinstance(body, dict) else {}), **local_only}
        return Response(body or {}, status=gw_status)

    @validated_request(
        request_serializer=AccountPoolPolicyRequestSerializer,
        responses={200: AccountPoolPolicyResponseSerializer},
    )
    def put(self, request):
        return self._update_policy(request)

    @validated_request(
        request_serializer=AccountPoolPolicyRequestSerializer,
        responses={200: AccountPoolPolicyResponseSerializer},
    )
    def post(self, request):
        return self._update_policy(request)


def _frontend_origin() -> str | None:
    """The origin (scheme://host[:port]) of the configured frontend, or None."""
    base = (getattr(settings, "FRONTEND_BASE_URL", "") or "").strip()
    parts = urlsplit(base)
    if parts.scheme not in ("http", "https") or not parts.netloc:
        return None
    return f"{parts.scheme}://{parts.netloc}"


def _oauth_cookie_samesite() -> Literal["Lax", "Strict", "None"]:
    raw = str(getattr(settings, "FI_REFRESH_COOKIE_SAMESITE", "Lax") or "Lax")
    if raw == "Strict":
        return "Lax"
    if raw == "None":
        return "None"
    return "Lax"


def _oauth_start_response(request, gw_status, body, caller):
    resp = Response(body or {}, status=gw_status)
    if gw_status == status.HTTP_200_OK and isinstance(body, dict):
        oauth_state = body.get("state")
        if isinstance(oauth_state, str) and oauth_state:
            signer = signing.TimestampSigner(salt=OAUTH_COOKIE_SALT)
            cookie_val = signer.sign_object(
                {
                    "state": oauth_state,
                    "org_id": caller[0],
                    "user_id": caller[1],
                }
            )
            samesite = _oauth_cookie_samesite()
            secure = (
                samesite == "None"
                or request.is_secure()
                or (_frontend_origin() or "").startswith("https://")
            )
            resp.set_cookie(
                OAUTH_COOKIE_NAME,
                cookie_val,
                max_age=OAUTH_COOKIE_MAX_AGE,
                path="/agentcc/account-pools/oauth/callback",
                httponly=True,
                secure=secure,
                samesite=samesite,
            )
    return resp


class AccountPoolsOAuthStartView(RefusesSupportWritesMixin, APIView):
    permission_classes = [IsAuthenticated]

    @validated_request(
        request_serializer=AccountPoolOAuthStartRequestSerializer,
        responses={200: AccountPoolOAuthStartResponseSerializer},
    )
    def post(self, request):
        caller, err = _verified_caller_context(request)
        if err is not None:
            return err
        data = dict(request.data) if isinstance(request.data, dict) else {}
        if _is_codex_provider(data.get("provider")):
            data["provider"] = "openai-codex"
            data.setdefault("auth_url", CODEX_OAUTH_DEFAULTS["auth_url"])
            data.setdefault("token_url", CODEX_OAUTH_DEFAULTS["token_url"])
            data.setdefault("scopes", CODEX_OAUTH_DEFAULTS["scopes"])
        data["scope"] = _account_scope(data.get("scope"))
        blocked = _codex_workspace_sharing_error(
            caller[0], data.get("provider"), data.get("scope")
        )
        if blocked is not None:
            return blocked
        gw_status, body = _forward_gateway(
            "POST", "/-/account-pools/oauth/start", caller, json_body=data
        )
        if gw_status >= status.HTTP_400_BAD_REQUEST:
            friendly = _friendly_oauth_start_error(gw_status, body)
            if (
                friendly is not None
                and friendly.data.get("error", {}).get("code")
                == "oauth_client_not_configured"
            ):
                # Gateway may have restarted and dropped in-memory OAuth client configs.
                try:
                    replayed = rehydrate_oauth_configs_to_gateway(
                        gateway_client.get_gateway_client(),
                        caller[0],
                        _proxy_headers(*caller),
                    )
                except (GatewayClientError, OSError):
                    replayed = 0
                if replayed > 0:
                    gw_status, body = _forward_gateway(
                        "POST", "/-/account-pools/oauth/start", caller, json_body=data
                    )
                    if gw_status < status.HTTP_400_BAD_REQUEST:
                        return _oauth_start_response(request, gw_status, body, caller)
                    friendly = _friendly_oauth_start_error(gw_status, body)
            if friendly is not None:
                return friendly
        return _oauth_start_response(request, gw_status, body, caller)


class AccountPoolOAuthExchangeView(RefusesSupportWritesMixin, APIView):
    permission_classes = [IsAuthenticated]

    @validated_request(
        request_serializer=AccountPoolOAuthExchangeRequestSerializer,
        responses={200: AccountPoolMutationResponseSerializer},
    )
    def post(self, request):
        caller, err = _verified_caller_context(request)
        if err is not None:
            return err
        org_id, user_id, _ = caller
        data = dict(request.data) if isinstance(request.data, dict) else {}
        blocked = _codex_workspace_sharing_error(
            org_id, data.get("provider"), data.get("scope")
        )
        if blocked is not None:
            return blocked
        gw_status, body = _forward_gateway(
            "POST",
            "/-/account-pools/oauth/exchange",
            caller,
            json_body=data,
            extra_headers={"X-Agentcc-Mirror-Credentials": "1"},
        )
        if gw_status >= status.HTTP_400_BAD_REQUEST:
            friendly = _friendly_oauth_exchange_error(gw_status, body)
            if friendly is not None:
                return friendly
        if (
            200 <= gw_status < 300
            and gw_status != status.HTTP_202_ACCEPTED
            and isinstance(body, dict)
        ):
            raw_acc = body.get("account")
            acc: dict[str, Any] = raw_acc if isinstance(raw_acc, dict) else body
            exchanged_creds = body.pop("credentials", None)
            if isinstance(raw_acc, dict):
                acc_creds = raw_acc.pop("credentials", None)
                if exchanged_creds is None:
                    exchanged_creds = acc_creds
            acc_id = str(acc.get("id") or "").strip()
            if acc_id:
                persist_account_record(
                    org_id,
                    acc_id,
                    owner_user_id=user_id,
                    provider=acc.get("provider")
                    or body.get("provider")
                    or data.get("provider", ""),
                    label=acc.get("label") or data.get("label", ""),
                    auth_type="oauth",
                    scope=acc.get("scope") or data.get("scope", "personal"),
                    credentials=exchanged_creds
                    if isinstance(exchanged_creds, dict)
                    else None,
                    base_url=acc.get("base_url") or "",
                    models_list=acc.get("models"),
                    **_reported_model_fields(acc),
                    oauth_provider=acc.get("oauth_provider")
                    or body.get("provider")
                    or data.get("oauth_provider")
                    or data.get("provider", ""),
                    oauth_scopes=acc.get("oauth_scopes"),
                )
        return Response(body or {}, status=gw_status)


class AccountPoolsOAuthRefreshView(RefusesSupportWritesMixin, APIView):
    permission_classes = [IsAuthenticated]

    @validated_request(
        request_serializer=AgentccEmptyRequestSerializer,
        responses={200: AccountPoolMutationResponseSerializer},
    )
    def post(self, request, account_id):
        caller, err = _verified_caller_context(request)
        if err is not None:
            return err
        if not _SAFE_ID_RE.fullmatch(account_id):
            return _pool_error(
                status.HTTP_400_BAD_REQUEST, "invalid_account_id", "Invalid account ID."
            )
        gw_status, body = _forward_gateway(
            "POST",
            f"/-/account-pools/{account_id}/oauth/refresh",
            caller,
            extra_headers={"X-Agentcc-Mirror-Credentials": "1"},
        )
        if gw_status >= status.HTTP_400_BAD_REQUEST:
            reconnect = _reconnect_required_error(gw_status, body)
            if reconnect is not None:
                return reconnect
        elif isinstance(body, dict):
            raw_acc = body.get("account")
            acc: dict[str, Any] = raw_acc if isinstance(raw_acc, dict) else body
            refreshed_creds = body.pop("credentials", None)
            if isinstance(raw_acc, dict):
                acc_creds = raw_acc.pop("credentials", None)
                if refreshed_creds is None:
                    refreshed_creds = acc_creds
            # Never `models`: that list says nothing about who chose it.
            patch: dict[str, Any] = _discovery_patch(acc)
            if isinstance(refreshed_creds, dict) and refreshed_creds:
                patch["credentials"] = refreshed_creds
            if patch:
                update_persisted_account(caller[0], account_id, patch)
        return Response(body or {}, status=gw_status)


class AccountPoolsRefreshView(RefusesSupportWritesMixin, APIView):
    """POST /agentcc/account-pools/<account_id>/refresh[/]

    Renew one account's sign-in when it is about to expire, then read its models
    and limits. The answer has a result for each part.
    """

    permission_classes = [IsAuthenticated]

    @validated_request(
        request_serializer=AgentccEmptyRequestSerializer,
        responses={200: AccountPoolRefreshResponseSerializer},
    )
    def post(self, request, account_id):
        caller, err = _verified_caller_context(request)
        if err is not None:
            return err
        if not _SAFE_ID_RE.fullmatch(account_id):
            return _pool_error(
                status.HTTP_400_BAD_REQUEST, "invalid_account_id", "Invalid account ID."
            )
        gw_status, body = _forward_gateway(
            "POST",
            f"/-/account-pools/{account_id}/refresh",
            caller,
            timeout=ACCOUNT_REFRESH_TIMEOUT_SEC,
            extra_headers={"X-Agentcc-Mirror-Credentials": "1"},
        )
        refused = _refused_account_action(gw_status, body)
        if refused is not None:
            return refused
        body = body if isinstance(body, dict) else {}
        raw_acc = body.get("account")
        acc: dict[str, Any] = dict(raw_acc) if isinstance(raw_acc, dict) else {}
        # `credentials` is a word for the browser. A renewed sign-in, which only
        # this trusted call is sent, is in `mirror_credentials`.
        acc.pop("credentials", None)
        credentials = body.get("credentials")
        patch: dict[str, Any] = _discovery_patch(acc)
        renewed = body.get("mirror_credentials")
        if isinstance(renewed, dict) and renewed:
            patch["credentials"] = renewed
        if patch:
            update_persisted_account(caller[0], account_id, patch)
        # Only these fields: a renewed sign-in must not reach the browser.
        answer: dict[str, Any] = {
            "account": acc,
            "credentials": credentials if isinstance(credentials, str) else "ok",
        }
        for part in ("models", "usage"):
            if isinstance(body.get(part), dict):
                answer[part] = body[part]
        return Response(answer, status=gw_status)


def _public_limit_reset(source):
    """An account's limit resets as the browser may see them."""
    if not isinstance(source, dict):
        return {}
    shown = {k: source[k] for k in _LIMIT_RESET_FIELDS if k in source}
    if isinstance(source.get("credits"), list):
        shown["credits"] = [
            {k: credit[k] for k in _LIMIT_RESET_CREDIT_FIELDS if k in credit}
            for credit in source["credits"]
            if isinstance(credit, dict)
        ]
    return shown


class AccountPoolsLimitResetView(APIView):
    """GET /agentcc/account-pools/<account_id>/limit-reset[/]"""

    permission_classes = [IsAuthenticated]

    @validated_request(responses={200: AccountPoolLimitResetStatusSerializer})
    def get(self, request, account_id):
        caller, err = _verified_caller_context(request)
        if err is not None:
            return err
        if not _SAFE_ID_RE.fullmatch(account_id):
            return _pool_error(
                status.HTTP_400_BAD_REQUEST, "invalid_account_id", "Invalid account ID."
            )
        gw_status, body = _forward_gateway(
            "GET", f"/-/account-pools/{account_id}/limit-reset", caller
        )
        refused = _refused_account_action(gw_status, body)
        if refused is not None:
            return refused
        body = body if isinstance(body, dict) else {}
        nested = body.get("limit_reset")
        return Response(
            _public_limit_reset(nested if isinstance(nested, dict) else body),
            status=gw_status,
        )


def _limit_reset_error(body):
    """The code of a gateway error, and the attempt that it names, if any."""
    error = body.get("error")
    error = error if isinstance(error, dict) else {}
    code = str(error.get("code") or body.get("code") or "").strip().lower()
    named = error.get("redeem_request_id") or body.get("redeem_request_id")
    try:
        return code, str(UUID(str(named)))
    except ValueError:
        return code, None


class AccountPoolsLimitResetConsumeView(RefusesSupportWritesMixin, APIView):
    """POST /agentcc/account-pools/<account_id>/limit-reset/consume[/]

    Spends one of the account's limit resets, which cannot be undone. The gateway
    decides who may (the owner of a personal account, an organization Owner or
    Admin for a shared one). Repeating a ``redeem_request_id`` never spends a
    second reset, so every answer that leaves it open whether one was spent is
    ``unconfirmed`` with the ID to repeat.
    """

    permission_classes = [IsAuthenticated]

    @validated_request(
        request_serializer=AccountPoolLimitResetConsumeRequestSerializer,
        responses={
            200: AccountPoolLimitResetResultSerializer,
            409: AccountPoolLimitResetResultSerializer,
        },
    )
    def post(self, request, account_id):
        caller, err = _verified_caller_context(request)
        if err is not None:
            return err
        if not _SAFE_ID_RE.fullmatch(account_id):
            return _pool_error(
                status.HTTP_400_BAD_REQUEST, "invalid_account_id", "Invalid account ID."
            )
        request_id = str(request.validated_data["redeem_request_id"])
        gw_status, raw = _forward_gateway(
            "POST",
            f"/-/account-pools/{account_id}/limit-reset/consume",
            caller,
            json_body={"redeem_request_id": request_id},
            timeout=LIMIT_RESET_CONSUME_TIMEOUT_SEC,
        )
        body: dict[str, Any] = raw if isinstance(raw, dict) else {}
        outcome, response = self._result(gw_status, body, request_id)
        org_id, user_id, role = caller
        # The record of who spent a reset: no sign-in and no credit ID.
        logger.info(
            "account_pool_limit_reset",
            org_id=org_id,
            user_id=user_id,
            role=role,
            account_id=account_id,
            redeem_request_id=request_id,
            outcome=outcome,
            gateway_status=gw_status,
        )
        return response

    def _result(self, gw_status, body, request_id):
        """``(outcome, response)`` for the gateway's answer."""
        code, named_id = _limit_reset_error(body)
        if status.is_success(gw_status):
            outcome = str(body.get("outcome") or "")
            if outcome not in _LIMIT_RESET_OUTCOMES:
                outcome = "unconfirmed"
            answer: dict[str, Any] = {
                "outcome": outcome,
                "redeem_request_id": request_id,
            }
            if isinstance(body.get("windows_reset"), int):
                answer["windows_reset"] = body["windows_reset"]
            if isinstance(body.get("reason"), str):
                answer["reason"] = body["reason"][:300]
            quota = body.get("quota")
            limit_reset = _public_limit_reset(
                quota.get("limit_reset") if isinstance(quota, dict) else None
            )
            if limit_reset:
                answer["limit_reset"] = limit_reset
            if isinstance(limit_reset.get("available_count"), int):
                answer["available_count"] = limit_reset["available_count"]
            return outcome, Response(answer)
        if code == "reset_in_progress":
            response = _pool_error(
                status.HTTP_409_CONFLICT,
                code,
                "Somebody is already resetting this account.",
            )
            response.data.update(outcome=code, redeem_request_id=request_id)
            return code, response
        if code == "reset_unresolved":
            # An earlier attempt is still open: that one has to be finished first.
            request_id = named_id or request_id
        elif gw_status < status.HTTP_500_INTERNAL_SERVER_ERROR or (
            gw_status == status.HTTP_503_SERVICE_UNAVAILABLE
            and code in _LIMIT_RESET_NOT_SENT
        ):
            # Refused, or never sent: this request used nothing.
            refused = _refused_account_action(gw_status, body)
            return code or "refused", refused
        return "unconfirmed", Response(
            {"outcome": "unconfirmed", "redeem_request_id": request_id}
        )


class AccountPoolsOAuthClientConfigView(RefusesSupportWritesMixin, APIView):
    permission_classes = [IsAuthenticated]

    @validated_request(
        responses={200: AccountPoolOAuthClientConfigListResponseSerializer},
    )
    def get(self, request):
        caller, err = _verified_caller_context(request)
        if err is not None:
            return err
        gw_status, body = _forward_gateway(
            "GET", "/-/account-pools/oauth/client-config", caller
        )
        return Response(body or {}, status=gw_status)

    def _save_config(self, request):
        caller, err = _verified_caller_context(request)
        if err is not None:
            return err
        org_id, _, role = caller
        if role not in ("admin", "owner"):
            return _pool_error(
                status.HTTP_403_FORBIDDEN,
                "admin_required",
                "Only organization admins can configure OAuth client apps.",
            )
        data = dict(request.data) if isinstance(request.data, dict) else {}
        provider = str(data.get("provider") or "").strip().lower()
        client_id = str(data.get("client_id") or "").strip()
        if not provider or not client_id:
            return _pool_error(
                status.HTTP_400_BAD_REQUEST,
                "invalid_request",
                "provider and client_id are required.",
            )
        persist_oauth_client_config(
            org_id,
            provider,
            client_id=client_id,
            client_secret=str(data.get("client_secret") or ""),
            redirect_uri=str(data.get("redirect_uri") or ""),
            auth_url=str(data.get("auth_url") or ""),
            token_url=str(data.get("token_url") or ""),
            scopes=data.get("scopes") if isinstance(data.get("scopes"), list) else [],
        )
        gw_status, body = _forward_gateway(
            "POST", "/-/account-pools/oauth/client-config", caller, json_body=data
        )
        return Response(
            body or {"provider": provider, "client_id": client_id}, status=gw_status
        )

    @validated_request(
        request_serializer=AccountPoolOAuthClientConfigRequestSerializer,
        responses={200: AccountPoolOAuthClientConfigResponseSerializer},
    )
    def put(self, request):
        return self._save_config(request)

    @validated_request(
        request_serializer=AccountPoolOAuthClientConfigRequestSerializer,
        responses={200: AccountPoolOAuthClientConfigResponseSerializer},
    )
    def post(self, request):
        return self._save_config(request)


class AccountPoolsModelsView(APIView):
    """GET /agentcc/account-pools/models[/]"""

    permission_classes = [IsAuthenticated]

    @validated_request(
        responses={200: AccountPoolsModelsResponseSerializer},
    )
    def get(self, request):
        caller, err = _verified_caller_context(request)
        if err is not None:
            return err
        gw_status, body = _forward_gateway("GET", "/-/account-pools/models", caller)
        if isinstance(body, dict) and "models" in body and body["models"] is None:
            body = {**body, "models": [], "data": body.get("data") or []}
        return Response(body or {}, status=gw_status)


class AccountPoolsModelsRefreshView(RefusesSupportWritesMixin, APIView):
    """POST /agentcc/account-pools/models/refresh[/]"""

    permission_classes = [IsAuthenticated]

    @validated_request(
        request_serializer=AgentccEmptyRequestSerializer,
        responses={200: AccountPoolsModelsRefreshResponseSerializer},
    )
    def post(self, request):
        caller, err = _verified_caller_context(request)
        if err is not None:
            return err
        gw_status, body = _forward_gateway(
            "POST", "/-/account-pools/models/refresh", caller, json_body={}
        )
        return Response(body or {}, status=gw_status)


class AccountPoolsTestView(RefusesSupportWritesMixin, APIView):
    """POST /agentcc/account-pools/test[/]"""

    permission_classes = [IsAuthenticated]

    @validated_request(
        request_serializer=AccountPoolTestRequestSerializer,
        responses={200: AccountPoolTestResponseSerializer},
    )
    def post(self, request):
        caller, err = _verified_caller_context(request)
        if err is not None:
            return err
        data = dict(request.data) if isinstance(request.data, dict) else {}
        gw_status, body = _forward_gateway(
            "POST",
            "/-/account-pools/test",
            caller,
            json_body=data,
            timeout=20.0,
        )
        return Response(body or {}, status=gw_status)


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
        or not hmac.compare_digest(expected_state.encode(), state_param.encode())
    ):
        return None

    from accounts.models import Organization, User  # noqa: PLC0415

    try:
        user = User.objects.filter(pk=user_id, is_active=True).first()
        org = Organization.objects.filter(pk=org_id).first()
    except (ValueError, TypeError, ValidationError):
        return None
    if user is None or org is None:
        return None
    level = user.get_membership_level(org)
    if level is None:
        return None
    return str(org.id), str(user.pk), _pool_role(level)


class _BrowserOAuthCallbackRenderer(JSONRenderer):
    """Allow browser `Accept: text/html` redirects through DRF content negotiation."""

    media_type = "text/html"
    format = "html"


class AccountPoolsOAuthCallbackView(APIView):
    """GET /agentcc/account-pools/oauth/callback[/]"""

    permission_classes = [AllowAny]
    renderer_classes = [JSONRenderer, _BrowserOAuthCallbackRenderer]

    @validated_request(
        query_serializer=AccountPoolOAuthCallbackQuerySerializer,
        responses={200: AccountPoolOAuthCallbackResponseSerializer},
    )
    def get(self, request):
        params = {
            k: request.query_params.get(k)
            for k in ("state", "code", "error")
            if request.query_params.get(k)
        }
        is_browser_redirect = (
            not request.headers.get("Authorization")
            and "text/html" in request.headers.get("Accept", "")
            and "application/json" not in request.headers.get("Accept", "")
        )

        if getattr(getattr(request, "user", None), "is_authenticated", False):
            # This GET connects an account, so it is a write to a support session.
            refuse_support_session(request)
            caller, err = _verified_caller_context(request)
            if err is not None:
                return err
        else:
            caller = _resolve_oauth_cookie_caller(request, params.get("state", ""))
            if caller is None:
                return _pool_error(
                    status.HTTP_401_UNAUTHORIZED,
                    "unauthorized",
                    "Authentication or valid OAuth session cookie is required.",
                )

        org_id, user_id, _ = caller
        gw_status, body = _forward_gateway(
            "GET",
            "/-/account-pools/oauth/callback",
            caller,
            params=params or None,
            extra_headers={"X-Agentcc-Mirror-Credentials": "1"},
        )
        if 200 <= gw_status < 300 and isinstance(body, dict):
            raw_acc = body.get("account")
            acc: dict[str, Any] = raw_acc if isinstance(raw_acc, dict) else body
            exchanged_creds = body.pop("credentials", None)
            if isinstance(raw_acc, dict):
                acc_creds = raw_acc.pop("credentials", None)
                if exchanged_creds is None:
                    exchanged_creds = acc_creds
            acc_id = str(acc.get("id") or "").strip()
            if acc_id:
                persist_account_record(
                    org_id,
                    acc_id,
                    owner_user_id=user_id,
                    provider=acc.get("provider") or body.get("provider", ""),
                    label=acc.get("label") or "",
                    auth_type=acc.get("auth_type") or "oauth",
                    scope=acc.get("scope") or "personal",
                    credentials=exchanged_creds
                    if isinstance(exchanged_creds, dict)
                    else None,
                    base_url=acc.get("base_url") or "",
                    models_list=acc.get("models"),
                    **_reported_model_fields(acc),
                    oauth_provider=acc.get("oauth_provider")
                    or body.get("provider", ""),
                    oauth_scopes=acc.get("oauth_scopes"),
                )

        samesite = _oauth_cookie_samesite()
        if is_browser_redirect:
            outcome = (
                "connected"
                if 200 <= gw_status < status.HTTP_300_MULTIPLE_CHOICES
                else "error"
            )
            origin = _frontend_origin()
            target_path = (
                f"{origin}{OAUTH_RETURN_PATH}" if origin else OAUTH_RETURN_PATH
            )
            sep = "&" if "?" in target_path else "?"
            error_obj = body.get("error") if isinstance(body, dict) else None
            error_code = error_obj.get("code") if isinstance(error_obj, dict) else None
            if outcome != "connected" and isinstance(error_code, str) and error_code:
                safe_code = re.sub(r"[^A-Za-z0-9_.-]", "_", error_code)[:80]
                sep_code = "&" if "?" in target_path else "?"
                target_path = f"{target_path}{sep_code}error_code={safe_code}"
                sep = "&"
            redirect_resp = HttpResponseRedirect(f"{target_path}{sep}oauth={outcome}")
            redirect_resp["Cache-Control"] = "no-store"
            redirect_resp["Referrer-Policy"] = "no-referrer"
            redirect_resp.delete_cookie(
                OAUTH_COOKIE_NAME,
                path="/agentcc/account-pools/oauth/callback",
                samesite=samesite,
            )
            return redirect_resp

        resp = Response(body or {}, status=gw_status)
        resp.delete_cookie(
            OAUTH_COOKIE_NAME,
            path="/agentcc/account-pools/oauth/callback",
            samesite=samesite,
        )
        return resp


def _verify_internal_admin_token(request) -> bool:
    sent = (
        request.headers.get("X-Agentcc-Admin-Token")
        or request.META.get("HTTP_X_AGENTCC_ADMIN_TOKEN")
        or ""
    ).strip()
    if not sent:
        return False
    allow_insecure = insecure_admin_token_allowed()
    expected = usable_admin_token(
        (getattr(agentcc_perms, "AGENTCC_ADMIN_TOKEN", "") or "").strip(),
        allow_insecure,
    )
    previous = usable_admin_token(
        (getattr(agentcc_perms, "AGENTCC_ADMIN_TOKEN_PREVIOUS", "") or "").strip(),
        allow_insecure,
    )
    if expected and hmac.compare_digest(sent.encode("utf-8"), expected.encode("utf-8")):
        return True
    if previous and hmac.compare_digest(sent.encode("utf-8"), previous.encode("utf-8")):
        return True
    return False


@csrf_exempt
def account_pools_internal_state(request):
    """Gateway-only startup rehydration endpoint (returns durable policies and
    mirrored OAuth accounts so a store wipe never reverts policy settings or
    drops OAuth accounts)."""
    if request.method != "GET":
        return JsonResponse(
            {
                "type": "error",
                "code": "method_not_allowed",
                "detail": "Method not allowed",
                "error": "method_not_allowed",
            },
            status=405,
        )
    if not _verify_internal_admin_token(request):
        return JsonResponse(
            {
                "type": "error",
                "code": "unauthorized",
                "detail": "Unauthorized",
                "error": "unauthorized",
            },
            status=401,
        )
    resp = JsonResponse(export_internal_rehydration_state(), status=200)
    resp["Cache-Control"] = "no-store"
    return resp


@csrf_exempt
def account_pools_internal_mirror(request):
    """Gateway-only callback to persist what it changed on its own: a renewed
    sign-in (``credentials``), a new model list (``models``), or both.

    ``{"mirrored": false}`` means the account is not saved here, which for a new
    one can mean not yet: the gateway tries again."""
    import json  # noqa: PLC0415

    if request.method != "POST":
        return JsonResponse(
            {
                "type": "error",
                "code": "method_not_allowed",
                "detail": "Method not allowed",
                "error": "method_not_allowed",
            },
            status=405,
        )
    if not _verify_internal_admin_token(request):
        return JsonResponse(
            {
                "type": "error",
                "code": "unauthorized",
                "detail": "Unauthorized",
                "error": "unauthorized",
            },
            status=401,
        )
    try:
        payload = json.loads(request.body.decode("utf-8") or "{}")
    except (ValueError, UnicodeDecodeError):
        return JsonResponse(
            {
                "type": "error",
                "code": "invalid_json",
                "detail": "Invalid JSON",
                "error": "invalid_json",
            },
            status=400,
        )
    if not isinstance(payload, dict):
        return JsonResponse(
            {
                "type": "error",
                "code": "invalid_payload",
                "detail": "Invalid payload",
                "error": "invalid_payload",
            },
            status=400,
        )
    ws_raw = str(payload.get("workspace_id") or "").strip()
    acc_id = str(payload.get("account_id") or "").strip()
    patch: dict[str, Any] = {}
    creds = payload.get("credentials")
    if isinstance(creds, dict) and creds:
        patch["credentials"] = creds
    models = payload.get("models")
    if isinstance(models, dict) and isinstance(models.get("discovered_models"), list):
        patch.update(_discovery_patch(models))
    # A part that was sent but cannot be read is an error, never half a save.
    unread = (bool(creds) and "credentials" not in patch) or (
        bool(models) and "discovered_models" not in patch
    )
    if not ws_raw or not acc_id or not patch or unread:
        return JsonResponse(
            {
                "type": "error",
                "code": "missing_fields",
                "detail": "Missing required fields",
                "error": "missing_fields",
            },
            status=400,
        )
    try:
        updated = update_persisted_account(ws_raw, acc_id, patch)
    except ValidationError:
        # A workspace ID that is not one names no saved account.
        updated = None
    return JsonResponse({"mirrored": updated is not None}, status=200)
