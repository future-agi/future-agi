import calendar
import json
import math
import re
import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal, InvalidOperation
from typing import Any

import structlog
from django.db import DataError, connection, models, transaction
from django.utils import timezone

from agentcc.models import (
    AgentccAPIKey,
    AgentccRequestAttempt,
    AgentccRequestLog,
    AgentccRequestOutcome,
    AgentccSession,
)
from agentcc.services.cost_pricing import COST_PENDING, is_unpriced, waits_for_cost
from agentcc.services.key_metadata import (
    PLATFORM_FUNDED_BILLING,
    RL_SESSION_METERING_PURPOSE,
)
from agentcc.services.metered_requests import (
    CACHE_MISS,
    CONDITIONAL_HITS,
    EXACT_HITS,
    KEY_BILLING_LOG_METADATA,
    SEMANTIC_HITS,
    USAGE_REFUSAL_CODES,
)
from agentcc.services.metered_requests import COST_CAME_FIRST as _COST_CAME_FIRST
from agentcc.services.notification_filters import entry_is_error as _entry_is_error
from agentcc.services.request_log_facts import entry_facts, with_facts
from agentcc.services.request_metrics import request_id_of, settles_request
from model_hub.services.credit_ledger_port import (
    CODE_CREDITS_INSUFFICIENT,
    CREDIT_REPEAT_TAG,
)

logger = structlog.get_logger(__name__)


# The codes the gateway sets on a request a budget refused.
BUDGET_ERROR_CODES = frozenset({"budget_exceeded", "org_budget_exceeded"})
# The refusal metadata the gateway's budget plugin stamps (stampRefusal): the
# level that refused, its period and the period's start.
_BUDGET_PERIODS = ("daily", "weekly", "monthly", "total")
# key: is the legacy display-name bucket; key_id: is the stable-key bucket.
# agent: names the administrative binding, never a caller-supplied run scope.
_BUDGET_LEVEL_PREFIXES = ("team:", "user:", "key:", "tag:", "agent:", "key_id:")
MAX_BUDGET_LEVEL_LEN = 256
# The callers choose the model names, so one batch can hold any number of them.
MAX_UNPRICED_MODELS_LOGGED = 20
# A period start later than the request itself (beyond clock skew) is not the
# request's period; the entry falls back to the per-day key.
_BUDGET_PERIOD_SKEW = timedelta(days=1)

# Internal retention/control metadata keys that callers must never be able to
# inject via x-agentcc-metadata or request body metadata.
RESERVED_LOG_METADATA_KEYS = frozenset(
    {"gateway_log_storage_mode", _COST_CAME_FIRST, COST_PENDING}
)
# What the late cost of a request sets on the request's row, with its metadata.
_LATE_COST_FIELDS = (
    "resolved_model",
    "input_tokens",
    "output_tokens",
    "total_tokens",
    "cost",
    "cost_source",
    "usage_estimated",
    "served_upstream_provider",
    "cached_tokens",
    "cache_write_tokens",
    "reasoning_tokens",
)

# Gateway key ids made from a per-process counter: config-file keys (key_N
# today, cfg_N once config keys get their own namespace) and keys minted by
# gateways before random ids.
COUNTER_KEY_ID = re.compile(r"(?:key|cfg)_[0-9]{1,12}")

# A batch record with this kind is an outcome event (outcome-event-v1), not a
# request log entry. It names its org at the top level.
OUTCOME_EVENT_KIND = "outcome"
# outcome-event-v1's outcome and source values.
_EVENT_OUTCOMES = frozenset({"ok", "bad", "empty", "verify_failed", "retried"})
_EVENT_SOURCES = frozenset(
    {AgentccRequestOutcome.Source.FEEDBACK, AgentccRequestOutcome.Source.PREV_OUTCOME}
)

# Top-level keys only a log entry v2 carries.
_V2_KEYS = frozenset(
    {
        "generation_id",
        "attempts",
        "attempt_count",
        "cached_tokens",
        "cache_write_tokens",
        "reasoning_tokens",
        "billing_mode",
        "credential_type",
        "cost_upstream",
        "cost_markup",
        "cost_markup_bps",
        "cost_source",
        "usage_estimated",
        "cost_landed",
        "served_upstream_provider",
        "upstream_key_id",
        "content_mode",
        "agent",
        "routing",
        "app",
        "tags",
        "end_user",
        "guardrail",
        "evidence",
        "eval_export",
    }
)
# Column: key in the entry's agent{} and routing{} objects.
_AGENT_COLUMNS = {
    "agent_framework": "framework",
    "agent_id": "agent_id",
    "agent_version": "agent_version",
    "agent_run_id": "run_id",
    "agent_parent_run_id": "parent_run_id",
    "agent_root_run_id": "root_run_id",
    "agent_task_id": "task_id",
    "agent_workflow": "workflow",
    "agent_step": "step",
    "agent_step_source": "step_source",
    "agent_env": "env",
    "agent_identity_source": "identity_source",
    "budget_scope": "budget_scope",
}
_ROUTING_COLUMNS = {
    "policy_version": "policy_version",
    "policy_variant": "policy_variant",
    "catalog_snapshot_id": "catalog_snapshot_id",
}
# The values of a log entry's error_source and, for request entries,
# error_category (the gateway's plugins/logging/record.go). Only MCP tool-call
# ingestion stores the "denied" category.
_ERROR_SOURCES = frozenset({"gateway", "provider", "client"})
_REQUEST_ERROR_CATEGORIES = frozenset({"budget", "rate_limit", "provider"})
# The most attempts a request makes; a longer attempts[] is cut to this.
MAX_ATTEMPTS = 16
_ATTEMPT_TEXT_FIELDS = (
    "kind",
    "reason",
    "provider",
    "model",
    "endpoint_id",
    "upstream_provider",
    "served_upstream_provider",
    "upstream_key_id",
    "credential_type",
    "outcome",
    "error_class",
    "error_origin",
    "error_message",
    "cost_source",
)
_ATTEMPT_INT_FIELDS = (
    "status_code",
    "latency_ms",
    "ttfb_ms",
    "prompt_tokens",
    "completion_tokens",
    "cached_tokens",
    "cache_write_tokens",
    "reasoning_tokens",
    "upstream_cost_micros",
    "billed_cost_micros",
    "landed_cost_micros",
    "upstream_fee_bps",
    "processing_fee_bps",
)


def _sanitize_entry_metadata(metadata):
    """Return a copy of entry metadata with reserved control keys stripped."""
    if not isinstance(metadata, dict):
        return {}
    return {
        k: v
        for k, v in metadata.items()
        if str(k).strip().lower() not in RESERVED_LOG_METADATA_KEYS
    }


def _monitor_only(entry):
    """True when every guardrail result is a Monitor-mode key-policy match.

    The gateway flags a request guardrail_triggered when a Monitor (log only)
    key policy matched, so the request log shows it. Nothing was blocked,
    redacted or warned: such a request must not raise guardrail.triggered.
    """
    results = entry.get("guardrail_results")
    if not isinstance(results, list) or not results:
        return False
    return all(
        isinstance(result, dict) and result.get("mode") == "monitor"
        for result in results
    )


def _guardrail_enforced(entry):
    """A guardrail acted on the request (not only a Monitor-mode match)."""
    return bool(entry.get("guardrail_triggered", False)) and not _monitor_only(entry)


def _event_types(entry):
    """The events a log entry raises, for webhooks and email alerts alike."""
    events = ["request.completed"]
    if bool(entry.get("is_error", False)) or int(entry.get("status_code", 0)) >= 400:
        events.append("error.occurred")
    if _guardrail_enforced(entry):
        events.append("guardrail.triggered")
    if entry.get("error_code") in BUDGET_ERROR_CODES:
        events.append("budget.exceeded")
    if _budget_warnings(entry):
        events.append("budget.warning")
    return events


def _metadata_text(metadata, name):
    value = metadata.get(name)
    if value is None or isinstance(value, bool | dict | list):
        return None
    return str(value) or None


def _entry_time(entry):
    """The entry's own time in UTC (its timestamp, else its start, else now)."""
    return _entry_priced_at(entry) or timezone.now().astimezone(UTC)


def _utc_text(dt):
    return dt.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _budget_refusal(entry):
    """The refusal's level and period, or None when absent or malformed.

    Returns {level, period, period_start (datetime, UTC)}.
    """
    metadata = entry.get("metadata")
    metadata = metadata if isinstance(metadata, dict) else {}
    level = _metadata_text(metadata, "budget_exceeded_level")
    start = _parse_datetime(_metadata_text(metadata, "budget_period_start"))
    if not level or len(level) > MAX_BUDGET_LEVEL_LEN:
        return None
    if not isinstance(start, datetime):
        return None
    if level != "org" and not (
        level.startswith(_BUDGET_LEVEL_PREFIXES) and level.split(":", 1)[1]
    ):
        return None
    start = (start if start.tzinfo else start.replace(tzinfo=UTC)).astimezone(UTC)
    if start > _entry_time(entry) + _BUDGET_PERIOD_SKEW:
        return None
    period = _metadata_text(metadata, "budget_period")
    return {
        "level": level,
        "period": period if period in _BUDGET_PERIODS else None,
        "period_start": start,
    }


def _budget_dedupe_key(entry):
    """What a budget.exceeded is sent once per, within a webhook.

    The refused level and its period start when the refusal carries them,
    else the error code and the entry's UTC day.
    """
    refusal = _budget_refusal(entry)
    if refusal is not None:
        return "|".join(("level", refusal["level"], _utc_text(refusal["period_start"])))
    return "|".join(
        (
            "code",
            str(entry.get("error_code") or ""),
            _entry_time(entry).date().isoformat(),
        )
    )


def _budget_period_expiry(period, start):
    """When a budget period starting at ``start`` (UTC) ends (None: never)."""
    if period == "total":
        return None
    if period == "daily":
        return start + timedelta(days=1)
    if period == "weekly":
        return start + timedelta(days=7)
    if period == "monthly":
        year, month = divmod(start.month, 12)
        year, month = start.year + year, month + 1
        return start.replace(
            year=year,
            month=month,
            day=min(start.day, calendar.monthrange(year, month)[1]),
        )
    # No period named: kept for the longest calendar period, a month.
    return start + timedelta(days=31)


def _budget_key_expiry(entry):
    """When the key's budget period is over (None: it never ends)."""
    refusal = _budget_refusal(entry)
    if refusal is None:
        day = _entry_time(entry).replace(hour=0, minute=0, second=0, microsecond=0)
        return day + timedelta(days=1)
    return _budget_period_expiry(refusal["period"], refusal["period_start"])


