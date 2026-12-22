"""Attempt-stable usage events for completed Jev evaluations.

Jev runs on the org's own TypeSafe key, so ``amount`` is the flat per-run eval
fee in credits; token counts are kept for usage reporting only.
"""

import uuid

from ee.jev.mapping import mapping_revision
from ee.jev.models import JEV_PROVIDER, JEV_SERVICE
from ee.usage.schemas.event_types import BillingEventType
from ee.usage.schemas.events import UsageEvent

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
    events = []
    for record in evaluator.client.attempts:
        attempt = record["attempt"]
        success = record["outcome"] == "success"
        usage = record.get("usage") or {}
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
                properties={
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
                },
            )
        )
    return events


def credits_per_answer():
    """What one Jev answer is charged, in credits: the flat per-run eval fee.
    Jev runs on the org's own key, so no provider cost is added. Every
    estimate of a Jev charge (Instant eval's) reads this, so it never drifts
    from what is billed."""
    from ee.usage.services.config import BillingConfig

    billing_config = BillingConfig.get()
    return billing_config.calculate_ai_credits(billing_config.get_eval_per_run_fee())


def emit_usage_events(evaluator, *, org_id, cell_or_run_id, extra_properties=None):
    """Emit a completed run's events at the flat per-run eval fee in credits, and return
    the credits they bill."""
    from ee.usage.services.emitter import emit

    amount = credits_per_answer()
    charge_event_id = resolve_charge_event_id(cell_or_run_id)
    events = build_usage_events(
        evaluator,
        org_id=org_id,
        cell_or_run_id=cell_or_run_id,
        amount=amount,
        extra_properties=extra_properties,
        charge_event_id=charge_event_id,
    )
    for event in events:
        emit(event)
    return sum(event.amount for event in events)
