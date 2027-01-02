"""Attempt-stable usage events for completed Jev evaluations.

Jev runs on the org's own TypeSafe key, so ``amount`` is the flat per-run eval
fee in credits; token counts are kept for usage reporting only.
"""

import uuid
from collections.abc import Mapping
from decimal import Decimal
from math import isfinite

import structlog
from django.core.exceptions import ValidationError
from django.db import DatabaseError, InterfaceError

from ee.jev.mapping import mapping_revision
from ee.jev.models import JEV_PROVIDER, JEV_SERVICE
from ee.usage.schemas.event_types import BillingEventType
from ee.usage.schemas.events import UsageEvent

logger = structlog.get_logger(__name__)

# What one AI credit costs, as BillingConfig.calculate_ai_credits converts it.
_USD_PER_CREDIT = Decimal("0.01")

# The billing consumer stores event_id as a UUID; uuid5 keeps the id stable
# across redelivery of the same run.
_EVENT_ID_NAMESPACE = uuid.UUID("5d7c6a3e-2f4b-4a1e-9c8d-6b0e1f2a3c4d")


_LEGACY_MAX_ATTEMPTS = 10
_LEGACY_STREAM_SCAN_LIMIT = 10_000
_CHARGE_FENCE_KEY_PREFIX = "jev:charge_event:"
_CHARGE_FENCE_TTL_SECONDS = 86_400
_CHARGE_FENCE_LUA = (
    "local cur = redis.call('GET', KEYS[1]) "
    "if cur and ARGV[3] ~= '1' then return cur end "
    "redis.call('SET', KEYS[1], ARGV[1], 'EX', tonumber(ARGV[2])) "
    "return ARGV[1]"
)


def usage_event_id(cell_or_run_id, attempt=None):
    """The id of a Jev run's usage event. The answer, which carries the
    charge, is keyed to the run alone (``attempt`` None), so a retry of the
    run that answers on another HTTP attempt keeps the id and is charged once.
    Each other attempt is keyed to the run and its attempt."""
    if attempt is None:
        return str(uuid.uuid5(_EVENT_ID_NAMESPACE, f"jev:{cell_or_run_id}:charge"))
    return str(uuid.uuid5(_EVENT_ID_NAMESPACE, f"jev:{cell_or_run_id}:{attempt}"))


def legacy_charge_event_ids(cell_or_run_id, max_attempts=_LEGACY_MAX_ATTEMPTS):
    """Attempt-keyed charge ids emitted by previous worker versions during rollout."""
    return [
        usage_event_id(cell_or_run_id, attempt)
        for attempt in range(1, max_attempts + 1)
    ]


def _existing_legacy_charge_event_id(
    cell_or_run_id, *, max_attempts=_LEGACY_MAX_ATTEMPTS
):
    """Return an already-billed legacy charge event_id for ``cell_or_run_id`` if one exists.

    During a rolling deploy from attempt-keyed charge ids (``jev:<run>:<attempt>``)
    to run-keyed charge ids (``jev:<run>:charge``), a run charged by an older worker
    and re-executed on a newer worker reuses the recorded legacy id so the billing
    consumer's unique ``event_id`` constraint prevents a second charge.
    """
    legacy_ids = legacy_charge_event_ids(cell_or_run_id, max_attempts=max_attempts)
    try:
        from ee.usage.models.usage import UsageEventLog

        existing = (
            UsageEventLog.objects.filter(
                event_id__in=legacy_ids,
                event_type=BillingEventType.JEV_EVALUATOR.value,
                amount_raw__gt=0,
            )
            .values_list("event_id", flat=True)
            .first()
        )
        return str(existing) if existing else None
    except Exception:  # noqa: BLE001 - DB unavailable in pure unit test contexts
        return None


def _is_positive_amount(raw) -> bool:
    if raw is None:
        return False
    try:
        return float(raw) > 0
    except (TypeError, ValueError):
        return False


