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

_CODEX_PROVIDERS = frozenset({"codex", "openai-codex", "chatgpt", "openai-oidc"})
_REMOVED_CODEX_SHARING_POLICY_KEY = "allow_shared_codex_subscriptions"


def is_codex_provider(*providers):
    return any(str(p or "").strip().lower() in _CODEX_PROVIDERS for p in providers)


def is_codex_account(provider="", oauth_provider="", auth_type="oauth"):
    prov = str(provider or "").strip().lower()
    oauth_prov = str(oauth_provider or "").strip().lower()
    if prov in _CODEX_PROVIDERS or oauth_prov in _CODEX_PROVIDERS:
        return True
    at = str(auth_type or "").strip().lower()
    return prov == "openai" and oauth_prov == "" and (not at or at in OAUTH_AUTH_TYPES)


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


def _normalize_model_ids(values):
    out = []
    seen = set()
    for raw in values or []:
        item = str(raw or "").strip()
        if item and item not in seen:
            seen.add(item)
            out.append(item)
    return out


def _merge_model_ids(*groups):
    merged = []
    seen = set()
    for group in groups:
        for item in _normalize_model_ids(group):
            if item not in seen:
                seen.add(item)
                merged.append(item)
    return merged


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
    user_models=None,
    discovered_models=None,
    models_verified=None,
    paused=False,
    oauth_provider="",
    oauth_scopes=None,
):
    """Upsert a Fernet-encrypted Connected Account record scoped to org_id.

    User-chosen model IDs (`user_models`) and live-discovered model IDs
    (`discovered_models`) are stored separately so refreshes or rehydration
    never erase user-chosen IDs, and unverified states remain explicit.
    """
    existing = AgentccAccountPoolRecord.objects.filter(
        organization_id=org_id,
        gateway_account_id=str(gateway_account_id),
        deleted=False,
    ).first()
    if user_models is not None:
        resolved_user_models = _normalize_model_ids(user_models)
    elif existing is not None:
        resolved_user_models = _normalize_model_ids(
            getattr(existing, "user_models", None)
        )
    else:
        resolved_user_models = _normalize_model_ids(models_list)

    if discovered_models is not None:
        resolved_discovered = _normalize_model_ids(discovered_models)
    elif existing is not None:
        resolved_discovered = _normalize_model_ids(
            getattr(existing, "discovered_models", None)
        )
    else:
        resolved_discovered = []

    if models_verified is not None:
        resolved_verified = bool(models_verified)
    elif discovered_models is not None:
        resolved_verified = len(resolved_discovered) > 0
    elif existing is not None:
        resolved_verified = bool(getattr(existing, "models_verified", False))
    else:
        resolved_verified = False

    effective_models = _merge_model_ids(
        resolved_user_models,
        resolved_discovered,
        models_list if user_models is None and discovered_models is None else [],
    )

    defaults = {
        "owner_user_id": str(owner_user_id or ""),
        "provider": str(provider or ""),
        "label": str(label or ""),
        "auth_type": str(auth_type or "oauth"),
        "scope": "personal"
        if is_codex_account(provider, oauth_provider, auth_type)
        else str(scope or "personal"),
        "base_url": str(base_url or ""),
        "models_list": effective_models,
        "user_models": resolved_user_models,
        "discovered_models": resolved_discovered,
        "models_verified": resolved_verified,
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
            if field == "scope":
                eff_provider = (
                    patch.get("provider")
                    if "provider" in patch
                    else getattr(rec, "provider", "")
                )
                eff_oauth_provider = (
                    patch.get("oauth_provider")
                    if "oauth_provider" in patch
                    else getattr(rec, "oauth_provider", "")
                )
                rec_auth_type = getattr(rec, "auth_type", "oauth")
                if is_codex_account(
                    eff_provider, eff_oauth_provider, rec_auth_type
                ) or is_codex_account(
                    getattr(rec, "provider", ""),
                    getattr(rec, "oauth_provider", ""),
                    rec_auth_type,
                ):
                    setattr(rec, field, "personal")
                    continue
                raw_scope = patch[field]
                if raw_scope is None or not str(raw_scope).strip():
                    continue
                setattr(rec, field, str(raw_scope).strip())
            else:
                setattr(rec, field, patch[field])
    models_changed = False
    if isinstance(patch.get("user_models"), list):
        rec.user_models = _normalize_model_ids(patch["user_models"])
        models_changed = True
    elif isinstance(patch.get("models"), list):
        # Explicit PATCH models are user-chosen and kept separate from discovery.
        rec.user_models = _normalize_model_ids(patch["models"])
        models_changed = True
    if isinstance(patch.get("discovered_models"), list):
        rec.discovered_models = _normalize_model_ids(patch["discovered_models"])
        rec.models_verified = (
            bool(patch["models_verified"])
            if "models_verified" in patch
            else len(rec.discovered_models) > 0
        )
        models_changed = True
    elif "models_verified" in patch:
        rec.models_verified = bool(patch["models_verified"])
    if models_changed:
        rec.models_list = _merge_model_ids(rec.user_models, rec.discovered_models)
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
    out = []
    for r in qs:
        is_codex = is_codex_account(r.provider, r.oauth_provider, r.auth_type)
        if (
            caller_user_id
            and is_codex
            and str(r.owner_user_id or "") != str(caller_user_id)
        ):
            continue
        out.append(
            {
                "id": r.gateway_account_id,
                "provider": r.provider,
                "label": r.label or r.gateway_account_id,
                "auth_type": r.auth_type,
                "scope": "personal" if is_codex else r.scope,
                "owner_user_id": r.owner_user_id,
                "models": _merge_model_ids(
                    getattr(r, "user_models", None),
                    getattr(r, "discovered_models", None),
                    getattr(r, "models_list", None),
                ),
                "user_models": _normalize_model_ids(getattr(r, "user_models", None)),
                "discovered_models": _normalize_model_ids(
                    getattr(r, "discovered_models", None)
                ),
                "models_verified": bool(getattr(r, "models_verified", False)),
                "models_status": (
                    "verified" if getattr(r, "models_verified", False) else "unverified"
                ),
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
        )
    return out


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


def list_persisted_oauth_client_configs(org_id):
    """Return bounded, secret-free saved OAuth client app configs for ``org_id``."""
    rows = (
        AgentccAccountPoolOAuthConfig.objects.filter(
            organization_id=org_id, deleted=False
        )
        .only("provider", "client_id", "redirect_uri", "encrypted_client_secret")
        .order_by("provider")[:50]
    )
    return [
        {
            "provider": str(cfg.provider or "").strip().lower(),
            "client_id": str(cfg.client_id or "").strip(),
            "redirect_uri": str(cfg.redirect_uri or "").strip(),
            "configured": bool(str(cfg.client_id or "").strip()),
            "has_secret": bool(cfg.encrypted_client_secret),
        }
        for cfg in rows
        if str(cfg.client_id or "").strip()
    ]


def get_persisted_pool_policy(org_id):
    policy = AgentccAccountPoolPolicy.objects.filter(
        organization_id=org_id, deleted=False
    ).first()
    return gateway_policy_payload(policy.policy_config) if policy is not None else {}


def persist_pool_policy(org_id, policy_config):
    """Merge ``policy_config`` into the stored policy so partial PUTs keep other keys."""
    merged = get_persisted_pool_policy(org_id)
    merged.update(gateway_policy_payload(policy_config))
    policy, _ = AgentccAccountPoolPolicy.objects.update_or_create(
        organization_id=org_id,
        defaults={"policy_config": merged, "deleted": False},
    )
    return policy


def gateway_policy_payload(policy_config):
    """Strip removed keys before reading or forwarding a pool policy."""
    return {
        k: v
        for k, v in dict(policy_config or {}).items()
        if k != _REMOVED_CODEX_SHARING_POLICY_KEY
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
        user_models = _normalize_model_ids(getattr(rec, "user_models", None))
        discovered_models = _normalize_model_ids(
            getattr(rec, "discovered_models", None)
        )
        effective_models = _merge_model_ids(
            user_models, discovered_models, getattr(rec, "models_list", None)
        )
        payload = {
            "id": rec.gateway_account_id,
            "provider": rec.provider,
            "label": rec.label,
            "auth_type": rec.auth_type,
            "scope": "personal"
            if is_codex_account(rec.provider, rec.oauth_provider, rec.auth_type)
            else ((rec.scope or "").strip() or "personal"),
            "owner_user_id": rec.owner_user_id,
            "models": effective_models,
            "user_models": user_models,
            "discovered_models": discovered_models,
            "models_verified": bool(getattr(rec, "models_verified", False)),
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


def _positive_float(value, default: float) -> float:
    if isinstance(value, bool) or value is None:
        return default
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return default
    return parsed if parsed > 0 else default


def _positive_int(value, default: int) -> int:
    if isinstance(value, bool) or value is None:
        return default
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return default
    return parsed if parsed > 0 else default


def export_internal_rehydration_state() -> dict[str, list[dict]]:
    """Export active durable pool policies and encrypted OAuth accounts for gateway
    startup rehydration after a Redis/file store wipe (served only over the
    admin-token internal route)."""
    policies: list[dict] = []
    for pol in AgentccAccountPoolPolicy.objects.filter(deleted=False):
        cfg = pol.policy_config if isinstance(pol.policy_config, dict) else {}
        gw_pol = gateway_policy_payload(cfg)
        strategy = (
            str(
                gw_pol.get("strategy")
                or gw_pol.get("default_strategy")
                or "cache_sticky_balanced"
            ).strip()
            or "cache_sticky_balanced"
        )
        managed_prompt_caching = gw_pol.get("managed_prompt_caching")
        if managed_prompt_caching is None:
            managed_prompt_caching = True
        policies.append(
            {
                "workspace_id": str(pol.organization_id),
                "fallback_to_byok": bool(gw_pol.get("fallback_to_byok", True)),
                "strategy": strategy,
                "managed_prompt_caching": bool(managed_prompt_caching),
                "soft_balance_cap_pct": _positive_float(
                    gw_pol.get("soft_balance_cap_pct"), 80.0
                ),
                "sticky_affinity_ttl_sec": _positive_int(
                    gw_pol.get("sticky_affinity_ttl_sec"), 600
                ),
            }
        )

    accounts: list[dict] = []
    for rec in AgentccAccountPoolRecord.objects.filter(deleted=False):
        if not rec.encrypted_credentials:
            continue
        if str(rec.auth_type or "").lower() not in OAUTH_AUTH_TYPES:
            continue
        creds = _decrypt_payload(rec.encrypted_credentials)
        if not isinstance(creds, dict) or not creds:
            continue
        user_models = _normalize_model_ids(getattr(rec, "user_models", None))
        discovered_models = _normalize_model_ids(
            getattr(rec, "discovered_models", None)
        )
        effective_models = _merge_model_ids(
            user_models, discovered_models, getattr(rec, "models_list", None)
        )
        accounts.append(
            {
                "workspace_id": str(rec.organization_id),
                "owner_user_id": str(rec.owner_user_id or ""),
                "account": {
                    "id": rec.gateway_account_id,
                    "provider": rec.provider,
                    "label": rec.label,
                    "auth_type": rec.auth_type,
                    "scope": (rec.scope or "").strip() or "personal",
                    "models": effective_models,
                    "paused": bool(rec.paused),
                    "oauth_provider": rec.oauth_provider,
                    "priority": rec.priority,
                    "weight": rec.weight,
                    "daily_token_cap": rec.daily_token_cap,
                    "monthly_usd_cap": rec.monthly_usd_cap,
                    "credentials": creds,
                },
            }
        )
    return {"policies": policies, "accounts": accounts}
