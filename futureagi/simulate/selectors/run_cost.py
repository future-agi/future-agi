"""Read-only actuals-only run cost selector for Simulation Live View (provisional -> final)."""

from __future__ import annotations

import logging
from collections import defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from decimal import ROUND_HALF_UP, Decimal
from functools import reduce
from operator import or_
from typing import Any, TypedDict
from uuid import UUID, uuid5

from django.db.models import Count, Prefetch, Q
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
    CallExecutionSnapshot,
    HostedHarnessAttempt,
    HostedHarnessBuilderTurnUsage,
    HostedHarnessCleanupReceipt,
    HostedHarnessExecution,
    HostedHarnessJob,
    HostedHarnessReceipt,
    HostedHarnessScenario,
    TestExecution,
)
from simulate.selectors.run_resume import (
    job_has_usage_refusal,
    job_stopped_by_usage_limit,
    native_has_usage_refusal,
    native_stopped_by_usage_limit,
)
from simulate.services.credit_cap_migration import job_dollar_cap
from simulate.services.harness_usage import (
    _AUTHORING_REPORT_KEY,
    _REPORT_KEY,
    NATIVE_RUN_BUDGET_KEY,
    SIMULATION_CREDITS_PER_USD,
    _billable_records,
    _bounded_usage_timestamp,
    _is_run_job,
    dimension_unit_usd,
    harness_consumption,
    hosted_sandbox_rates_usd,
    is_billable_receipt,
    is_cloud_billing_active,
    native_sim_usd,
    provisional_sim_usd,
    provisional_sim_usd_batch,
    sandbox_compute_usd,
    shown_credits,
    voice_simulation_pricing_unit_usd,
    workspace_max_run_credits,
)
from simulate.services.hosted_harness import (
    PLATFORM_FAILURE_DOMAINS,
    _resolve_scenario_modality,
    current_receipt_filter,
    current_run_receipts,
)
from simulate.services.phone_telephony import uses_platform_phone_telephony
from simulate.services.regrade_snapshot import (
    GRADING_SNAPSHOT_KEY,
    build_grading_snapshot,
)
from simulate.services.run_limit_unit import shown_credit_places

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
    at: str
    event: str
    credits: float


class RunCostPayload(TypedDict):
    credits_total: float
    state: str
    final_reason: str
    by_action: list[RunCostActionRow]
    not_in_total: list[RunCostNotInTotalRow]
    history: list[RunCostHistoryRow]


@dataclass
class _ActionAccumulator:
    action: str
    unit: str
    quantity: Decimal = _ZERO
    credits: Decimal = _ZERO


@dataclass(frozen=True)
class _HistoryItem:
    at: datetime
    priority: int
    event: str
    credits: Decimal


@dataclass(frozen=True)
class _ReceiptFact:
    attempt_id: UUID
    attempt_number: int
    execution_key: str
    is_current: bool
    status: str
    linked_call_id: UUID | None
    provider_call_id: str | None
    target_cost_cents: int | None
    created_at: datetime


@dataclass(frozen=True)
class _MeteredItem:
    occurred_at: datetime
    sort_order: int
    action: str
    unit: str
    dimension: str
    period: str
    quantity_native: Decimal
    quantity_display: Decimal | None
    bucket_quantity: Decimal
    persisted_cost_usd: Decimal | None
    ledger_row_id: int | None
    event_id: str | None
    history_group: tuple[str, str, int]
    trial_key: str | None = None
    unpriced_authoring: bool = False


@dataclass
class _HostedUsageContext:
    attempts: list[HostedHarnessAttempt] = field(default_factory=list)
    cleanup_receipts: dict[UUID, HostedHarnessCleanupReceipt] = field(
        default_factory=dict
    )
    metadata: Mapping[str, Any] = field(default_factory=dict)
    billable_receipts: dict[tuple[UUID, str], _ReceiptFact] = field(
        default_factory=dict
    )
    infra_excluded_receipts: dict[tuple[UUID, str], datetime] = field(
        default_factory=dict
    )
    infra_excluded_call_ids: set[UUID] = field(default_factory=set)
    skipped_receipts: set[tuple[UUID, str]] = field(default_factory=set)
    total_sandbox_seconds: Decimal = _ZERO


class _TieredPricingCursor:
    """Prices chronological metered items using authoritative persisted charges or tiered schedules."""

    def __init__(
        self,
        *,
        schedules: Mapping[str, ee_boundary.DimensionPricingSchedule],
        prior_usage: Mapping[tuple[str, str], Decimal],
        interleaved_usage: Mapping[
            tuple[str, str], Sequence[ee_boundary.InterleavedUsageEvent]
        ],
        ee_billing_available: bool,
    ) -> None:
        self._schedules = schedules
        self._running_usage: dict[tuple[str, str], Decimal] = dict(prior_usage)
        self._interleaved_usage = interleaved_usage
        self._interleaved_index: dict[tuple[str, str], int] = {}
        self._ee_billing_available = ee_billing_available
        self.unresolved_cost = False

    def _consume_interleaved_before(
        self, period_key: tuple[str, str], item: _MeteredItem
    ) -> None:
        events = self._interleaved_usage.get(period_key)
        if not events:
            return
        idx = self._interleaved_index.get(period_key, 0)
        added = _ZERO
        while idx < len(events):
            other = events[idx]
            other_ts = _ensure_aware(other.timestamp, item.occurred_at)
            if item.ledger_row_id is not None:
                precedes = other_ts < item.occurred_at or (
                    other_ts == item.occurred_at and other.row_id < item.ledger_row_id
                )
            else:
                precedes = other_ts <= item.occurred_at
            if not precedes:
                break
            added += other.amount_display
            idx += 1
        self._interleaved_index[period_key] = idx
        if added > _ZERO:
            self._running_usage[period_key] = (
                self._running_usage.get(period_key, _ZERO) + added
            )

    def price_item(self, item: _MeteredItem) -> Decimal:
        if item.unpriced_authoring:
            if self._ee_billing_available:
                self.unresolved_cost = True
            return _ZERO

        schedule = self._schedules.get(item.dimension)
        if item.quantity_display is not None:
            display_quantity = max(_ZERO, item.quantity_display)
        elif schedule is not None and schedule.native_to_display_divisor > _ZERO:
            display_quantity = max(
                _ZERO, item.quantity_native / schedule.native_to_display_divisor
            )
        else:
            display_quantity = max(_ZERO, item.quantity_native)

        period_key = (item.period, item.dimension)
        self._consume_interleaved_before(period_key, item)
        prior_display = self._running_usage.get(period_key, _ZERO)
        self._running_usage[period_key] = prior_display + display_quantity

        if item.persisted_cost_usd is not None:
            return max(_ZERO, item.persisted_cost_usd / ee_boundary.CREDIT_USD)

        if schedule is not None and schedule.pricing_configured:
            usd = ee_boundary.price_usage_usd(
                schedule,
                prior_usage_display=prior_display,
                quantity_display=display_quantity,
            )
            return max(_ZERO, usd / ee_boundary.CREDIT_USD)

        if not self._ee_billing_available:
            return _ZERO

        if display_quantity > _ZERO:
            self.unresolved_cost = True
        return _ZERO


def _quantize_4(value: Decimal) -> Decimal:
    return value.quantize(_QUANT_4, rounding=ROUND_HALF_UP)


def _quantize_6(value: Decimal) -> Decimal:
    return value.quantize(_QUANT_6, rounding=ROUND_HALF_UP)


def _ensure_aware(value: datetime | None, fallback: datetime) -> datetime:
    resolved = value or fallback
    if timezone.is_naive(resolved):
        return timezone.make_aware(resolved, UTC)
    return resolved


def _parse_iso_timestamp(raw: Any, fallback: datetime) -> datetime:
    if isinstance(raw, datetime):
        return _ensure_aware(raw, fallback)
    if isinstance(raw, str) and raw.strip():
        parsed = parse_datetime(raw.strip())
        if parsed is not None:
            return _ensure_aware(parsed, fallback)
    return _ensure_aware(fallback, fallback)


def _period_for_timestamp(value: datetime) -> str:
    return value.astimezone(UTC).strftime("%Y-%m")


def _iso_utc(value: datetime) -> str:
    return value.astimezone(UTC).isoformat().replace("+00:00", "Z")


def _plural(count: int, singular: str, plural: str | None = None) -> str:
    if count == 1:
        return singular
    return plural or f"{singular}s"


