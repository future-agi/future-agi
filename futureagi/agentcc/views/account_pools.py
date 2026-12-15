"""OAuth-only Connected Accounts proxy & Codex OAuth views (`/agentcc/account-pools*`)."""

import json
import re
from typing import Any

import structlog
from django.http import JsonResponse
from django.views.decorators.csrf import csrf_exempt
from rest_framework import status
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from accounts.models.organization_membership import OrganizationMembership
from accounts.utils import get_request_organization
from agentcc.serializers.account_pools import (
    AccountPoolCreateRequestSerializer,
    AccountPoolMutationResponseSerializer,
    AccountPoolOAuthClientConfigRequestSerializer,
    AccountPoolOAuthClientConfigResponseSerializer,
    AccountPoolOAuthExchangeRequestSerializer,
    AccountPoolOAuthStartRequestSerializer,
    AccountPoolOAuthStartResponseSerializer,
    AccountPoolPolicyRequestSerializer,
    AccountPoolPolicyResponseSerializer,
    AccountPoolsHealthResponseSerializer,
    AccountPoolsListResponseSerializer,
    AccountPoolsModelsRefreshRequestSerializer,
    AccountPoolsModelsRefreshResponseSerializer,
    AccountPoolsModelsResponseSerializer,
    AccountPoolsTestRequestSerializer,
    AccountPoolsTestResponseSerializer,
    AccountPoolUpdateRequestSerializer,
)
from agentcc.serializers.contracts import AgentccEmptyRequestSerializer
from agentcc.services import gateway_client
from agentcc.services.account_pool_persistence import (
    CODEX_SHARING_POLICY_KEY,
    export_internal_rehydration_state,
    gateway_policy_payload,
    get_persisted_pool_policy,
    list_persisted_accounts,
    persist_account_record,
    persist_oauth_client_config,
    persist_pool_policy,
    rehydrate_oauth_configs_to_gateway,
    rehydrate_org_accounts_to_gateway,
    rehydrate_org_policy_to_gateway,
    soft_delete_persisted_account,
    update_persisted_account,
)
from agentcc.services.gateway_client import GatewayClientError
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


def _pool_error(http_status, code, message):
    return Response(
        {
            "type": "api_error",
            "code": code,
            "detail": message,
            "error": {"code": code, "message": message},
        },
        status=http_status,
    )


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
    membership = (
        OrganizationMembership.no_workspace_objects.filter(
            organization=org, user=user, deleted=False
        )
        .values("role")
        .first()
    )
    raw_role = membership["role"] if membership is not None else ""
    role = (
        str(raw_role or getattr(user, "organization_role", "") or "member")
        .strip()
        .lower()
    )
    if role in ("org_admin", "organization_admin"):
        role = "admin"
    return (str(org.id), str(user.id), role), None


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


def _attach_model_metadata(accounts, persisted):
    """Merge separate user-chosen vs discovered model stores and explicit verification state."""
    by_id = {str(p.get("id")): p for p in (persisted or []) if isinstance(p, dict)}
    out = []
    for acc in accounts:
        if not isinstance(acc, dict):
            continue
        p = by_id.get(str(acc.get("id")), {})
        raw_user_models = acc.get("user_models")
        if not isinstance(raw_user_models, list):
            raw_user_models = p.get("user_models")
        user_models = list(raw_user_models) if isinstance(raw_user_models, list) else []
        raw_discovered = acc.get("discovered_models")
        if not isinstance(raw_discovered, list):
            raw_discovered = p.get("discovered_models")
        discovered_models = (
            list(raw_discovered) if isinstance(raw_discovered, list) else []
        )
        gw_models = list(acc.get("models") or [])
        if not discovered_models and gw_models and not user_models:
            discovered_models = gw_models
        merged = []
        seen = set()
        for m in [*user_models, *discovered_models, *gw_models]:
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


def _codex_workspace_sharing_error(org_id, provider, scope):
    """Block sharing one personal Codex (ChatGPT) login org-wide until an admin opts in."""
    if not _is_codex_provider(provider):
        return None
    if str(scope or "personal").strip().lower() == "personal":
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


def _friendly_oauth_start_error(gw_status, body):
    """Replace raw gateway sign-in errors with actionable, coded messages."""
    message = ""
    if isinstance(body, dict):
        err = body.get("error")
        message = str(err.get("message") if isinstance(err, dict) else err or "")
    lowered = message.lower()
    if "redirect_uri" in lowered and "https" in lowered:
        return _pool_error(
            status.HTTP_400_BAD_REQUEST,
            "oauth_redirect_requires_https",
            "Browser sign-in needs this app to be served over HTTPS on a public "
            "hostname. Open the dashboard through its HTTPS URL, or use the "
            "workspace OAuth client settings to register an HTTPS redirect URI.",
        )
    if "client" in lowered and (
        "not configured" in lowered
        or "no oauth client" in lowered
        or "missing" in lowered
    ):
        return _pool_error(
            status.HTTP_400_BAD_REQUEST,
            "oauth_client_not_configured",
            "No OAuth client app is configured for this provider yet. An admin "
            "needs to add a client ID and secret first.",
        )
    return None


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


