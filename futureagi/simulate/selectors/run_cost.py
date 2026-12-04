"""Actual run cost read model for Simulation Live View (provisional -> final)."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from decimal import ROUND_HALF_UP, Decimal
from typing import Any, TypedDict
from uuid import UUID, uuid5

from django.db.models import Prefetch
from django.http import Http404
from django.shortcuts import get_object_or_404
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from simulate import ee_boundary
from simulate.constants.live_view import (
    LiveAgentConnector,
    RunCostNotInTotalStatus,
    RunCostState,
)
from simulate.models import (
    CallExecution,
    HostedHarnessAttempt,
    HostedHarnessBuilderTurnUsage,
    HostedHarnessCleanupReceipt,
    HostedHarnessJob,
    TestExecution,
)
from simulate.services.harness_usage import (
    _AUTHORING_REPORT_KEY,
    _REPORT_KEY,
    _billable_records,
    _bounded_usage_timestamp,
    is_billable_receipt,
)
from simulate.services.hosted_harness import PLATFORM_FAILURE_DOMAINS
from simulate.services.phone_telephony import uses_platform_phone_telephony
from simulate.views.scoping import run_test_workspace_filter

_QUANT_4 = Decimal("0.0001")
_QUANT_6 = Decimal("0.000001")
_ZERO = Decimal("0")
_ONE = Decimal("1.0000")
_CENTS_PER_USD = Decimal("100")
_SECONDS_PER_MINUTE = Decimal("60")

_TERMINAL_JOB_STATES = frozenset(
    {
        HostedHarnessJob.State.COMPLETED,
        HostedHarnessJob.State.FAILED,
        HostedHarnessJob.State.CANCELED,
    }
)
_SETTLED_EXECUTION_STATUSES = frozenset(
    {
        TestExecution.ExecutionStatus.COMPLETED,
        TestExecution.ExecutionStatus.FAILED,
        TestExecution.ExecutionStatus.CANCELLED,
    }
)

_VOICE_CALL_ACTION = "voice_call"
_TEXT_CALL_ACTION = "text_call"
_GRADING_ACTION = "grading"
_AUTHORING_ACTION = "harness_authoring"
_ANALYSIS_ACTION = "failure_analysis"

_GRADING_EVENT_TYPES = frozenset(
    {
        "turing_large_evaluator",
        "turing_small_evaluator",
        "turing_flash_evaluator",
        "protect_evaluator",
        "protect_flash_evaluator",
        "code_evaluator",
        "jev_evaluator",
        "eval_explanation",
    }
)
_ANALYSIS_EVENT_TYPES = frozenset({"trace_error_analysis", "error_localizer"})

_EXTERNAL_PROVIDER_CONNECTORS = frozenset(
    {
        LiveAgentConnector.VAPI.value,
        LiveAgentConnector.RETELL.value,
        LiveAgentConnector.RETELL_CHAT.value,
        LiveAgentConnector.LIVEKIT.value,
    }
)
_PROVIDER_COST_REPORTING_CONNECTORS = frozenset(
    {
        LiveAgentConnector.VAPI.value,
        LiveAgentConnector.RETELL.value,
        LiveAgentConnector.RETELL_CHAT.value,
    }
)
_CUSTOMER_HOSTED_CONNECTORS = frozenset(
    {
        LiveAgentConnector.REMOTE.value,
        LiveAgentConnector.MCP_CLIENT.value,
    }
)
_PROVIDER_LABELS = {
    LiveAgentConnector.VAPI.value: "Vapi",
    LiveAgentConnector.RETELL.value: "Retell",
    LiveAgentConnector.RETELL_CHAT.value: "Retell Chat",
    LiveAgentConnector.LIVEKIT.value: "LiveKit",
}
_PROVIDER_ITEM_LABELS = {
    LiveAgentConnector.VAPI.value: "Vapi call minutes (customer account)",
    LiveAgentConnector.RETELL.value: "Retell call minutes (customer account)",
    LiveAgentConnector.RETELL_CHAT.value: "Retell Chat usage (customer account)",
    LiveAgentConnector.LIVEKIT.value: "LiveKit call minutes (customer account)",
}
_DIMENSION_UNITS = {
    "voice_sim_minutes": "minutes",
    "text_sim_tokens": "tokens",
    "ai_credits": "credits",
    "storage": "gb",
}


class RunCostActionRow(TypedDict):
    action: str
    quantity: float
    unit: str
    rate: float
    credits: float
    share: float


class RunCostNotInTotalRow(TypedDict):
    item: str
    status: str
    amount: float | None
    currency: str | None


class RunCostHistoryRow(TypedDict):
    at: datetime
    event: str
    credits: float


class RunCostPayload(TypedDict):
    credits_total: float
    state: str
    final_reason: str | None
    by_action: list[RunCostActionRow]
    not_in_total: list[RunCostNotInTotalRow]
    history: list[RunCostHistoryRow]


@dataclass
class _ActionAccumulator:
    action: str
    unit: str
    quantity: Decimal = _ZERO
    credits: Decimal = _ZERO
    configured_rate: Decimal = _ZERO


@dataclass
class _HistoryItem:
    at: datetime
    priority: int
    event: str
    credits: Decimal


@dataclass
class _HostedUsageContext:
    attempts: list[HostedHarnessAttempt] = field(default_factory=list)
    cleanup_receipts: dict[UUID, HostedHarnessCleanupReceipt] = field(
        default_factory=dict
    )
    billable_call_keys: dict[str, UUID | None] = field(default_factory=dict)
    receipt_target_costs_cents: dict[str, int] = field(default_factory=dict)
    infra_excluded_keys: dict[str, datetime] = field(default_factory=dict)
    infra_excluded_call_ids: set[UUID] = field(default_factory=set)
    skipped_keys: set[str] = field(default_factory=set)
    total_sandbox_seconds: Decimal = _ZERO
    metadata: Mapping[str, Any] = field(default_factory=dict)


def _quantize_4(value: Decimal) -> Decimal:
    return value.quantize(_QUANT_4, rounding=ROUND_HALF_UP)


def _quantize_6(value: Decimal) -> Decimal:
    return value.quantize(_QUANT_6, rounding=ROUND_HALF_UP)


def _ensure_aware(timestamp: datetime | None, fallback: datetime) -> datetime:
    resolved = timestamp or fallback
    if timezone.is_naive(resolved):
        return timezone.make_aware(resolved, UTC)
    return resolved


def _parse_iso_timestamp(value: Any, fallback: datetime) -> datetime:
    if isinstance(value, datetime):
        return _ensure_aware(value, fallback)
    if isinstance(value, str) and value.strip():
        parsed = parse_datetime(value.strip())
        if parsed is not None:
            return _ensure_aware(parsed, fallback)
    return _ensure_aware(fallback, timezone.now())


def _plural(count: int, singular: str, plural: str | None = None) -> str:
    return singular if count == 1 else (plural or f"{singular}s")


def _cost_usd_from_breakdown(breakdown: Any) -> Decimal | None:
    if not isinstance(breakdown, Mapping) or not breakdown:
        return None
    total = breakdown.get("total")
    if isinstance(total, (int, float, Decimal)) and not isinstance(total, bool):
        return max(_ZERO, Decimal(str(total)))
    parts: list[Decimal] = []
    for value in breakdown.values():
        if isinstance(value, Mapping):
            part_cost = value.get("cost")
            if isinstance(part_cost, (int, float, Decimal)) and not isinstance(
                part_cost, bool
            ):
                parts.append(max(_ZERO, Decimal(str(part_cost))))
    if parts:
        return sum(parts, _ZERO)
    return None


def _ledger_entry_credits(
    entry: ee_boundary.RunUsageLedgerEntry,
    rates: Mapping[str, Decimal],
) -> Decimal:
    if entry.dimension == "ai_credits":
        return max(_ZERO, entry.amount_display)
    if entry.cost_estimate_usd is not None:
        return max(_ZERO, entry.cost_estimate_usd / ee_boundary.CREDIT_USD)
    return max(_ZERO, entry.amount_raw * rates.get(entry.dimension, _ZERO))


def _reconcile_actions(
    accumulators: Sequence[_ActionAccumulator],
) -> tuple[Decimal, list[RunCostActionRow]]:
    active = [
        item for item in accumulators if item.quantity > _ZERO or item.credits > _ZERO
    ]
    if not active:
        return _ZERO, []

    active.sort(key=lambda item: (-item.credits, item.action))
    raw_total = sum((item.credits for item in active), _ZERO)
    credits_total = _quantize_4(raw_total)
    rounded_credits = [_quantize_4(item.credits) for item in active]

    residual = credits_total - sum(rounded_credits, _ZERO)
    if residual > _ZERO:
        rounded_credits[0] += residual
    elif residual < _ZERO:
        remaining = -residual
        for index in range(len(rounded_credits)):
            if remaining <= _ZERO:
                break
            deduct = min(rounded_credits[index], remaining)
            rounded_credits[index] -= deduct
            remaining -= deduct

    if credits_total > _ZERO:
        shares = [
            min(_ONE, max(_ZERO, _quantize_4(row_credits / credits_total)))
            for row_credits in rounded_credits
        ]
        share_residual = _ONE - sum(shares, _ZERO)
        if share_residual > _ZERO:
            remaining_share = share_residual
            for index in range(len(shares)):
                if remaining_share <= _ZERO:
                    break
                addition = min(_ONE - shares[index], remaining_share)
                shares[index] += addition
                remaining_share -= addition
        elif share_residual < _ZERO:
            remaining_share = -share_residual
            for index in range(len(shares)):
                if remaining_share <= _ZERO:
                    break
                deduction = min(shares[index], remaining_share)
                shares[index] -= deduction
                remaining_share -= deduction
    else:
        shares = [_QUANT_4 * 0 for _ in active]

    rows: list[RunCostActionRow] = []
    for item, row_credits, share in zip(active, rounded_credits, shares, strict=True):
        if item.quantity > _ZERO:
            rate = (
                _quantize_6(row_credits / item.quantity)
                if row_credits > _ZERO
                else _ZERO
            )
        else:
            rate = _quantize_6(item.configured_rate)
        rows.append(
            {
                "action": item.action,
                "quantity": float(_quantize_4(item.quantity)),
                "unit": item.unit,
                "rate": float(rate),
                "credits": float(row_credits),
                "share": float(share),
            }
        )
    return credits_total, rows


def _extract_payload_connector(payload: Mapping[str, Any]) -> tuple[str, str]:
    raw_agent = payload.get("agent")
    agent: Mapping[str, Any] = raw_agent if isinstance(raw_agent, Mapping) else {}
    raw_source = payload.get("source")
    source: Mapping[str, Any] = raw_source if isinstance(raw_source, Mapping) else {}
    connector = str(agent.get("connector") or "").strip().lower()
    source_kind = str(source.get("kind") or "").strip().lower()
    return connector, source_kind


def _detect_connector_and_source(
    job: HostedHarnessJob | None,
    calls: Sequence[CallExecution],
) -> tuple[str | None, str, str]:
    if job is not None:
        payload: Mapping[str, Any] = (
            job.payload if isinstance(job.payload, Mapping) else {}
        )
        connector, source_kind = _extract_payload_connector(payload)
        environment = job.environment
        if environment is not None and isinstance(environment.payload, Mapping):
            env_connector, env_source_kind = _extract_payload_connector(
                environment.payload
            )
            if not connector or connector == LiveAgentConnector.AUTO.value:
                connector = env_connector
            if not source_kind:
                source_kind = env_source_kind
        if uses_platform_phone_telephony(payload):
            return None, connector, source_kind
        external_provider = (
            connector if connector in _EXTERNAL_PROVIDER_CONNECTORS else None
        )
        return external_provider, connector, source_kind

    for call in calls:
        provider_data = call.provider_call_data
        if isinstance(provider_data, Mapping):
            for provider_key in provider_data:
                normalized = str(provider_key).strip().lower()
                if normalized in _EXTERNAL_PROVIDER_CONNECTORS:
                    return normalized, normalized, ""
    return None, "", ""


def _bucket_for(
    buckets: dict[str, _ActionAccumulator],
    action: str,
    unit: str,
    configured_rate: Decimal = _ZERO,
) -> _ActionAccumulator:
    bucket = buckets.get(action)
    if bucket is None:
        bucket = _ActionAccumulator(
            action=action,
            unit=unit,
            configured_rate=configured_rate,
        )
        buckets[action] = bucket
    return bucket


def _ledger_action_spec(
    entry: ee_boundary.RunUsageLedgerEntry,
) -> tuple[str, str, Decimal]:
    event_type = entry.event_type
    if event_type in _GRADING_EVENT_TYPES:
        return _GRADING_ACTION, "evaluations", Decimal("1")
    if event_type in _ANALYSIS_EVENT_TYPES:
        return _ANALYSIS_ACTION, "runs", Decimal("1")
    if event_type == _VOICE_CALL_ACTION:
        return _VOICE_CALL_ACTION, "minutes", max(_ZERO, entry.amount_raw)
    if event_type == _TEXT_CALL_ACTION:
        return _TEXT_CALL_ACTION, "tokens", max(_ZERO, entry.amount_raw)
    if event_type == _AUTHORING_ACTION:
        return _AUTHORING_ACTION, "stages", Decimal("1")
    unit = _DIMENSION_UNITS.get(entry.dimension, "events")
    quantity = (
        Decimal("1")
        if entry.dimension == "ai_credits"
        else max(_ZERO, entry.amount_display)
    )
    return event_type[:128], unit, quantity


def _collect_hosted_usage(
    job: HostedHarnessJob,
    *,
    ledger_by_id: Mapping[str, ee_boundary.RunUsageLedgerEntry],
    rates: Mapping[str, Decimal],
    buckets: dict[str, _ActionAccumulator],
    history_items: list[_HistoryItem],
    consumed_ledger_ids: set[str],
    fallback_timestamp: datetime,
) -> _HostedUsageContext:
    payload = job.payload if isinstance(job.payload, Mapping) else {}
    raw_metadata = payload.get("metadata")
    metadata: Mapping[str, Any] = (
        raw_metadata if isinstance(raw_metadata, Mapping) else {}
    )
    context = _HostedUsageContext(
        attempts=list(job.attempts.all()),
        metadata=metadata,
    )
    legacy_reports = metadata.get(_REPORT_KEY) or {}
    legacy_authoring_reports = metadata.get(_AUTHORING_REPORT_KEY) or {}
    legacy_runtimes = metadata.get("sandbox_runtime") or {}
    simulation_only = bool(metadata.get("simulation_only"))
    authoring_spend = (
        {}
        if simulation_only
        else (metadata.get("harness_spend") or {}).get("attempts") or {}
    )
    multiple_attempts = len(context.attempts) > 1

    for attempt in context.attempts:
        try:
            cleanup_receipt = attempt.cleanup_receipt
        except HostedHarnessCleanupReceipt.DoesNotExist:
            cleanup_receipt = None
        if cleanup_receipt is not None:
            context.cleanup_receipts[attempt.id] = cleanup_receipt

        for receipt in attempt.result_receipts.all():
            key = (
                receipt.execution.execution_key
                if receipt.execution_id
                else receipt.scenario.scenario_key
            )
            body = receipt.body if isinstance(receipt.body, Mapping) else {}
            failure = body.get("failure")
            failure_domain = (
                failure.get("domain") if isinstance(failure, Mapping) else None
            )
            call_body = body.get("call")
            linked_call_id = (
                receipt.execution.call_execution_id
                if receipt.execution_id
                else getattr(receipt.scenario, "call_execution_id", None)
            )
            if failure_domain in PLATFORM_FAILURE_DOMAINS:
                if key not in context.billable_call_keys:
                    context.infra_excluded_keys[key] = _ensure_aware(
                        receipt.created_at, fallback_timestamp
                    )
                    if linked_call_id is not None:
                        context.infra_excluded_call_ids.add(linked_call_id)
                continue
            if is_billable_receipt(receipt.status, call_body, failure_domain):
                context.billable_call_keys[key] = linked_call_id
                context.infra_excluded_keys.pop(key, None)
                if linked_call_id is not None:
                    context.infra_excluded_call_ids.discard(linked_call_id)
                context.skipped_keys.discard(key)
                if isinstance(call_body, Mapping):
                    target_metrics = call_body.get("target_metrics")
                    if (
                        isinstance(target_metrics, Mapping)
                        and target_metrics.get("cost_cents") is not None
                    ):
                        context.receipt_target_costs_cents[key] = int(
                            target_metrics["cost_cents"]
                        )
            elif (
                key not in context.billable_call_keys
                and key not in context.infra_excluded_keys
            ):
                context.skipped_keys.add(key)

        attempt_key = str(attempt.id)
        report = (
            attempt.usage_report
            if attempt.usage_report is not None
            else legacy_reports.get(attempt_key)
        )
        if isinstance(report, Mapping) and isinstance(report.get("records"), list):
            for raw_item in report["records"]:
                if (
                    isinstance(raw_item, Mapping)
                    and raw_item.get("failure_domain") in PLATFORM_FAILURE_DOMAINS
                ):
                    record_key = str(raw_item.get("scenario_key") or "")
                    if record_key and record_key not in context.billable_call_keys:
                        context.infra_excluded_keys.setdefault(
                            record_key,
                            _parse_iso_timestamp(
                                raw_item.get("occurred_at"),
                                attempt.created_at,
                            ),
                        )

            attempt_trial_keys: set[str] = set()
            attempt_call_credits = _ZERO
            attempt_latest_at: datetime | None = None
            for item in _billable_records(attempt, dict(report)):
                action = item["action"]
                dimension = (
                    "text_sim_tokens"
                    if action == _TEXT_CALL_ACTION
                    else "voice_sim_minutes"
                )
                unit = "tokens" if action == _TEXT_CALL_ACTION else "minutes"
                event_id = str(uuid5(UUID(str(attempt.id)), str(item["id"])))
                ledger_entry = ledger_by_id.get(event_id)
                if ledger_entry is not None:
                    consumed_ledger_ids.add(event_id)
                    quantity = max(_ZERO, ledger_entry.amount_raw)
                    credits = _ledger_entry_credits(ledger_entry, rates)
                    occurred_at = _ensure_aware(
                        ledger_entry.timestamp, attempt.created_at
                    )
                else:
                    quantity = max(_ZERO, Decimal(str(item["amount"])))
                    credits = quantity * rates.get(dimension, _ZERO)
                    occurred_at = _ensure_aware(
                        _bounded_usage_timestamp(attempt, item["occurred_at"]),
                        attempt.created_at,
                    )
                bucket = _bucket_for(buckets, action, unit, rates.get(dimension, _ZERO))
                bucket.quantity += quantity
                bucket.credits += credits
                attempt_trial_keys.add(str(item["scenario_key"]))
                attempt_call_credits += credits
                if attempt_latest_at is None or occurred_at > attempt_latest_at:
                    attempt_latest_at = occurred_at

            if attempt_trial_keys:
                trial_count = len(attempt_trial_keys)
                prefix = (
                    f"Attempt {attempt.attempt_number}: " if multiple_attempts else ""
                )
                history_items.append(
                    _HistoryItem(
                        at=attempt_latest_at or fallback_timestamp,
                        priority=0,
                        event=f"{prefix}{trial_count} {_plural(trial_count, 'trial')} metered",
                        credits=attempt_call_credits,
                    )
                )

        if not simulation_only:
            _collect_attempt_authoring(
                attempt,
                authoring_report=(
                    attempt.authoring_usage_report
                    if attempt.authoring_usage_report is not None
                    else legacy_authoring_reports.get(attempt_key)
                ),
                live_spend=authoring_spend.get(str(attempt.attempt_number)),
                ledger_by_id=ledger_by_id,
                rates=rates,
                buckets=buckets,
                history_items=history_items,
                consumed_ledger_ids=consumed_ledger_ids,
                fallback_timestamp=fallback_timestamp,
            )

        runtime = (
            attempt.sandbox_runtime
            if attempt.sandbox_runtime
            else legacy_runtimes.get(attempt_key)
        )
        if isinstance(runtime, Mapping) and runtime.get("seconds") is not None:
            context.total_sandbox_seconds += max(
                _ZERO, Decimal(str(runtime["seconds"]))
            )

    if not simulation_only:
        _collect_builder_turn_usage(
            job,
            ledger_by_id=ledger_by_id,
            rates=rates,
            buckets=buckets,
            history_items=history_items,
            consumed_ledger_ids=consumed_ledger_ids,
            fallback_timestamp=fallback_timestamp,
        )

    return context


def _collect_attempt_authoring(
    attempt: HostedHarnessAttempt,
    *,
    authoring_report: Any,
    live_spend: Any,
    ledger_by_id: Mapping[str, ee_boundary.RunUsageLedgerEntry],
    rates: Mapping[str, Decimal],
    buckets: dict[str, _ActionAccumulator],
    history_items: list[_HistoryItem],
    consumed_ledger_ids: set[str],
    fallback_timestamp: datetime,
) -> None:
    authoring_stages = 0
    authoring_credits = _ZERO
    authoring_at: datetime | None = None
    if isinstance(authoring_report, Mapping):
        for record in authoring_report.get("records") or []:
            if not isinstance(record, Mapping):
                continue
            stage_name = str(record.get("stage") or "")
            event_id = str(uuid5(UUID(str(attempt.id)), f"authoring:{stage_name}"))
            ledger_entry = ledger_by_id.get(event_id)
            if ledger_entry is not None:
                consumed_ledger_ids.add(event_id)
                stage_credits = _ledger_entry_credits(ledger_entry, rates)
                stage_at = _ensure_aware(ledger_entry.timestamp, attempt.created_at)
            else:
                stage_credits = max(_ZERO, Decimal(str(record.get("credits") or 0)))
                stage_at = _ensure_aware(
                    attempt.cleanup_verified_at or attempt.created_at,
                    fallback_timestamp,
                )
            if stage_credits <= _ZERO:
                continue
            bucket = _bucket_for(buckets, _AUTHORING_ACTION, "stages", Decimal("1"))
            bucket.quantity += Decimal("1")
            bucket.credits += stage_credits
            authoring_stages += 1
            authoring_credits += stage_credits
            if authoring_at is None or stage_at > authoring_at:
                authoring_at = stage_at
    elif isinstance(live_spend, Mapping):
        for stage in live_spend.get("stages") or []:
            if not isinstance(stage, Mapping):
                continue
            priced_credits = ee_boundary.price_authoring_stage_credits(stage)
            if priced_credits is None or priced_credits <= _ZERO:
                continue
            bucket = _bucket_for(buckets, _AUTHORING_ACTION, "stages", Decimal("1"))
            bucket.quantity += Decimal("1")
            bucket.credits += priced_credits
            authoring_stages += 1
            authoring_credits += priced_credits
            authoring_at = _ensure_aware(
                attempt.updated_at or attempt.created_at,
                fallback_timestamp,
            )
    if authoring_stages > 0:
        history_items.append(
            _HistoryItem(
                at=authoring_at or fallback_timestamp,
                priority=0,
                event=f"Authoring ({authoring_stages} {_plural(authoring_stages, 'stage')}) metered",
                credits=authoring_credits,
            )
        )


def _collect_builder_turn_usage(
    job: HostedHarnessJob,
    *,
    ledger_by_id: Mapping[str, ee_boundary.RunUsageLedgerEntry],
    rates: Mapping[str, Decimal],
    buckets: dict[str, _ActionAccumulator],
    history_items: list[_HistoryItem],
    consumed_ledger_ids: set[str],
    fallback_timestamp: datetime,
) -> None:
    builder_turns = list(
        HostedHarnessBuilderTurnUsage.no_workspace_objects.filter(
            job_id=job.id, report__isnull=False
        ).only("command_message_id", "report", "created_at")
    )
    turn_stages = 0
    turn_credits = _ZERO
    turn_at: datetime | None = None
    for turn in builder_turns:
        for record in (turn.report or {}).get("records") or []:
            if not isinstance(record, Mapping):
                continue
            stage_name = str(record.get("stage") or "")
            event_id = str(
                uuid5(
                    UUID(str(turn.command_message_id)),
                    f"authoring:{stage_name}",
                )
            )
            ledger_entry = ledger_by_id.get(event_id)
            if ledger_entry is not None:
                consumed_ledger_ids.add(event_id)
                stage_credits = _ledger_entry_credits(ledger_entry, rates)
                stage_at = _ensure_aware(ledger_entry.timestamp, turn.created_at)
            else:
                stage_credits = max(_ZERO, Decimal(str(record.get("credits") or 0)))
                stage_at = _ensure_aware(turn.created_at, fallback_timestamp)
            if stage_credits <= _ZERO:
                continue
            bucket = _bucket_for(buckets, _AUTHORING_ACTION, "stages", Decimal("1"))
            bucket.quantity += Decimal("1")
            bucket.credits += stage_credits
            turn_stages += 1
            turn_credits += stage_credits
            if turn_at is None or stage_at > turn_at:
                turn_at = stage_at
    if turn_stages > 0:
        history_items.append(
            _HistoryItem(
                at=turn_at or fallback_timestamp,
                priority=0,
                event=f"Builder turns ({turn_stages} {_plural(turn_stages, 'turn')}) metered",
                credits=turn_credits,
            )
        )


def _collect_remaining_ledger_usage(
    ledger_entries: Sequence[ee_boundary.RunUsageLedgerEntry],
    *,
    consumed_ledger_ids: set[str],
    rates: Mapping[str, Decimal],
    buckets: dict[str, _ActionAccumulator],
    history_items: list[_HistoryItem],
    fallback_timestamp: datetime,
) -> None:
    grouped: dict[str, tuple[int, Decimal, datetime]] = {}
    for entry in ledger_entries:
        if entry.event_id in consumed_ledger_ids:
            continue
        if entry.properties.get("failure_domain") in PLATFORM_FAILURE_DOMAINS:
            continue
        action, unit, quantity = _ledger_action_spec(entry)
        credits = _ledger_entry_credits(entry, rates)
        bucket = _bucket_for(buckets, action, unit, rates.get(entry.dimension, _ZERO))
        bucket.quantity += quantity
        bucket.credits += credits

        entry_at = _ensure_aware(entry.timestamp, fallback_timestamp)
        prev_count, prev_credits, prev_at = grouped.get(action, (0, _ZERO, entry_at))
        grouped[action] = (
            prev_count + 1,
            prev_credits + credits,
            max(prev_at, entry_at),
        )

    for action, (count, credits, latest_at) in sorted(grouped.items()):
        if action == _GRADING_ACTION:
            event_label = (
                f"Evaluations ({count} {_plural(count, 'evaluation')}) metered"
            )
        elif action == _ANALYSIS_ACTION:
            event_label = "Failure analysis metered"
        elif action in (_VOICE_CALL_ACTION, _TEXT_CALL_ACTION):
            event_label = f"{count} {_plural(count, 'call')} metered"
        else:
            event_label = f"{action.replace('_', ' ').capitalize()} ({count} {_plural(count, 'event')}) metered"
        history_items.append(
            _HistoryItem(at=latest_at, priority=0, event=event_label, credits=credits)
        )


def _resolve_cost_state(
    *,
    execution: TestExecution,
    job: HostedHarnessJob | None,
    context: _HostedUsageContext,
    external_provider: str | None,
    provider_tracks_cost: bool,
    provider_reported_count: int,
    provider_usage_pending: bool,
    missing_cleanup: bool,
    missing_seal: bool,
) -> tuple[str, str]:
    job_terminal = job is None or job.state in _TERMINAL_JOB_STATES
    execution_settled = execution.status in _SETTLED_EXECUTION_STATUSES
    if job is not None and not job_terminal:
        return (
            RunCostState.PROVISIONAL.value,
            "Run is still in progress; cost updates as trials settle.",
        )
    if execution.status == TestExecution.ExecutionStatus.EVALUATING:
        return (
            RunCostState.PROVISIONAL.value,
            "Waiting for trial evaluations to finish before finalizing cost.",
        )
    if not execution_settled:
        return (
            RunCostState.PROVISIONAL.value,
            "Run is still in progress; cost updates as trials settle.",
        )
    if missing_cleanup:
        return (
            RunCostState.PROVISIONAL.value,
            "Waiting for sandbox cleanup and usage seal.",
        )
    if missing_seal:
        return (
            RunCostState.PROVISIONAL.value,
            "Waiting for usage seal after sandbox cleanup.",
        )
    if provider_usage_pending:
        provider_label = _PROVIDER_LABELS.get(external_provider or "", "Provider")
        return (
            RunCostState.PROVISIONAL.value,
            f"Waiting for {provider_label} usage to settle.",
        )
    if job is not None and not context.attempts:
        return (
            RunCostState.FINAL.value,
            "No sandbox attempts ran; no charges accrued.",
        )
    if provider_tracks_cost and provider_reported_count > 0:
        provider_label = _PROVIDER_LABELS[external_provider or ""]
        return (
            RunCostState.FINAL.value,
            f"Usage sealed and {provider_label} usage reported.",
        )
    if job is not None:
        return (
            RunCostState.FINAL.value,
            "Usage sealed after sandbox cleanup.",
        )
    return (
        RunCostState.FINAL.value,
        "Run settled with all metered usage recorded.",
    )


def get_scoped_execution_for_cost(
    request: Any, test_execution_id: Any
) -> TestExecution:
    """Resolve a TestExecution within the caller's organization and active workspace."""
    organization = getattr(request, "organization", None) or getattr(
        getattr(request, "user", None), "organization", None
    )
    if organization is None:
        raise Http404
    return get_object_or_404(
        TestExecution.no_workspace_objects.select_related(
            "run_test",
            "agent_definition",
        ),
        run_test_workspace_filter(request, "run_test"),
        id=test_execution_id,
        run_test__organization=organization,
        run_test__deleted=False,
    )