def _pending_stream_legacy_charge_event_id(
    cell_or_run_id,
    *,
    max_attempts=_LEGACY_MAX_ATTEMPTS,
    max_stream_scan=_LEGACY_STREAM_SCAN_LIMIT,
    redis_client=None,
):
    """Return an unconsumed legacy charge event_id sitting in usage:events if present.

    Closes the rolling-deploy window where an older worker pushed an
    attempt-keyed charge (jev:<run>:<attempt>) to Redis usage:events
    and a newer worker retries the run before the consumer drains that entry
    into UsageEventLog.
    """
    legacy_ids = set(legacy_charge_event_ids(cell_or_run_id, max_attempts=max_attempts))
    try:
        from ee.usage.services import emitter

        client = redis_client if redis_client is not None else emitter.get_redis()
        entries = client.xrevrange(emitter.STREAM_KEY, count=max_stream_scan)
        for _entry_id, fields in entries or ():
            if not isinstance(fields, dict):
                continue
            event_id = fields.get("event_id")
            if (
                event_id in legacy_ids
                and fields.get("event_type") == BillingEventType.JEV_EVALUATOR.value
                and _is_positive_amount(fields.get("amount"))
            ):
                return str(event_id)
        return None
    except Exception:  # noqa: BLE001 - Redis unavailable in pure unit test contexts
        return None


def _fence_charge_event_id(
    cell_or_run_id,
    candidate_id: str,
    *,
    force_legacy: bool = False,
    redis_client=None,
) -> str:
    """Atomically bind cell_or_run_id to a single charge event_id in Redis."""
    try:
        from ee.usage.services import emitter

        client = redis_client if redis_client is not None else emitter.get_redis()
        key = f"{_CHARGE_FENCE_KEY_PREFIX}{cell_or_run_id}"
        fenced = client.eval(
            _CHARGE_FENCE_LUA,
            1,
            key,
            candidate_id,
            str(_CHARGE_FENCE_TTL_SECONDS),
            "1" if force_legacy else "0",
        )
        if isinstance(fenced, bytes):
            return fenced.decode("utf-8")
        return str(fenced) if fenced else candidate_id
    except Exception:  # noqa: BLE001 - Redis unavailable in pure unit test contexts
        return candidate_id


def resolve_charge_event_id(
    cell_or_run_id,
    *,
    recorded_charge_ids=None,
    max_attempts=_LEGACY_MAX_ATTEMPTS,
    redis_client=None,
):
    """Resolve the charge event id for cell_or_run_id, honoring legacy charges
    in both Postgres (UsageEventLog) and the unconsumed Redis usage:events
    stream, fenced per run so mixed-version retries never double-charge."""
    if recorded_charge_ids is not None:
        for legacy_id in legacy_charge_event_ids(
            cell_or_run_id, max_attempts=max_attempts
        ):
            if legacy_id in recorded_charge_ids:
                return legacy_id
        return usage_event_id(cell_or_run_id, None)
    existing = _existing_legacy_charge_event_id(
        cell_or_run_id, max_attempts=max_attempts
    )
    if existing:
        return _fence_charge_event_id(
            cell_or_run_id, existing, force_legacy=True, redis_client=redis_client
        )
    pending = _pending_stream_legacy_charge_event_id(
        cell_or_run_id, max_attempts=max_attempts, redis_client=redis_client
    )
    if pending:
        return _fence_charge_event_id(
            cell_or_run_id, pending, force_legacy=True, redis_client=redis_client
        )
    return _fence_charge_event_id(
        cell_or_run_id,
        usage_event_id(cell_or_run_id, None),
        force_legacy=False,
        redis_client=redis_client,
    )