class AccountPoolsCollectionView(APIView):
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
        if gw_status == status.HTTP_200_OK and isinstance(body, dict):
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
                },
                status=gw_status,
            )
        return Response(
            {
                "accounts": _attach_model_metadata(
                    _enrich_owner_names(org_id, _oauth_only(persisted)),
                    persisted,
                ),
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
        invalid = _oauth_create_error(data)
        if invalid is not None:
            return invalid
        payload = dict(data)
        payload["auth_type"] = str(data["auth_type"]).strip().lower()
        # Ownership is always the verified caller, never a client-supplied id.
        payload["owner_user_id"] = user_id
        if _is_codex_provider(payload.get("provider")):
            payload["provider"] = "openai-codex"
            payload.setdefault("oauth_provider", "openai-codex")
        blocked = _codex_workspace_sharing_error(
            org_id, payload.get("provider"), payload.get("scope")
        )
        if blocked is not None:
            return blocked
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
                    user_models=explicit_models
                    if isinstance(explicit_models, list)
                    else [],
                    models_verified=False,
                    oauth_provider=acc.get("oauth_provider")
                    or payload.get("oauth_provider", ""),
                )
        return Response(body or {}, status=gw_status)


class AccountPoolsDetailView(APIView):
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
            update_persisted_account(caller[0], account_id, patch_data)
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
            soft_delete_persisted_account(
                caller[0], account_id, caller_user_id=caller[1], role=caller[2]
            )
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


class AccountPoolsPolicyView(APIView):
    permission_classes = [IsAuthenticated]

    @validated_request(
        responses={200: AccountPoolPolicyResponseSerializer},
    )
    def get(self, request):
        caller, err = _verified_caller_context(request)
        if err is not None:
            return err
        org_id = caller[0]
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
        effective = rehydrate_org_policy_to_gateway(
            gateway_client.get_gateway_client(),
            org_id,
            _proxy_headers(*caller),
            body if isinstance(body, dict) else {},
        )
        merged = effective if effective is not None else (body or {})
        return Response({**merged, **codex_sharing}, status=gw_status)

    @validated_request(
        request_serializer=AccountPoolPolicyRequestSerializer,
        responses={200: AccountPoolPolicyResponseSerializer},
    )
    def put(self, request):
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
                "PUT", "/-/account-pools/policy", caller, json_body=data
            )
        else:
            gw_status, body = status.HTTP_200_OK, {}
        if 200 <= gw_status < 300:
            persist_pool_policy(org_id, {**data, **local_only})
            body = {**(body if isinstance(body, dict) else {}), **local_only}
        return Response(body or {}, status=gw_status)


class AccountPoolsOAuthStartView(APIView):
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
                        return Response(body or {}, status=gw_status)
                    friendly = _friendly_oauth_start_error(gw_status, body)
            if friendly is not None:
                return friendly
        return Response(body or {}, status=gw_status)


class AccountPoolOAuthExchangeView(APIView):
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
                    provider=acc.get("provider")
                    or data.get("provider", "openai-codex"),
                    label=acc.get("label") or data.get("label", ""),
                    auth_type="oauth",
                    scope=acc.get("scope") or data.get("scope", "personal"),
                    credentials=exchanged_creds
                    if isinstance(exchanged_creds, dict)
                    else None,
                    models_list=acc.get("models"),
                    oauth_provider=acc.get("oauth_provider")
                    or data.get("provider", "openai-codex"),
                )
        return Response(body or {}, status=gw_status)


class AccountPoolsOAuthRefreshView(APIView):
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
            refreshed_creds = body.pop("credentials", None)
            raw_acc = body.get("account")
            if isinstance(raw_acc, dict):
                acc_creds = raw_acc.pop("credentials", None)
                if refreshed_creds is None:
                    refreshed_creds = acc_creds
                acc: dict[str, Any] = raw_acc
            else:
                acc = body
            patch_data: dict[str, Any] = {}
            models = acc.get("models")
            if isinstance(models, list) and models:
                patch_data["models"] = models
            if isinstance(refreshed_creds, dict) and refreshed_creds:
                patch_data["credentials"] = refreshed_creds
            if patch_data:
                update_persisted_account(caller[0], account_id, patch_data)
            if isinstance(raw_acc, dict):
                return Response(raw_acc, status=gw_status)
        return Response(body or {}, status=gw_status)


