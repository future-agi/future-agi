"""Durable persistence and self-healing gateway rehydration for Connected Accounts.

Mirrors Connected Account mutations (OAuth client app configs, API-key accounts,
and routing policies) into Fernet-encrypted Postgres tables so they survive Go
gateway restarts even when the gateway lacks a pre-mounted vault file, and
provides authoritative owner/base_url lookups for Django-side authorization.
"""

from __future__ import annotations

from typing import Any

import structlog
from django.core.exceptions import ValidationError
from django.db import DatabaseError
from django.utils import timezone

from agentcc.models.account_pool import (
    AgentccAccountPoolOAuthConfig,
    AgentccAccountPoolPolicy,
    AgentccAccountPoolRecord,
)
from integrations.services.credentials import CredentialManager

logger = structlog.get_logger(__name__)

_SECRET_ACCOUNT_FIELDS = (
    "access_token",
    "refresh_token",
    "oauth_access_token",
    "oauth_refresh_token",
)
_OAUTH_AUTH_TYPES = frozenset({"oauth", "oauth2", "oidc"})
_POLICY_KEYS = (
    "strategy",
    "managed_prompt_caching",
    "soft_balance_cap_pct",
    "sticky_affinity_ttl_sec",
    "fallback_to_byok",
)


def _encrypt_dict(payload: dict[str, Any]) -> bytes:
    cleaned = {
        k: v
        for k, v in payload.items()
        if isinstance(v, str) and v.strip()
    }
    if not cleaned:
        return b""
    return bytes(CredentialManager().encrypt(cleaned))


def _decrypt_dict(blob: bytes | memoryview | None) -> dict[str, Any]:
    if not blob:
        return {}
    try:
        decoded = CredentialManager().decrypt(bytes(blob))
        return decoded if isinstance(decoded, dict) else {}
    except Exception:
        logger.warning("account_pool_persistence_decrypt_failed")
        return {}


def _extract_account_view(resp_body: Any) -> dict[str, Any]:
    if not isinstance(resp_body, dict):
        return {}
    if isinstance(resp_body.get("account"), dict):
        return resp_body["account"]
    return resp_body


def record_oauth_client_config(org_id: str, req_body: dict[str, Any]) -> None:
    """Persist an OAuth client app configuration encrypted in Postgres."""
    if not org_id or not isinstance(req_body, dict):
        return
    provider = str(req_body.get("provider") or "").strip()
    client_id = str(req_body.get("client_id") or "").strip()
    if not provider or not client_id:
        return
    try:
        existing = AgentccAccountPoolOAuthConfig.no_workspace_objects.filter(
            organization_id=org_id, provider=provider, deleted=False
        ).first()
        client_secret = str(req_body.get("client_secret") or "").strip()
        if client_secret:
            enc_secret = _encrypt_dict({"client_secret": client_secret})
        elif existing is not None:
            enc_secret = bytes(existing.encrypted_client_secret or b"")
        else:
            enc_secret = b""

        scopes = req_body.get("scopes")
        scopes_list = (
            [str(s) for s in scopes if isinstance(s, str) and s.strip()]
            if isinstance(scopes, list)
            else []
        )
        defaults = {
            "client_id": client_id,
            "encrypted_client_secret": enc_secret,
            "redirect_uri": str(req_body.get("redirect_uri") or "").strip(),
            "auth_url": str(req_body.get("auth_url") or "").strip(),
            "token_url": str(req_body.get("token_url") or "").strip(),
            "scopes": scopes_list,
            "deleted": False,
            "deleted_at": None,
        }
        if existing is not None:
            for field, value in defaults.items():
                setattr(existing, field, value)
            existing.save(update_fields=[*defaults.keys(), "updated_at"])
        else:
            AgentccAccountPoolOAuthConfig.no_workspace_objects.create(
                organization_id=org_id,
                provider=provider,
                **defaults,
            )
    except (DatabaseError, ValidationError, ValueError):
        logger.debug("account_pool_oauth_config_persist_skipped", org_id=org_id)
    except Exception:
        logger.warning("account_pool_oauth_config_persist_failed", org_id=org_id)