def build_usage_events(
    evaluator,
    *,
    org_id,
    cell_or_run_id,
    amount,
    charge_event_id=None,
    extra_properties=None,
    fee_waived: bool = False,
):
    """One event per attempt the client made: a 429 then a success is two
    events. Only the successful attempt carries ``amount`` and token units (the
    client keeps none for a failed one), so the others are zero-amount records
    of the attempt and its outcome. Count runs by the ``outcome == "success"``
    events, not by events. The successful attempt's event is keyed to the run
    alone (usage_event_id), or to a previously recorded legacy charge id during
    a mixed-version rollout."""
    actual = evaluator.last_jev or {}
    extra = dict(extra_properties) if extra_properties else {}
    resolved_charge_id = charge_event_id or usage_event_id(cell_or_run_id, None)
    is_managed = getattr(evaluator.client, "is_managed", False) is True
    events = []
    for record in evaluator.client.attempts:
        attempt = record["attempt"]
        success = record["outcome"] == "success"
        usage = record.get("usage") or {}
        properties = {
            **extra,
            "provider": getattr(evaluator, "connection", JEV_PROVIDER),
            "service": JEV_SERVICE,
            "requested_model": evaluator._model,
            "actual_model": actual.get("actual_model") if success else None,
            "mapping_revision": mapping_revision(evaluator.mapping),
            "input_tokens": usage.get("input_tokens", 0),
            "output_tokens": usage.get("output_tokens", 0),
            "attempt": attempt,
            "outcome": record["outcome"],
        }
        if is_managed or record.get("billing_mode") == "managed":
            properties["billing_mode"] = "managed"
            if success and record.get("gateway_cost_usd") is not None:
                properties["gateway_cost_usd"] = record["gateway_cost_usd"]
        if success and fee_waived:
            properties["eval_fee_waived"] = True
        events.append(
            UsageEvent(
                event_id=(
                    resolved_charge_id
                    if success
                    else usage_event_id(cell_or_run_id, attempt)
                ),
                org_id=str(org_id),
                event_type=BillingEventType.JEV_EVALUATOR.value,
                amount=amount if success else 0,
                properties=properties,
            )
        )
    return events


def _v2_eval_judge_usd_rate() -> float:
    """Return the Pricing V2 USD rate for one hosted judge run.

    ``eval_judge_runs`` is a native V2 usage rate.  Its legacy
    ``ApiCallType.per_call`` value, when present, is a run count and must never
    be interpreted as dollars.
    """
    default_rate = 0.001
    try:
        from ee.cloud.billing import pricing_v2
    except (ImportError, ModuleNotFoundError):
        return default_rate

    usage_rates = getattr(pricing_v2, "usage_rates", None)
    if not isinstance(usage_rates, Mapping):
        from django.conf import settings

        # By the path billing's admission uses: the loader's cache holds one
        # path, so asking by another would make every check read it anew.
        path = getattr(settings, "BILLING_CONFIG_PATH", None)
        try:
            try:
                catalog = (
                    pricing_v2.load_catalog(path) if path else pricing_v2.load_catalog()
                )
            except TypeError:
                # Some loaders take no path.
                catalog = pricing_v2.load_catalog()
        except Exception:  # noqa: BLE001 - its CatalogError too: usage is still billed
            logger.warning("jev_v2_catalog_unread", exc_info=True)
            return default_rate
        usage_rates = getattr(catalog, "usage_rates", None)
    if not isinstance(usage_rates, Mapping):
        return default_rate
    rate_config = usage_rates.get("eval_judge_runs")
    if rate_config is None:
        return default_rate

    tiers = (
        rate_config.get("tiers")
        if isinstance(rate_config, Mapping)
        else getattr(rate_config, "tiers", None)
    ) or ()
    try:
        first_tier = next(iter(tiers), None)
    except TypeError:
        first_tier = None
    if first_tier is not None:
        if isinstance(first_tier, Mapping):
            tier_usd = first_tier.get("usd")
        elif isinstance(first_tier, (tuple, list)) and len(first_tier) > 1:
            tier_usd = first_tier[1]
        else:
            tier_usd = getattr(first_tier, "usd", None)
        if tier_usd is not None:
            try:
                value = float(tier_usd)
            except (TypeError, ValueError):
                value = default_rate
            if isfinite(value) and value > 0:
                return value

    usd = (
        rate_config.get("usd")
        if isinstance(rate_config, Mapping)
        else getattr(rate_config, "usd", None)
    )
    if usd is not None:
        try:
            value = float(usd)
        except (TypeError, ValueError):
            value = default_rate
        if isfinite(value) and value > 0:
            return value
    return default_rate