def _budget_warnings(entry):
    """Validated budget threshold crossings stamped by the gateway on ``entry``.

    Returns a list of dicts with ``level``, ``period``, ``period_start`` (UTC
    datetime), ``threshold`` (float in (0, 1]), ``threshold_percent`` (float),
    ``spend`` (float | None), and ``limit`` (float | None). Malformed items are
    ignored so untrusted or partial metadata never breaks ingestion.
    """
    metadata = entry.get("metadata")
    if not isinstance(metadata, dict):
        return []
    raw = metadata.get("budget_warnings")
    if not raw:
        return []
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except (ValueError, TypeError):
            return []
    if not isinstance(raw, list):
        return []

    entry_time = _entry_time(entry)
    out = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        level = _metadata_text(item, "level")
        if not level or len(level) > MAX_BUDGET_LEVEL_LEN:
            continue
        if level != "org" and not (
            level.startswith(_BUDGET_LEVEL_PREFIXES) and level.split(":", 1)[1]
        ):
            continue
        start = _parse_datetime(_metadata_text(item, "period_start"))
        if not isinstance(start, datetime):
            continue
        start = (start if start.tzinfo else start.replace(tzinfo=UTC)).astimezone(UTC)
        if start > entry_time + _BUDGET_PERIOD_SKEW:
            continue
        raw_threshold = item.get("threshold")
        if isinstance(raw_threshold, bool) or raw_threshold is None:
            continue
        try:
            threshold = float(raw_threshold)
        except (TypeError, ValueError):
            continue
        if not (0 < threshold <= 1):
            continue
        period = _metadata_text(item, "period")
        period = period if period in _BUDGET_PERIODS else None
        spend = _optional_non_negative_float(item.get("spend"))
        limit = _optional_non_negative_float(item.get("limit"))
        out.append(
            {
                "level": level,
                "period": period,
                "period_start": start,
                "threshold": threshold,
                "threshold_percent": round(threshold * 100, 2),
                "spend": spend,
                "limit": limit,
            }
        )
    return out


def _optional_non_negative_float(value):
    if value is None or isinstance(value, bool):
        return None
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return None
    return parsed if parsed >= 0 else None


def _budget_warning_dedupe_key(warning):
    """What a budget.warning is sent once per, within a subscriber."""
    threshold_tag = f"{warning['threshold']:.6f}".rstrip("0").rstrip(".")
    return "|".join(
        (
            "warn",
            warning["level"],
            _utc_text(warning["period_start"]),
            threshold_tag,
        )
    )


def _budget_warning_key_expiry(warning):
    return _budget_period_expiry(warning["period"], warning["period_start"])


def _budget_warning_message(warning):
    pct = f"{warning['threshold_percent']:g}%"
    level = warning["level"]
    period = f" {warning['period']}" if warning.get("period") else ""
    if warning.get("spend") is not None and warning.get("limit") is not None:
        return (
            f"{level} budget reached {pct} "
            f"(${warning['spend']:.2f} of ${warning['limit']:.2f}{period} limit)"
        )
    return f"{level} budget reached {pct} of{period} limit"


def _budget_warning_fields(warning):
    fields = {
        "budget_level": warning["level"],
        "budget_period": warning["period"],
        "budget_period_start": _utc_text(warning["period_start"]),
        "threshold": warning["threshold"],
        "threshold_percent": warning["threshold_percent"],
        "warning_message": _budget_warning_message(warning),
    }
    if warning.get("spend") is not None:
        fields["spend"] = warning["spend"]
    if warning.get("limit") is not None:
        fields["limit"] = warning["limit"]
    return {k: v for k, v in fields.items() if v is not None}


def _claim_webhook_budget_keys(candidates):
    """The ids (``id()``) of the budget events to write.

    ``candidates``: (webhook, dedupe_key, expires, event) for each budget
    exceeded/warning event a webhook's filters route to it, in batch order.
    Each webhook receives one budget.exceeded per budget level and period, and
    one budget.warning per budget level, period, and threshold; the keys it
    already received are kept on its row (budget_event_keys) until their period
    is over, so a burst of requests, in one batch or across batches, sends one
    event, not one per request. Runs inside the caller's transaction: the
    webhook rows stay locked until the events are written, so concurrent
    ingests of one org never both claim a key.

    The lock is FOR NO KEY UPDATE. Every event insert checks its foreign key
    with FOR KEY SHARE on the webhook row, in its batch's own order; a plain
    FOR UPDATE conflicts with that, so it would block, and deadlock with, the
    batches that claim nothing and take no lock here.
    """
    from agentcc.models.webhook import AgentccWebhook
    from agentcc.services.alert_dispatcher import claim_budget_key

    by_webhook: dict = {}
    for candidate in candidates:
        if len(candidate) == 3:
            webhook, entry, event = candidate
            dedupe_key = _budget_dedupe_key(entry)
            expires = _budget_key_expiry(entry)
        else:
            webhook, dedupe_key, expires, event = candidate
        by_webhook.setdefault(webhook.id, []).append((dedupe_key, expires, event))

    now = timezone.now()
    claimed: set[int] = set()
    locked = (
        AgentccWebhook.no_workspace_objects.select_for_update(no_key=True)
        .filter(id__in=list(by_webhook))
        .order_by("id")
    )
    for webhook in locked:
        budget_keys = webhook.budget_event_keys
        changed = False
        for dedupe_key, expires, event in by_webhook[webhook.id]:
            budget_keys, new = claim_budget_key(
                budget_keys,
                dedupe_key,
                expires,
                now,
            )
            if new:
                claimed.add(id(event))
                changed = True
        if changed:
            AgentccWebhook.no_workspace_objects.filter(id=webhook.id).update(
                budget_event_keys=budget_keys
            )
    return claimed


class _EntryKeys:
    """The gateway key of each entry of one ingested batch, as (id, name).

    The id is the gateway key id (the log's ``auth_key_id``), the identity the
    gateway itself has when it evaluates an alert rule, so a filter's key
    means the same in both runtimes. The names are read in one query, on
    first use, and shared by the batch's webhooks and email alerts. A key the
    platform does not know (a config-file key) has only its id.
    """

    def __init__(self, org, logs):
        self._org = org
        self._logs = logs
        self._names = None

    def _read(self):
        key_ids = {
            key_id
            for entry in self._logs
            if isinstance(entry, dict) and (key_id := _entry_key_id(entry))
        }
        if not key_ids:
            return {}
        return dict(
            AgentccAPIKey.no_workspace_objects.filter(
                organization=self._org, gateway_key_id__in=key_ids
            ).values_list("gateway_key_id", "name")
        )

    def of(self, entry):
        if self._names is None:
            self._names = self._read()
        key_id = _entry_key_id(entry) or ""
        return key_id, self._names.get(key_id, "")


def _event_cost(entry):
    """The cost a webhook reports: the one of the stored request log, or None
    when nothing priced the request, so that a receiver cannot read it as free."""
    if entry.get("cache_hit"):
        return 0.0
    metadata = entry.get("metadata")
    source = entry.get("cost_source") or (
        metadata.get("cost_source") if isinstance(metadata, dict) else None
    )
    cost = _compute_cost(entry)
    return None if is_unpriced(source, cost) else float(cost)


def _dispatch_webhook_events(org, logs, keys=None):
    from agentcc.models.webhook import AgentccWebhook, AgentccWebhookEvent
    from agentcc.services.notification_filters import matches, route_fields

    webhooks = list(
        AgentccWebhook.no_workspace_objects.filter(
            organization=org,
            is_active=True,
            deleted=False,
        )
    )
    if not webhooks:
        return

    webhooks_by_event: dict = {}
    for webhook in webhooks:
        for event_type in webhook.events or []:
            webhooks_by_event.setdefault(event_type, []).append(webhook)

    if not webhooks_by_event:
        return

    keys = keys or _EntryKeys(org, logs)
    events_to_create = []
    # (webhook, entry, event) for each budget.exceeded built below; only the
    # ones whose budget key is new to their webhook are written.
    budget_candidates = []
    for entry in logs:
        if not isinstance(entry, dict):
            continue

        is_error = _entry_is_error(entry)
        key = keys.of(entry)

        base_payload = {
            "request_id": entry.get("request_id", ""),
            "model": entry.get("model", ""),
            "resolved_model": entry.get("resolved_model", ""),
            "provider": entry.get("provider", ""),
            "latency_ms": int(entry.get("latency_ms", 0)),
            "input_tokens": int(
                entry.get("prompt_tokens") or entry.get("input_tokens") or 0
            ),
            "output_tokens": int(
                entry.get("completion_tokens") or entry.get("output_tokens") or 0
            ),
            "total_tokens": int(entry.get("total_tokens", 0)),
            "status_code": int(entry.get("status_code", 0)),
            "is_error": is_error,
            "error_message": entry.get("error_message", ""),
            "cache_hit": bool(entry.get("cache_hit", False)),
            # The stored request log, its API and filter, CSV export, analytics
            # and the Datadog export all read the gateway's flag, which is set
            # for Monitor matches too; the payload reports the same value and
            # says separately whether the match was Monitor-only.
            "guardrail_triggered": bool(entry.get("guardrail_triggered", False)),
            "guardrail_monitored": _monitor_only(entry),
            "cost": _event_cost(entry),
        }

        for event_type in _event_types(entry):
            for webhook in webhooks_by_event.get(event_type, []):
                # A webhook hears only the keys, metadata and
                # status classes its filters name, and its payload says whose
                # request it was.
                if not matches(webhook.filters, entry, event_type, key):
                    continue
                if event_type == "budget.warning":
                    for warning in _budget_warnings(entry):
                        event = AgentccWebhookEvent(
                            organization=org,
                            webhook=webhook,
                            event_type=event_type,
                            payload={
                                **base_payload,
                                **route_fields(entry, webhook.filters, *key),
                                **_budget_warning_fields(warning),
                                "event": event_type,
                            },
                            status=AgentccWebhookEvent.PENDING,
                        )
                        events_to_create.append(event)
                        budget_candidates.append(
                            (
                                webhook,
                                _budget_warning_dedupe_key(warning),
                                _budget_warning_key_expiry(warning),
                                event,
                            )
                        )
                    continue
                events_to_create.append(
                    AgentccWebhookEvent(
                        organization=org,
                        webhook=webhook,
                        event_type=event_type,
                        payload={
                            **base_payload,
                            **route_fields(entry, webhook.filters, *key),
                            "event": event_type,
                        },
                        status=AgentccWebhookEvent.PENDING,
                    )
                )
                if event_type == "budget.exceeded":
                    budget_candidates.append(
                        (
                            webhook,
                            _budget_dedupe_key(entry),
                            _budget_key_expiry(entry),
                            events_to_create[-1],
                        )
                    )

    # A webhook's budget keys are claimed and its events written in one
    # transaction, so a failed write never spends a key without an event.
    # Delivery runs outside it, never under the webhook row locks.
    if events_to_create:
        with transaction.atomic():
            if budget_candidates:
                claimed = _claim_webhook_budget_keys(budget_candidates)
                events_to_create = [
                    event
                    for event in events_to_create
                    if event.event_type not in ("budget.exceeded", "budget.warning")
                    or id(event) in claimed
                ]
            if events_to_create:
                AgentccWebhookEvent.no_workspace_objects.bulk_create(
                    events_to_create, ignore_conflicts=True
                )

    if events_to_create:
        logger.info(
            "webhook_events_enqueued",
            org_id=str(org.id),
            count=len(events_to_create),
        )

        # Outbound webhook delivery runs on the background schedule rather than
        # inline during request-log ingestion, so slow or failing receivers
        # never stall log ingestion. Enforce the per-webhook pending cap here.
        from agentcc.services.webhook_hygiene import enforce_pending_cap

        try:
            enforce_pending_cap({event.webhook_id for event in events_to_create})
        except Exception:
            logger.exception("webhook_pending_cap_failed", org_id=str(org.id))