def _schedule_depends_on_prior_usage(
    schedule: ee_boundary.DimensionPricingSchedule | None,
) -> bool:
    if schedule is None or not schedule.pricing_configured or schedule.unlimited_free:
        return False
    if schedule.free_allowance_display > _ZERO:
        return True
    if len(schedule.tiers) > 1:
        return True
    if len(schedule.tiers) == 1:
        only = schedule.tiers[0]
        return only.tier_start > _ZERO or only.tier_end is not None
    return False


def _reconcile_actions(
    accumulators: Sequence[_ActionAccumulator],
) -> tuple[Decimal, list[RunCostActionRow]]:
    """Round action credits and shares cleanly so by_action sums exactly to credits_total and 1.0."""
    active = [
        item for item in accumulators if item.quantity > _ZERO or item.credits > _ZERO
    ]
    if not active:
        return _QUANT_4 * 0, []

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
            rate = _ZERO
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
) -> _ActionAccumulator:
    bucket = buckets.get(action)
    if bucket is None:
        bucket = _ActionAccumulator(action=action, unit=unit)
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


def _extract_target_metrics(
    call_body: Any,
) -> tuple[str | None, int | None]:
    if not isinstance(call_body, Mapping):
        return None, None
    target_metrics = call_body.get("target_metrics")
    if not isinstance(target_metrics, Mapping):
        return None, None
    raw_provider_id = target_metrics.get("provider_call_id")
    provider_call_id = (
        str(raw_provider_id).strip()
        if raw_provider_id is not None and str(raw_provider_id).strip()
        else None
    )
    raw_cost = target_metrics.get("cost_cents")
    cost_cents = int(raw_cost) if raw_cost is not None else None
    return provider_call_id, cost_cents


def _record_receipt_fact(
    context: _HostedUsageContext,
    *,
    attempt: HostedHarnessAttempt,
    execution_key: str,
    is_current: bool,
    status: str,
    body: Any,
    linked_call_id: UUID | None,
    created_at: datetime,
) -> None:
    receipt_key = (attempt.id, execution_key)
    body_map: Mapping[str, Any] = body if isinstance(body, Mapping) else {}
    failure = body_map.get("failure")
    failure_domain = failure.get("domain") if isinstance(failure, Mapping) else None
    call_body = body_map.get("call")

    if failure_domain in PLATFORM_FAILURE_DOMAINS:
        context.infra_excluded_receipts[receipt_key] = created_at
        if is_current and linked_call_id is not None:
            context.infra_excluded_call_ids.add(linked_call_id)
        return

    if is_billable_receipt(status, call_body, failure_domain):
        provider_call_id, target_cost_cents = _extract_target_metrics(call_body)
        context.billable_receipts[receipt_key] = _ReceiptFact(
            attempt_id=attempt.id,
            attempt_number=attempt.attempt_number,
            execution_key=execution_key,
            is_current=is_current,
            status=status,
            linked_call_id=linked_call_id,
            provider_call_id=provider_call_id,
            target_cost_cents=target_cost_cents,
            created_at=created_at,
        )
        context.infra_excluded_receipts.pop(receipt_key, None)
        if is_current and linked_call_id is not None:
            context.infra_excluded_call_ids.discard(linked_call_id)
        context.skipped_receipts.discard(receipt_key)
        return

    context.skipped_receipts.add(receipt_key)


def _load_execution_key_to_call_id(
    job: HostedHarnessJob,
    attempts: Sequence[HostedHarnessAttempt],
) -> dict[str, UUID]:
    mapping: dict[str, UUID] = {}
    has_history = False
    for attempt in attempts:
        if attempt.receipt_history:
            has_history = True
        for receipt in attempt.result_receipts.all():
            execution = receipt.execution if receipt.execution_id else None
            if execution is not None and execution.call_execution_id is not None:
                mapping[execution.execution_key] = execution.call_execution_id
            else:
                scenario_call_id = getattr(receipt.scenario, "call_execution_id", None)
                if scenario_call_id is not None:
                    mapping[receipt.scenario.scenario_key] = scenario_call_id
    if not has_history:
        return mapping

    for exec_key, call_id in HostedHarnessExecution.no_workspace_objects.filter(
        job_id=job.id,
        call_execution_id__isnull=False,
    ).values_list("execution_key", "call_execution_id"):
        mapping.setdefault(str(exec_key), call_id)
    for scenario_key, call_id in HostedHarnessScenario.no_workspace_objects.filter(
        job_id=job.id,
        call_execution_id__isnull=False,
    ).values_list("scenario_key", "call_execution_id"):
        mapping.setdefault(str(scenario_key), call_id)
    return mapping


def _collect_hosted_usage(
    job: HostedHarnessJob,
    *,
    ledger_by_id: Mapping[str, ee_boundary.RunUsageLedgerEntry],
    metered_items: list[_MeteredItem],
    consumed_ledger_ids: set[str],
    fallback_timestamp: datetime,
    sort_counter: list[int],
) -> _HostedUsageContext:
    payload = job.payload if isinstance(job.payload, Mapping) else {}
    raw_metadata = payload.get("metadata")
    metadata: Mapping[str, Any] = (
        raw_metadata if isinstance(raw_metadata, Mapping) else {}
    )
    attempts = list(job.attempts.all())
    context = _HostedUsageContext(attempts=attempts, metadata=metadata)
    execution_key_to_call_id = _load_execution_key_to_call_id(job, attempts)

    legacy_reports = metadata.get(_REPORT_KEY) or {}
    legacy_authoring_reports = metadata.get(_AUTHORING_REPORT_KEY) or {}
    legacy_runtimes = metadata.get("sandbox_runtime") or {}
    simulation_only = bool(metadata.get("simulation_only"))
    authoring_spend = (
        {}
        if simulation_only
        else (metadata.get("harness_spend") or {}).get("attempts") or {}
    )
    has_attempt_authoring = False

    for attempt in attempts:
        try:
            cleanup_receipt = attempt.cleanup_receipt
        except HostedHarnessCleanupReceipt.DoesNotExist:
            cleanup_receipt = None
        if cleanup_receipt is not None:
            context.cleanup_receipts[attempt.id] = cleanup_receipt

        current_keys_for_attempt: set[str] = set()
        for receipt in attempt.result_receipts.all():
            execution = receipt.execution if receipt.execution_id else None
            key = (
                execution.execution_key
                if execution is not None
                else receipt.scenario.scenario_key
            )
            current_keys_for_attempt.add(key)
            linked_call_id = (
                execution.call_execution_id
                if execution is not None
                else getattr(receipt.scenario, "call_execution_id", None)
            )
            _record_receipt_fact(
                context,
                attempt=attempt,
                execution_key=key,
                is_current=True,
                status=receipt.status,
                body=receipt.body,
                linked_call_id=linked_call_id,
                created_at=_ensure_aware(receipt.created_at, fallback_timestamp),
            )

        raw_history = attempt.receipt_history or {}
        if isinstance(raw_history, Mapping):
            for hist_key_raw, hist_entry in raw_history.items():
                hist_key = str(hist_key_raw)
                if hist_key in current_keys_for_attempt or not isinstance(
                    hist_entry, Mapping
                ):
                    continue
                hist_body = hist_entry.get("body")
                hist_call_body = (
                    hist_body.get("call") if isinstance(hist_body, Mapping) else None
                )
                hist_ts = _parse_iso_timestamp(
                    hist_call_body.get("ended_at")
                    if isinstance(hist_call_body, Mapping)
                    else None,
                    attempt.cleanup_verified_at
                    or attempt.updated_at
                    or attempt.created_at,
                )
                _record_receipt_fact(
                    context,
                    attempt=attempt,
                    execution_key=hist_key,
                    is_current=False,
                    status=str(hist_entry.get("status") or ""),
                    body=hist_body,
                    linked_call_id=execution_key_to_call_id.get(hist_key),
                    created_at=hist_ts,
                )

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
                    receipt_key = (attempt.id, record_key)
                    if record_key and receipt_key not in context.billable_receipts:
                        context.infra_excluded_receipts.setdefault(
                            receipt_key,
                            _parse_iso_timestamp(
                                raw_item.get("occurred_at"),
                                attempt.created_at,
                            ),
                        )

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
                sort_counter[0] += 1
                if ledger_entry is not None:
                    consumed_ledger_ids.add(event_id)
                    occurred_at = _ensure_aware(
                        ledger_entry.timestamp, attempt.created_at
                    )
                    metered_items.append(
                        _MeteredItem(
                            occurred_at=occurred_at,
                            sort_order=sort_counter[0],
                            action=action,
                            unit=unit,
                            dimension=ledger_entry.dimension,
                            period=ledger_entry.period,
                            quantity_native=max(_ZERO, ledger_entry.amount_raw),
                            quantity_display=max(_ZERO, ledger_entry.amount_display),
                            bucket_quantity=max(_ZERO, ledger_entry.amount_raw),
                            persisted_cost_usd=ledger_entry.cost_estimate_usd,
                            ledger_row_id=ledger_entry.row_id,
                            event_id=event_id,
                            history_group=(
                                "attempt_calls",
                                attempt_key,
                                attempt.attempt_number,
                            ),
                            trial_key=str(item["scenario_key"]),
                        )
                    )
                else:
                    occurred_at = _ensure_aware(
                        _bounded_usage_timestamp(attempt, item["occurred_at"]),
                        attempt.created_at,
                    )
                    quantity = max(_ZERO, Decimal(str(item["amount"])))
                    metered_items.append(
                        _MeteredItem(
                            occurred_at=occurred_at,
                            sort_order=sort_counter[0],
                            action=action,
                            unit=unit,
                            dimension=dimension,
                            period=_period_for_timestamp(occurred_at),
                            quantity_native=quantity,
                            quantity_display=None,
                            bucket_quantity=quantity,
                            persisted_cost_usd=None,
                            ledger_row_id=None,
                            event_id=event_id,
                            history_group=(
                                "attempt_calls",
                                attempt_key,
                                attempt.attempt_number,
                            ),
                            trial_key=str(item["scenario_key"]),
                        )
                    )

        if not simulation_only:
            added_authoring = _collect_attempt_authoring(
                attempt,
                authoring_report=(
                    attempt.authoring_usage_report
                    if attempt.authoring_usage_report is not None
                    else legacy_authoring_reports.get(attempt_key)
                ),
                live_spend=authoring_spend.get(str(attempt.attempt_number)),
                ledger_by_id=ledger_by_id,
                metered_items=metered_items,
                consumed_ledger_ids=consumed_ledger_ids,
                fallback_timestamp=fallback_timestamp,
                sort_counter=sort_counter,
            )
            has_attempt_authoring = has_attempt_authoring or added_authoring

        runtime = (
            attempt.sandbox_runtime
            if attempt.sandbox_runtime
            else legacy_runtimes.get(attempt_key)
        )
        if isinstance(runtime, Mapping) and runtime.get("seconds") is not None:
            context.total_sandbox_seconds += max(
                _ZERO, Decimal(str(runtime["seconds"]))
            )

    if not simulation_only and not has_attempt_authoring:
        _collect_builder_turn_usage(
            job,
            ledger_by_id=ledger_by_id,
            metered_items=metered_items,
            consumed_ledger_ids=consumed_ledger_ids,
            fallback_timestamp=fallback_timestamp,
            sort_counter=sort_counter,
        )

    return context


