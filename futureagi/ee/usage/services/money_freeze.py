"""The ledger's money freeze: an org with a receivable or an open dispute.

The same rule as the ee Stripe adapter's ``money_freeze_reason``
(``billing/managed_credits_checkout.py``), kept here so the ledger never
imports the cloud module. In this order:

- ``receivable_open``: the account owes, its debt bucket is above zero
  (``ledger_balance(org).debt_micros``);
- ``dispute_open``: a ``dispute_hold`` entry with no ``dispute_release`` of the
  same dispute (``stripe_ref``). A lost dispute leaves its hold standing, so
  the org stays frozen until a person decides otherwise;
- otherwise ``""``.

While frozen, the spendable balance the ledger caches and signals is 0
(``spendable``) and the gateway's granted push is capped at the settled spend
(``gateway_push.granted_value``), so the gateway admits no new spend;
``managed_credits.grant`` refuses and
``auto_topup.claim_auto_topup`` never charges. The ledger's admission refusal
and the console's balance summary name the reason instead of the generic
"add credits" text. The freeze never changes a stored bucket.
"""

from __future__ import annotations

import json
import os
from datetime import UTC, datetime
from typing import Any

import structlog
from django.conf import settings

from ee.usage.models.managed_credits import ManagedCreditAccount, ManagedCreditEntry

logger = structlog.get_logger(__name__)

RECEIVABLE_OPEN = "receivable_open"
DISPUTE_OPEN = "dispute_open"
OSS_BUNDLE_PROMO_FROZEN = "oss_bundle_promo_frozen"

FREEZE_OSS_BUNDLE_PROMO_ENV = "FREEZE_OSS_BUNDLE_PROMO"
FREEZE_OSS_BUNDLE_PROMO_SETTING = "FREEZE_OSS_BUNDLE_PROMO"
BUNDLE_FREEZE_PROMO_REDIS_KEY = "bundle:freeze:promo"
BUNDLE_FREEZE_PROMO_META_REDIS_KEY = "bundle:freeze:promo:meta"

_TRUTHY_FLAGS = frozenset({"1", "true", "yes", "on", "frozen"})
_Kind = ManagedCreditEntry.Kind


def dispute_open(org_id: Any) -> bool:
    """True when a ``dispute_hold`` of the org has no ``dispute_release``."""
    released = ManagedCreditEntry.objects.filter(
        organization_id=org_id, kind=_Kind.DISPUTE_RELEASE
    ).values("stripe_ref")
    return (
        ManagedCreditEntry.objects.filter(
            organization_id=org_id, kind=_Kind.DISPUTE_HOLD
        )
        .exclude(stripe_ref__in=released)
        .exists()
    )


def freeze_reason_for(org_id: Any, *, debt_micros: int) -> str:
    """The freeze reason given the account's debt (read under the caller's lock)."""
    if debt_micros > 0:
        return RECEIVABLE_OPEN
    if dispute_open(org_id):
        return DISPUTE_OPEN
    return ""


def freeze_reason_of(org_id: Any) -> str:
    """``freeze_reason`` by org id (for callers holding no ``Organization``)."""
    debt = (
        ManagedCreditAccount.objects.filter(organization_id=org_id)
        .values_list("debt_micros", flat=True)
        .first()
    )
    return freeze_reason_for(org_id, debt_micros=debt or 0)


def freeze_reason(org) -> str:
    """Why new grants and spendable money are frozen for ``org``, or ``""``."""
    return freeze_reason_of(org.pk)


def spendable(balance_micros: int, frozen: bool) -> int:
    """The balance cached and signalled as spendable: 0 while frozen, never negative."""
    return 0 if frozen else max(balance_micros, 0)


# --- Instant OSS Bundle Promo Kill-Switch (env/setting + Redis sync) --------------