def _send_email_alerts(org, logs, keys=None):
    """Record the events that the entries raise on each active alert of the org whose
    filters let them through (alert_dispatcher).

    The dispatcher sends them off the request path, at most once per cooldown. What
    comes during the cooldown waits for the next email. The events that need a
    threshold (error.rate_spike, latency.spike, cost.threshold) are not raised by an
    entry: the every-minute evaluator records them.
    """
    from agentcc.models import AgentccEmailAlert
    from agentcc.services.alert_dispatcher import (
        REQUEST_EVENTS,
        record_request_events,
    )
    from agentcc.services.notification_filters import matches

    alerts = list(
        AgentccEmailAlert.no_workspace_objects.filter(
            organization=org, is_active=True, deleted=False
        )
    )
    keys = keys or _EntryKeys(org, logs)
    events_by_alert = {}
    for alert in alerts:
        wanted = set(alert.events or []).intersection(REQUEST_EVENTS)
        if not wanted:
            continue
        # An alert emails only about the keys, metadata and status
        # classes its filters name.
        events = []
        for entry in logs:
            if not isinstance(entry, dict):
                continue
            key = keys.of(entry)
            for event_type in _event_types(entry):
                if event_type not in wanted or not matches(
                    alert.filters, entry, event_type, key
                ):
                    continue
                if event_type == "budget.warning":
                    for warning in _budget_warnings(entry):
                        events.append(
                            _alert_event(
                                event_type,
                                entry,
                                alert.filters,
                                key,
                                budget_warning=warning,
                            )
                        )
                else:
                    events.append(_alert_event(event_type, entry, alert.filters, key))
        if events:
            events_by_alert[alert.id] = events
    if events_by_alert:
        record_request_events(org, events_by_alert)


def _alert_event(event_type, entry, filters, key, *, budget_warning=None):
    """One event as alert_dispatcher records it: what the email says about it."""
    from agentcc.services.notification_filters import route_fields

    routed = route_fields(entry, filters, *key)
    context = {
        field: entry.get(field)
        for field in (
            "request_id",
            "model",
            "provider",
            "status_code",
            "error_code",
            "error_message",
        )
    } | {
        # Whose request it was, where known.
        field: routed[field]
        for field in (
            "api_key_id",
            "api_key_name",
            "application",
            "service",
            "status_class",
        )
    }
    if budget_warning is not None:
        context |= _budget_warning_fields(budget_warning)
    event = {
        "event": event_type,
        "at": _entry_time(entry).isoformat(),
        "context": {field: value for field, value in context.items() if value},
    }
    if event_type == "budget.exceeded":
        event["budget_key"] = _budget_dedupe_key(entry)
        event["budget_key_expires"] = _budget_key_expiry(entry)
    elif event_type == "budget.warning" and budget_warning is not None:
        event["budget_key"] = _budget_warning_dedupe_key(budget_warning)
        event["budget_key_expires"] = _budget_warning_key_expiry(budget_warning)
    return event


MAX_BODY_SIZE = 65536  # 64KB
MAX_SESSION_ID_LEN = 255  # matches VARCHAR(255) DB column


def _parse_datetime(value):
    if not value:
        return None
    if isinstance(value, datetime):
        return value
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except (ValueError, AttributeError):
        return None


def _entry_priced_at(entry):
    """The entry's own UTC timestamp (else its start), the instant its catalogue
    price is read at.

    The gateway writes UTC, so a timestamp without an offset is read as UTC.
    None (price at the clock) when the entry has neither as a usable time.
    """
    for value in (entry.get("timestamp"), entry.get("started_at")):
        parsed = _parse_datetime(value) if value else None
        if not isinstance(parsed, datetime):
            continue
        if parsed.tzinfo is None or parsed.utcoffset() is None:
            return parsed.replace(tzinfo=UTC)
        return parsed.astimezone(UTC)
    return None


def _truncate_json(value, max_size=MAX_BODY_SIZE):
    if value is None:
        return None
    serialized = json.dumps(value)
    if len(serialized) <= max_size:
        return value
    return {"_truncated": True, "_original_size": len(serialized)}


def _sanitize_session_id(sid):
    """Return the session ID unchanged, or empty string if it exceeds the DB column length."""
    if not sid:
        return ""
    if len(sid) > MAX_SESSION_ID_LEN:
        logger.warning(
            "session_id_too_long_in_request_log",
            session_id_len=len(sid),
            max_len=MAX_SESSION_ID_LEN,
        )
        return ""
    return sid


def _sanitize_headers(headers):
    if not headers or not isinstance(headers, dict):
        return headers
    sensitive_keys = {"authorization", "x-api-key", "api-key", "x-auth-token"}
    return {k: "***" if k.lower() in sensitive_keys else v for k, v in headers.items()}


def _warn_unpriced_models(org, models: set[str]) -> None:
    """Name the models of a batch that have no known price, in one warning.

    A warning for each request made a batch wait for the log handler's lock.
    """
    if models:
        logger.warning(
            "gateway_unknown_model_pricing",
            org_id=str(org.id),
            model_count=len(models),
            models=sorted(models)[:MAX_UNPRICED_MODELS_LOGGED],
        )


def _compute_cost(entry, unpriced_models: set[str] | None = None):
    """Return the cost of one request, 0 when nothing prices it.

    A model without a known price is added to ``unpriced_models``. A request
    that waits for its cost is not priced here.
    """
    if waits_for_cost(entry):
        return 0
    gateway_cost = entry.get("cost", 0)
    metadata = entry.get("metadata") or {}
    if not isinstance(metadata, dict):
        metadata = {}

    # Gateway cache hits made no upstream call, so incurred cost is always 0
    # and must never be re-priced from the cached response's token usage.
    if (
        bool(entry.get("cache_hit", False))
        or metadata.get("cost_source") == "cache_hit"
    ):
        return 0

    # The gateway recorded an authoritative cost from org custom pricing or the
    # provider's own response. That is the cost even when it is 0 (custom zero
    # rates and free tiers exist), so it is never re-priced from the catalogue.
    if (
        metadata.get("cost_source") in {"org_custom", "provider_reported"}
        and isinstance(gateway_cost, (int, float))
        and not isinstance(gateway_cost, bool)
        and math.isfinite(gateway_cost)
        and gateway_cost >= 0
    ):
        return gateway_cost

    try:
        parsed_cost = Decimal(str(gateway_cost))
        if parsed_cost.is_finite() and parsed_cost > 0:
            return gateway_cost
    except (InvalidOperation, TypeError):
        pass

    try:
        prompt_tokens = int(
            entry.get("prompt_tokens") or entry.get("input_tokens") or 0
        )
    except (TypeError, ValueError):
        prompt_tokens = 0

    try:
        completion_tokens = int(
            entry.get("completion_tokens") or entry.get("output_tokens") or 0
        )
    except (TypeError, ValueError):
        completion_tokens = 0

    from agentic_eval.core_evals.fi_utils.token_count_helper import (
        calculate_total_cost,
        cost_is_unknown,
        optional_audio_seconds,
        optional_usage_count,
    )
    from agentic_eval.core_evals.run_prompt.model_pricing import get_model_info

    priced_at = _entry_priced_at(entry)
    input_characters = optional_usage_count(metadata.get("input_characters"))
    output_characters = optional_usage_count(metadata.get("output_characters"))
    audio_seconds = optional_audio_seconds(metadata.get("audio_seconds"))
    images_generated = optional_usage_count(metadata.get("images_generated"))
    num_images = optional_usage_count(metadata.get("num_images"))
    quality = metadata.get("quality") or "standard"

    for model in [entry.get("resolved_model"), entry.get("model")]:
        if not model:
            continue

        model_info = get_model_info(model)
        is_image_model = bool(
            model_info and model_info.get("mode") == "image_generation"
        )

        if not any(
            (
                prompt_tokens,
                completion_tokens,
                input_characters,
                output_characters,
                audio_seconds,
                images_generated,
                num_images,
                is_image_model,
            )
        ):
            continue

        token_usage: dict[str, int | float | str] = {
            "prompt_tokens": prompt_tokens,
            "completion_tokens": completion_tokens,
        }
        # Only include optional unit fields when reported so token-only requests
        # do not fabricate character or audio usage for fallback selection.
        if input_characters is not None:
            token_usage["input_characters"] = input_characters
        if output_characters is not None:
            token_usage["output_characters"] = output_characters
        if audio_seconds is not None:
            token_usage["audio_seconds"] = audio_seconds
        if num_images is not None:
            token_usage["num_images"] = num_images

        if "images_generated" in metadata or is_image_model:
            token_usage["images_generated"] = (
                images_generated
                if images_generated is not None
                else (
                    0
                    if "images_generated" in metadata
                    and metadata.get("images_generated") is not None
                    else 1
                )
            )
            token_usage["quality"] = quality

        try:
            result = (
                calculate_total_cost(
                    model, token_usage, at=priced_at, warn_missing=False
                )
                or {}
            )
            # Do not store generic default fallback estimates (such as the
            # $15/1M character TTS default) as a known request cost; leave
            # unpriced requests at 0 so they stay marked unpriced.
            is_default = result.get("pricing_source") == "default"
            if is_default or cost_is_unknown(result):
                if unpriced_models is not None:
                    unpriced_models.add(str(model))
                continue
            total = result.get("total_cost")
            if total:
                return total
        except Exception:
            pass

    return 0