def credits_per_answer(org=None, *, run_id: str = ""):
    """What one Jev answer is charged, in credits: the flat per-run eval fee.
    Jev runs on the org's own key, so no provider cost is added. Every
    estimate of a Jev charge (Instant eval's) reads this, so it never drifts
    from what is billed. When ``org_id`` is supplied and has an active bundle
    eval-fee waiver quota remaining, returns ``0.0``."""
    from ee.usage.services.config import BillingConfig

    billing_config = BillingConfig.get()
    # Pricing V2 charges eval_judge_runs at $0.001/run. Keep the historical
    # default for callers that do not provide an organization.
    org_id = getattr(org, "id", org) if org is not None else None
    is_v2 = False
    if org is not None:
        from ee.usage.services.metering import get_cached_plan, is_v2_first_plan_hint

        try:
            is_v2 = is_v2_first_plan_hint(get_cached_plan(str(org_id)))
        except ValidationError:  # not the id of an organization
            is_v2 = False
        except (
            AttributeError,
            DatabaseError,
            ImportError,
            InterfaceError,
            KeyError,
            OSError,
            TypeError,
            ValueError,
        ):
            # The run is still billed, at the historical fee.
            logger.warning("jev_plan_unread", org_id=str(org_id), exc_info=True)
            is_v2 = False
    base_fee = (
        _v2_eval_judge_usd_rate() if is_v2 else billing_config.get_eval_per_run_fee()
    )
    if org_id is not None:
        try:
            from ee.usage.services.scoped_credits import (
                resolve_eval_per_run_fee_for_org,
            )

            effective_fee, waived = resolve_eval_per_run_fee_for_org(
                org_id,
                base_fee,
                idempotency_key=f"jev:{run_id}" if run_id else "",
            )
            if waived and effective_fee <= 0:
                return 0.0
            base_fee = effective_fee
        except Exception:  # noqa: BLE001 - waiver lookup must never break billing
            logger.warning(
                "jev_eval_fee_waiver_lookup_failed", org_id=org_id, exc_info=True
            )
    if is_v2:
        # A flat fee, not an AI provider's cost: no markup on it.
        return float(Decimal(str(base_fee)) / _USD_PER_CREDIT)
    return billing_config.calculate_ai_credits(base_fee)


def emit_usage_events(evaluator, *, org_id, cell_or_run_id, extra_properties=None):
    """Emit a completed run's events at the flat per-run eval fee in credits, and return
    the credits they bill."""
    from ee.usage.services.emitter import emit

    has_success = any(
        record.get("outcome") == "success" for record in evaluator.client.attempts
    )
    fee_waived = False
    if has_success:
        try:
            amount = credits_per_answer(org_id, run_id=str(cell_or_run_id))
        except TypeError:
            try:
                amount = credits_per_answer(org_id)
            except TypeError:
                # Existing integrations commonly stub the historical zero-argument
                # helper. Preserve that API while allowing org-aware implementations.
                amount = credits_per_answer()
        fee_waived = amount == 0.0
    else:
        amount = credits_per_answer()
    charge_event_id = resolve_charge_event_id(cell_or_run_id)
    events = build_usage_events(
        evaluator,
        org_id=org_id,
        cell_or_run_id=cell_or_run_id,
        amount=amount,
        extra_properties=extra_properties,
        charge_event_id=charge_event_id,
        fee_waived=fee_waived,
    )
    for event in events:
        emit(event)
    return sum(event.amount for event in events)