def record_account_created(
    org_id: str,
    owner_user_id: str,
    req_body: dict[str, Any],
    resp_body: Any,
) -> None:
    """Persist a newly created Connected Account encrypted in Postgres."""
    if not org_id or not isinstance(req_body, dict):
        return
    view = _extract_account_view(resp_body)
    gateway_account_id = str(view.get("id") or "").strip()
    if not gateway_account_id:
        return
    provider = str(view.get("provider") or req_body.get("provider") or "").strip()
    if not provider:
        return

    secrets = {
        field: str(req_body.get(field) or "").strip()
        for field in _SECRET_ACCOUNT_FIELDS
        if str(req_body.get(field) or "").strip()
    }
    enc_creds = _encrypt_dict(secrets)

    models_val = view.get("models") if isinstance(view.get("models"), list) else req_body.get("models")
    models_list = [str(m) for m in models_val] if isinstance(models_val, list) else []
    oauth_scopes_val = (
        view.get("oauth_scopes")
        if isinstance(view.get("oauth_scopes"), list)
        else req_body.get("oauth_scopes")
    )
    oauth_scopes = (
        [str(s) for s in oauth_scopes_val] if isinstance(oauth_scopes_val, list) else []
    )
    defaults = {
        "owner_user_id": str(view.get("owner_user_id") or owner_user_id or "").strip(),
        "provider": provider,
        "label": str(view.get("label") or req_body.get("label") or "").strip(),
        "auth_type": str(view.get("auth_type") or req_body.get("auth_type") or "oauth2").strip(),
        "scope": str(view.get("scope") or req_body.get("scope") or "personal").strip(),
        "encrypted_credentials": enc_creds,
        "base_url": str(view.get("base_url") or req_body.get("base_url") or "").strip(),
        "models_list": models_list,
        "priority": int(view.get("priority") or req_body.get("priority") or 0),
        "weight": int(view.get("weight") or req_body.get("weight") or 1),
        "daily_token_cap": int(view.get("daily_token_cap") or req_body.get("daily_token_cap") or 0),
        "monthly_usd_cap": float(view.get("monthly_usd_cap") or req_body.get("monthly_usd_cap") or 0.0),
        "strategy": str(view.get("strategy") or req_body.get("strategy") or "").strip(),
        "paused": bool(view.get("paused", False)),
        "oauth_provider": str(view.get("oauth_provider") or req_body.get("oauth_provider") or "").strip(),
        "oauth_scopes": oauth_scopes,
        "deleted": False,
        "deleted_at": None,
    }
    try:
        AgentccAccountPoolRecord.no_workspace_objects.update_or_create(
            organization_id=org_id,
            gateway_account_id=gateway_account_id,
            deleted=False,
            defaults=defaults,
        )
    except (DatabaseError, ValidationError, ValueError):
        logger.debug("account_pool_record_persist_skipped", org_id=org_id)
    except Exception:
        logger.warning("account_pool_record_persist_failed", org_id=org_id)