def ingest_request_logs(logs):
    if not logs:
        return 0

    from agentcc.services.gateway_extensions import claim_logs

    tool_calls = []
    mcp_usage_events = []
    outcome_events = []
    request_logs = []
    for entry in logs:
        if isinstance(entry, dict) and entry.get("kind") == "tool_call":
            tool_calls.append(entry)
        elif isinstance(entry, dict) and entry.get("kind") == OUTCOME_EVENT_KIND:
            # An outcome event is not a request: it is stored on its own and
            # never metered, alerted on or counted as a request log.
            outcome_events.append(entry)
        elif isinstance(entry, dict) and entry.get("kind") == "mcp_call":
            mcp_usage_events.append(entry)
        else:
            request_logs.append(entry)

    # Request entries another app owns (for example metered hosted authoring) leave the
    # batch here; tool-call and MCP usage entries keep their own ingestion paths.
    def _record_failure(current: Exception | None, exc: Exception) -> Exception:
        if current is None or (
            isinstance(current, ValueError) and not isinstance(exc, ValueError)
        ):
            return exc
        return current

    request_logs, claimed_count = claim_logs(request_logs)
    ingested = claimed_count
    failure: Exception | None = None
    if request_logs:
        # Process request logs first so a failure on the tool-call path cannot
        # drop request logs delivered in the same mixed webhook batch.
        # One gateway batch holds the requests of every org the gateway served,
        # so each entry is stored, metered and alerted on under its own org.
        batches, unresolved, quarantined, key_only = _group_by_org(request_logs)
        if unresolved:
            logger.warning("log_ingestion_skipped_no_org", log_count=unresolved)
        if quarantined:
            logger.warning("log_ingestion_quarantined", log_count=quarantined)
        if key_only:
            logger.warning("log_ingestion_key_only_batch", log_count=key_only)
        # One org's failure must not abandon other orgs, tool calls, or MCP usage
        # in the same batch. Re-raised at the end; 5xx triggers a resend (saved
        # rows are skipped), whereas ValueError maps to 400 in the webhook view.
        for org, entries in batches:
            try:
                ingested += _ingest_org_logs(org, entries)
            except Exception as exc:  # noqa: BLE001 - re-raised after the rest of the batch
                logger.exception("org_log_ingestion_failed", org_id=str(org.id))
                failure = _record_failure(failure, exc)

    if tool_calls:
        from agentcc.services.mcp_tool_call_ingestion import ingest as ingest_tool_calls

        try:
            ingested += ingest_tool_calls(tool_calls)
        except Exception as exc:  # noqa: BLE001 - re-raised after the rest of the batch
            logger.exception("tool_call_ingestion_failed", event_count=len(tool_calls))
            failure = _record_failure(failure, exc)

    if mcp_usage_events:
        from agentcc.services.mcp_usage_ingestion import ingest_mcp_call_usage

        try:
            ingested += ingest_mcp_call_usage(mcp_usage_events)
        except Exception as exc:  # noqa: BLE001 - re-raised after the rest of the batch
            logger.exception(
                "mcp_usage_ingestion_failed", event_count=len(mcp_usage_events)
            )
            failure = _record_failure(failure, exc)

    if outcome_events:
        try:
            _ingest_outcome_events(outcome_events)
        except Exception:  # noqa: BLE001 - an outcome failure must not fail the request logs
            logger.exception(
                "outcome_event_ingestion_failed", event_count=len(outcome_events)
            )

    if failure is not None:
        raise failure

    return ingested


# What the gateway leaves out of a batch it delivers later from its spool. A row
# refused for one of these would be stored, and metered, a second time from there.
_UNSPOOLED_FIELDS = ("request_body", "response_body", "request_headers")


def _save_request_logs(
    org, objects: list[AgentccRequestLog]
) -> tuple[set[uuid.UUID], set[uuid.UUID]]:
    """Save a batch of request logs; a row the database refuses drops alone.

    The batch is saved in one insert. If the database refuses a value in it
    (a field longer than its column, a number out of range, an unsupported
    character in JSON), the rows are saved one at a time instead. A refused row
    is saved without its bodies and request headers, and left out only when it
    is refused again. The log names the database error by its class and SQLSTATE
    code, never the values. Returns the ids of the rows left out, and of those
    that lost their content. Callers read back which rows were saved.
    """
    try:
        with transaction.atomic():
            AgentccRequestLog.no_workspace_objects.bulk_create(
                objects, ignore_conflicts=True
            )
        return set(), set()
    except DataError as exc:
        logger.warning(
            "request_log_batch_refused_saving_rows_one_by_one",
            org_id=str(org.id),
            rows=len(objects),
            **_database_error_fields(exc),
        )

    left_out: set[uuid.UUID] = set()
    without_content: set[uuid.UUID] = set()
    for obj in objects:
        refusal = _refusal_of_row(obj)
        if refusal and any(
            getattr(obj, field) is not None for field in _UNSPOOLED_FIELDS
        ):
            logger.warning(
                "request_log_row_refused_saving_without_content",
                org_id=str(org.id),
                **_database_error_fields(refusal),
            )
            for field in _UNSPOOLED_FIELDS:
                setattr(obj, field, None)
            refusal = _refusal_of_row(obj)
            if not refusal:
                without_content.add(obj.id)
        if refusal:
            logger.warning(
                "request_log_row_refused",
                org_id=str(org.id),
                **_database_error_fields(refusal),
            )
            left_out.add(obj.id)
    return left_out, without_content


def _refusal_of_row(obj: AgentccRequestLog) -> DataError | None:
    """Save one row; the error when the database refuses a value in it."""
    try:
        with transaction.atomic():
            AgentccRequestLog.no_workspace_objects.bulk_create(
                [obj], ignore_conflicts=True
            )
    except DataError as exc:
        return exc
    return None


def _database_error_fields(exc: Exception) -> dict[str, str | None]:
    """The driver's error class and SQLSTATE code (for example
    StringDataRightTruncation and 22001). The error text is left out: for some
    types Postgres quotes the refused value in it."""
    cause = exc.__cause__ or exc
    return {
        "error_class": type(cause).__name__,
        "sqlstate": getattr(cause, "sqlstate", None),
    }


STORED_LOG_MODES = frozenset({"raw_050", "observe_100"})
_VALID_LOG_STORAGE_MODES = frozenset({"off"}) | STORED_LOG_MODES
_ENTITLEMENT_LOG_STORAGE_FEATURES = (
    "gateway_log_storage_mode",
    "gateway_logs_storage_mode",
    "gateway_log_storage_enabled",
)


def _normalize_storage_mode(mode: Any) -> str:
    normalized = str(mode or "").strip().lower()
    if normalized == "zdr":
        return "off"
    if normalized in _VALID_LOG_STORAGE_MODES:
        return normalized
    return "off"


def stored_logs_before_the_price(org_id: Any) -> bool:
    """Return True when ``org_id`` stored gateway logs before storage pricing
    and has not moved to a plan that bills storage."""
    if not org_id:
        return False
    from tfc.ee_gating import org_stores_logs_as_before

    return org_stores_logs_as_before(str(org_id))


def _default_log_storage_mode_with_origin(org_id: Any = None) -> tuple[str, bool]:
    """Resolve ``(mode, stored_without_choice)`` when no explicit mode is saved.

    On Future AGI Cloud, stored gateway logs are billed per GB, so an
    organization stores nothing until it turns storage on (``"off"``), unless
    it is a verified pre-storage-pricing organization (``"raw_050"``,
    ``stored_without_choice=True``). A self-hosted install never bills storage
    and keeps storing logs. Any error while detecting the deployment or legacy
    status fails closed to ``("off", False)``.
    """
    try:
        from ee.usage.deployment import DeploymentMode
    except ImportError:
        return "raw_050", False
    try:
        if not DeploymentMode.is_cloud():
            return "raw_050", False
        if stored_logs_before_the_price(org_id):
            return "raw_050", True
        return "off", False
    except Exception:  # noqa: BLE001 - fail closed on deployment or legacy status lookup error
        logger.warning("gateway_log_storage_default_detection_failed", exc_info=True)
        return "off", False


def _default_log_storage_mode(org_id: Any = None) -> str:
    """Return the default Gateway Log Storage mode for an org with no choice."""
    return _default_log_storage_mode_with_origin(org_id)[0]


def _resolve_gateway_log_storage(org) -> tuple[str, bool]:
    """Resolve ``(storage_mode, stored_without_choice)`` in one lookup pass.

    Resolution order:
    1. ``OrganizationRetentionPolicy`` (when the retention model is installed).
    2. ``PlanEntitlement`` per-org override on the dev line
       (``gateway_log_storage_mode``: 0 = off, 1 = raw_050, 2 = observe_100;
       or boolean ``gateway_log_storage_enabled``).
    3. Active ``AgentccOrgConfig.privacy['gateway_log_storage_mode']``.
    4. No explicit choice: ``_default_log_storage_mode_with_origin(org.id)``.
    5. Fails closed to ``("off", False)`` on any unexpected lookup error so a
       DB fault never persists ZDR payloads or waives billing.
    """
    if org is None:
        return "off", False
    try:
        retention_policy_cls: Any = None
        try:
            from ee.usage.models.retention_policy import OrganizationRetentionPolicy

            retention_policy_cls = OrganizationRetentionPolicy
        except ImportError:
            retention_policy_cls = None

        if retention_policy_cls is not None:
            mode = (
                retention_policy_cls.objects.filter(
                    organization=org,
                    data_type="gateway_logs",
                    deleted=False,
                )
                .values_list("gateway_log_storage_mode", flat=True)
                .first()
            )
            if mode is not None:
                return _normalize_storage_mode(mode), False

        entitlement_model: Any = None
        try:
            from ee.usage.models.usage import PlanEntitlement

            entitlement_model = PlanEntitlement
        except ImportError:
            entitlement_model = None

        if entitlement_model is not None:
            ent = (
                entitlement_model.objects.filter(
                    organization=org,
                    feature="gateway_log_storage_mode",
                    deleted=False,
                )
                .only("value_int", "value_bool")
                .first()
            )
            if ent is None:
                ent = (
                    entitlement_model.objects.filter(
                        organization=org,
                        feature__in=_ENTITLEMENT_LOG_STORAGE_FEATURES,
                        deleted=False,
                    )
                    .only("value_int", "value_bool")
                    .first()
                )
            if ent is not None:
                if ent.value_bool is False or ent.value_int == 0:
                    return "off", False
                if ent.value_int == 2:
                    return "observe_100", False
                if ent.value_int == 1 or (
                    ent.value_int is None and ent.value_bool is True
                ):
                    return "raw_050", False
                return "off", False

        from agentcc.models.org_config import AgentccOrgConfig

        active_privacy = (
            AgentccOrgConfig.no_workspace_objects.filter(
                organization=org,
                is_active=True,
                deleted=False,
            )
            .values_list("privacy", flat=True)
            .first()
        )
        if isinstance(active_privacy, dict):
            raw_mode = active_privacy.get(
                "gateway_log_storage_mode"
            ) or active_privacy.get("gatewayLogStorageMode")
            if raw_mode is not None:
                return _normalize_storage_mode(raw_mode), False

        return _default_log_storage_mode_with_origin(org.id)
    except Exception:  # noqa: BLE001 - fail closed to off so ZDR is never bypassed on lookup fault
        logger.exception(
            "gateway_log_storage_mode_lookup_failed",
            org_id=str(getattr(org, "id", "")),
        )
        return "off", False


def _gateway_log_storage_mode(org) -> str:
    """Resolve the organization's Gateway Log Storage mode ('off', 'raw_050', 'observe_100')."""
    return _resolve_gateway_log_storage(org)[0]