class AccountPoolsOAuthClientConfigView(APIView):
    permission_classes = [IsAuthenticated]

    @validated_request(
        request_serializer=AccountPoolOAuthClientConfigRequestSerializer,
        responses={200: AccountPoolOAuthClientConfigResponseSerializer},
    )
    def put(self, request):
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
            "PUT", "/-/account-pools/oauth/client-config", caller, json_body=data
        )
        return Response(
            body or {"provider": provider, "client_id": client_id}, status=gw_status
        )


class AccountPoolsModelsView(APIView):
    permission_classes = [IsAuthenticated]

    @validated_request(
        responses={200: AccountPoolsModelsResponseSerializer},
    )
    def get(self, request):
        caller, err = _verified_caller_context(request)
        if err is not None:
            return err
        gw_status, body = _forward_gateway("GET", "/-/account-pools/models", caller)
        return Response(body or {}, status=gw_status)


class AccountPoolsModelsRefreshView(APIView):
    permission_classes = [IsAuthenticated]

    @validated_request(
        request_serializer=AccountPoolsModelsRefreshRequestSerializer,
        responses={200: AccountPoolsModelsRefreshResponseSerializer},
    )
    def post(self, request):
        caller, err = _verified_caller_context(request)
        if err is not None:
            return err
        org_id = caller[0]
        gw_status, body = _forward_gateway(
            "POST", "/-/account-pools/models/refresh", caller, json_body={}
        )
        if 200 <= gw_status < 300 and isinstance(body, dict):
            accounts = body.get("accounts")
            if isinstance(accounts, list):
                for acc in accounts:
                    if not isinstance(acc, dict) or not acc.get("id"):
                        continue
                    discovered = acc.get("discovered_models")
                    if isinstance(discovered, list):
                        persist_account_record(
                            org_id,
                            acc["id"],
                            provider=acc.get("provider", ""),
                            label=acc.get("label", ""),
                            auth_type=acc.get("auth_type", "oauth"),
                            scope=acc.get("scope", "personal"),
                            owner_user_id=acc.get("owner_user_id", ""),
                            models_list=acc.get("models") or discovered,
                            discovered_models=discovered,
                            models_verified=bool(acc.get("models_verified", False)),
                        )
        return Response(body or {}, status=gw_status)


class AccountPoolsTestView(APIView):
    permission_classes = [IsAuthenticated]

    @validated_request(
        request_serializer=AccountPoolsTestRequestSerializer,
        responses={200: AccountPoolsTestResponseSerializer},
    )
    def post(self, request):
        caller, err = _verified_caller_context(request)
        if err is not None:
            return err
        payload = (
            dict(request.validated_data)
            if isinstance(request.validated_data, dict)
            else {}
        )
        gw_status, body = _forward_gateway(
            "POST", "/-/account-pools/test", caller, json_body=payload
        )
        return Response(body or {}, status=gw_status)


def _verify_internal_admin_token(request) -> bool:
    import hmac

    from agentcc import permissions as agentcc_perms

    sent = str(request.headers.get("X-Agentcc-Admin-Token") or "").strip()
    if not sent:
        return False
    expected = str(getattr(agentcc_perms, "AGENTCC_ADMIN_TOKEN", "") or "").strip()
    previous = str(
        getattr(agentcc_perms, "AGENTCC_ADMIN_TOKEN_PREVIOUS", "") or ""
    ).strip()
    if expected and hmac.compare_digest(sent.encode("utf-8"), expected.encode("utf-8")):
        return True
    if previous and hmac.compare_digest(sent.encode("utf-8"), previous.encode("utf-8")):
        return True
    return False


@csrf_exempt
def account_pools_internal_state(request):
    """Gateway-only startup rehydration endpoint (returns durable policies and
    mirrored OAuth accounts so a store wipe never reverts fallback_to_byok or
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
    return JsonResponse(export_internal_rehydration_state(), status=200)


@csrf_exempt
def account_pools_internal_mirror(request):
    """Gateway-only callback to persist rotated OAuth tokens after background refresh."""
    import json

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
    creds = payload.get("credentials")
    if not ws_raw or not acc_id or not isinstance(creds, dict) or not creds:
        return JsonResponse(
            {
                "type": "error",
                "code": "missing_fields",
                "detail": "Missing required fields",
                "error": "missing_fields",
            },
            status=400,
        )
    updated = update_persisted_account(ws_raw, acc_id, {"credentials": creds})
    return JsonResponse({"mirrored": updated is not None}, status=200)
