"""Durable encrypted Postgres persistence & rehydration for Connected Accounts."""

import structlog
from cryptography.fernet import InvalidToken
from django.utils import timezone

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
        "scope": str(scope or "personal"),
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
    connected = AgentccAccountPoolRecord.objects.filter(
        organization_id=org_id,
        gateway_account_id=str(gateway_account_id),
        deleted=False,
    )
    rec = connected.first()
    if rec is None:
        return None
    changed = {}

    def put(field, value):
        setattr(rec, field, value)
        changed[field] = value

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
                raw_scope = patch[field]
                if raw_scope is None or not str(raw_scope).strip():
                    continue
                put(field, str(raw_scope).strip())
            else:
                put(field, patch[field])
    models_changed = False
    if isinstance(patch.get("user_models"), list):
        put("user_models", _normalize_model_ids(patch["user_models"]))
        models_changed = True
    elif isinstance(patch.get("models"), list):
        # Explicit PATCH models are user-chosen and kept separate from discovery.
        put("user_models", _normalize_model_ids(patch["models"]))
        models_changed = True
    if isinstance(patch.get("discovered_models"), list):
        put("discovered_models", _normalize_model_ids(patch["discovered_models"]))
        put(
            "models_verified",
            bool(patch["models_verified"])
            if "models_verified" in patch
            else len(rec.discovered_models) > 0,
        )
        models_changed = True
    elif "models_verified" in patch:
        put("models_verified", bool(patch["models_verified"]))
    if models_changed:
        put(
            "models_list",
            _merge_model_ids(rec.user_models, rec.discovered_models),
        )
    if isinstance(patch.get("credentials"), dict) and patch["credentials"]:
        put("encrypted_credentials", _encrypt_payload(patch["credentials"]))
    # Only while the account is still connected: somebody can disconnect it
    # between the read above and this write, for example while the gateway
    # sends a renewed sign-in. Saving the whole row would connect it again.
    if not connected.update(updated_at=timezone.now(), **changed):
        return None
    return rec


def soft_delete_persisted_account(
    org_id, gateway_account_id, *, caller_user_id="", role="admin"
):
    """Disconnect an account and empty its stored sign-in in the same write.

    The row stays without it, so that the account is known as disconnected.
    """
    qs = AgentccAccountPoolRecord.objects.filter(
        organization_id=org_id,
        gateway_account_id=str(gateway_account_id),
        deleted=False,
    )
    if role not in ("admin", "owner"):
        if not caller_user_id:
            return 0
        qs = qs.filter(owner_user_id=str(caller_user_id))
    disconnected = qs.update(deleted=True, encrypted_credentials=b"")
    if disconnected:
        # An older server can still run beside this one for a while and leave a
        # stored sign-in on what it disconnects.
        AgentccAccountPoolRecord.all_objects.filter(
            organization_id=org_id, deleted=True
        ).exclude(encrypted_credentials=b"").update(encrypted_credentials=b"")
    return disconnected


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
        # The gateway serves this path as GET and POST only; a PUT is a 405.
        gw_status, _ = client.account_pools_request(
            "POST",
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
        # Rehydration is an organization-admin recovery path. Personal records
        # belong to their original member and must never be replayed into the
        # shared gateway pool during another member's visit.
        if (str(rec.scope or "").strip().lower() or "personal") == "personal":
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
            "scope": (rec.scope or "").strip() or "personal",
            "owner_user_id": rec.owner_user_id,
            "models": effective_models,
            "user_models": user_models,
            "discovered_models": discovered_models,
            "models_verified": bool(getattr(rec, "models_verified", False)),
            "paused": rec.paused,
            "oauth_provider": rec.oauth_provider,
            "oauth_scopes": list(getattr(rec, "oauth_scopes", None) or []),
            "priority": rec.priority,
            "weight": rec.weight,
            "daily_token_cap": rec.daily_token_cap,
            "monthly_usd_cap": rec.monthly_usd_cap,
            "credentials": _decrypt_payload(rec.encrypted_credentials),
        }
        creds = payload["credentials"]
        if isinstance(creds, dict):
            if creds.get("access_token"):
                payload["oauth_access_token"] = creds["access_token"]
            if creds.get("refresh_token"):
                payload["oauth_refresh_token"] = creds["refresh_token"]
        base_url = str(getattr(rec, "base_url", "") or "").strip()
        if base_url:
            payload["base_url"] = base_url
        try:
            owner_headers = dict(headers or {})
            owner_id = str(rec.owner_user_id or "")
            if owner_id:
                owner_headers["X-Account-Pool-User-Id"] = owner_id
                owner_headers["X-User-ID"] = owner_id
            gw_status, _ = client.account_pools_request(
                "POST",
                "/-/account-pools",
                headers=owner_headers,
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

    oauth_client_configs: list[dict[str, object]] = []
    for oauth_cfg in AgentccAccountPoolOAuthConfig.objects.filter(deleted=False):
        secret = _decrypt_payload(oauth_cfg.encrypted_client_secret)
        oauth_client_configs.append(
            {
                "workspace_id": str(oauth_cfg.organization_id),
                "config": {
                    "provider": oauth_cfg.provider,
                    "client_id": oauth_cfg.client_id,
                    "client_secret": secret.get("client_secret", "")
                    if isinstance(secret, dict)
                    else "",
                    "redirect_uri": oauth_cfg.redirect_uri,
                    "auth_url": oauth_cfg.auth_url,
                    "token_url": oauth_cfg.token_url,
                    "scopes": list(oauth_cfg.scopes or []),
                },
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
        account_payload = {
            "id": rec.gateway_account_id,
            "provider": rec.provider,
            "label": rec.label,
            "auth_type": rec.auth_type,
            "scope": (rec.scope or "").strip() or "personal",
            "models": effective_models,
            "paused": bool(rec.paused),
            "oauth_provider": rec.oauth_provider,
            "oauth_scopes": list(getattr(rec, "oauth_scopes", None) or []),
            "priority": rec.priority,
            "weight": rec.weight,
            "daily_token_cap": rec.daily_token_cap,
            "monthly_usd_cap": rec.monthly_usd_cap,
            "credentials": creds,
        }
        base_url = str(getattr(rec, "base_url", "") or "").strip()
        if base_url:
            account_payload["base_url"] = base_url
        accounts.append(
            {
                "workspace_id": str(rec.organization_id),
                "owner_user_id": str(rec.owner_user_id or ""),
                "account": account_payload,
            }
        )
    return {
        "policies": policies,
        "accounts": accounts,
        "oauth_client_configs": oauth_client_configs,
    }