def _entry_marked_zdr_off(entry) -> bool:
    """Deprecated untrusted metadata flag check — always returns False.

    Log storage suppression is controlled strictly by the organization's
    authoritative policy (``_gateway_log_storage_mode(org) == "off"``), never
    by caller-supplied request metadata.
    """
    return False


def _classify_cache_hit(entry) -> str:
    """Classify a gateway log entry's cache status.

    Returns one of: ``'hit_semantic'``, ``'hit_exact'``, ``'hit_conditional'``,
    or ``'miss'``. Reads ``metadata.cache_status`` first (matching the gateway's
    cache plugin and flusher), falling back to ``cache_type`` / ``cache_tier``.
    """
    if not isinstance(entry, dict):
        return "miss"
    raw_meta = entry.get("metadata")
    metadata: dict = raw_meta if isinstance(raw_meta, dict) else {}
    cache_status = (
        str(entry.get("cache_status") or metadata.get("cache_status") or "")
        .strip()
        .lower()
    )
    if cache_status in SEMANTIC_HITS:
        return "hit_semantic"
    if cache_status in CONDITIONAL_HITS:
        return "hit_conditional"
    if cache_status in EXACT_HITS:
        return "hit_exact"
    if cache_status == CACHE_MISS:
        return "miss"

    if not entry.get("cache_hit"):
        return "miss"
    try:
        if int(entry.get("status_code") or 0) == 304:
            return "hit_conditional"
    except (TypeError, ValueError):
        pass
    cache_kind = (
        str(
            entry.get("cache_type")
            or entry.get("cache_tier")
            or metadata.get("cache_type")
            or metadata.get("cache_tier")
            or ""
        )
        .strip()
        .lower()
    )
    if cache_kind in SEMANTIC_HITS:
        return "hit_semantic"
    if cache_kind in ("conditional", "304"):
        return "hit_conditional"
    # Conservative default: exact-match (L1) is the gateway default and costs $0.
    return "hit_exact"


def _is_semantic_cache_hit(entry) -> bool:
    """Return True only for billable semantic (L2) cache hits."""
    return _classify_cache_hit(entry) == "hit_semantic"


def _json_bytes(value: Any) -> int:
    if value is None or value == "" or value == {}:
        return 0
    return len(
        json.dumps(
            value, separators=(",", ":"), ensure_ascii=False, default=str
        ).encode("utf-8")
    )


def _stored_payload_bytes(obj: AgentccRequestLog) -> int:
    """The bytes a stored row's payload columns hold.

    Measured after truncation and header masking, as the row is saved: the
    request and response bodies, headers, metadata, guardrail results and
    error message. The fixed-size columns are not counted, and neither are the
    gateway's own facts about the request, which are kept in metadata only
    because they have no column: they never raise what a request's log costs.
    """
    return (
        _json_bytes(obj.request_body)
        + _json_bytes(obj.response_body)
        + _json_bytes(obj.request_headers)
        + _json_bytes(obj.response_headers)
        + _json_bytes(with_facts(obj.metadata or {}, {}))
        + _json_bytes(obj.guardrail_results)
        + len((obj.error_message or "").encode("utf-8"))
    )


def _non_billed_platform_key_ids(key_ids) -> set[str]:
    """Return gateway key ids whose traffic must not emit GATEWAY_REQUEST billing.

    Includes both RL session metering keys (charged on the RL episode) and
    org-bound platform gateway keys (already billed at the platform activity
    level for Run prompt, eval judges, experiments, and Playground). Their
    request logs, guardrails, and org budgets still apply normally.
    """
    ids = {key_id for key_id in key_ids if key_id}
    if not ids:
        return set()
    platform_ids = set(
        AgentccAPIKey.no_workspace_objects.filter(
            gateway_key_id__in=ids, is_platform_key=True
        ).values_list("gateway_key_id", flat=True)
    )
    return platform_ids | _rl_metering_key_ids(ids)


def _rl_metering_key_ids(key_ids) -> set[str]:
    """Return gateway key ids bound to RL sessions as platform metering keys.

    ``purpose`` is caller metadata, so it alone never exempts a key; only keys
    that a platform ``RlSession`` is explicitly bound to are excluded from
    gateway request and log-storage billing (charged on the RL episode instead).
    """
    from simulate.models import RlSession

    ids = {key_id for key_id in key_ids if key_id}
    if not ids:
        return set()
    return set(
        AgentccAPIKey.no_workspace_objects.filter(
            gateway_key_id__in=ids, metadata__purpose=RL_SESSION_METERING_PURPOSE
        )
        .filter(
            gateway_key_id__in=RlSession.no_workspace_objects.filter(
                metering_gateway_key_id__in=ids
            ).values("metering_gateway_key_id")
        )
        .values_list("gateway_key_id", flat=True)
    )


def _is_platform_funded_entry(entry: Any) -> bool:
    """True when the gateway stamped ``key_billing=platform_funded`` from a key."""
    metadata = entry.get("metadata") if isinstance(entry, dict) else None
    if not isinstance(metadata, dict):
        return False
    return metadata.get(KEY_BILLING_LOG_METADATA) == PLATFORM_FUNDED_BILLING


def emit_gateway_log_bytes(
    *,
    org_id: str,
    stored_bytes: int,
    storage_mode: str,
    rows: int,
    event_id: str | None = None,
) -> Any:
    """Unified ``gateway_logs_gb`` producer for stored gateway request log bytes."""
    if stored_bytes <= 0 or storage_mode not in STORED_LOG_MODES:
        return None
    from ee.usage.schemas.event_types import BillingEventType
    from ee.usage.schemas.events import UsageEvent
    from ee.usage.services.emitter import emit

    own_id: dict[str, Any] = {"event_id": event_id} if event_id else {}
    event = UsageEvent(
        org_id=str(org_id),
        event_type=BillingEventType.GATEWAY_LOG_BYTES,
        amount=int(stored_bytes),
        properties={
            "gateway_log_storage_mode": storage_mode,
            "rows": int(rows),
            "bytes": int(stored_bytes),
        },
        **own_id,
    )
    emit(event)
    return event


def _request_log_row(org, entry, unpriced_models: set[str]) -> AgentccRequestLog:
    """The unsaved request log row of an entry."""
    is_cache_hit = bool(entry.get("cache_hit", False))
    raw_metadata = entry.get("metadata")
    metadata = dict(raw_metadata) if isinstance(raw_metadata, dict) else {}
    if is_cache_hit and not metadata.get("cost_source"):
        metadata["cost_source"] = "cache_hit"
    # The gateway sends the refusal code top level; the daily cap
    # reader counts refusals by metadata.error_code.
    if entry.get("error_code") in BUDGET_ERROR_CODES:
        metadata["error_code"] = entry["error_code"]
    stored_metadata = with_facts(_sanitize_entry_metadata(metadata), entry_facts(entry))
    if waits_for_cost(entry):
        stored_metadata[COST_PENDING] = True

    row = AgentccRequestLog(
        organization=org,
        request_id=entry.get("request_id", ""),
        model=entry.get("model", ""),
        provider=entry.get("provider", ""),
        resolved_model=entry.get("resolved_model", ""),
        latency_ms=int(entry.get("latency_ms", 0)),
        started_at=_parse_datetime(entry.get("timestamp") or entry.get("started_at")),
        input_tokens=int(entry.get("prompt_tokens") or entry.get("input_tokens") or 0),
        output_tokens=int(
            entry.get("completion_tokens") or entry.get("output_tokens") or 0
        ),
        total_tokens=int(entry.get("total_tokens", 0)),
        cost=_compute_cost(entry, unpriced_models),
        status_code=int(entry.get("status_code", 0)),
        is_stream=bool(entry.get("is_stream", False)),
        is_error=_entry_is_error(entry),
        error_message=entry.get("error_message", ""),
        error_code=_text(entry.get("error_code")),
        error_source=_error_source(entry),
        error_category=_error_category(entry),
        cache_hit=is_cache_hit,
        fallback_used=bool(entry.get("fallback_used", False)),
        guardrail_triggered=bool(entry.get("guardrail_triggered", False)),
        api_key_id=_entry_key_id(entry) or "",
        user_id=entry.get("user_id", ""),
        session_id=_sanitize_session_id(entry.get("session_id", "")),
        routing_strategy=entry.get("routing_strategy", ""),
        metadata=stored_metadata,
        request_body=_truncate_json(entry.get("request_body")),
        response_body=_truncate_json(entry.get("response_body")),
        request_headers=_sanitize_headers(entry.get("request_headers")),
        response_headers=entry.get("response_headers"),
        guardrail_results=entry.get("guardrail_results"),
        **_v2_columns(entry, metadata),
    )
    # A value that does not fit its column is shortened or left out, so it
    # never drops the row as a whole.
    _fit_to_columns(row, _FITTED_FIELDS)
    return row