def record_account_updated(
    org_id: str,
    account_id: str,
    req_body: dict[str, Any],
    resp_body: Any,
) -> None:
    """Update a persisted Connected Account after a successful gateway PATCH."""
    if not org_id or not account_id:
        return
    try:
        rec = AgentccAccountPoolRecord.no_workspace_objects.filter(
            organization_id=org_id,
            gateway_account_id=account_id,
            deleted=False,
        ).first()
        if rec is None:
            return
        view = _extract_account_view(resp_body)
        if "label" in req_body or "label" in view:
            rec.label = str(view.get("label", req_body.get("label", rec.label)) or "")
        if "scope" in req_body or "scope" in view:
            rec.scope = str(view.get("scope", req_body.get("scope", rec.scope)) or rec.scope)
        if "paused" in req_body or "paused" in view:
            rec.paused = bool(view.get("paused", req_body.get("paused", rec.paused)))
        if isinstance(view.get("models"), list):
            rec.models_list = [str(m) for m in view["models"]]
        elif isinstance(req_body.get("models"), list):
            rec.models_list = [str(m) for m in req_body["models"]]
        if "priority" in req_body or "priority" in view:
            rec.priority = int(view.get("priority", req_body.get("priority", rec.priority)) or 0)
        if "weight" in req_body or "weight" in view:
            rec.weight = int(view.get("weight", req_body.get("weight", rec.weight)) or 1)
        if "daily_token_cap" in req_body or "daily_token_cap" in view:
            rec.daily_token_cap = int(
                view.get("daily_token_cap", req_body.get("daily_token_cap", rec.daily_token_cap)) or 0
            )
        if "monthly_usd_cap" in req_body or "monthly_usd_cap" in view:
            rec.monthly_usd_cap = float(
                view.get("monthly_usd_cap", req_body.get("monthly_usd_cap", rec.monthly_usd_cap)) or 0.0
            )
        if "strategy" in req_body or "strategy" in view:
            rec.strategy = str(view.get("strategy", req_body.get("strategy", rec.strategy)) or "")
        if "base_url" in req_body or "base_url" in view:
            rec.base_url = str(view.get("base_url", req_body.get("base_url", rec.base_url)) or "").strip()
        if isinstance(req_body, dict) and str(req_body.get("api_key") or "").strip():
            creds = _decrypt_dict(rec.encrypted_credentials)
            creds["api_key"] = str(req_body["api_key"]).strip()
            rec.encrypted_credentials = _encrypt_dict(creds)
        rec.save()
    except (DatabaseError, ValidationError, ValueError):
        logger.debug("account_pool_record_update_skipped", org_id=org_id)
    except Exception:
        logger.warning("account_pool_record_update_failed", org_id=org_id)


def record_account_deleted(org_id: str, account_id: str) -> None:
    """Soft-delete a persisted Connected Account after gateway DELETE."""
    if not org_id or not account_id:
        return
    try:
        AgentccAccountPoolRecord.no_workspace_objects.filter(
            organization_id=org_id,
            gateway_account_id=account_id,
            deleted=False,
        ).update(deleted=True, deleted_at=timezone.now())
    except (DatabaseError, ValidationError, ValueError):
        logger.debug("account_pool_record_delete_skipped", org_id=org_id)
    except Exception:
        logger.warning("account_pool_record_delete_failed", org_id=org_id)


def record_policy_updated(org_id: str, req_body: dict[str, Any], resp_body: Any) -> None:
    """Persist workspace account-pool routing policy in Postgres."""
    if not org_id or not isinstance(req_body, dict):
        return
    if isinstance(resp_body, dict) and isinstance(resp_body.get("policy"), dict):
        policy_data = resp_body["policy"]
    elif isinstance(resp_body, dict) and any(k in resp_body for k in _POLICY_KEYS):
        policy_data = {k: resp_body[k] for k in _POLICY_KEYS if k in resp_body}
    else:
        policy_data = {k: req_body[k] for k in _POLICY_KEYS if k in req_body} or dict(req_body)
    if not isinstance(policy_data, dict) or not policy_data:
        return
    try:
        existing = AgentccAccountPoolPolicy.no_workspace_objects.filter(
            organization_id=org_id, deleted=False
        ).first()
        merged = dict(existing.policy_config) if existing and isinstance(existing.policy_config, dict) else {}
        merged.update(policy_data)
        AgentccAccountPoolPolicy.no_workspace_objects.update_or_create(
            organization_id=org_id,
            defaults={"policy_config": merged, "deleted": False, "deleted_at": None},
        )
    except (DatabaseError, ValidationError, ValueError):
        logger.debug("account_pool_policy_persist_skipped", org_id=org_id)
    except Exception:
        logger.warning("account_pool_policy_persist_failed", org_id=org_id)


