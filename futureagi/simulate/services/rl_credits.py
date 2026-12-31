"""Shared credits lookup for RL training attempts (outside-agent and hosted-agent).

An attempt's model and token use is read from ``ee.usage.models.usage.UsageEventLog`` by
billing ``event_id`` and priced at the dimension's standard rate, in the $1 credits every
Simulate page counts in. Free allowances aren't taken off and sandbox time, billed on
events of its own, isn't in it. On OSS installs or when an event has not yet been priced,
lookups return ``None`` without failing.
"""

from __future__ import annotations

from collections.abc import Iterable
from decimal import Decimal
from typing import TYPE_CHECKING
from uuid import UUID

from tfc.ee_gating import is_oss

if TYPE_CHECKING:
    from simulate.models import HostedHarnessExecution, RlSession


def credits_by_event_ids(
    event_ids: Iterable[UUID | str | None],
) -> dict[UUID, Decimal]:
    """Return ``{event_id: credits}`` for the events billing has counted.

    The usage consumer writes the dimension the organization's plan counts an event on:
    ``text_sim_tokens`` on a plan from before Pricing V2, ``simulate_text_tokens`` or
    ``rl_environment_model_usd`` on the new ones. A dimension without a price of its own
    is left out, so its attempt reads as not priced rather than free."""
    if is_oss():
        return {}
    from ee.usage.models.usage import UsageEventLog
    from simulate.services import harness_usage

    normalized: list[UUID] = []
    for raw in event_ids:
        if not raw:
            continue
        try:
            normalized.append(raw if isinstance(raw, UUID) else UUID(str(raw)))
        except (TypeError, ValueError):
            continue
    if not normalized:
        return {}
    rows = UsageEventLog.objects.filter(event_id__in=normalized).values_list(
        "event_id", "organization_id", "dimension", "amount_display"
    )
    unit_usd: dict[tuple[str, str], Decimal] = {}
    credits: dict[UUID, Decimal] = {}
    for event_id, organization_id, dimension, amount in rows:
        priced = (str(organization_id), dimension)
        if priced not in unit_usd:
            unit_usd[priced] = harness_usage.dimension_unit_usd(
                dimension, org_id=str(organization_id)
            )
        if unit_usd[priced] > 0:
            credits[event_id] = (
                amount * unit_usd[priced] / harness_usage.SIMULATION_CREDIT_USD
            )
    return credits


def _session_is_billable(session: RlSession) -> bool:
    grading = getattr(session, "grading", None) or {}
    return bool(grading.get("graded")) or bool(grading.get("customer_spoke"))


def session_credits(sessions: Iterable[RlSession]) -> dict[UUID, Decimal | None]:
    """Return ``{session.id: credits_or_None}`` for non-test ``RlSession`` rows."""
    from simulate.services.rl_sessions import usage_event_id

    trainer_sessions = [
        session
        for session in sessions
        if getattr(session, "test_evaluation_id", None) is None
    ]
    event_by_session = {
        session.id: usage_event_id(session) for session in trainer_sessions
    }
    by_event = credits_by_event_ids(event_by_session.values())
    out: dict[UUID, Decimal | None] = {}
    for session in trainer_sessions:
        found = by_event.get(event_by_session[session.id])
        if found is not None:
            out[session.id] = found
        elif session.finished_at is not None and not _session_is_billable(session):
            out[session.id] = Decimal("0")
        else:
            out[session.id] = None
    return out


def hosted_execution_event_ids(
    executions: Iterable[HostedHarnessExecution],
) -> dict[UUID, list[UUID]]:
    """Compute the billable ``event_id`` values emitted for each ``HostedHarnessExecution``.

    A usage record is billed on its own id or, when it carries the model's cost, on its
    ``rl-model:`` id (``harness_usage.emit_harness_usage``): both are looked up."""
    from simulate.models import HostedHarnessAttempt
    from simulate.services import harness_usage
    from simulate.services.harness_usage import is_billable_receipt
    from simulate.services.hosted_harness import PLATFORM_FAILURE_DOMAINS

    execution_list = list(executions)
    if not execution_list:
        return {}
    job_ids = {execution.job_id for execution in execution_list}
    attempts = list(
        HostedHarnessAttempt.no_workspace_objects.filter(
            job_id__in=job_ids, usage_report__isnull=False
        ).only("id", "job_id", "usage_report")
    )
    records_by_job_key: dict[tuple[UUID, str], list[UUID]] = {}
    for attempt in attempts:
        records = (attempt.usage_report or {}).get("records") or []
        for item in records:
            if not isinstance(item, dict):
                continue
            item_id = item.get("id")
            scenario_key = item.get("scenario_key")
            if not item_id or not scenario_key:
                continue
            if item.get("failure_domain") in PLATFORM_FAILURE_DOMAINS:
                continue
            try:
                event_ids = [
                    harness_usage.usage_event_id(attempt.id, record_id)
                    for record_id in (str(item_id), f"rl-model:{item_id}")
                ]
            except (TypeError, ValueError):
                continue
            records_by_job_key.setdefault(
                (attempt.job_id, str(scenario_key)), []
            ).extend(event_ids)

    result: dict[UUID, list[UUID]] = {}
    for execution in execution_list:
        receipt = getattr(execution, "receipt", None)
        if receipt is not None:
            body = getattr(receipt, "body", None) or {}
            if not is_billable_receipt(
                receipt.status,
                body.get("call"),
                (body.get("failure") or {}).get("domain"),
            ):
                result[execution.id] = []
                continue
        exec_key = getattr(execution, "execution_key", None)
        if exec_key:
            key = str(exec_key)
        else:
            source_scenario = getattr(execution, "source_scenario", None)
            scenario_key = (
                getattr(source_scenario, "scenario_key", None)
                if source_scenario is not None
                else None
            )
            key = str(scenario_key) if scenario_key else ""
        seen: list[UUID] = []
        if key:
            for eid in records_by_job_key.get((execution.job_id, key), ()):
                if eid not in seen:
                    seen.append(eid)
        result[execution.id] = seen
    return result


def hosted_execution_credits(
    executions: Iterable[HostedHarnessExecution],
) -> dict[UUID, Decimal | None]:
    """Return ``{execution.id: total_credits_or_None}`` for hosted-agent executions."""
    execution_list = list(executions)
    exec_by_id = {ex.id: ex for ex in execution_list}
    event_map = hosted_execution_event_ids(execution_list)
    all_ids = [eid for eids in event_map.values() for eid in eids]
    by_event = credits_by_event_ids(all_ids)
    out: dict[UUID, Decimal | None] = {}
    for execution_id, eids in event_map.items():
        if not eids:
            ex = exec_by_id[execution_id]
            out[execution_id] = (
                Decimal("0") if getattr(ex, "receipt", None) is not None else None
            )
            continue
        found = [by_event[eid] for eid in eids if eid in by_event]
        out[execution_id] = sum(found, Decimal("0")) if found else None
    return out


def sum_credits(
    values: Iterable[Decimal | None],
) -> tuple[Decimal | None, bool]:
    """Sum per-attempt credits, returning ``(total_or_None, credits_partial)``."""
    if is_oss():
        return None, False
    items = list(values)
    known = [value for value in items if value is not None]
    partial = len(known) < len(items)
    if not known:
        return None, partial
    return sum(known, Decimal("0")), partial


def format_credits(value: Decimal | None) -> str | None:
    """Format a ``Decimal`` credit value as a decimal string for JSON responses."""
    if value is None:
        return None
    return format(value, "f")
