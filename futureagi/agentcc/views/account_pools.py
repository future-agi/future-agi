"""OAuth-only Connected Accounts proxy & Codex OAuth views (`/agentcc/account-pools*`)."""

import re
from typing import Any

import structlog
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
    AccountPoolUpdateRequestSerializer,
)
from agentcc.serializers.contracts import AgentccEmptyRequestSerializer
from agentcc.services import gateway_client
from agentcc.services.account_pool_persistence import (
    list_persisted_accounts,
    persist_account_record,
    persist_oauth_client_config,
    persist_pool_policy,
    rehydrate_org_accounts_to_gateway,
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
    "models": ["gpt-5.3-codex", "gpt-5.2-codex", "gpt-5.1-codex"],
}


def _pool_error(http_status, code, message):
    return Response({"error": {"code": code, "message": message}}, status=http_status)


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
    }


def _is_oauth_only_payload(data):
    auth_type = str(data.get("auth_type") or "oauth").strip().lower()
    if auth_type not in _OAUTH_AUTH_TYPES:
        return False
    creds = data.get("credentials")
    return not (
        isinstance(creds, dict)
        and creds.get("api_key")
        and not creds.get("access_token")
    )


def _forward_gateway(
    method, path, caller, *, params=None, json_body=None, timeout=20.0
):
    try:
        client = gateway_client.get_gateway_client()
        gw_status, body = client.account_pools_request(
            method,
            path,
            headers=_proxy_headers(*caller),
            params=params,
            json_body=json_body,
            timeout=timeout,
        )
        if gw_status == status.HTTP_401_UNAUTHORIZED:
            return (
                status.HTTP_502_BAD_GATEWAY,
                {
                    "error": {
                        "code": "gateway_auth_error",
                        "message": "Gateway rejected internal authentication for Connected Accounts.",
                    }
                },
            )
        return gw_status, body
    except GatewayClientError as exc:
        err_status = (
            status.HTTP_502_BAD_GATEWAY
            if exc.status_code == status.HTTP_401_UNAUTHORIZED
            else exc.status_code
        )
        return err_status, {"error": {"code": exc.error_code, "message": str(exc)}}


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
        if gw_status == status.HTTP_200_OK and isinstance(body, dict):
            accounts = body.get("accounts")
            if isinstance(accounts, list) and len(accounts) == 0:
                persisted = list_persisted_accounts(
                    org_id, caller_user_id=user_id, role=role
                )
                if persisted:
                    if role in ("admin", "owner"):
                        try:
                            rehydrate_org_accounts_to_gateway(
                                gateway_client.get_gateway_client(),
                                org_id,
                                _proxy_headers(*caller),
                            )
                        except (GatewayClientError, OSError):
                            logger.warning(
                                "account_pool_rehydrate_error", org_id=org_id
                            )
                    return Response(
                        {
                            "accounts": persisted,
                            "rehydrated": role in ("admin", "owner"),
                        }
                    )
            return Response(body, status=gw_status)
        return Response(
            {
                "accounts": list_persisted_accounts(
                    org_id, caller_user_id=user_id, role=role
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
        if not _is_oauth_only_payload(data):
            return _pool_error(
                status.HTTP_400_BAD_REQUEST,
                "oauth_only_required",
                "Connected Accounts supports OAuth connections only. Configure API keys under Gateway Providers.",
            )
        payload = dict(data)
        payload["auth_type"] = str(data.get("auth_type") or "oauth").strip().lower()
        payload["owner_user_id"] = user_id
        if str(payload.get("provider") or "").lower() in ("codex", "openai-codex"):
            payload["provider"] = "openai-codex"
            payload.setdefault("oauth_provider", "openai-codex")
            payload.setdefault("models", CODEX_OAUTH_DEFAULTS["models"])
        gw_status, body = _forward_gateway(
            "POST", "/-/account-pools", caller, json_body=payload
        )
        if 200 <= gw_status < 300 and isinstance(body, dict):
            raw_acc = body.get("account")
            acc: dict[str, Any] = raw_acc if isinstance(raw_acc, dict) else body
            acc_id = str(acc.get("id") or payload.get("id") or "").strip()
            if acc_id:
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
        if (
            "auth_type" in patch_data
            and str(patch_data["auth_type"]).lower() not in _OAUTH_AUTH_TYPES
        ):
            return _pool_error(
                status.HTTP_400_BAD_REQUEST,
                "oauth_only_required",
                "Connected Accounts supports OAuth connections only.",
            )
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
        gw_status, body = _forward_gateway("GET", "/-/account-pools/policy", caller)
        return Response(body or {}, status=gw_status)

    @validated_request(
        request_serializer=AccountPoolPolicyRequestSerializer,
        responses={200: AccountPoolPolicyResponseSerializer},
    )
    def put(self, request):
        caller, err = _verified_caller_context(request)
        if err is not None:
            return err
        data = request.data if isinstance(request.data, dict) else {}
        gw_status, body = _forward_gateway(
            "PUT", "/-/account-pools/policy", caller, json_body=data
        )
        if 200 <= gw_status < 300:
            persist_pool_policy(caller[0], data)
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
        if str(data.get("provider") or "").strip().lower() in (
            "codex",
            "openai-codex",
            "chatgpt",
        ):
            data["provider"] = "openai-codex"
            data.setdefault("auth_url", CODEX_OAUTH_DEFAULTS["auth_url"])
            data.setdefault("token_url", CODEX_OAUTH_DEFAULTS["token_url"])
            data.setdefault("scopes", CODEX_OAUTH_DEFAULTS["scopes"])
        gw_status, body = _forward_gateway(
            "POST", "/-/account-pools/oauth/start", caller, json_body=data
        )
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
        gw_status, body = _forward_gateway(
            "POST", "/-/account-pools/oauth/exchange", caller, json_body=data
        )
        if 200 <= gw_status < 300 and isinstance(body, dict):
            raw_acc = body.get("account")
            acc: dict[str, Any] = raw_acc if isinstance(raw_acc, dict) else body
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
                    models_list=acc.get("models") or CODEX_OAUTH_DEFAULTS["models"],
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
            "POST", f"/-/account-pools/{account_id}/oauth/refresh", caller
        )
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