def lookup_account_owner_and_base_url(
    org_id: str,
    account_id: str,
) -> tuple[str, str] | None:
    """Return ``(owner_user_id, base_url)`` from Postgres if known, else None."""
    if not org_id or not account_id:
        return None
    try:
        row = (
            AgentccAccountPoolRecord.no_workspace_objects.filter(
                organization_id=org_id,
                gateway_account_id=account_id,
                deleted=False,
            )
            .values_list("owner_user_id", "base_url")
            .first()
        )
        if row is None:
            return None
        return (str(row[0] or ""), str(row[1] or ""))
    except (DatabaseError, ValidationError, ValueError):
        return None


def _persisted_counts(org_id: str) -> tuple[int, int, dict[str, Any] | None]:
    """Return ``(oauth_config_count, replayable_oauth_account_count, persisted_policy)``."""
    try:
        oauth_count = AgentccAccountPoolOAuthConfig.no_workspace_objects.filter(
            organization_id=org_id, deleted=False
        ).count()
        acct_count = (
            AgentccAccountPoolRecord.no_workspace_objects.filter(
                organization_id=org_id,
                deleted=False,
                auth_type__in=tuple(_OAUTH_AUTH_TYPES),
            )
            .exclude(encrypted_credentials=b"")
            .count()
        )
        policy_row = AgentccAccountPoolPolicy.no_workspace_objects.filter(
            organization_id=org_id, deleted=False
        ).first()
        policy_cfg = (
            dict(policy_row.policy_config)
            if policy_row is not None and isinstance(policy_row.policy_config, dict) and policy_row.policy_config
            else None
        )
        return oauth_count, acct_count, policy_cfg
    except (DatabaseError, ValidationError, ValueError):
        return 0, 0, None


def _policy_differs(persisted: dict[str, Any] | None, live: dict[str, Any] | None) -> bool:
    if not persisted or not isinstance(live, dict):
        return False
    for key, expected in persisted.items():
        if key not in _POLICY_KEYS:
            continue
        if live.get(key) != expected:
            return True
    return False