def get_run_cost(execution: TestExecution) -> RunCostPayload:
    """Build the actual-only run cost read model for one TestExecution."""
    organization_id = execution.run_test.organization_id
    fallback_timestamp = _ensure_aware(
        execution.completed_at or execution.started_at or execution.created_at,
        timezone.now(),
    )

    job = (
        HostedHarnessJob.no_workspace_objects.filter(
            test_execution_id=execution.id,
            organization_id=organization_id,
        )
        .select_related("environment")
        .prefetch_related(
            Prefetch(
                "attempts",
                queryset=HostedHarnessAttempt.no_workspace_objects.select_related(
                    "cleanup_receipt"
                )
                .prefetch_related(
                    "result_receipts__execution",
                    "result_receipts__scenario",
                )
                .order_by("attempt_number"),
            )
        )
        .first()
    )

    calls = list(
        CallExecution.no_workspace_objects.filter(test_execution_id=execution.id).only(
            "id",
            "status",
            "duration_seconds",
            "customer_call_id",
            "customer_cost_cents",
            "customer_cost_breakdown",
            "provider_call_data",
            "started_at",
            "completed_at",
            "created_at",
        )
    )
    call_by_id = {call.id: call for call in calls}

    ledger_entries = ee_boundary.usage_ledger_entries_for_run(
        organization_id,
        test_execution_id=execution.id,
        harness_job_id=job.id if job is not None else None,
        call_execution_ids=[call.id for call in calls],
    )
    ledger_by_id = {entry.event_id: entry for entry in ledger_entries}

    needed_dimensions = [
        "voice_sim_minutes",
        "text_sim_tokens",
        "ai_credits",
        *(entry.dimension for entry in ledger_entries),
    ]
    rates = ee_boundary.billing_dimension_credit_rates(
        organization_id, needed_dimensions
    )

    buckets: dict[str, _ActionAccumulator] = {}
    history_items: list[_HistoryItem] = []
    consumed_ledger_ids: set[str] = set()

    context = (
        _collect_hosted_usage(
            job,
            ledger_by_id=ledger_by_id,
            rates=rates,
            buckets=buckets,
            history_items=history_items,
            consumed_ledger_ids=consumed_ledger_ids,
            fallback_timestamp=fallback_timestamp,
        )
        if job is not None
        else _HostedUsageContext()
    )

    _collect_remaining_ledger_usage(
        ledger_entries,
        consumed_ledger_ids=consumed_ledger_ids,
        rates=rates,
        buckets=buckets,
        history_items=history_items,
        fallback_timestamp=fallback_timestamp,
    )

    if (
        job is not None
        and _GRADING_ACTION not in buckets
        and job.fix_eval_cost_usd is not None
        and job.fix_eval_cost_usd > _ZERO
    ):
        eval_credits = Decimal(str(job.fix_eval_cost_usd)) / ee_boundary.CREDIT_USD
        eval_count = max(1, len(context.billable_call_keys))
        bucket = _bucket_for(buckets, _GRADING_ACTION, "evaluations", Decimal("1"))
        bucket.quantity += Decimal(str(eval_count))
        bucket.credits += eval_credits
        history_items.append(
            _HistoryItem(
                at=fallback_timestamp,
                priority=0,
                event=f"Evaluations ({eval_count} {_plural(eval_count, 'evaluation')}) metered",
                credits=eval_credits,
            )
        )

    credits_total_dec, by_action = _reconcile_actions(list(buckets.values()))

    external_provider, connector, source_kind = _detect_connector_and_source(job, calls)
    provider_tracks_cost = external_provider in _PROVIDER_COST_REPORTING_CONNECTORS

    evaluated_call_ids: set[UUID] = set()
    billable_provider_costs: list[Decimal | None] = []
    if job is not None:
        for key, linked_call_id in context.billable_call_keys.items():
            call = (
                call_by_id.get(linked_call_id) if linked_call_id is not None else None
            )
            if call is not None:
                evaluated_call_ids.add(call.id)
            cost_usd: Decimal | None = None
            if call is not None and call.customer_cost_cents is not None:
                cost_usd = max(
                    _ZERO, Decimal(call.customer_cost_cents) / _CENTS_PER_USD
                )
            elif key in context.receipt_target_costs_cents:
                cost_usd = max(
                    _ZERO,
                    Decimal(context.receipt_target_costs_cents[key]) / _CENTS_PER_USD,
                )
            elif call is not None:
                cost_usd = _cost_usd_from_breakdown(call.customer_cost_breakdown)
            billable_provider_costs.append(cost_usd)
    else:
        for call in calls:
            if call.status != CallExecution.CallStatus.COMPLETED:
                continue
            evaluated_call_ids.add(call.id)
            cost_usd = (
                max(_ZERO, Decimal(call.customer_cost_cents) / _CENTS_PER_USD)
                if call.customer_cost_cents is not None
                else _cost_usd_from_breakdown(call.customer_cost_breakdown)
            )
            billable_provider_costs.append(cost_usd)

    reported_costs = [usd for usd in billable_provider_costs if usd is not None]
    provider_billable_count = len(billable_provider_costs)
    provider_reported_count = len(reported_costs)
    provider_reported_usd = sum(reported_costs, _ZERO)

    explicit_provider_pending = bool(
        context.metadata.get("provider_usage_pending")
    ) or any(
        bool((receipt.details or {}).get("provider_usage_pending"))
        for receipt in context.cleanup_receipts.values()
    )
    provider_usage_pending = explicit_provider_pending or (
        provider_tracks_cost
        and provider_billable_count > 0
        and provider_reported_count < provider_billable_count
    )

    job_terminal = job is None or job.state in _TERMINAL_JOB_STATES
    execution_settled = execution.status in _SETTLED_EXECUTION_STATUSES
    run_active = not (job_terminal and execution_settled)

    not_in_total: list[RunCostNotInTotalRow] = []
    if external_provider is not None:
        is_pending_row = provider_usage_pending or (
            run_active and provider_tracks_cost and provider_reported_count == 0
        )
        has_amount = provider_reported_count > 0
        not_in_total.append(
            {
                "item": _PROVIDER_ITEM_LABELS[external_provider],
                "status": (
                    RunCostNotInTotalStatus.PENDING.value
                    if is_pending_row
                    else RunCostNotInTotalStatus.BILLED_BY_PROVIDER.value
                ),
                "amount": float(_quantize_4(provider_reported_usd))
                if has_amount
                else None,
                "currency": "USD" if has_amount else None,
            }
        )

    if source_kind == LiveAgentConnector.REMOTE.value or (
        connector in _CUSTOMER_HOSTED_CONNECTORS
    ):
        target_label = (
            "Customer-hosted MCP server"
            if connector == LiveAgentConnector.MCP_CLIENT.value
            else "Customer-hosted agent endpoint"
        )
        not_in_total.append(
            {
                "item": target_label,
                "status": RunCostNotInTotalStatus.CUSTOMER_HOSTED.value,
                "amount": None,
                "currency": None,
            }
        )

    if context.total_sandbox_seconds > _ZERO:
        sandbox_minutes = float(
            (context.total_sandbox_seconds / _SECONDS_PER_MINUTE).quantize(
                Decimal("0.01"), rounding=ROUND_HALF_UP
            )
        )
        not_in_total.append(
            {
                "item": f"Hosted sandbox runtime ({sandbox_minutes} min observed)",
                "status": RunCostNotInTotalStatus.NOT_CHARGED.value,
                "amount": 0.0,
                "currency": None,
            }
        )

    infra_count = len(context.infra_excluded_keys)
    if infra_count > 0:
        not_in_total.append(
            {
                "item": f"{infra_count} {_plural(infra_count, 'trial')} excluded due to infrastructure failure",
                "status": RunCostNotInTotalStatus.NOT_CHARGED.value,
                "amount": 0.0,
                "currency": None,
            }
        )
        history_items.append(
            _HistoryItem(
                at=max(context.infra_excluded_keys.values()),
                priority=1,
                event=f"{infra_count} {_plural(infra_count, 'trial')} excluded (infrastructure failure)",
                credits=_ZERO,
            )
        )

    cancelled_unstarted = (
        sum(
            1
            for call in calls
            if call.id not in evaluated_call_ids
            and call.id not in context.infra_excluded_call_ids
            and call.status == CallExecution.CallStatus.CANCELLED
        )
        if not run_active
        else 0
    )
    unstarted_count = max(len(context.skipped_keys), cancelled_unstarted)
    if unstarted_count > 0:
        not_in_total.append(
            {
                "item": f"{unstarted_count} {_plural(unstarted_count, 'trial')} not started",
                "status": RunCostNotInTotalStatus.NOT_CHARGED.value,
                "amount": 0.0,
                "currency": None,
            }
        )

    missing_cleanup = False
    missing_seal = False
    for attempt in context.attempts:
        cleanup_receipt = context.cleanup_receipts.get(attempt.id)
        if cleanup_receipt is None or not cleanup_receipt.verified_absent:
            missing_cleanup = True
            continue
        sealed_at_raw = (cleanup_receipt.details or {}).get("usage_sealed_at")
        if not sealed_at_raw:
            missing_seal = True
            continue
        seal_prefix = (
            f"Attempt {attempt.attempt_number}: " if len(context.attempts) > 1 else ""
        )
        history_items.append(
            _HistoryItem(
                at=_parse_iso_timestamp(sealed_at_raw, cleanup_receipt.updated_at),
                priority=2,
                event=f"{seal_prefix}Usage sealed",
                credits=credits_total_dec,
            )
        )

    cost_state, final_reason = _resolve_cost_state(
        execution=execution,
        job=job,
        context=context,
        external_provider=external_provider,
        provider_tracks_cost=provider_tracks_cost,
        provider_reported_count=provider_reported_count,
        provider_usage_pending=provider_usage_pending,
        missing_cleanup=missing_cleanup,
        missing_seal=missing_seal,
    )

    history_items.sort(key=lambda item: (item.at, item.priority, item.event))
    history: list[RunCostHistoryRow] = [
        {
            "at": item.at,
            "event": item.event[:255],
            "credits": float(_quantize_4(max(_ZERO, item.credits))),
        }
        for item in history_items
    ]

    return {
        "credits_total": float(credits_total_dec),
        "state": cost_state,
        "final_reason": final_reason,
        "by_action": by_action,
        "not_in_total": not_in_total,
        "history": history,
    }
