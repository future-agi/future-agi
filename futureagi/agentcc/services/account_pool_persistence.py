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

OAUTH_AUTH_TYPES = frozenset({"oauth", "oauth2", "oauth_pkce", "oidc"})

# Django-owned policy flag: never forwarded to the gateway.
CODEX_SHARING_POLICY_KEY = "allow_shared_codex_subscriptions"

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
            "priority": r.priority,
            "weight": r.weight,
            "daily_token_cap": r.daily_token_cap,
            "monthly_usd_cap": r.monthly_usd_cap,
            # Without stored tokens the gateway cannot be re-seeded after a restart,
            # so the user has to sign in again.
            "needs_reconnect": not bool(r.encrypted_credentials),
            "created_at": r.created_at.isoformat() if r.created_at else None,
        }
        for r in qs
    ]


def persisted_pool_meta(org_id):
    """Return ``{gateway_account_id: {label, provider, scope, owner_user_id}}`` from durable records."""
    return {
        r["gateway_account_id"]: {
            "label": r["label"] or r["gateway_account_id"],
            "provider": r["provider"],
            "scope": str(r["scope"] or "").lower(),
            "owner_user_id": str(r.get("owner_user_id") or "").strip(),
        }
        for r in AgentccAccountPoolRecord.objects.filter(
            organization_id=org_id, deleted=False
        ).values("gateway_account_id", "label", "provider", "scope", "owner_user_id")
    }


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


def get_persisted_pool_policy(org_id):
    policy = AgentccAccountPoolPolicy.objects.filter(
        organization_id=org_id, deleted=False
    ).first()
    return dict(policy.policy_config or {}) if policy is not None else {}


def persist_pool_policy(org_id, policy_config):
    """Merge ``policy_config`` into the stored policy so partial PUTs keep other keys."""
    merged = get_persisted_pool_policy(org_id)
    merged.update(dict(policy_config or {}))
    policy, _ = AgentccAccountPoolPolicy.objects.update_or_create(
        organization_id=org_id,
        defaults={"policy_config": merged, "deleted": False},
    )
    return policy


def gateway_policy_payload(policy_config):
    """Strip Django-owned keys before sending a policy to the gateway."""
    return {
        k: v
        for k, v in dict(policy_config or {}).items()
        if k != CODEX_SHARING_POLICY_KEY
    }


def rehydrate_org_policy_to_gateway(client, org_id, headers, gateway_policy=None):
    """Replay the persisted pool policy when the gateway lost or diverged from it.

    Returns the effective policy (persisted values win) or ``None`` when there is
    nothing persisted for the org.
    """
    persisted = gateway_policy_payload(get_persisted_pool_policy(org_id))
    if not persisted:
        return None
    current = gateway_policy if isinstance(gateway_policy, dict) else {}
    if all(current.get(k) == v for k, v in persisted.items()):
        return {**current, **persisted}
    try:
        gw_status, _ = client.account_pools_request(
            "PUT",
            "/-/account-pools/policy",
            headers=headers,
            json_body=persisted,
            timeout=5.0,
        )
    except (GatewayClientError, OSError):
        logger.warning("account_pool_policy_rehydrate_failed", org_id=str(org_id))
        return {**current, **persisted}
    if not 200 <= gw_status < 300:
        logger.warning("account_pool_policy_rehydrate_rejected", org_id=str(org_id))
    return {**current, **persisted}


def rehydrate_oauth_configs_to_gateway(client, org_id, headers):
    """Replay persisted OAuth client app configs into a gateway that lost them."""
    replayed = 0
    for cfg in AgentccAccountPoolOAuthConfig.objects.filter(
        organization_id=org_id, deleted=False
    ):
        payload = {
            "provider": cfg.provider,
            "client_id": cfg.client_id,
            "client_secret": _decrypt_payload(cfg.encrypted_client_secret).get(
                "client_secret", ""
            ),
            "redirect_uri": cfg.redirect_uri,
            "auth_url": cfg.auth_url,
            "token_url": cfg.token_url,
            "scopes": list(cfg.scopes or []),
        }
        try:
            gw_status, _ = client.account_pools_request(
                "PUT",
                "/-/account-pools/oauth/client-config",
                headers=headers,
                json_body=payload,
                timeout=5.0,
            )
        except (GatewayClientError, OSError):
            logger.warning(
                "account_pool_oauth_config_rehydrate_failed", provider=cfg.provider
            )
            continue
        if 200 <= gw_status < 300:
            replayed += 1
    return replayed


def rehydrate_org_accounts_to_gateway(client, org_id, headers, existing_ids=None):
    """Replay durable Postgres Connected Accounts missing from the gateway pool.

    Only OAuth accounts with stored credentials are replayed; accounts that were
    never mirrored (or are not OAuth) are left for the user to reconnect.
    """
    rehydrated = 0
    present = {str(i) for i in (existing_ids or [])}
    for rec in AgentccAccountPoolRecord.objects.filter(
        organization_id=org_id, deleted=False
    ):
        if rec.gateway_account_id in present or not rec.encrypted_credentials:
            continue
        if str(rec.auth_type or "").lower() not in OAUTH_AUTH_TYPES:
            continue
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
            "priority": rec.priority,
            "weight": rec.weight,
            "daily_token_cap": rec.daily_token_cap,
            "monthly_usd_cap": rec.monthly_usd_cap,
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