def rehydrate_org_account_pools(
    org_id: str,
    *,
    client=None,
    live_accounts: list[dict[str, Any]] | None = None,
    live_oauth_configs: list[dict[str, Any]] | None = None,
    live_policy: dict[str, Any] | None = None,
) -> dict[str, int]:
    """Replay any persisted Connected Account state missing from the Go gateway.

    Safe and idempotent: when nothing is persisted in Postgres, performs zero
    gateway calls. When the gateway restarted with an empty/ephemeral store,
    re-creates missing OAuth client configs, routing policy, and OAuth
    accounts, updating ``gateway_account_id`` mappings in Postgres.
    """
    result = {"oauth_configs_restored": 0, "accounts_restored": 0, "policy_restored": 0}
    if not org_id:
        return result

    try:
        oauth_rows = list(
            AgentccAccountPoolOAuthConfig.no_workspace_objects.filter(
                organization_id=org_id, deleted=False
            )
        )
        acct_rows = list(
            AgentccAccountPoolRecord.no_workspace_objects.filter(
                organization_id=org_id, deleted=False
            )
        )
        policy_row = AgentccAccountPoolPolicy.no_workspace_objects.filter(
            organization_id=org_id, deleted=False
        ).first()
    except (DatabaseError, ValidationError, ValueError):
        return result

    replayable_accts = [
        r
        for r in acct_rows
        if r.encrypted_credentials
        and str(r.auth_type or "").strip().lower() in _OAUTH_AUTH_TYPES
    ]
    if not oauth_rows and not replayable_accts and policy_row is None:
        return result

    if client is None:
        from agentcc.services import gateway_client

        client = gateway_client.get_gateway_client()

    admin_headers = {
        "X-Org-Id": str(org_id),
        "X-Account-Pool-User-Id": "system-rehydrate",
        "X-Account-Pool-Role": "admin",
    }

    # 1. Restore missing OAuth client app configs
    if oauth_rows:
        existing_oauth_providers: set[str] = set()
        if live_oauth_configs is None:
            try:
                st, body = client.account_pools_request(
                    "GET", "/-/account-pools/oauth/client-config", headers=admin_headers
                )
                if 200 <= st < 300 and isinstance(body, dict):
                    raw_cfgs = body.get("oauth_client_configs") or body.get("configs") or []
                    if isinstance(raw_cfgs, list):
                        live_oauth_configs = raw_cfgs
            except Exception:
                live_oauth_configs = []
        for item in live_oauth_configs or []:
            if isinstance(item, dict) and item.get("provider"):
                existing_oauth_providers.add(str(item["provider"]).strip().lower())

        for cfg in oauth_rows:
            if cfg.provider.strip().lower() in existing_oauth_providers:
                continue
            secret_dict = _decrypt_dict(cfg.encrypted_client_secret)
            payload: dict[str, Any] = {
                "provider": cfg.provider,
                "client_id": cfg.client_id,
            }
            if secret_dict.get("client_secret"):
                payload["client_secret"] = secret_dict["client_secret"]
            if cfg.redirect_uri:
                payload["redirect_uri"] = cfg.redirect_uri
            if cfg.auth_url:
                payload["auth_url"] = cfg.auth_url
            if cfg.token_url:
                payload["token_url"] = cfg.token_url
            if cfg.scopes:
                payload["scopes"] = list(cfg.scopes)
            try:
                st, _ = client.account_pools_request(
                    "POST",
                    "/-/account-pools/oauth/client-config",
                    headers=admin_headers,
                    json_body=payload,
                )
                if 200 <= st < 300:
                    result["oauth_configs_restored"] += 1
            except Exception:
                logger.warning(
                    "account_pool_rehydrate_oauth_failed",
                    org_id=org_id,
                    provider=cfg.provider,
                )

    # 2. Restore missing connected accounts with persisted credentials
    if replayable_accts:
        existing_ids: set[str] = set()
        if live_accounts is None:
            try:
                st, body = client.account_pools_request(
                    "GET", "/-/account-pools", headers=admin_headers
                )
                if 200 <= st < 300 and isinstance(body, dict):
                    raw_accts = body.get("accounts") or body.get("data") or []
                    if isinstance(raw_accts, list):
                        live_accounts = raw_accts
            except Exception:
                live_accounts = []
        for item in live_accounts or []:
            if isinstance(item, dict) and item.get("id"):
                existing_ids.add(str(item["id"]).strip())

        for rec in replayable_accts:
            if rec.gateway_account_id in existing_ids:
                continue
            creds = _decrypt_dict(rec.encrypted_credentials)
            if not creds:
                continue
            payload = {
                "provider": rec.provider,
                "label": rec.label,
                "auth_type": rec.auth_type or "oauth2",
                "scope": rec.scope or "personal",
                **{k: v for k, v in creds.items() if k != "api_key"},
            }
            if rec.base_url:
                payload["base_url"] = rec.base_url
            if rec.models_list:
                payload["models"] = list(rec.models_list)
            if rec.priority:
                payload["priority"] = rec.priority
            if rec.weight and rec.weight > 0:
                payload["weight"] = rec.weight
            if rec.daily_token_cap:
                payload["daily_token_cap"] = rec.daily_token_cap
            if rec.monthly_usd_cap:
                payload["monthly_usd_cap"] = rec.monthly_usd_cap
            if rec.strategy:
                payload["strategy"] = rec.strategy
            if rec.oauth_provider:
                payload["oauth_provider"] = rec.oauth_provider
            if rec.oauth_scopes:
                payload["oauth_scopes"] = list(rec.oauth_scopes)

            actor_headers = {
                "X-Org-Id": str(org_id),
                "X-Account-Pool-User-Id": rec.owner_user_id or "system-rehydrate",
                "X-Account-Pool-Role": "admin",
            }
            try:
                st, body = client.account_pools_request(
                    "POST",
                    "/-/account-pools",
                    headers=actor_headers,
                    json_body=payload,
                )
                if 200 <= st < 300:
                    new_view = _extract_account_view(body)
                    new_id = str(new_view.get("id") or "").strip()
                    if new_id and new_id != rec.gateway_account_id:
                        rec.gateway_account_id = new_id
                        rec.save(update_fields=["gateway_account_id", "updated_at"])
                    if rec.paused and new_id:
                        client.account_pools_request(
                            "PATCH",
                            f"/-/account-pools/{new_id}",
                            headers=actor_headers,
                            json_body={"paused": True},
                        )
                    result["accounts_restored"] += 1
            except Exception:
                logger.warning(
                    "account_pool_rehydrate_account_failed",
                    org_id=org_id,
                    provider=rec.provider,
                )

    # 3. Restore workspace pool policy when restarting, missing, or drifted from Postgres
    if policy_row is not None and isinstance(policy_row.policy_config, dict) and policy_row.policy_config:
        should_restore_policy = (
            result["oauth_configs_restored"] > 0
            or result["accounts_restored"] > 0
            or _policy_differs(policy_row.policy_config, live_policy)
            or (live_accounts is not None and len(live_accounts) == 0)
        )
        if should_restore_policy:
            try:
                st, _ = client.account_pools_request(
                    "POST",
                    "/-/account-pools/policy",
                    headers=admin_headers,
                    json_body=policy_row.policy_config,
                )
                if 200 <= st < 300:
                    result["policy_restored"] += 1
            except Exception:
                logger.warning("account_pool_rehydrate_policy_failed", org_id=org_id)

    return result