def _ingest_org_logs(org, logs):
    from agentcc.services import request_metrics

    storage_mode, stored_without_choice = _resolve_gateway_log_storage(org)
    if storage_mode == "off":
        return _ingest_unstored_logs(org, logs)

    late_costs = [e for e in logs if settles_request(e)]
    logs = [e for e in logs if not settles_request(e)]
    objects = []
    entries = []
    unpriced_models: set[str] = set()
    for entry in logs:
        try:
            obj = _request_log_row(org, entry, unpriced_models)
            objects.append(obj)
            entries.append(entry)
        except Exception:  # noqa: BLE001 - isolate malformed log entries so valid batch rows save
            logger.exception(
                "failed_to_parse_log_entry",
                request_id=(
                    entry.get("request_id", "") if isinstance(entry, dict) else ""
                ),
                model=entry.get("model", "") if isinstance(entry, dict) else "",
            )

    _warn_unpriced_models(org, unpriced_models)

    # A saved row marks its request as seen: when the gateway sends the batch
    # again, it is not metered. So what the metering has to read is read first,
    # and an error until the rows are committed leaves none of them behind.
    metering_keys = _non_billed_platform_key_ids(o.api_key_id for o in objects)
    bytes_are_paid = (
        bool(objects) and storage_mode in STORED_LOG_MODES and not stored_without_choice
    )

    unstored = []
    if objects:
        with transaction.atomic():
            left_out, without_content = _save_request_logs(org, objects)
            # A row left out leaves nothing that tells that its request comes
            # again, so it is remembered like a request whose log is not stored.
            unstored = request_metrics.first_sighting(
                org,
                [e for o, e in zip(objects, entries, strict=True) if o.id in left_out],
            )
            # So is one saved without its content: it may have been counted while
            # storage was off, or come again when it is.
            bare = [
                e
                for o, e in zip(objects, entries, strict=True)
                if o.id in without_content
            ]
            new = set(map(request_id_of, request_metrics.first_sighting(org, bare)))
            counted_before = set(map(request_id_of, bare)) - new
            # The gateway resends a batch whose response it did not get in time, so
            # a batch can hold rows saved already. The unique request ID skips
            # those; only the rows saved now go on to webhooks and metering.
            saved_ids = set(
                # The primary: a row that a replica does not have yet is not metered.
                AgentccRequestLog.no_workspace_objects.using("default")
                .filter(id__in=[obj.id for obj in objects])
                .values_list("id", flat=True)
            )
            saved_ids |= _complete_rows_whose_cost_came_first(
                org,
                [o for o in objects if o.id not in saved_ids and o.id not in left_out],
            )
        new_pairs = [
            (o, e)
            for o, e in zip(objects, entries, strict=True)
            if o.id in saved_ids and request_id_of(e) not in counted_before
        ]
        objects = [o for o, _ in new_pairs]
        entries = [e for _, e in new_pairs]

    # Metered before anything else is done with the saved rows: a process that
    # ends in between loses the usage of the batch.
    #
    # RL metering keys, org platform BYOK keys, and gateway-stamped
    # platform-funded keys are platform traffic: never billed as gateway
    # requests or stored log bytes.
    billed_pairs = [
        (o, e)
        for o, e in zip(objects, entries, strict=True)
        if o.api_key_id not in metering_keys and not _is_platform_funded_entry(e)
    ]
    billed_entries = [e for _, e in billed_pairs] + [
        e
        for e in unstored
        if (_entry_key_id(e) or "") not in metering_keys
        and not _is_platform_funded_entry(e)
    ]
    # The row of a refused try stays in the log, but its text is not paid storage.
    stored_bytes = (
        sum(
            _stored_payload_bytes(o)
            for o, e in billed_pairs
            if not _refused_by_usage_limit(e) and not _is_refused_credit_repeat(e)
        )
        if bytes_are_paid
        else 0
    )
    _meter_requests(
        org,
        entries=billed_entries,
        logged=entries + unstored,
        stored_bytes=stored_bytes,
        storage_mode=storage_mode,
    )

    if objects:
        try:
            _save_request_attempts(org, objects, entries)
        except Exception:  # noqa: BLE001 - attempt storage must not drop logs or metering
            logger.exception(
                "request_attempt_ingestion_failed",
                org_id=str(org.id),
                log_count=len(objects),
            )

    _notify(org, entries)

    if entries:
        try:
            _ensure_sessions_exist(org, entries)
        except Exception:  # noqa: BLE001 - session auto-creation failure must not break ingestion
            logger.exception("ensure_sessions_failed", org_id=str(org.id))

    api_key_ids = {obj.api_key_id for obj in objects if obj.api_key_id}
    if api_key_ids:
        AgentccAPIKey.no_workspace_objects.filter(
            organization=org,
            gateway_key_id__in=api_key_ids,
            status=AgentccAPIKey.ACTIVE,
        ).update(last_used_at=timezone.now())

    # Last, so that an error here, after which the gateway sends the batch
    # again, never stops the metering of the requests above.
    _save_late_costs(org, late_costs)

    return len(objects)


def _save_late_costs(org, entries) -> None:
    """Set the usage and cost that came after their requests were logged.

    The entry of a late cost has the request ID of its request and is not one
    more request: it is never metered, alerted on or sent to webhooks. It sets
    values and never adds, so a batch that is sent again changes nothing. When
    the request has no row, the cost is saved as a row of its own, which the
    request's entry completes if it still comes. When retention has deleted the
    row, no row comes back: the cost goes where the purge puts it, to the spend
    ledger, once.
    """
    from agentcc.services import request_metrics, retention

    for entry in entries:
        if not entry.get("request_id"):
            continue
        try:
            row = _request_log_row(org, entry, set())
        except Exception:  # noqa: BLE001 - a malformed entry must not refuse its batch
            logger.exception(
                "failed_to_parse_log_entry", request_id=str(entry["request_id"])
            )
            continue
        row.latency_ms = 0  # the time until the answer was read
        try:
            if not _set_late_cost(org, row):
                if retention.request_log_expired(org, row.started_at):
                    # Together: an error in between would lose the cost.
                    with transaction.atomic():
                        if request_metrics.first_sighting(org, [entry]):
                            retention.add_to_spend_ledger(row)
                    continue
                metadata = row.metadata
                row.metadata = {**metadata, _COST_CAME_FIRST: True}
                _save_request_logs(org, [row])
                if not AgentccRequestLog.no_workspace_objects.filter(
                    id=row.id
                ).exists():
                    # The request's own entry was saved in between.
                    row.metadata = metadata
                    _set_late_cost(org, row)
            # Remembered, for a batch that is sent again after the purge took
            # the row and its cost.
            request_metrics.first_sighting(org, [entry])
        except DataError as exc:
            logger.warning(
                "late_request_cost_refused",
                org_id=str(org.id),
                **_database_error_fields(exc),
            )


def _set_late_cost(org, late: AgentccRequestLog) -> bool:
    """Set the values of ``late`` on its request's row, which waits no longer;
    whether there is one. The row keeps the facts of its request's own entry."""
    late_metadata = with_facts(late.metadata, {})
    with transaction.atomic():
        return bool(
            AgentccRequestLog.no_workspace_objects.filter(
                organization=org, request_id=late.request_id
            ).update(
                **{field: getattr(late, field) for field in _LATE_COST_FIELDS},
                metadata=models.Func(
                    models.F("metadata"),
                    models.Value(late_metadata, output_field=models.JSONField()),
                    template=f"(%(expressions)s) - '{COST_PENDING}'::text",
                    arg_joiner=" || ",
                ),
                updated_at=timezone.now(),
            )
        )


def _complete_rows_whose_cost_came_first(org, objects) -> set[uuid.UUID]:
    """Fill in the rows that hold only a late cost with their request's own entry.

    ``objects`` are the rows that a saved row kept out. Returns the ids of those
    completed: their requests are new, and are metered like any other.
    """
    if not objects:
        return set()
    by_request_id = {obj.request_id: obj for obj in objects}
    completed = set()
    with transaction.atomic():
        for row in AgentccRequestLog.no_workspace_objects.select_for_update().filter(
            organization=org,
            request_id__in=by_request_id,
            metadata__contains={_COST_CAME_FIRST: True},
        ):
            obj = by_request_id[row.request_id]
            obj.id, obj.created_at = row.id, row.created_at
            for field in _LATE_COST_FIELDS:
                setattr(obj, field, getattr(row, field))
            obj.metadata = {**obj.metadata, **with_facts(row.metadata, {})}
            del obj.metadata[_COST_CAME_FIRST]
            obj.metadata.pop(COST_PENDING, None)
            obj.save(force_update=True)
            completed.add(obj.id)
    return completed


def _notify(org, entries):
    """Send the batch's webhooks and email alerts; never raises."""
    # A call that waits for held credit is reported once, by its first refusal.
    entries = [e for e in entries if not _is_refused_credit_repeat(e)]
    if not entries:
        return
    # One read of the batch's key names, shared by webhooks and alerts.
    keys = _EntryKeys(org, entries)
    try:
        _dispatch_webhook_events(org, entries, keys)
    except Exception:  # noqa: BLE001 - webhook delivery failure must not break ingestion
        logger.exception("webhook_dispatch_failed", org_id=str(org.id))

    try:
        _send_email_alerts(org, entries, keys)
    except Exception:  # noqa: BLE001 - email alert failure must not break ingestion
        logger.exception("email_alert_dispatch_failed", org_id=str(org.id))


def _ingest_unstored_logs(org, logs):
    """Gateway log storage is off: keep no row, only the per-minute request counters.

    No request log is stored and no session is created. Webhooks and email
    alerts are still sent, without the error text, which can quote the request.
    The requests are still metered (without log-storage bytes) and counted in
    the analytics aggregates, and their keys are still marked used. A resent
    batch is counted and notified once.
    """
    from agentcc.services import request_metrics

    entries = [e for e in logs if isinstance(e, dict)]
    # Read before the requests are marked as seen: an error after that, and the
    # resent batch would not be metered.
    metering_keys = _non_billed_platform_key_ids(
        _entry_key_id(e) or "" for e in entries
    )
    seen_now = request_metrics.first_sighting(org, entries)
    entries = [e for e in seen_now if not settles_request(e)]
    billed_entries = [
        e
        for e in entries
        if (_entry_key_id(e) or "") not in metering_keys
        and not _is_platform_funded_entry(e)
    ]
    _meter_requests(
        org,
        entries=billed_entries,
        logged=entries,
        stored_bytes=0,
        storage_mode="off",
    )
    _notify(org, [{**entry, "error_message": ""} for entry in entries])
    unpriced_models: set[str] = set()
    request_metrics.record_unstored_requests(
        org,
        seen_now,
        parse_datetime=_parse_datetime,
        compute_cost=lambda e: _compute_cost(e, unpriced_models),
        key_id_of=lambda e: _entry_key_id(e) or "",
    )
    _warn_unpriced_models(org, unpriced_models)
    api_key_ids = {
        key_id
        for entry in entries
        if isinstance((key_id := _entry_key_id(entry)), str) and key_id
    }
    if api_key_ids:
        AgentccAPIKey.no_workspace_objects.filter(
            organization=org,
            gateway_key_id__in=api_key_ids,
            status=AgentccAPIKey.ACTIVE,
        ).update(last_used_at=timezone.now())
    return 0


# The origin the gateway stamps on a request that the platform itself sent.
_INTERNAL_SERVICE_ORIGIN = "fa_internal_service"


def _refused_by_usage_limit(entry) -> bool:
    """The gateway refused the request because usage had reached a limit.

    A provider can answer with the same words, and that request was made, so
    the error has to be the gateway's own.
    """
    return (
        _text(entry.get("error_code")) in USAGE_REFUSAL_CODES
        and _error_source(entry) == "gateway"
        and _error_category(entry) != "provider"
    )


def _is_credit_repeat(entry) -> bool:
    """The platform sent this call before and waited for held credit.

    One call is one use, however often it is sent. Only the gateway writes the
    origin, so the same tag on a customer's request changes nothing.
    """
    if _text(entry.get("request_origin")) != _INTERNAL_SERVICE_ORIGIN:
        return False
    return CREDIT_REPEAT_TAG in (_tags(entry.get("tags")) or ())


def _is_refused_credit_repeat(entry) -> bool:
    return (
        _is_credit_repeat(entry)
        and str(entry.get("error_code")) == CODE_CREDITS_INSUFFICIENT
    )