def _collect_attempt_authoring(
    attempt: HostedHarnessAttempt,
    *,
    authoring_report: Any,
    live_spend: Any,
    ledger_by_id: Mapping[str, ee_boundary.RunUsageLedgerEntry],
    metered_items: list[_MeteredItem],
    consumed_ledger_ids: set[str],
    fallback_timestamp: datetime,
    sort_counter: list[int],
) -> bool:
    added = False
    attempt_key = str(attempt.id)
    if isinstance(authoring_report, Mapping):
        for record in authoring_report.get("records") or []:
            if not isinstance(record, Mapping):
                continue
            stage_name = str(record.get("stage") or "")
            event_id = str(uuid5(UUID(str(attempt.id)), f"authoring:{stage_name}"))
            ledger_entry = ledger_by_id.get(event_id)
            sort_counter[0] += 1
            if ledger_entry is not None:
                consumed_ledger_ids.add(event_id)
                stage_at = _ensure_aware(ledger_entry.timestamp, attempt.created_at)
                if ledger_entry.amount_display <= _ZERO and (
                    ledger_entry.cost_estimate_usd is None
                    or ledger_entry.cost_estimate_usd <= _ZERO
                ):
                    continue
                metered_items.append(
                    _MeteredItem(
                        occurred_at=stage_at,
                        sort_order=sort_counter[0],
                        action=_AUTHORING_ACTION,
                        unit="stages",
                        dimension=ledger_entry.dimension,
                        period=ledger_entry.period,
                        quantity_native=max(_ZERO, ledger_entry.amount_raw),
                        quantity_display=max(_ZERO, ledger_entry.amount_display),
                        bucket_quantity=Decimal("1"),
                        persisted_cost_usd=ledger_entry.cost_estimate_usd,
                        ledger_row_id=ledger_entry.row_id,
                        event_id=event_id,
                        history_group=(
                            "attempt_authoring",
                            attempt_key,
                            attempt.attempt_number,
                        ),
                    )
                )
                added = True
            else:
                raw_credits = max(_ZERO, Decimal(str(record.get("credits") or 0)))
                if raw_credits <= _ZERO:
                    continue
                stage_at = _ensure_aware(
                    attempt.cleanup_verified_at or attempt.created_at,
                    fallback_timestamp,
                )
                metered_items.append(
                    _MeteredItem(
                        occurred_at=stage_at,
                        sort_order=sort_counter[0],
                        action=_AUTHORING_ACTION,
                        unit="stages",
                        dimension="ai_credits",
                        period=_period_for_timestamp(stage_at),
                        quantity_native=raw_credits,
                        quantity_display=raw_credits,
                        bucket_quantity=Decimal("1"),
                        persisted_cost_usd=None,
                        ledger_row_id=None,
                        event_id=event_id,
                        history_group=(
                            "attempt_authoring",
                            attempt_key,
                            attempt.attempt_number,
                        ),
                    )
                )
                added = True
    elif isinstance(live_spend, Mapping):
        for stage in live_spend.get("stages") or []:
            if not isinstance(stage, Mapping):
                continue
            has_tokens = bool(stage.get("tokens_in") or stage.get("tokens_out"))
            priced_credits = ee_boundary.price_authoring_stage_credits(stage)
            stage_at = _ensure_aware(
                attempt.updated_at or attempt.created_at,
                fallback_timestamp,
            )
            if priced_credits is None:
                if has_tokens:
                    sort_counter[0] += 1
                    metered_items.append(
                        _MeteredItem(
                            occurred_at=stage_at,
                            sort_order=sort_counter[0],
                            action=_AUTHORING_ACTION,
                            unit="stages",
                            dimension="ai_credits",
                            period=_period_for_timestamp(stage_at),
                            quantity_native=_ZERO,
                            quantity_display=_ZERO,
                            bucket_quantity=Decimal("1"),
                            persisted_cost_usd=None,
                            ledger_row_id=None,
                            event_id=None,
                            history_group=(
                                "attempt_authoring",
                                attempt_key,
                                attempt.attempt_number,
                            ),
                            unpriced_authoring=True,
                        )
                    )
                    added = True
                continue
            if priced_credits <= _ZERO:
                continue
            sort_counter[0] += 1
            metered_items.append(
                _MeteredItem(
                    occurred_at=stage_at,
                    sort_order=sort_counter[0],
                    action=_AUTHORING_ACTION,
                    unit="stages",
                    dimension="ai_credits",
                    period=_period_for_timestamp(stage_at),
                    quantity_native=priced_credits,
                    quantity_display=priced_credits,
                    bucket_quantity=Decimal("1"),
                    persisted_cost_usd=None,
                    ledger_row_id=None,
                    event_id=None,
                    history_group=(
                        "attempt_authoring",
                        attempt_key,
                        attempt.attempt_number,
                    ),
                )
            )
            added = True
    return added