def maybe_rehydrate_on_read(
    org_id: str,
    *,
    gateway_body: Any,
    client=None,
) -> bool:
    """Trigger rehydration if gateway state is missing or drifted from Postgres."""
    if not org_id or not isinstance(gateway_body, dict):
        return False
    persisted_oauth, persisted_accts, persisted_policy = _persisted_counts(org_id)
    if persisted_oauth == 0 and persisted_accts == 0 and not persisted_policy:
        return False

    live_oauth = gateway_body.get("oauth_client_configs")
    if live_oauth is None:
        live_oauth = gateway_body.get("configs")
    live_oauth_list = live_oauth if isinstance(live_oauth, list) else None

    live_accts = gateway_body.get("accounts")
    if live_accts is None:
        live_accts = gateway_body.get("data")
    live_accts_list = live_accts if isinstance(live_accts, list) else None

    live_policy = gateway_body.get("policy")
    if not isinstance(live_policy, dict):
        live_policy = (
            gateway_body
            if any(k in gateway_body for k in _POLICY_KEYS)
            else None
        )

    needs_oauth = (
        persisted_oauth > 0
        and live_oauth_list is not None
        and len(live_oauth_list) < persisted_oauth
    )
    needs_accts = (
        persisted_accts > 0
        and live_accts_list is not None
        and len(live_accts_list) < persisted_accts
    )
    needs_policy = _policy_differs(persisted_policy, live_policy)
    if not (needs_oauth or needs_accts or needs_policy):
        return False

    restored = rehydrate_org_account_pools(
        org_id,
        client=client,
        live_accounts=live_accts_list,
        live_oauth_configs=live_oauth_list,
        live_policy=live_policy,
    )
    return (
        restored["oauth_configs_restored"] > 0
        or restored["accounts_restored"] > 0
        or restored["policy_restored"] > 0
    )
