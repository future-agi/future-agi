"""Durable encrypted Postgres persistence & rehydration for Connected Accounts."""

import structlog
from cryptography.fernet import InvalidToken

from agentcc.models import (
    AgentccAccountPoolOAuthConfig,
    AgentccAccountPoolPolicy,
    AgentccAccountPoolRecord,
)
from agentcc.services.gateway_client import GatewayClientError
from integrations.services.credentials import CredentialManager

logger = structlog.get_logger(__name__)


def _encrypt_payload(payload):
    return CredentialManager.encrypt(payload) if payload else b""


def _decrypt_payload(blob):
    if not blob:
        return {}
    raw = bytes(blob) if isinstance(blob, memoryview) else blob
    try:
        decoded = CredentialManager.decrypt(raw)
        return decoded if isinstance(decoded, dict) else {}
    except (InvalidToken, ValueError, TypeError):
        logger.warning("account_pool_decrypt_failed")
        return {}


def persist_account_record(
    org_id,
    gateway_account_id,
    *,
    owner_user_id="",
    provider="",
    label="",
    auth_type="oauth",
    scope="personal",
    credentials=None,
    base_url="",
    models_list=None,
    paused=False,
    oauth_provider="",
    oauth_scopes=None,
):
    """Upsert a Fernet-encrypted Connected Account record scoped to org_id."""
    defaults = {
        "owner_user_id": str(owner_user_id or ""),
        "provider": str(provider or ""),
        "label": str(label or ""),
        "auth_type": str(auth_type or "oauth"),
        "scope": str(scope or "personal"),
        "base_url": str(base_url or ""),
        "models_list": list(models_list or []),
        "paused": bool(paused),
        "oauth_provider": str(oauth_provider or ""),
        "oauth_scopes": list(oauth_scopes or []),
        "deleted": False,
    }
    if credentials:
        defaults["encrypted_credentials"] = _encrypt_payload(credentials)
    rec, _ = AgentccAccountPoolRecord.objects.update_or_create(
        organization_id=org_id,
        gateway_account_id=str(gateway_account_id),
        deleted=False,
        defaults=defaults,
    )
    return rec


def update_persisted_account(org_id, gateway_account_id, patch):
    rec = AgentccAccountPoolRecord.objects.filter(
        organization_id=org_id,
        gateway_account_id=str(gateway_account_id),
        deleted=False,
    ).first()
    if rec is None:
        return None
    for field in (
        "label",
        "scope",
        "paused",
        "priority",
        "weight",
        "daily_token_cap",
        "monthly_usd_cap",
        "strategy",
    ):
        if field in patch:
            setattr(rec, field, patch[field])
    if isinstance(patch.get("models"), list):
        rec.models_list = list(patch["models"])
    if isinstance(patch.get("credentials"), dict) and patch["credentials"]:
        rec.encrypted_credentials = _encrypt_payload(patch["credentials"])
    rec.save()
    return rec


def soft_delete_persisted_account(
    org_id, gateway_account_id, *, caller_user_id="", role="admin"
):
    qs = AgentccAccountPoolRecord.objects.filter(
        organization_id=org_id,
        gateway_account_id=str(gateway_account_id),
        deleted=False,
    )
    if role not in ("admin", "owner"):
        if not caller_user_id:
            return 0
        qs = qs.filter(owner_user_id=str(caller_user_id))
    return qs.update(deleted=True)


def list_persisted_accounts(org_id, *, caller_user_id="", role="member"):
    qs = AgentccAccountPoolRecord.objects.filter(organization_id=org_id, deleted=False)
    if role not in ("admin", "owner") and caller_user_id:
        qs = qs.filter(owner_user_id=str(caller_user_id))
    return [
        {
            "id": r.gateway_account_id,
            "provider": r.provider,
            "label": r.label or r.gateway_account_id,
            "auth_type": r.auth_type,
            "scope": r.scope,
            "owner_user_id": r.owner_user_id,
            "models": list(r.models_list or []),
            "paused": r.paused,
            "oauth_provider": r.oauth_provider,
            "created_at": r.created_at.isoformat() if r.created_at else None,
        }
        for r in qs
    ]


def persist_oauth_client_config(
    org_id,
    provider,
    *,
    client_id,
    client_secret="",
    redirect_uri="",
    auth_url="",
    token_url="",
    scopes=None,
):
    defaults = {
        "client_id": str(client_id),
        "redirect_uri": str(redirect_uri or ""),
        "auth_url": str(auth_url or ""),
        "token_url": str(token_url or ""),
        "scopes": list(scopes or []),
        "deleted": False,
    }
    if client_secret:
        defaults["encrypted_client_secret"] = _encrypt_payload(
            {"client_secret": client_secret}
        )
    cfg, _ = AgentccAccountPoolOAuthConfig.objects.update_or_create(
        organization_id=org_id,
        provider=str(provider).lower().strip(),
        deleted=False,
        defaults=defaults,
    )
    return cfg


def persist_pool_policy(org_id, policy_config):
    policy, _ = AgentccAccountPoolPolicy.objects.update_or_create(
        organization_id=org_id,
        defaults={"policy_config": dict(policy_config or {}), "deleted": False},
    )
    return policy


def rehydrate_org_accounts_to_gateway(client, org_id, headers):
    """Replay durable Postgres Connected Accounts into an empty gateway pool."""
    rehydrated = 0
    for rec in AgentccAccountPoolRecord.objects.filter(
        organization_id=org_id, deleted=False
    ):
        payload = {
            "id": rec.gateway_account_id,
            "provider": rec.provider,
            "label": rec.label,
            "auth_type": rec.auth_type,
            "scope": rec.scope,
            "owner_user_id": rec.owner_user_id,
            "models": list(rec.models_list or []),
            "paused": rec.paused,
            "oauth_provider": rec.oauth_provider,
            "credentials": _decrypt_payload(rec.encrypted_credentials),
        }
        try:
            gw_status, _ = client.account_pools_request(
                "POST",
                "/-/account-pools",
                headers=headers,
                json_body=payload,
                timeout=5.0,
            )
            if 200 <= gw_status < 300:
                rehydrated += 1
        except (GatewayClientError, OSError):
            logger.warning(
                "account_pool_rehydrate_failed", account_id=rec.gateway_account_id
            )
    return rehydrated