def _collect_builder_turn_usage(
    job: HostedHarnessJob,
    *,
    ledger_by_id: Mapping[str, ee_boundary.RunUsageLedgerEntry],
    metered_items: list[_MeteredItem],
    consumed_ledger_ids: set[str],
    fallback_timestamp: datetime,
    sort_counter: list[int],
) -> None:
    turn_rows = list(
        HostedHarnessBuilderTurnUsage.no_workspace_objects.filter(job_id=job.id)
        .order_by("created_at")
        .values("id", "command_message_id", "report", "created_at")
    )
    if not turn_rows:
        return
    for row in turn_rows:
        report = row["report"]
        if not isinstance(report, Mapping):
            continue
        command_key = UUID(str(row["command_message_id"]))
        for record in report.get("records") or []:
            if not isinstance(record, Mapping):
                continue
            stage_name = str(record.get("stage") or "")
            event_id = str(uuid5(command_key, f"authoring:{stage_name}"))
            ledger_entry = ledger_by_id.get(event_id)
            sort_counter[0] += 1
            if ledger_entry is not None:
                consumed_ledger_ids.add(event_id)
                if ledger_entry.amount_display <= _ZERO and (
                    ledger_entry.cost_estimate_usd is None
                    or ledger_entry.cost_estimate_usd <= _ZERO
                ):
                    continue
                turn_at = _ensure_aware(ledger_entry.timestamp, fallback_timestamp)
                metered_items.append(
                    _MeteredItem(
                        occurred_at=turn_at,
                        sort_order=sort_counter[0],
                        action=_AUTHORING_ACTION,
                        unit="stages",
                        dimension=ledger_entry.dimension,
                        period=ledger_entry.period,
                        quantity_native=max(_ZERO, ledger_entry.amount_raw),
                        quantity_display=max(_ZERO, ledger_entry.amount_display),
                        bucket_quantity=Decimal("1"),
                        persisted_cost_usd=ledger_entry.cost_estimate_usd,
                        ledger_row_id=ledger_entry.row_id,
                        event_id=event_id,
                        history_group=("builder_authoring", str(job.id), 0),
                    )
                )
            else:
                raw_credits = max(_ZERO, Decimal(str(record.get("credits") or 0)))
                if raw_credits <= _ZERO:
                    continue
                turn_at = _ensure_aware(row["created_at"], fallback_timestamp)
                metered_items.append(
                    _MeteredItem(
                        occurred_at=turn_at,
                        sort_order=sort_counter[0],
                        action=_AUTHORING_ACTION,
                        unit="stages",
                        dimension="ai_credits",
                        period=_period_for_timestamp(turn_at),
                        quantity_native=raw_credits,
                        quantity_display=raw_credits,
                        bucket_quantity=Decimal("1"),
                        persisted_cost_usd=None,
                        ledger_row_id=None,
                        event_id=event_id,
                        history_group=("builder_authoring", str(job.id), 0),
                    )
                )


def _collect_remaining_ledger_usage(
    ledger_entries: Sequence[ee_boundary.RunUsageLedgerEntry],
    *,
    consumed_ledger_ids: set[str],
    metered_items: list[_MeteredItem],
    fallback_timestamp: datetime,
    sort_counter: list[int],
) -> None:
    for entry in ledger_entries:
        if entry.event_id in consumed_ledger_ids:
            continue
        action, unit, quantity = _ledger_action_spec(entry)
        entry_at = _ensure_aware(entry.timestamp, fallback_timestamp)
        sort_counter[0] += 1
        metered_items.append(
            _MeteredItem(
                occurred_at=entry_at,
                sort_order=sort_counter[0],
                action=action,
                unit=unit,
                dimension=entry.dimension,
                period=entry.period,
                quantity_native=max(_ZERO, entry.amount_raw),
                quantity_display=max(_ZERO, entry.amount_display),
                bucket_quantity=quantity,
                persisted_cost_usd=entry.cost_estimate_usd,
                ledger_row_id=entry.row_id,
                event_id=entry.event_id,
                history_group=("ledger", action, 0),
            )
        )


def _snapshot_provider_call_id(snapshot: CallExecutionSnapshot) -> str | None:
    if snapshot.customer_call_id:
        return str(snapshot.customer_call_id).strip()
    if snapshot.service_provider_call_id:
        return str(snapshot.service_provider_call_id).strip()
    provider_data = snapshot.provider_call_data
    if isinstance(provider_data, Mapping):
        for key in ("id", "call_id", "provider_call_id"):
            value = provider_data.get(key)
            if value is not None and str(value).strip():
                return str(value).strip()
    return None


def _resolve_historical_snapshot_cost_usd(
    fact: _ReceiptFact,
    snapshots_by_call_id: Mapping[UUID, list[CallExecutionSnapshot]],
    used_snapshot_ids: set[UUID],
) -> Decimal | None:
    if fact.linked_call_id is None:
        return None
    candidates = snapshots_by_call_id.get(fact.linked_call_id, [])
    if not candidates or not fact.provider_call_id:
        return None
    for snapshot in candidates:
        if snapshot.id in used_snapshot_ids:
            continue
        if _snapshot_provider_call_id(snapshot) == fact.provider_call_id:
            used_snapshot_ids.add(snapshot.id)
            if snapshot.customer_cost_cents is not None:
                return max(
                    _ZERO, Decimal(snapshot.customer_cost_cents) / _CENTS_PER_USD
                )
            return None
    return None