def _meter_requests(org, *, entries, logged, stored_bytes, storage_mode):
    """Emit usage events for gateway requests, semantic cache hits, and stored payload bytes.

    ``logged`` are all new entries of the batch, also those of the platform's own
    keys: the gateway can keep a place for each (``held_requests``).

    The entries were not seen before, by request id. Their events get an id of
    their own, so they are kept while Redis is away (see ``emit``). An entry
    without a request id can come again, and nothing tells.
    """
    if not logged and stored_bytes <= 0:
        return
    try:
        try:
            from ee.usage.deployment import DeploymentMode
        except ImportError:
            return

        if DeploymentMode.is_oss():
            return

        from ee.usage.schemas.event_types import BillingEventType
        from ee.usage.schemas.events import UsageEvent
        from ee.usage.services import held_requests
        from ee.usage.services.emitter import emit

        def own_id() -> dict[str, Any]:
            named = all(str(e.get("request_id") or "").strip() for e in entries)
            return {"event_id": str(uuid.uuid4())} if named else {}

        calls = [e for e in entries if not _is_credit_repeat(e)]
        semantic_hits = sum(1 for e in calls if _is_semantic_cache_hit(e))
        exact_or_cond_hits = sum(
            1
            for e in calls
            if _classify_cache_hit(e) in ("hit_exact", "hit_conditional")
        )
        # A refused try is not a use. Counted, it would push the usage further
        # over the very limit that refused it.
        counted = [
            e
            for e in calls
            if not _is_semantic_cache_hit(e) and not _refused_by_usage_limit(e)
        ]
        held = held_requests.settle(
            str(org.id),
            logged=map(request_id_of, logged),
            counted=map(request_id_of, counted),
        )

        if counted:
            props: dict[str, Any] = {"batch_size": len(entries)}
            if held:
                props[held_requests.EVENT_PROPERTY] = held
            if exact_or_cond_hits > 0:
                props["exact_or_conditional_cache_hits"] = exact_or_cond_hits
            if stored_bytes > 0:
                props["stored_payload_bytes"] = stored_bytes
            emit(
                UsageEvent(
                    org_id=str(org.id),
                    event_type=BillingEventType.GATEWAY_REQUEST,
                    amount=len(counted),
                    properties=props,
                    **own_id(),
                )
            )
        if semantic_hits > 0:
            emit(
                UsageEvent(
                    org_id=str(org.id),
                    event_type=BillingEventType.GATEWAY_CACHE_HIT,
                    amount=semantic_hits,
                    properties={"cache_status": "hit_semantic"},
                    **own_id(),
                )
            )
        if stored_bytes > 0:
            emit_gateway_log_bytes(
                org_id=str(org.id),
                stored_bytes=stored_bytes,
                storage_mode=storage_mode,
                rows=sum(1 for e in entries if not _refused_by_usage_limit(e)),
                **own_id(),
            )
        if any(_refused_by_usage_limit(e) for e in entries):
            # The gateway reads limits that expire after an hour, and only
            # counted usage renews them. An organization that is refused has none.
            from ee.usage.services.metering import publish_quotas_for_org

            publish_quotas_for_org(str(org.id))
    except Exception:  # noqa: BLE001 - metering failure must not break log ingestion
        logger.warning(
            "gateway_usage_metering_failed",
            org_id=str(getattr(org, "id", "")),
            exc_info=True,
        )


def _ensure_sessions_exist(org, logs):
    """Auto-create AgentccSession rows for any new session_ids in the batch."""
    if not org:
        return
    session_ids = set()
    for entry in logs:
        if not isinstance(entry, dict):
            continue
        sid = entry.get("session_id")
        if not sid:
            continue
        if len(sid) > MAX_SESSION_ID_LEN:
            logger.warning(
                "session_id_too_long_skipped",
                session_id_len=len(sid),
                max_len=MAX_SESSION_ID_LEN,
            )
            continue
        session_ids.add(sid)
    if not session_ids:
        return
    existing = set(
        AgentccSession.no_workspace_objects.filter(
            organization=org,
            session_id__in=session_ids,
        ).values_list("session_id", flat=True)
    )
    new_ids = session_ids - existing
    if not new_ids:
        return
    AgentccSession.no_workspace_objects.bulk_create(
        [AgentccSession(organization=org, session_id=sid, name=sid) for sid in new_ids],
        ignore_conflicts=True,
    )
    logger.info(
        "auto_created_sessions",
        count=len(new_ids),
        session_ids=list(new_ids),
    )


def _group_by_org(logs):
    """
    Split a batch into (org, entries) groups in first-seen order. An entry's
    org is its API key's org, else the org the gateway stamped in its
    metadata; an entry whose key's org differs from that stamp, whose key id
    is live in more than one org, or whose counter-style key id has no stamp,
    is quarantined. Returns the groups and
    the numbers of entries with no org, quarantined, and stored on their
    key's org alone (no org stamp to confirm it).
    """
    from accounts.models import Organization

    dict_entries = [entry for entry in logs if isinstance(entry, dict)]
    # An entry whose key id is not text is left out on its own: it is never
    # placed by its metadata instead, and the rest of the batch is kept.
    entries = [entry for entry in dict_entries if _entry_key_id(entry) is not None]
    if len(entries) < len(dict_entries):
        logger.warning(
            "log_ingestion_skipped_malformed_key_id",
            log_count=len(dict_entries) - len(entries),
        )
    key_ids = {_entry_key_id(entry) for entry in entries} - {""}
    key_orgs: dict[str, dict[str, Organization]] = {}
    # The orgs of every live active (non-revoked, non-expired, non-deleted) key
    # with each id. Live ids are unique, so more than one org for an id is
    # ambiguous and never used.
    if key_ids:
        for api_key in AgentccAPIKey.no_workspace_objects.filter(
            gateway_key_id__in=key_ids,
            status=AgentccAPIKey.ACTIVE,
        ).select_related("organization"):
            if api_key.organization:
                key_orgs.setdefault(api_key.gateway_key_id, {})[
                    str(api_key.organization_id)
                ] = api_key.organization

    metadata_org_ids = {
        _metadata_org_id(entry)
        for entry in entries
        if not key_orgs.get(_entry_key_id(entry))
    } - {""}
    metadata_orgs = {}
    if metadata_org_ids:
        valid_ids = []
        for org_id in metadata_org_ids:
            try:
                valid_ids.append(str(uuid.UUID(org_id)))
            except ValueError:
                continue
        metadata_orgs = {
            str(org.id): org for org in Organization.objects.filter(id__in=valid_ids)
        }

    groups = {}
    unresolved = len(logs) - len(dict_entries)
    quarantined = key_only = 0
    for entry in entries:
        key_id = _entry_key_id(entry)
        owners, claims = key_orgs.get(key_id), _org_claims(entry)
        reason = None
        if owners and len(owners) > 1:
            reason = "ambiguous_key"
        elif owners and not claims:
            # Every gateway entry for a live key must stamp the key's org.
            reason = "missing_org_claim"
        elif owners and claims - set(owners):
            reason = "key_org_mismatch"
        elif not owners and len(claims) > 1:
            reason = "conflicting_org_claims"
        if reason:
            # The key's org is not provably the entry's own: store nothing.
            quarantined += 1
            logger.warning(
                "log_ingestion_owner_conflict",
                request_id=str(entry.get("request_id") or ""),
                gateway_key_id=str(key_id or ""),
                reason=reason,
            )
            continue
        if owners:
            org: Organization | None = next(iter(owners.values()))
        else:
            org = metadata_orgs.get(_metadata_org_id(entry))
        if org is None:
            unresolved += 1
            continue
        groups.setdefault(org.id, (org, []))[1].append(entry)
    return list(groups.values()), unresolved, quarantined, key_only


def _org_claims(entry):
    """The orgs an entry claims: the gateway stamps its key's org as both."""
    metadata = entry.get("metadata")
    if not isinstance(metadata, dict):
        return set()
    return {
        str(metadata.get(name) or "").strip() for name in ("org_id", "key_org_id")
    } - {""}


def _entry_key_id(entry):
    """The gateway key an entry was served with: "" for none, None if malformed.

    The key the gateway authenticated (``auth_key_id``) comes first, then
    ``api_key_id``; a field that is absent or empty text is passed over. Only
    NUL-free text is a key id: any non-string or NUL-containing value in the
    first field set, even 0 or an empty list, marks the entry malformed rather
    than falling through.
    """
    for field in ("auth_key_id", "api_key_id"):
        key_id = entry.get(field)
        if key_id is None or key_id == "":
            continue
        return key_id if isinstance(key_id, str) and "\x00" not in key_id else None
    return ""


def _metadata_org_id(entry):
    metadata = entry.get("metadata")
    if not isinstance(metadata, dict):
        return ""
    return str(metadata.get("org_id") or "")


_SHORTENED_COLUMNS = frozenset(
    {
        "model",
        "provider",
        "resolved_model",
        "routing_strategy",
        "user_id",
        "app_title",
        "app_referer",
        "end_user",
        "endpoint_id",
        "upstream_provider",
        "error_message",
    }
)


def _retention_cutoff(org, now=None):
    """Return the request-log retention cutoff for ``org``, or ``None``."""
    from agentcc.models.org_config import AgentccOrgConfig
    from agentcc.services.retention import deleting_log_days

    config = (
        AgentccOrgConfig.no_workspace_objects.filter(
            organization=org, is_active=True, deleted=False
        )
        .only("privacy")
        .first()
    )
    days = deleting_log_days(org.pk, config.privacy) if config else None
    return (now or timezone.now()) - timedelta(days=days) if days else None


def _fit_to_columns(row, names=None):
    """Make every value fit its column so one oversized field never drops a batch.

    With ``names``, only those fields are fitted.
    """
    for field in row._meta.concrete_fields:
        if names is not None and field.name not in names:
            continue
        value = getattr(row, field.attname)
        if value is None or _fits(field, value):
            continue
        logger.warning(
            "log_value_does_not_fit_column",
            table=row._meta.db_table,
            column=field.name,
        )
        if isinstance(field, models.CharField) and field.name in _SHORTENED_COLUMNS:
            max_len = field.max_length or 0
            setattr(row, field.attname, value[:max_len])
        else:
            setattr(row, field.attname, None if field.null else field.get_default())


def _fits(field, value):
    if isinstance(field, models.CharField):
        return (
            not isinstance(value, str)
            or field.max_length is None
            or len(value) <= field.max_length
        )
    if isinstance(field, models.IntegerField):
        if not isinstance(value, int):
            return True
        low, high = connection.ops.integer_field_range(field.get_internal_type())
        return (low is None or value >= low) and (high is None or value <= high)
    if isinstance(field, models.DecimalField):
        try:
            return abs(Decimal(str(value))) < Decimal(10) ** (
                field.max_digits - field.decimal_places
            )
        except InvalidOperation:
            return False
    return True


# The request log fields that ingestion fits to their columns. The request and
# key ids are not among them: a cut id would be the id of something else.
_FITTED_FIELDS = frozenset(
    {
        "model",
        "provider",
        "resolved_model",
        "routing_strategy",
        "user_id",
        "error_code",
        "error_source",
        "error_category",
        "billing_mode",
        "credential_type",
        "cost_source",
        "served_upstream_provider",
        "content_mode",
        "cached_tokens",
        "cache_write_tokens",
        "reasoning_tokens",
        "attempt_count",
        "generation_id",
        "agent_turn",
        "app_title",
        "app_referer",
        "end_user",
        *_AGENT_COLUMNS,
        *_ROUTING_COLUMNS,
    }
)


