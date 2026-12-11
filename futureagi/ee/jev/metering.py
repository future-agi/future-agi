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


def resolve_charge_event_id(
    cell_or_run_id,
    *,
    recorded_charge_ids=None,
    max_attempts=_LEGACY_MAX_ATTEMPTS,
):
    """Resolve the charge event id for ``cell_or_run_id``, honoring legacy charges."""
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
    return existing or usage_event_id(cell_or_run_id, None)


def build_usage_events(
    evaluator, *, org_id, cell_or_run_id, amount, charge_event_id=None
):
    """One event per attempt the client made: a 429 then a success is two
    events. Only the successful attempt carries ``amount`` and token units (the
    client keeps none for a failed one), so the others are zero-amount records
    of the attempt and its outcome. Count runs by the ``outcome == "success"``
    events, not by events. The successful attempt's event is keyed to the run
    alone (usage_event_id), or to a previously recorded legacy charge id during
    a mixed-version rollout."""
    actual = evaluator.last_jev or {}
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


def emit_usage_events(evaluator, *, org_id, cell_or_run_id):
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
        charge_event_id=charge_event_id,
    )
    for event in events:
        emit(event)
    return sum(event.amount for event in events)