def _parse_bool_flag(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    if isinstance(value, bytes):
        value = value.decode("utf-8", errors="ignore")
    if isinstance(value, str):
        return value.strip().lower() in _TRUTHY_FLAGS
    return False


def _default_redis():
    from ee.usage.services.emitter import get_redis

    return get_redis()


def _configured_oss_bundle_promo_freeze() -> bool:
    """Read ``FREEZE_OSS_BUNDLE_PROMO`` from Django settings or process env."""
    if getattr(settings, "configured", False) and hasattr(
        settings, FREEZE_OSS_BUNDLE_PROMO_SETTING
    ):
        if _parse_bool_flag(getattr(settings, FREEZE_OSS_BUNDLE_PROMO_SETTING)):
            return True
    return _parse_bool_flag(os.environ.get(FREEZE_OSS_BUNDLE_PROMO_ENV, ""))


def is_oss_bundle_promo_frozen(
    *,
    redis_client: Any = None,
    check_redis: bool = True,
    fail_closed_on_redis_error: bool = True,
) -> bool:
    """True when ``FREEZE_OSS_BUNDLE_PROMO`` is active via setting, env, or Redis.

    Checks Django setting ``FREEZE_OSS_BUNDLE_PROMO``, env var
    ``FREEZE_OSS_BUNDLE_PROMO``, and Redis key ``bundle:freeze:promo``.
    Defaults to failing closed (``fail_closed_on_redis_error=True``) when
    Redis cannot be reached so a cache outage never bypasses an active freeze.
    """
    if _configured_oss_bundle_promo_freeze():
        return True
    if not check_redis:
        return False
    client = redis_client
    if client is None:
        try:
            client = _default_redis()
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "oss_bundle_promo_freeze_redis_unavailable",
                error=type(exc).__name__,
            )
            return bool(fail_closed_on_redis_error)
    try:
        raw = client.get(BUNDLE_FREEZE_PROMO_REDIS_KEY)
    except Exception as exc:  # noqa: BLE001
        logger.warning(
            "oss_bundle_promo_freeze_redis_read_failed",
            error=type(exc).__name__,
        )
        return bool(fail_closed_on_redis_error)
    return _parse_bool_flag(raw)


def set_oss_bundle_promo_freeze(
    frozen: bool,
    *,
    reason: str = "",
    actor: str = "",
    redis_client: Any = None,
    ttl_seconds: int | None = None,
) -> dict[str, Any]:
    """Instantly flip ``bundle:freeze:promo`` in Redis for bundle admission & billing.

    - ``frozen=True`` writes ``"1"`` to ``bundle:freeze:promo`` (with optional TTL)
      so promotional bundle admission halts immediately.
    - ``frozen=False`` deletes ``bundle:freeze:promo``.
    """
    client = redis_client if redis_client is not None else _default_redis()
    now_iso = datetime.now(tz=UTC).isoformat()
    meta_payload = json.dumps(
        {
            "frozen": bool(frozen),
            "reason": str(reason or ""),
            "actor": str(actor or ""),
            "updated_at": now_iso,
        }
    )
    if frozen:
        if ttl_seconds is not None and int(ttl_seconds) > 0:
            client.set(BUNDLE_FREEZE_PROMO_REDIS_KEY, "1", ex=int(ttl_seconds))
            client.set(
                BUNDLE_FREEZE_PROMO_META_REDIS_KEY, meta_payload, ex=int(ttl_seconds)
            )
        else:
            client.set(BUNDLE_FREEZE_PROMO_REDIS_KEY, "1")
            client.set(BUNDLE_FREEZE_PROMO_META_REDIS_KEY, meta_payload)
    else:
        client.delete(BUNDLE_FREEZE_PROMO_REDIS_KEY)
        client.set(BUNDLE_FREEZE_PROMO_META_REDIS_KEY, meta_payload)

    logger.warning(
        "oss_bundle_promo_freeze_updated",
        frozen=bool(frozen),
        redis_key=BUNDLE_FREEZE_PROMO_REDIS_KEY,
        reason=str(reason or ""),
        actor=str(actor or ""),
    )
    return {
        "frozen": bool(frozen),
        "redis_key": BUNDLE_FREEZE_PROMO_REDIS_KEY,
        "redis_synced": True,
        "reason": str(reason or ""),
        "updated_at": now_iso,
    }


def sync_oss_bundle_promo_freeze_to_redis(
    *,
    redis_client: Any = None,
    reason: str = "env_setting_sync",
) -> bool:
    """Sync env/setting ``FREEZE_OSS_BUNDLE_PROMO`` into Redis ``bundle:freeze:promo``."""
    frozen = _configured_oss_bundle_promo_freeze()
    set_oss_bundle_promo_freeze(
        frozen,
        reason=reason,
        actor="system",
        redis_client=redis_client,
    )
    return frozen


def bundle_promo_freeze_reason(
    *,
    redis_client: Any = None,
    check_redis: bool = True,
    fail_closed_on_redis_error: bool = True,
) -> str:
    """Return ``OSS_BUNDLE_PROMO_FROZEN`` when the kill-switch is active, else ``""``."""
    return (
        OSS_BUNDLE_PROMO_FROZEN
        if is_oss_bundle_promo_frozen(
            redis_client=redis_client,
            check_redis=check_redis,
            fail_closed_on_redis_error=fail_closed_on_redis_error,
        )
        else ""
    )