def _storable(text):
    """Whether Postgres can store the text: it refuses a NUL character and an
    unpaired surrogate, and one refused value would drop the whole row."""
    try:
        text.encode()
    except UnicodeEncodeError:
        return False
    return "\x00" not in text


def _text(value):
    """A text value, or None when it is absent, empty, not a scalar or not
    storable."""
    if value is None or isinstance(value, bool | dict | list):
        return None
    text = str(value)
    return text if text and _storable(text) else None


def _dict(value):
    return value if isinstance(value, dict) else {}


def _non_negative_int(value):
    """A non-negative integer, or None."""
    if value is None or isinstance(value, bool):
        return None
    try:
        number = int(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return number if number >= 0 else None


def _bool_or_none(value):
    return value if isinstance(value, bool) else None


def _tags(value):
    if not isinstance(value, list):
        return None
    return [
        tag for tag in value if isinstance(tag, str) and tag and _storable(tag)
    ] or None


def _score(value):
    """A finite number, or None."""
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    try:
        score = float(value)
    except OverflowError:
        return None
    return score if math.isfinite(score) else None


def _is_v2(entry):
    return not _V2_KEYS.isdisjoint(entry)


def _error_source(entry):
    """Whose words the entry's error message is, or None: an unknown value is
    not stored, since it is an enum and never cut to fit."""
    source = _text(entry.get("error_source"))
    return source if source in _ERROR_SOURCES else None


def _error_category(entry):
    """The entry's error category, or None. Nothing is inferred for an entry
    that did not send one."""
    category = _text(entry.get("error_category"))
    return category if category in _REQUEST_ERROR_CATEGORIES else None


def _v2_columns(entry, metadata):
    """The log entry v2 columns of an entry.

    Top-level fields win, and an entry without them falls back to the
    gateway's earlier metadata keys (billing_mode, cost_source, auto_decision,
    usage_estimated). A v2 entry omits a false usage_estimated or
    routing.auto, so an omitted one is stored as False; an older entry's
    stays NULL (not reported). Never raises on a malformed value.
    """
    agent = _dict(entry.get("agent"))
    routing = _dict(entry.get("routing"))
    app = _dict(entry.get("app"))
    columns = {
        "billing_mode": _text(entry.get("billing_mode")),
        "credential_type": _text(entry.get("credential_type")),
        "cost_source": _text(entry.get("cost_source")),
        "usage_estimated": _bool_or_none(entry.get("usage_estimated")),
        "served_upstream_provider": _text(entry.get("served_upstream_provider")),
        "content_mode": _text(entry.get("content_mode")),
        "cached_tokens": _non_negative_int(entry.get("cached_tokens")),
        "cache_write_tokens": _non_negative_int(entry.get("cache_write_tokens")),
        "reasoning_tokens": _non_negative_int(entry.get("reasoning_tokens")),
        "generation_id": _text(entry.get("generation_id")),
        "agent_turn": _non_negative_int(agent.get("turn")),
        "auto_routed": _bool_or_none(routing.get("auto")),
        "app_title": _text(app.get("title")),
        "app_referer": _text(app.get("referer")),
        "end_user": _text(entry.get("end_user")),
        "tags": _tags(entry.get("tags")),
    }
    for column, key in _AGENT_COLUMNS.items():
        columns[column] = _text(agent.get(key))
    for column, key in _ROUTING_COLUMNS.items():
        columns[column] = _text(routing.get(key))
    for column, value in _legacy_billing_columns(metadata).items():
        if columns[column] is None:
            columns[column] = value
    if _is_v2(entry):
        for column in ("usage_estimated", "auto_routed"):
            if columns[column] is None:
                columns[column] = False
    attempt_count = _attempt_count(entry)
    if attempt_count is not None:
        columns["attempt_count"] = attempt_count
    return columns


def _legacy_billing_columns(metadata):
    """The v2 columns an older entry carries only as gateway metadata keys."""
    if not isinstance(metadata, dict):
        return {}
    columns = {}
    for key in ("billing_mode", "cost_source"):
        value = _text(metadata.get(key))
        if value:
            columns[key] = value
    if metadata.get("auto_decision"):
        columns["auto_routed"] = True
    if metadata.get("usage_estimated") == "true":
        columns["usage_estimated"] = True
    return columns


def _attempt_count(entry):
    """How many upstream attempts the request made; None keeps the default (1).

    The gateway omits attempt_count when a request made no attempt, so a v2
    cache hit without attempts[] made none and is stored as 0. An older entry
    never reports attempts and keeps the default.
    """
    count = _non_negative_int(entry.get("attempt_count"))
    if count is not None:
        return count
    attempts = entry.get("attempts")
    if isinstance(attempts, list) and attempts:
        return min(len(attempts), MAX_ATTEMPTS)
    if _is_v2(entry) and bool(entry.get("cache_hit")):
        return 0
    return None


def _save_request_attempts(org, objects, entries):
    """Persist log-entry-v2 attempts[] for newly stored request logs."""
    attempts = [
        attempt
        for log_row, entry in zip(objects, entries, strict=True)
        for attempt in _attempt_rows(org, log_row, entry)
    ]
    if not attempts:
        return
    try:
        with transaction.atomic():
            AgentccRequestAttempt.objects.bulk_create(attempts, ignore_conflicts=True)
        return
    except DataError as exc:
        logger.warning(
            "request_attempt_batch_refused_saving_rows_one_by_one",
            org_id=str(org.id),
            rows=len(attempts),
            **_database_error_fields(exc),
        )
    for attempt in attempts:
        try:
            with transaction.atomic():
                AgentccRequestAttempt.objects.bulk_create(
                    [attempt], ignore_conflicts=True
                )
        except DataError as exc:
            logger.warning(
                "request_attempt_row_refused",
                org_id=str(org.id),
                **_database_error_fields(exc),
            )


def _attempt_rows(org, log_row, entry):
    """The AgentccRequestAttempt rows of a new log row's attempts[]."""
    attempts = entry.get("attempts")
    if not isinstance(attempts, list) or not log_row.request_id:
        return []
    if len(attempts) > MAX_ATTEMPTS:
        logger.warning("log_entry_too_many_attempts", count=len(attempts))
        attempts = attempts[:MAX_ATTEMPTS]
    rows = []
    for attempt in attempts:
        row = _attempt_row(org, log_row, attempt) if isinstance(attempt, dict) else None
        if row is None:
            logger.warning("log_entry_attempt_skipped", request_id=log_row.request_id)
            continue
        rows.append(row)
    return rows


def _attempt_row(org, log_row, attempt):
    attempt_id = _text(attempt.get("attempt_id"))
    index = _non_negative_int(attempt.get("index"))
    if not attempt_id or not index:
        return None
    if not _fits(AgentccRequestAttempt._meta.get_field("attempt_id"), attempt_id):
        return None
    if not _fits(AgentccRequestAttempt._meta.get_field("index"), index):
        return None
    row = AgentccRequestAttempt(
        organization=org,
        request_log=log_row,
        request_id=log_row.request_id,
        attempt_id=attempt_id,
        index=index,
        started_at=_parse_datetime(attempt.get("started_at")),
        usage_estimated=attempt.get("usage_estimated") is True,
        billable=attempt.get("billable") is True,
        **{field: _text(attempt.get(field)) or "" for field in _ATTEMPT_TEXT_FIELDS},
        **{
            field: _non_negative_int(attempt.get(field))
            for field in _ATTEMPT_INT_FIELDS
        },
    )
    _fit_to_columns(row)
    return row if row.attempt_id and row.index else None


def _ingest_outcome_events(events):
    """Store outcome events (outcome-event-v1), once per event_id.

    Each event names its org at the top level (org_id); it carries no API key
    and no metadata. An event is kept even when its request has not arrived
    yet: readers join on (organization, request_id). An org that stores no
    gateway logs stores none of its outcome events either. An event off the
    contract is rejected and logged by its id and the reason, never by its
    content. Returns how many rows were offered for insert.
    """
    orgs: dict[str, Any] = {}
    storage_off: dict[str, bool] = {}
    rows: list[AgentccRequestOutcome] = []
    for event in events:
        row, reason = _outcome_event_row(event, orgs)
        if row is None:
            logger.warning(
                "outcome_event_rejected",
                reason=reason,
                event_id=(_text(event.get("event_id")) or "")[:64],
            )
            continue
        org_key = str(row.organization_id)
        if org_key not in storage_off:
            storage_off[org_key] = _gateway_log_storage_mode(row.organization) == "off"
        if storage_off[org_key]:
            continue
        rows.append(row)
    if rows:
        AgentccRequestOutcome.objects.bulk_create(rows, ignore_conflicts=True)
    return len(rows)


def _outcome_event_row(event, orgs):
    """The AgentccRequestOutcome row of one event, or None and why not."""
    event_id = _text(event.get("event_id"))
    if not event_id:
        return None, "missing_event_id"
    if not _fits(AgentccRequestOutcome._meta.get_field("event_id"), event_id):
        return None, "event_id_too_long"  # cutting it could merge two events
    request_id = _text(event.get("generation_id"))
    if not request_id:
        return None, "missing_generation_id"
    if not _fits(AgentccRequestOutcome._meta.get_field("request_id"), request_id):
        return None, "generation_id_too_long"  # a cut id joins the wrong request
    outcome, source = _text(event.get("outcome")), _text(event.get("source"))
    if outcome not in _EVENT_OUTCOMES:
        return None, "invalid_outcome"
    if source not in _EVENT_SOURCES:
        return None, "invalid_source"
    ts_ms = _non_negative_int(event.get("ts_ms"))
    if ts_ms is None:
        return None, "invalid_ts_ms"
    try:
        occurred_at = datetime.fromtimestamp(ts_ms / 1000, UTC)
    except (TypeError, ValueError, OverflowError, OSError):
        return None, "invalid_ts_ms"
    org = _org_by_id(event.get("org_id"), orgs)
    if org is None:
        return None, "unknown_org"
    row = AgentccRequestOutcome(
        organization=org,
        request_id=request_id,
        event_id=event_id,
        outcome=outcome,
        source=source,
        score=_score(event.get("score")),
        agent_run_id=_text(event.get("agent_run_id")),
        agent_id=_text(event.get("agent_id")),
        agent_step=_text(event.get("agent_step")),
        model=_text(event.get("model")) or "",
        occurred_at=occurred_at,
    )
    _fit_to_columns(row)
    return row, None


def _org_by_id(org_id, cache):
    """The org with this id, or None; cache memoises lookups across a batch."""
    from accounts.models import Organization

    org_id = _text(org_id)
    if not org_id:
        return None
    if org_id not in cache:
        try:
            cache[org_id] = Organization.objects.filter(id=uuid.UUID(org_id)).first()
        except (TypeError, ValueError, AttributeError):
            cache[org_id] = None  # not an org id at all
    return cache[org_id]