def _resolve_cost_state(
    *,
    execution: TestExecution,
    job: HostedHarnessJob | None,
    context: _HostedUsageContext,
    external_provider: str | None,
    provider_tracks_cost: bool,
    provider_reported_count: int,
    provider_usage_pending: bool,
    unresolved_cost: bool,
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
    is_external_provider_run = external_provider is not None
    if missing_cleanup:
        return (
            RunCostState.PROVISIONAL.value,
            "Waiting for usage seal."
            if is_external_provider_run
            else "Waiting for sandbox cleanup and usage seal.",
        )
    if missing_seal:
        return (
            RunCostState.PROVISIONAL.value,
            "Waiting for usage seal."
            if is_external_provider_run
            else "Waiting for usage seal after sandbox cleanup.",
        )
    if provider_usage_pending:
        provider_label = _PROVIDER_LABELS.get(external_provider or "", "Provider")
        return (
            RunCostState.PROVISIONAL.value,
            f"Waiting for {provider_label} usage to settle.",
        )
    if unresolved_cost:
        return (
            RunCostState.PROVISIONAL.value,
            "Waiting for billing pricing or charge settlement before finalizing cost.",
        )
    if job is not None and not context.attempts:
        return (
            RunCostState.FINAL.value,
            "No provider attempts ran; no charges accrued."
            if is_external_provider_run
            else "No sandbox attempts ran; no charges accrued.",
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
            "Usage sealed."
            if is_external_provider_run
            else "Usage sealed after sandbox cleanup.",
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
    from simulate.views.scoping import run_test_workspace_filter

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

    ee_billing_available = ee_boundary.has_usage_billing()
    ledger_since_candidates = [
        ts
        for ts in (
            getattr(execution, "created_at", None),
            getattr(job, "created_at", None) if job is not None else None,
        )
        if ts is not None
    ]
    ledger_since = min(ledger_since_candidates) if ledger_since_candidates else None
    ledger_entries = ee_boundary.usage_ledger_entries_for_run(
        organization_id,
        test_execution_id=execution.id,
        harness_job_id=job.id if job is not None else None,
        call_execution_ids=[call.id for call in calls],
        since=ledger_since,
    )
    ledger_by_id = {entry.event_id: entry for entry in ledger_entries}

    metered_items: list[_MeteredItem] = []
    consumed_ledger_ids: set[str] = set()
    sort_counter = [0]

    context = (
        _collect_hosted_usage(
            job,
            ledger_by_id=ledger_by_id,
            metered_items=metered_items,
            consumed_ledger_ids=consumed_ledger_ids,
            fallback_timestamp=fallback_timestamp,
            sort_counter=sort_counter,
        )
        if job is not None
        else _HostedUsageContext()
    )

    _collect_remaining_ledger_usage(
        ledger_entries,
        consumed_ledger_ids=consumed_ledger_ids,
        metered_items=metered_items,
        fallback_timestamp=fallback_timestamp,
        sort_counter=sort_counter,
    )

    metered_items.sort(
        key=lambda item: (
            item.occurred_at,
            0 if item.ledger_row_id is not None else 1,
            item.ledger_row_id if item.ledger_row_id is not None else 0,
            item.sort_order,
        )
    )

    needed_dimensions = list(dict.fromkeys(item.dimension for item in metered_items))
    schedules = (
        ee_boundary.billing_dimension_pricing_schedules(
            organization_id, needed_dimensions
        )
        if needed_dimensions
        else {}
    )

    tiered_pairs_needing_lookup = {
        (item.period, item.dimension)
        for item in metered_items
        if item.persisted_cost_usd is None
        and not item.unpriced_authoring
        and _schedule_depends_on_prior_usage(schedules.get(item.dimension))
    }
    period_windows: dict[tuple[str, str], ee_boundary.PeriodUsageWindow] = {}
    for item in metered_items:
        if item.unpriced_authoring:
            continue
        pair = (item.period, item.dimension)
        if pair not in tiered_pairs_needing_lookup:
            continue
        existing_window = period_windows.get(pair)
        if existing_window is None:
            period_windows[pair] = ee_boundary.PeriodUsageWindow(
                min_ts=item.occurred_at,
                min_row_id=item.ledger_row_id,
                max_ts=item.occurred_at,
                max_row_id=item.ledger_row_id,
            )
        else:
            # metered_items is already sorted in canonical order (persisted rows before
            # unpersisted items at equal timestamps), so the last item seen is the max bound.
            period_windows[pair] = ee_boundary.PeriodUsageWindow(
                min_ts=existing_window.min_ts,
                min_row_id=existing_window.min_row_id,
                max_ts=item.occurred_at,
                max_row_id=item.ledger_row_id,
            )

    exclude_event_ids = [
        item.event_id for item in metered_items if item.event_id is not None
    ]
    prior_usage, interleaved_usage = (
        ee_boundary.period_usage_context_by_dimension(
            organization_id,
            period_windows=period_windows,
            exclude_event_ids=exclude_event_ids,
        )
        if period_windows
        else ({}, {})
    )

    pricing_cursor = _TieredPricingCursor(
        schedules=schedules,
        prior_usage=prior_usage,
        interleaved_usage=interleaved_usage,
        ee_billing_available=ee_billing_available,
    )

    buckets: dict[str, _ActionAccumulator] = {}
    history_items: list[_HistoryItem] = []
    multiple_attempts = len(context.attempts) > 1
    attempt_call_groups: dict[tuple[str, int], tuple[set[str], Decimal, datetime]] = {}
    attempt_authoring_groups: dict[tuple[str, int], tuple[int, Decimal, datetime]] = {}
    builder_authoring_total = _ZERO
    builder_authoring_count = 0
    builder_authoring_at: datetime | None = None
    ledger_groups: dict[str, tuple[int, Decimal, datetime]] = {}

    for item in metered_items:
        credits = pricing_cursor.price_item(item)
        bucket = _bucket_for(buckets, item.action, item.unit)
        bucket.quantity += item.bucket_quantity
        bucket.credits += credits

        kind, group_key, attempt_number = item.history_group
        if kind == "attempt_calls":
            key = (group_key, attempt_number)
            prev_keys, prev_credits, prev_at = attempt_call_groups.get(
                key, (set(), _ZERO, item.occurred_at)
            )
            if item.trial_key:
                prev_keys.add(item.trial_key)
            attempt_call_groups[key] = (
                prev_keys,
                prev_credits + credits,
                max(prev_at, item.occurred_at),
            )
        elif kind == "attempt_authoring":
            key = (group_key, attempt_number)
            prev_count, prev_credits, prev_at = attempt_authoring_groups.get(
                key, (0, _ZERO, item.occurred_at)
            )
            attempt_authoring_groups[key] = (
                prev_count + 1,
                prev_credits + credits,
                max(prev_at, item.occurred_at),
            )
        elif kind == "builder_authoring":
            builder_authoring_count += 1
            builder_authoring_total += credits
            builder_authoring_at = (
                item.occurred_at
                if builder_authoring_at is None
                else max(builder_authoring_at, item.occurred_at)
            )
        else:
            prev_count, prev_credits, prev_at = ledger_groups.get(
                item.action, (0, _ZERO, item.occurred_at)
            )
            ledger_groups[item.action] = (
                prev_count + 1,
                prev_credits + credits,
                max(prev_at, item.occurred_at),
            )

    for (_, attempt_number), (trial_keys, group_credits, latest_at) in sorted(
        attempt_call_groups.items(), key=lambda entry: entry[0][1]
    ):
        trial_count = len(trial_keys)
        if trial_count <= 0:
            continue
        prefix = f"Attempt {attempt_number}: " if multiple_attempts else ""
        history_items.append(
            _HistoryItem(
                at=latest_at,
                priority=0,
                event=f"{prefix}{trial_count} {_plural(trial_count, 'trial')} metered",
                credits=group_credits,
            )
        )

    for (_, attempt_number), (stage_count, group_credits, latest_at) in sorted(
        attempt_authoring_groups.items(), key=lambda entry: entry[0][1]
    ):
        prefix = f"Attempt {attempt_number}: " if multiple_attempts else ""
        history_items.append(
            _HistoryItem(
                at=latest_at,
                priority=0,
                event=(
                    f"{prefix}Harness authoring "
                    f"({stage_count} {_plural(stage_count, 'stage')}) metered"
                ),
                credits=group_credits,
            )
        )

    if builder_authoring_count > 0:
        history_items.append(
            _HistoryItem(
                at=builder_authoring_at or fallback_timestamp,
                priority=0,
                event=(
                    f"Harness authoring "
                    f"({builder_authoring_count} {_plural(builder_authoring_count, 'turn')}) metered"
                ),
                credits=builder_authoring_total,
            )
        )

    for action, (count, group_credits, latest_at) in sorted(ledger_groups.items()):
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
            _HistoryItem(
                at=latest_at, priority=0, event=event_label, credits=group_credits
            )
        )

    if (
        job is not None
        and _GRADING_ACTION not in buckets
        and job.fix_eval_cost_usd is not None
        and job.fix_eval_cost_usd > _ZERO
    ):
        eval_credits = Decimal(str(job.fix_eval_cost_usd)) / ee_boundary.CREDIT_USD
        eval_count = max(1, len(context.billable_receipts))
        bucket = _bucket_for(buckets, _GRADING_ACTION, "evaluations")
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

    historical_missing_cost_call_ids = {
        fact.linked_call_id
        for fact in context.billable_receipts.values()
        if not fact.is_current
        and fact.target_cost_cents is None
        and fact.linked_call_id is not None
    }
    snapshots_by_call_id: dict[UUID, list[CallExecutionSnapshot]] = {}
    snapshot_lookup_call_ids: set[UUID] = set()
    if provider_tracks_cost:
        if job is not None:
            snapshot_lookup_call_ids = historical_missing_cost_call_ids
        else:
            snapshot_lookup_call_ids = {call.id for call in calls}
    if snapshot_lookup_call_ids:
        for snapshot in (
            CallExecutionSnapshot.no_workspace_objects.filter(
                call_execution_id__in=snapshot_lookup_call_ids,
                rerun_type=CallExecutionSnapshot.RerunType.CALL_AND_EVAL,
                deleted=False,
            )
            .only(
                "id",
                "call_execution_id",
                "customer_call_id",
                "service_provider_call_id",
                "customer_cost_cents",
                "provider_call_data",
                "status",
                "snapshot_timestamp",
            )
            .order_by("snapshot_timestamp", "id")
        ):
            snapshots_by_call_id.setdefault(snapshot.call_execution_id, []).append(
                snapshot
            )

    evaluated_call_ids: set[UUID] = set()
    used_snapshot_ids: set[UUID] = set()
    billable_provider_costs: list[Decimal | None] = []
    if job is not None:
        for fact in context.billable_receipts.values():
            if fact.is_current and fact.linked_call_id is not None:
                evaluated_call_ids.add(fact.linked_call_id)
            cost_usd: Decimal | None = None
            if fact.target_cost_cents is not None:
                cost_usd = max(_ZERO, Decimal(fact.target_cost_cents) / _CENTS_PER_USD)
            elif fact.is_current:
                call = (
                    call_by_id.get(fact.linked_call_id)
                    if fact.linked_call_id is not None
                    else None
                )
                if call is not None and call.customer_cost_cents is not None:
                    cost_usd = max(
                        _ZERO, Decimal(call.customer_cost_cents) / _CENTS_PER_USD
                    )
            else:
                cost_usd = _resolve_historical_snapshot_cost_usd(
                    fact, snapshots_by_call_id, used_snapshot_ids
                )
            billable_provider_costs.append(cost_usd)

    for call in calls:
        if call.id in evaluated_call_ids or call.id in context.infra_excluded_call_ids:
            continue
        if call.status in (
            CallExecution.CallStatus.COMPLETED,
            CallExecution.CallStatus.ONGOING,
            CallExecution.CallStatus.ANALYZING,
        ):
            if call.customer_cost_cents is not None:
                billable_provider_costs.append(
                    max(_ZERO, Decimal(call.customer_cost_cents) / _CENTS_PER_USD)
                )
            elif call.status == CallExecution.CallStatus.COMPLETED and (
                call.customer_call_id or call.duration_seconds
            ):
                billable_provider_costs.append(None)
        if job is None:
            for snapshot in snapshots_by_call_id.get(call.id, []):
                if snapshot.customer_cost_cents is not None:
                    billable_provider_costs.append(
                        max(
                            _ZERO,
                            Decimal(snapshot.customer_cost_cents) / _CENTS_PER_USD,
                        )
                    )
                elif snapshot.status == CallExecution.CallStatus.COMPLETED:
                    billable_provider_costs.append(None)

    provider_reported_usd = sum(
        (amount for amount in billable_provider_costs if amount is not None), _ZERO
    )
    provider_reported_count = sum(
        1 for amount in billable_provider_costs if amount is not None
    )
    provider_pending_count = sum(
        1 for amount in billable_provider_costs if amount is None
    )
    provider_usage_pending = provider_tracks_cost and provider_pending_count > 0

    not_in_total: list[RunCostNotInTotalRow] = []
    job_terminal = job is None or job.state in _TERMINAL_JOB_STATES
    execution_settled = execution.status in _SETTLED_EXECUTION_STATUSES
    run_active = (
        not job_terminal
        or not execution_settled
        or execution.status == TestExecution.ExecutionStatus.EVALUATING
    )

    if external_provider is not None:
        is_pending_row = provider_tracks_cost and (
            provider_usage_pending
            or (run_active and provider_reported_count == 0)
            or (len(billable_provider_costs) > 0 and provider_reported_count == 0)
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

    infra_count = len(context.infra_excluded_receipts)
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
                at=max(context.infra_excluded_receipts.values()),
                priority=1,
                event=f"{infra_count} {_plural(infra_count, 'trial')} excluded (infrastructure failure)",
                credits=_ZERO,
            )
        )

    billable_execution_keys = {
        fact.execution_key for fact in context.billable_receipts.values()
    }
    infra_execution_keys = {key for _, key in context.infra_excluded_receipts}
    unstarted_skipped = {
        key
        for _, key in context.skipped_receipts
        if key not in billable_execution_keys and key not in infra_execution_keys
    }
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
    unstarted_count = max(len(unstarted_skipped), cancelled_unstarted)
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
        unresolved_cost=pricing_cursor.unresolved_cost,
        missing_cleanup=missing_cleanup,
        missing_seal=missing_seal,
    )

    history_items.sort(key=lambda item: (item.at, item.priority, item.event))
    history: list[RunCostHistoryRow] = [
        {
            "at": _iso_utc(item.at),
            "event": item.event,
            "credits": float(_quantize_4(item.credits)),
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


logger = logging.getLogger(__name__)

MIN_BASIS_CALLS = 5
MAX_BASIS_RUNS = 5
_CANDIDATE_SCAN_LIMIT = 50
_TERMINAL_STATES = frozenset(
    {
        HostedHarnessJob.State.COMPLETED,
        HostedHarnessJob.State.FAILED,
        HostedHarnessJob.State.CANCELED,
    }
)

# Verified billing items not gated by the per-run credit limit in v1:
# - error_localizer: emits BillingEventType.ERROR_LOCALIZER asynchronously outside on_billed.
# - eval_only_reruns: re-grading / Add evals accrue into fix_eval_cost_usd without a gate.
# (CSAT runs AgentEvaluator directly without emitting ee.usage events, so it is not listed.)
UNCOUNTED_ITEMS: tuple[str, ...] = ("error_localizer", "eval_only_reruns")


def _unavailable_estimate(
    reason: str, *, max_allowed: Decimal | int | None
) -> dict[str, Any]:
    return {
        "available": False,
        "reason": reason,
        "low": None,
        "high": None,
        "per_call_low": None,
        "per_call_high": None,
        "basis_runs": 0,
        "assumptions": [],
        "max_allowed": max_allowed,
    }


def estimate_run(
    environment: HostedHarnessJob, *, calls: int, voice: bool
) -> dict[str, Any]:
    """Estimate credit cost for ``calls`` calls of ``environment`` from its own finalized
    history, or return an honest unavailable state with a closed reason."""
    if not is_cloud_billing_active():
        return _unavailable_estimate("billing_off", max_allowed=None)

    max_allowed = workspace_max_run_credits(environment.workspace_id)
    dimension = "voice_sim_minutes" if voice else "text_sim_tokens"
    env_org_id = (
        str(environment.organization_id)
        if getattr(environment, "organization_id", None)
        else None
    )
    try:
        if voice:
            unit_usd = voice_simulation_pricing_unit_usd(org_id=env_org_id)
        else:
            unit_usd = dimension_unit_usd(dimension, org_id=env_org_id)
    except Exception:
        logger.exception(
            "run_estimate_price_lookup_failed environment_id=%s dimension=%s",
            environment.id,
            dimension,
        )
        return _unavailable_estimate("no_price", max_allowed=max_allowed)
    if unit_usd <= 0:
        return _unavailable_estimate("no_price", max_allowed=max_allowed)

    candidates = list(
        HostedHarnessJob.no_workspace_objects.filter(
            environment_id=environment.id,
            cost_final_at__isnull=False,
            fix_run__isnull=True,
            verify_of__isnull=True,
            fix_cost_usd__isnull=False,
        )
        .select_related("test_execution")
        .order_by("-cost_final_at")[:_CANDIDATE_SCAN_LIMIT]
    )
    if not candidates:
        return _unavailable_estimate("no_history", max_allowed=max_allowed)

    if environment.run_test_id and environment.run_test is not None:
        current_snapshot = build_grading_snapshot(environment.run_test)
        current_eval_keys = set((current_snapshot.get("eval_hashes") or {}).keys())
        current_tool_eval = bool(current_snapshot.get("enable_tool_evaluation", False))
    else:
        current_eval_keys = set()
        current_tool_eval = False

    candidate_ids = [run.id for run in candidates]
    billable_counts: dict[Any, int] = defaultdict(int)
    for (
        job_id,
        r_status,
        call_obj,
        failure_domain,
    ) in HostedHarnessReceipt.no_workspace_objects.filter(
        job_id__in=candidate_ids
    ).values_list("job_id", "status", "body__call", "body__failure__domain"):
        if is_billable_receipt(r_status, call_obj, failure_domain):
            billable_counts[job_id] += 1

    per_call_averages: list[float] = []
    missing_eval_snapshot = False
    for run in candidates:
        billable = billable_counts.get(run.id, 0)
        if billable < MIN_BASIS_CALLS:
            continue
        past_snapshot = (
            (run.test_execution.execution_metadata or {}).get(GRADING_SNAPSHOT_KEY)
            if run.test_execution is not None
            else None
        )
        if isinstance(past_snapshot, dict) and "eval_hashes" in past_snapshot:
            past_eval_keys = set((past_snapshot.get("eval_hashes") or {}).keys())
            past_tool_eval = bool(past_snapshot.get("enable_tool_evaluation", False))
            if (
                past_eval_keys != current_eval_keys
                or past_tool_eval != current_tool_eval
            ):
                continue
        else:
            missing_eval_snapshot = True

        total_usd = (run.fix_cost_usd or Decimal(0)) + (
            run.fix_eval_cost_usd or Decimal(0)
        )
        per_call_averages.append(float(shown_credits(total_usd)) / billable)
        if len(per_call_averages) >= MAX_BASIS_RUNS:
            break

    if not per_call_averages:
        return _unavailable_estimate("no_history", max_allowed=max_allowed)

    basis_count = len(per_call_averages)
    min_per_call = min(per_call_averages)
    max_per_call = max(per_call_averages)
    call_count = max(0, int(calls))
    places = shown_credit_places()
    run_word = "run" if basis_count == 1 else "runs"
    assumptions = [
        (
            f"From {basis_count} earlier {run_word} of this environment at standard rates "
            f"(lowest and highest per-call average of the last {basis_count} {run_word})."
        ),
        "Your agent's own model and voice-platform minutes aren't included.",
    ]
    if missing_eval_snapshot:
        assumptions.append("Evaluations may have changed since.")

    return {
        "available": True,
        "reason": None,
        "low": round(call_count * min_per_call, places),
        "high": round(call_count * max_per_call, places),
        "per_call_low": round(min_per_call, places + 2),
        "per_call_high": round(max_per_call, places + 2),
        "basis_runs": basis_count,
        "assumptions": assumptions,
        "max_allowed": max_allowed,
    }


def _receipt_waiver_counts(job: HostedHarnessJob) -> tuple[int, int]:
    """Return ``(not_started_count, platform_failure_count)`` for current run receipts."""
    not_started = 0
    platform_failure = 0
    rows = current_run_receipts(job).values_list(
        "body__failure__domain", "body__failure__code"
    )
    for domain, code in rows:
        if code == "usage_exhausted":
            not_started += 1
        elif domain in PLATFORM_FAILURE_DOMAINS:
            platform_failure += 1
    return not_started, platform_failure


def _not_started_count(job: HostedHarnessJob) -> int:
    """Count unstarted calls refused by the usage gate in the current attempt cycle.

    Skips querying receipts when no usage refusal is recorded on the job.
    """
    if not job_has_usage_refusal(job):
        return 0
    return (
        current_run_receipts(job).filter(body__failure__code="usage_exhausted").count()
    )


def _hosted_job_cost(
    job: HostedHarnessJob,
    *,
    include_detail: bool,
    consumption: dict[str, Any] | None = None,
    not_started_override: int | None = None,
    sim_usd_override: Decimal | None = None,
    pricing_error_override: bool = False,
) -> dict[str, Any]:
    if job.state not in _TERMINAL_STATES:
        state = "running"
    elif job.cost_final_at is not None:
        state = "final"
    else:
        state = "provisional"

    stopped_by = job_stopped_by_usage_limit(job)
    if include_detail:
        not_started, platform_failure = _receipt_waiver_counts(job)
    else:
        not_started = (
            not_started_override
            if not_started_override is not None
            else _not_started_count(job)
        )
        platform_failure = 0

    if not is_cloud_billing_active():
        result: dict[str, Any] = {
            "credits": None,
            "basis": "list_rate",
            "state": state,
            "max_credits": job_dollar_cap(job),
            "limit_reached_at": job.limit_reached_at,
            "stopped_by": stopped_by,
            "not_started": not_started,
            "final_credits": None,
            "cost_final_at": job.cost_final_at,
            "cost_adjusted_at": job.cost_adjusted_at,
            "late_usage_credits": None,
            "reason": "billing_off",
        }
        if include_detail:
            result["by_action"] = []
            result["not_in_total"] = [
                {"item": "not_started", "count": not_started},
                {"item": "platform_failure", "count": platform_failure},
            ]
            result["uncounted"] = list(UNCOUNTED_ITEMS)
        return result

    eval_usd = (job.fix_eval_cost_usd or Decimal(0)).quantize(Decimal("0.0001"))
    sim_usd: Decimal | None = None
    usage_quantities: dict[str, Decimal] | None = None
    pricing_error = pricing_error_override

    if state == "final":
        sim_usd = (job.fix_cost_usd or Decimal(0)).quantize(Decimal("0.0001"))
        if include_detail:
            used = (
                consumption
                if consumption is not None
                else (harness_consumption(job) or {})
            )
            usage_quantities = {
                "text_sim_tokens": Decimal(str(used.get("text_sim_tokens") or 0)),
                "voice_sim_minutes": Decimal(str(used.get("voice_sim_minutes") or 0)),
            }
    elif not pricing_error:
        if sim_usd_override is not None:
            sim_usd = sim_usd_override
        else:
            try:
                sim_usd, usage_quantities = provisional_sim_usd(job)
            except Exception:
                logger.exception("run_cost_read_pricing_failed job_id=%s", job.id)
                pricing_error = True

    if pricing_error or sim_usd is None:
        result = {
            "credits": None,
            "basis": "list_rate",
            "state": state,
            "max_credits": job_dollar_cap(job),
            "limit_reached_at": job.limit_reached_at,
            "stopped_by": stopped_by,
            "not_started": not_started,
            "final_credits": None,
            "cost_final_at": job.cost_final_at,
            "cost_adjusted_at": job.cost_adjusted_at,
            "late_usage_credits": None,
            "reason": "pricing_unavailable",
        }
        if include_detail:
            result["by_action"] = []
            result["not_in_total"] = [
                {"item": "not_started", "count": not_started},
                {"item": "platform_failure", "count": platform_failure},
            ]
            result["uncounted"] = list(UNCOUNTED_ITEMS)
        return result

    sim_credits_dec = shown_credits(sim_usd)
    eval_credits_dec = shown_credits(eval_usd)
    total_credits_dec = sim_credits_dec + eval_credits_dec
    total_credits = float(total_credits_dec)

    final_credits: float | None = None
    late_usage_credits: float | None = None
    if state == "final":
        if job.final_usd is not None:
            final_credits_dec = shown_credits(job.final_usd)
            final_credits = float(final_credits_dec)
            if job.cost_adjusted_at is not None:
                delta_dec = total_credits_dec - final_credits_dec
                if delta_dec != Decimal(0):
                    late_usage_credits = float(delta_dec)
        else:
            final_credits = total_credits

    result = {
        "credits": total_credits,
        "basis": "list_rate",
        "state": state,
        "max_credits": job_dollar_cap(job),
        "limit_reached_at": job.limit_reached_at,
        "stopped_by": stopped_by,
        "not_started": not_started,
        "final_credits": final_credits,
        "cost_final_at": job.cost_final_at,
        "cost_adjusted_at": job.cost_adjusted_at,
        "late_usage_credits": late_usage_credits,
        "reason": None,
    }
    if include_detail:
        quantities = usage_quantities or {
            "text_sim_tokens": Decimal(0),
            "voice_sim_minutes": Decimal(0),
        }
        is_voice = (
            quantities["voice_sim_minutes"] > 0
            or _resolve_scenario_modality(job, {}) == "voice"
        )
        dimension = "voice_sim_minutes" if is_voice else "text_sim_tokens"
        unit = "minutes" if is_voice else "tokens"
        quantity = float(
            quantities["voice_sim_minutes"]
            if is_voice
            else quantities["text_sim_tokens"]
        )
        job_org_id = (
            str(job.organization_id) if getattr(job, "organization_id", None) else None
        )
        try:
            rate_credits: float | None = float(
                dimension_unit_usd(dimension, org_id=job_org_id)
                * SIMULATION_CREDITS_PER_USD
            )
        except Exception:
            logger.exception(
                "run_cost_rate_lookup_failed job_id=%s dimension=%s",
                job.id,
                dimension,
            )
            rate_credits = None
        try:
            sbx_usd, sbx_usage = sandbox_compute_usd(job, org_id=job_org_id)
            sbx_credits_dec = shown_credits(sbx_usd)
            vcpu_rate_usd, ram_rate_usd = hosted_sandbox_rates_usd(org_id=job_org_id)
            sbx_vcpu_rate_credits: float | None = float(
                vcpu_rate_usd * SIMULATION_CREDITS_PER_USD
            )
            sbx_memory_rate_credits: float | None = float(
                ram_rate_usd * SIMULATION_CREDITS_PER_USD
            )
        except Exception:
            logger.exception("run_cost_sandbox_rate_lookup_failed job_id=%s", job.id)
            sbx_credits_dec = Decimal("0.00")
            sbx_usage = {"sandbox_vcpu_hours": Decimal("0")}
            sbx_vcpu_rate_credits = None
            sbx_memory_rate_credits = None
        has_sandbox_compute = (
            sbx_credits_dec > 0
            or (sbx_usage.get("sandbox_vcpu_hours") or 0) > 0
            or (sbx_usage.get("sandbox_ram_gib_hours") or 0) > 0
        )
        sim_only_credits_dec = (
            max(Decimal("0.00"), sim_credits_dec - sbx_credits_dec)
            if has_sandbox_compute
            else sim_credits_dec
        )
        by_action: list[dict[str, Any]] = [
            {
                "action": "simulation",
                "quantity": quantity,
                "unit": unit,
                "rate_credits": rate_credits,
                "credits": float(sim_only_credits_dec),
            },
        ]
        if has_sandbox_compute:
            by_action.append(
                {
                    "action": "sandbox compute",
                    "quantity": float(sbx_usage.get("sandbox_vcpu_hours") or 0),
                    "unit": "vcpu_hours",
                    "rate_credits": sbx_vcpu_rate_credits,
                    # The credits of this row are for vCPU and memory together.
                    "memory_gib_hours": float(
                        sbx_usage.get("sandbox_ram_gib_hours") or 0
                    ),
                    "memory_rate_credits": sbx_memory_rate_credits,
                    "credits": float(sbx_credits_dec),
                }
            )
        by_action.append(
            {
                "action": "evaluations",
                "quantity": None,
                "unit": None,
                "rate_credits": None,
                "credits": float(eval_credits_dec),
            }
        )
        result["by_action"] = by_action
        result["not_in_total"] = [
            {"item": "not_started", "count": not_started},
            {"item": "platform_failure", "count": platform_failure},
        ]
        result["uncounted"] = list(UNCOUNTED_ITEMS)
    return result


def _native_execution_cost(
    execution: TestExecution,
    *,
    not_started_override: int | None = None,
) -> dict[str, Any] | None:
    budget = (execution.execution_metadata or {}).get(NATIVE_RUN_BUDGET_KEY)
    if not isinstance(budget, dict):
        return None
    cost_final_at = (
        parse_datetime(budget["cost_final_at"])
        if isinstance(budget.get("cost_final_at"), str)
        else None
    )
    cost_adjusted_at = (
        parse_datetime(budget["cost_adjusted_at"])
        if isinstance(budget.get("cost_adjusted_at"), str)
        else None
    )
    limit_reached_at = (
        parse_datetime(budget["limit_reached_at"])
        if isinstance(budget.get("limit_reached_at"), str)
        else None
    )
    if execution.status not in _SETTLED_EXECUTION_STATUSES:
        state = "running"
    elif cost_final_at is not None:
        state = "final"
    else:
        state = "provisional"

    stopped_by = native_stopped_by_usage_limit(execution)
    if not_started_override is not None:
        not_started = not_started_override
    elif not native_has_usage_refusal(execution):
        not_started = 0
    else:
        not_started = CallExecution.no_workspace_objects.filter(
            test_execution=execution,
            deleted=False,
            call_metadata__failure_code="usage_exhausted",
        ).count()
    max_credits = budget.get("max_credits")

    if not is_cloud_billing_active():
        return {
            "credits": None,
            "basis": "list_rate",
            "state": state,
            "max_credits": max_credits,
            "limit_reached_at": limit_reached_at,
            "stopped_by": stopped_by,
            "not_started": not_started,
            "final_credits": None,
            "cost_final_at": cost_final_at,
            "cost_adjusted_at": cost_adjusted_at,
            "late_usage_credits": None,
            "reason": "billing_off",
        }

    eval_usd = Decimal(str(budget.get("eval_cost_usd") or "0")).quantize(
        Decimal("0.0001")
    )
    if state == "final" and budget.get("sim_cost_usd") is not None:
        sim_usd: Decimal | None = Decimal(str(budget["sim_cost_usd"])).quantize(
            Decimal("0.0001")
        )
    else:
        exec_org_id = None
        if getattr(execution, "run_test_id", None) and getattr(
            execution, "run_test", None
        ):
            raw_org = getattr(execution.run_test, "organization_id", None)
            if raw_org:
                exec_org_id = str(raw_org)
        if exec_org_id is None and getattr(execution, "agent_definition_id", None):
            raw_org = getattr(execution.agent_definition, "organization_id", None)
            if raw_org:
                exec_org_id = str(raw_org)
        try:
            sim_usd, _ = native_sim_usd(execution.id, org_id=exec_org_id)
        except Exception:
            logger.exception(
                "native_run_cost_read_pricing_failed test_execution_id=%s",
                execution.id,
            )
            return {
                "credits": None,
                "basis": "list_rate",
                "state": state,
                "max_credits": max_credits,
                "limit_reached_at": limit_reached_at,
                "stopped_by": stopped_by,
                "not_started": not_started,
                "final_credits": None,
                "cost_final_at": cost_final_at,
                "cost_adjusted_at": cost_adjusted_at,
                "late_usage_credits": None,
                "reason": "pricing_unavailable",
            }

    sim_credits_dec = shown_credits(sim_usd)
    eval_credits_dec = shown_credits(eval_usd)
    total_credits_dec = sim_credits_dec + eval_credits_dec
    total_credits = float(total_credits_dec)

    final_credits: float | None = None
    late_usage_credits: float | None = None
    if state == "final":
        if budget.get("final_usd") is not None:
            final_credits_dec = shown_credits(Decimal(str(budget["final_usd"])))
            final_credits = float(final_credits_dec)
            if cost_adjusted_at is not None:
                delta_dec = total_credits_dec - final_credits_dec
                if delta_dec != Decimal(0):
                    late_usage_credits = float(delta_dec)
        else:
            final_credits = total_credits

    return {
        "credits": total_credits,
        "basis": "list_rate",
        "state": state,
        "max_credits": max_credits,
        "limit_reached_at": limit_reached_at,
        "stopped_by": stopped_by,
        "not_started": not_started,
        "final_credits": final_credits,
        "cost_final_at": cost_final_at,
        "cost_adjusted_at": cost_adjusted_at,
        "late_usage_credits": late_usage_credits,
        "reason": None,
    }


def run_cost_summary(
    execution: TestExecution, job: HostedHarnessJob | None = None
) -> dict[str, Any] | None:
    """Header cost summary for a run (`execution.cost` on v3 calls read)."""
    if job is not None and _is_run_job(job):
        return _hosted_job_cost(job, include_detail=False)
    return _native_execution_cost(execution)


def run_cost_summaries(
    executions: Sequence[TestExecution],
) -> dict[UUID, dict[str, Any] | None]:
    """Batched header cost summaries for many runs without per-run queries."""
    if not executions:
        return {}
    hosted_pairs: list[tuple[TestExecution, HostedHarnessJob]] = []
    native_runs: list[TestExecution] = []
    for execution in executions:
        job = getattr(execution, "hosted_harness_job", None)
        if job is not None and _is_run_job(job):
            hosted_pairs.append((execution, job))
        else:
            native_runs.append(execution)

    hosted_not_started: dict[UUID, int] = {}
    refused_jobs = [job for _, job in hosted_pairs if job_has_usage_refusal(job)]
    if refused_jobs:
        scope = reduce(
            or_,
            (Q(job_id=job.id) & current_receipt_filter(job) for job in refused_jobs),
        )
        rows = (
            HostedHarnessReceipt.no_workspace_objects.filter(
                scope, body__failure__code="usage_exhausted"
            )
            .values("job_id")
            .annotate(total=Count("id"))
        )
        hosted_not_started = {row["job_id"]: int(row["total"]) for row in rows}

    provisional_usd_by_job: dict[UUID, Decimal] = {}
    batch_pricing_error = False
    if is_cloud_billing_active():
        provisional_jobs = [
            job
            for _, job in hosted_pairs
            if job.state not in _TERMINAL_STATES or job.cost_final_at is None
        ]
        if provisional_jobs:
            try:
                priced = provisional_sim_usd_batch(provisional_jobs)
                provisional_usd_by_job = {
                    job_id: usd for job_id, (usd, _usage) in priced.items()
                }
            except Exception:
                logger.exception(
                    "run_cost_batch_read_pricing_failed job_count=%s",
                    len(provisional_jobs),
                )
                batch_pricing_error = True

    native_not_started: dict[UUID, int] = {}
    refused_native_ids = [
        execution.id
        for execution in native_runs
        if isinstance(
            (execution.execution_metadata or {}).get(NATIVE_RUN_BUDGET_KEY), dict
        )
        and native_has_usage_refusal(execution)
    ]
    if refused_native_ids:
        call_rows = (
            CallExecution.no_workspace_objects.filter(
                test_execution_id__in=refused_native_ids,
                deleted=False,
                call_metadata__failure_code="usage_exhausted",
            )
            .values("test_execution_id")
            .annotate(total=Count("id"))
        )
        native_not_started = {
            row["test_execution_id"]: int(row["total"]) for row in call_rows
        }

    out: dict[UUID, dict[str, Any] | None] = {}
    for execution, job in hosted_pairs:
        is_provisional = job.state not in _TERMINAL_STATES or job.cost_final_at is None
        out[execution.id] = _hosted_job_cost(
            job,
            include_detail=False,
            not_started_override=hosted_not_started.get(job.id, 0),
            sim_usd_override=(
                provisional_usd_by_job.get(job.id)
                if is_provisional and not batch_pricing_error
                else None
            ),
            pricing_error_override=is_provisional and batch_pricing_error,
        )
    for execution in native_runs:
        out[execution.id] = _native_execution_cost(
            execution,
            not_started_override=native_not_started.get(execution.id, 0),
        )
    return out


def run_cost_detail(
    job: HostedHarnessJob, *, consumption: dict[str, Any] | None = None
) -> dict[str, Any] | None:
    """Full Cost drawer payload for a hosted run (`cost` on harness-jobs read)."""
    if not _is_run_job(job):
        return None
    return _hosted_job_cost(job, include_detail=True, consumption=consumption)
