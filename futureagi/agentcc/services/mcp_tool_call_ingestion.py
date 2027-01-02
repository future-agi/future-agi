"""Replay-safe persistence for gateway ``mcp-tool-call-v1`` records.

Tool-call records share the gateway log webhook with request logs and outcome
records. They create ``AgentccToolCall`` rows and project denied calls into
the request log, but never create request usage events.
"""

import hashlib
import importlib
from collections.abc import Sequence
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from typing import Any

import structlog
from django.core.exceptions import ValidationError
from django.db import DatabaseError, DataError, IntegrityError, transaction
from django.utils import timezone

from accounts.models import Organization
from agentcc.models import AgentccRequestLog, AgentccToolCall
from agentcc.models.mcp_tool_call import GUARDRAIL_BLOCK_CODES, URL_MAX_LENGTH
from agentcc.services.mcp_refused_arguments import is_refused, withheld_marker
from agentcc.services.request_log_facts import entry_facts, with_facts
from tfc.ee_gating import is_oss

logger = structlog.get_logger(__name__)

# A tool call's agent columns, by the name the log entry's agent block uses.
_AGENT_COLUMNS = {
    "framework": "agent_framework",
    "agent_id": "agent_id",
    "agent_version": "agent_version",
    "run_id": "agent_run_id",
    "parent_run_id": "agent_parent_run_id",
    "root_run_id": "agent_root_run_id",
    "task_id": "agent_task_id",
    "trace_id": "agent_trace_id",
    "workflow": "agent_workflow",
    "step": "agent_step",
    "turn": "agent_turn",
}

_DENYING_LAYERS = frozenset({"policy", "registry", "run_guard", "budget", "rate_limit"})

_EVIDENCE_FIELDS = (
    "identity",
    "account_label",
    "end_user",
    "policy",
    "flow",
    "shaped",
    "gateway_id",
    "virtual_server_slug",
)

MAX_CONTENT_DEPTH = 512
_JSON_COLUMNS = ("arguments", "result", "guardrail", "evidence")


def ingest(records: Sequence[object]) -> int:
    """Insert valid tool-call records and return the number newly inserted."""
    inserted, _ = ingest_with_counts(records)
    return inserted


def ingest_with_counts(records: Sequence[object]) -> tuple[int, int]:
    """Return the numbers of new tool-call rows and request-log projections.

    ``event_id`` is the replay key. Records lacking an event id or an
    ``org_id`` are rejected independently, including when an API key could
    otherwise identify an organization. Rejections are logged and do not
    make a mixed batch fail.
    """
    if not records:
        return 0, 0

    organizations: dict[str, Organization | None] = {}
    valid: list[tuple[str, Organization, dict[object, object]]] = []
    seen_valid_event_ids: set[str] = set()
    for record in records:
        if not isinstance(record, dict):
            logger.warning("mcp_tool_call_rejected", reason="not_an_object")
            continue
        event_id = _identifier(record.get("event_id"), 64)
        org_id = _identifier(record.get("org_id"), 64)
        if not event_id:
            logger.warning("mcp_tool_call_rejected", reason="missing_event_id")
            continue
        if not org_id:
            logger.warning(
                "mcp_tool_call_rejected", event_id=event_id, reason="missing_org_id"
            )
            continue
        organization = organizations.get(org_id)
        if org_id not in organizations:
            try:
                organization = Organization.objects.filter(id=org_id).first()
            except (ValueError, ValidationError):
                organization = None
            organizations[org_id] = organization
        if organization is None:
            logger.warning(
                "mcp_tool_call_rejected", event_id=event_id, reason="unknown_org_id"
            )
            continue
        if event_id in seen_valid_event_ids:
            logger.info(
                "mcp_tool_call_duplicate",
                event_id=event_id,
                reason="duplicate_in_batch",
            )
            continue
        seen_valid_event_ids.add(event_id)
        valid.append((event_id, organization, record))

    if not valid:
        return 0, 0

    by_organization: dict[
        object, tuple[Organization, list[tuple[str, dict[object, object]]]]
    ] = {}
    for event_id, organization, record in valid:
        bucket = by_organization.setdefault(organization.pk, (organization, []))
        bucket[1].append((event_id, record))

    inserted = projected = 0
    first_failure = None
    for organization, organization_records in by_organization.values():
        try:
            calls, logs = _ingest_organization(organization, organization_records)
            inserted += calls
            projected += logs
        except Exception as exc:  # noqa: BLE001 - boundary exception handling
            first_failure = first_failure or exc
            logger.warning(
                "mcp_tool_call_org_failed",
                organization_id=str(organization.pk),
                row_count=len(organization_records),
                error_type=type(exc).__name__,
            )
    if first_failure is not None:
        raise first_failure
    return inserted, projected


def _ingest_organization(organization, records):
    """Insert one organization's rows without poisoning other organizations."""
    event_ids = {event_id for event_id, _ in records}
    with transaction.atomic():
        existing = set(
            AgentccToolCall.objects.filter(
                organization=organization, event_id__in=event_ids
            ).values_list("event_id", flat=True)
        )
        from agentcc.services.log_ingestion import _fit_to_columns

        rows = []
        for event_id, record in records:
            if event_id in existing:
                continue
            try:
                row = _row(event_id, organization, record)
                _drop_too_deep_content(row)
                _fit_to_columns(row)
            except Exception as exc:  # noqa: BLE001 - boundary exception handling
                logger.warning(
                    "mcp_tool_call_rejected",
                    event_id=event_id,
                    reason="unmappable",
                    error_type=type(exc).__name__,
                )
                continue
            rows.append(row)

        if not rows:
            return 0, 0

        stored = _insert_rows(rows)
        _settle_managed_tool_calls(organization, stored)
        projected = _project_denials(organization, stored)
        _queue_exports(organization, [row.event_id for row in stored])
    _note_credential_use(organization, stored)
    return len(stored), projected


def _note_credential_use(organization, calls):
    """Tell the shared credentials of the servers that these calls were sent to. The
    calls are stored by now, so an error here must not send the batch again."""
    used: dict[str, datetime] = {}
    for call in calls:
        # A person's own account and a key of ours are no stored credential.
        if call.dispatched and call.credential_source not in ("user", "managed"):
            at = min(call.started_at, timezone.now())
            used[call.server_id] = max(at, used.get(call.server_id, at))
    if not used:
        return
    from agentcc.services.mcp_credentials import note_shared_use

    try:
        note_shared_use(organization.pk, used)
    except Exception as exc:  # noqa: BLE001 - boundary exception handling
        logger.warning(
            "mcp_credential_use_not_noted",
            organization_id=str(organization.pk),
            error_type=type(exc).__name__,
        )


def _insert_rows(rows):
    """Return the actual inserts, excluding conflicts with concurrent deliveries."""
    try:
        with transaction.atomic():
            return AgentccToolCall.objects.bulk_create(rows)
    except _ROW_REJECTIONS:
        pass

    stored = []
    for row in rows:
        try:
            with transaction.atomic():
                AgentccToolCall.objects.bulk_create([row])
        except _ROW_REJECTIONS as exc:
            if (
                isinstance(exc, IntegrityError)
                and AgentccToolCall.objects.filter(event_id=row.event_id).exists()
            ):
                continue
            logger.warning(
                "mcp_tool_call_row_rejected",
                organization_id=str(row.organization_id),
                event_id=row.event_id,
                error_type=type(exc).__name__,
            )
        else:
            stored.append(row)
    return stored


def _project_denials(organization, calls):
    """Store and count content-free request logs for denials within retention."""
    denied = [call for call in calls if call.outcome == AgentccToolCall.Outcome.DENIED]
    if not denied:
        return 0

    from agentcc.services.log_ingestion import _ensure_sessions_exist, _retention_cutoff

    cutoff = _retention_cutoff(organization)
    logs = []
    for call in denied:
        if cutoff is not None and call.started_at < cutoff:
            continue
        guardrail_blocked = call.error_code in GUARDRAIL_BLOCK_CODES
        checks = _blocking_checks(call) if guardrail_blocked else []
        metadata = {
            "mcp_tool_call_id": call.event_id,
            "mcp_tool": call.tool,
            "mcp_server_id": call.server_id,
            "denied_by": call.denied_by,
            "request_kind": "mcp_tool_call",
            "error_code": call.error_code,
            "error_source": "gateway",
            "error_category": "denied",
            "agent_id": call.agent_id,
            "agent_run_id": call.agent_run_id,
            "agent_parent_run_id": call.agent_parent_run_id,
            "agent_root_run_id": call.agent_root_run_id,
            # As the gateway writes them for a request that a guardrail blocked.
            "guardrail_action": "blocked" if guardrail_blocked else "",
            "guardrail_name": ",".join(checks),
        }
        logs.append(
            AgentccRequestLog(
                organization=organization,
                request_id=f"mcp_{call.event_id}",
                provider="mcp",
                started_at=call.started_at,
                latency_ms=call.latency_ms or 0,
                is_error=True,
                error_message=call.error_message or call.error_code,
                guardrail_triggered=guardrail_blocked,
                guardrail_results=[{"name": name, "action": "block"} for name in checks]
                or None,
                error_code=call.error_code or None,
                error_source="gateway",
                error_category="denied",
                agent_id=call.agent_id or None,
                agent_run_id=call.agent_run_id or None,
                agent_parent_run_id=call.agent_parent_run_id or None,
                agent_root_run_id=call.agent_root_run_id or None,
                api_key_id=call.api_key_id,
                user_id=call.user_id,
                session_id=call.session_id,
                metadata=with_facts(
                    {key: value for key, value in metadata.items() if value},
                    entry_facts(
                        {
                            # The same shape a model request's entry has, so a
                            # run lists its denied calls and Logs filters them.
                            "agent": {
                                field: getattr(call, column)
                                for field, column in _AGENT_COLUMNS.items()
                            },
                            "error_category": "denied",
                            "error_source": "gateway",
                            "error_code": call.error_code,
                        }
                    ),
                ),
            )
        )
    if logs:
        AgentccRequestLog.no_workspace_objects.bulk_create(logs, ignore_conflicts=True)
        _ensure_sessions_exist(
            organization, [{"session_id": log.session_id} for log in logs]
        )
    return len(logs)


def _blocking_checks(call):
    """The names of the checks that blocked a call; an older gateway sends none."""
    names = (call.guardrail or {}).get("blocked")
    if not isinstance(names, list):
        return []
    return [name for name in names if isinstance(name, str) and name]


_ROW_REJECTIONS = (DataError, IntegrityError, RecursionError)


def _json_depth(value, limit):
    """Nesting depth of a JSON value, counted without recursion."""
    if not isinstance(value, (dict, list, tuple)):
        return 0
    deepest = 0
    level: list[Any] = [value]
    while level and deepest <= limit:
        deepest += 1
        following: list[Any] = []
        for container in level:
            items = container.values() if isinstance(container, dict) else container
            following.extend(
                item for item in items if isinstance(item, (dict, list, tuple))
            )
        level = following
    return deepest


def _drop_too_deep_content(row):
    """Clear JSON columns nested beyond the bound; log each drop."""
    for column in _JSON_COLUMNS:
        if _json_depth(getattr(row, column), MAX_CONTENT_DEPTH) > MAX_CONTENT_DEPTH:
            setattr(row, column, None)
            logger.warning(
                "mcp_tool_call_content_dropped",
                event_id=row.event_id,
                column=column,
                reason="too_deep",
                max_depth=MAX_CONTENT_DEPTH,
            )


_BYO_CREDENTIAL_TYPES = frozenset({"byok", "api_key", "oauth2", "org", "user"})


def _is_platform_managed_tool_call(
    server_id: str,
    billing_mode: str,
    credential_type: str,
) -> bool:
    """Return True when a tool call targets a platform-managed connector/server."""
    norm_mode = str(billing_mode or "").strip().lower()
    norm_cred = str(credential_type or "").strip().lower()
    norm_server = str(server_id or "").strip().lower()
    if norm_mode == AgentccToolCall.BillingMode.MANAGED or norm_cred in (
        "managed",
        "managed_vendor",
    ):
        return True
    if norm_server.startswith("fagi.") and norm_cred not in _BYO_CREDENTIAL_TYPES:
        return True
    return False


def _extract_reported_units(call) -> Decimal | int | float:
    evidence = getattr(call, "evidence", None)
    if isinstance(evidence, dict):
        for container in (evidence, evidence.get("billing") or {}):
            if not isinstance(container, dict):
                continue
            for field in ("units", "quantity"):
                raw = container.get(field)
                if raw is not None and raw != "":
                    if isinstance(raw, bool):
                        continue
                    if isinstance(raw, (int, float)) and raw > 0:
                        return raw
                    if isinstance(raw, str):
                        try:
                            dec = Decimal(raw)
                            if dec > 0:
                                return dec
                        except InvalidOperation:
                            pass
    return 1


def _settle_managed_tool_calls(organization, calls):
    """Stamp resolved live pricing and atomically deduct credits for managed tool calls."""
    managed_calls = [
        call
        for call in calls
        if _is_platform_managed_tool_call(
            call.server_id, call.billing_mode, call.credential_type
        )
    ]
    if not managed_calls:
        return

    if is_oss():
        return
    try:
        settlement = importlib.import_module("ee.usage.services.tool_credit_settlement")
        settle_managed_tool_call = settlement.settle_managed_tool_call
    except ImportError:
        return

    for call in managed_calls:
        succeeded = (
            call.outcome == AgentccToolCall.Outcome.SUCCESS and not call.is_error
        )
        cred_type = (
            call.credential_type
            if call.credential_type in ("managed", "managed_vendor")
            else "managed"
        )
        units = _extract_reported_units(call)
        try:
            with transaction.atomic():
                res = settle_managed_tool_call(
                    organization,
                    event_id=call.event_id,
                    gateway_idempotency_key=call.tool_call_id or call.event_id,
                    app_id=call.server_id,
                    tool_name=call.upstream_tool or call.tool,
                    credential_type=cred_type,
                    succeeded=succeeded,
                    units=units,
                    reported_upstream_micros=(
                        call.upstream_cost_micros
                        if call.cost_source
                        in ("price_table", "provider_reported", "org_custom")
                        else None
                    ),
                    reported_billed_micros=(
                        call.billed_cost_micros
                        if call.cost_source
                        in ("price_table", "provider_reported", "org_custom")
                        else None
                    ),
                    cost_source=call.cost_source,
                    request_id=call.request_id or call.event_id,
                    occurred_at=call.started_at,
                    api_key_id=call.api_key_id,
                    agent_id=call.agent_id,
                    agent_run_id=call.agent_run_id,
                )
                evidence = dict(call.evidence or {})
                evidence["settlement_booked"] = True
                evidence["settlement_retry_pending"] = False
                if res.cost_source == "price_table" and (
                    call.billed_cost_micros != res.billed_cost_micros
                    or call.upstream_cost_micros != res.upstream_cost_micros
                    or call.cost_source != res.cost_source
                ):
                    call.upstream_cost_micros = res.upstream_cost_micros
                    call.billed_cost_micros = res.billed_cost_micros
                    call.markup_micros = res.markup_micros
                    call.markup_bps = res.markup_bps
                    call.cost_source = res.cost_source
                    AgentccToolCall.objects.filter(pk=call.pk).update(
                        evidence=evidence,
                        upstream_cost_micros=res.upstream_cost_micros,
                        billed_cost_micros=res.billed_cost_micros,
                        markup_micros=res.markup_micros,
                        markup_bps=res.markup_bps,
                        cost_source=res.cost_source,
                    )
                else:
                    AgentccToolCall.objects.filter(pk=call.pk).update(evidence=evidence)
        except Exception as exc:  # noqa: BLE001 - boundary exception handling
            evidence = dict(call.evidence or {})
            evidence["settlement_retry_pending"] = True
            try:
                with transaction.atomic():
                    AgentccToolCall.objects.filter(pk=call.pk).update(evidence=evidence)
            except DatabaseError:
                logger.warning(
                    "mcp_managed_tool_retry_flag_persist_failed", event_id=call.event_id
                )
            logger.warning(
                "mcp_managed_tool_settlement_failed",
                organization_id=str(organization.pk),
                event_id=call.event_id,
                error_type=type(exc).__name__,
            )


def _queue_exports(organization, event_ids):
    """Queue the stored calls' SIEM exports when the optional SIEM module exists."""
    if not event_ids:
        return
    try:
        siem_delivery = importlib.import_module("agentcc.services.siem_delivery")
    except ImportError:
        return

    try:
        with transaction.atomic():
            siem_delivery.enqueue(organization, event_ids)
    except Exception as exc:  # noqa: BLE001 - boundary exception handling
        logger.warning(
            "siem_export_queue_failed",
            organization_id=str(organization.pk),
            row_count=len(event_ids),
            error_type=type(exc).__name__,
        )


ingest_tool_calls = ingest


def _row(event_id, organization, record):
    """Map one validated event into the Django model without trusting shape."""
    agent = record.get("agent") if isinstance(record.get("agent"), dict) else {}
    content_mode = _text(record.get("content_mode"), 8)
    full_content = content_mode == "full"
    outcome = _text(record.get("outcome"), 16)
    denied_by = record.get("denied_by")
    if (
        outcome != AgentccToolCall.Outcome.DENIED
        or not isinstance(denied_by, str)
        or denied_by not in _DENYING_LAYERS
    ):
        denied_by = ""
    dispatched = _boolean(record.get("dispatched"))
    approval_id = _approval_reference(record.get("approval_id"))
    arguments = _content(record.get("arguments")) if full_content else None
    if is_refused(outcome, dispatched, approval_id):
        arguments = withheld_marker(
            record.get("arguments"),
            present="arguments" in record,
            full=full_content,
        )
    server_id = _text(record.get("server_id"), 64)
    billing_mode = _text(record.get("billing_mode"), 16)
    credential_type = _text(record.get("credential_type"), 32)
    if _is_platform_managed_tool_call(server_id, billing_mode, credential_type):
        billing_mode = AgentccToolCall.BillingMode.MANAGED
        if credential_type.lower() in ("", "none"):
            credential_type = "managed"
    return AgentccToolCall(
        organization=organization,
        event_id=event_id,
        tool_call_id=_text(record.get("tool_call_id"), 64),
        request_id=_text(record.get("request_id"), 64),
        generation_id=_text(record.get("generation_id"), 64),
        ts_ms=_non_negative_int(record.get("ts_ms")),
        started_at=_started_at(record),
        api_key_id=_text(record.get("api_key_id"), 255),
        principal_kind=_text(record.get("principal_kind"), 16),
        user_id=_text(record.get("user_id"), 255),
        client_id=_text(record.get("client_id"), URL_MAX_LENGTH),
        virtual_server_id=_text(record.get("virtual_server_id"), 64),
        server_id=server_id,
        tool=_text(record.get("tool"), 255),
        upstream_tool=_text(record.get("upstream_tool"), 255),
        tool_revision=_text(record.get("tool_revision"), 64),
        via=_text(record.get("via"), 32),
        era=_text(record.get("era"), 16),
        protocol_version=_text(record.get("protocol_version"), 16),
        session_hash=_text(record.get("session_hash"), 64),
        agent_framework=_text(agent.get("framework"), 32),
        agent_id=_text(agent.get("agent_id"), 128),
        agent_version=_text(agent.get("agent_version"), 128),
        agent_run_id=_text(agent.get("run_id"), 128),
        agent_parent_run_id=_text(agent.get("parent_run_id"), 128),
        agent_root_run_id=_text(agent.get("root_run_id"), 128),
        agent_task_id=_text(agent.get("task_id"), 128),
        agent_trace_id=_text(agent.get("trace_id"), 128),
        agent_workflow=_text(agent.get("workflow"), 128),
        agent_step=_text(agent.get("step"), 32),
        agent_turn=_non_negative_int(agent.get("turn")),
        agent_identity_source=_text(agent.get("identity_source"), 32),
        session_id=_text(agent.get("session_id"), 255),
        outcome=outcome,
        denied_by=denied_by,
        is_error=_boolean(record.get("is_error")),
        error_class=_text(record.get("error_class"), 32),
        error_origin=_text(record.get("error_origin"), 16),
        error_code=_text(record.get("error_code"), 64),
        error_message=(
            _error_message(record.get("error_message")) if full_content else ""
        ),
        approval_id=approval_id,
        guardrail=_dict_or_none(record.get("guardrail")),
        latency_ms=_non_negative_int(record.get("latency_ms")),
        upstream_latency_ms=_non_negative_int(record.get("upstream_latency_ms")),
        gateway_overhead_ms=_non_negative_int(record.get("gateway_overhead_ms")),
        bytes_in=_non_negative_int(record.get("bytes_in")),
        bytes_out=_non_negative_int(record.get("bytes_out")),
        billing_mode=billing_mode,
        credential_type=credential_type,
        credential_source=_text(record.get("credential_source"), 16),
        fallback_from=_text(record.get("fallback_from"), 16),
        upstream_cost_micros=_non_negative_int(record.get("upstream_cost_micros"), 0),
        billed_cost_micros=_non_negative_int(record.get("billed_cost_micros"), 0),
        markup_micros=_non_negative_int(record.get("markup_micros"), 0),
        markup_bps=_non_negative_int(record.get("markup_bps"), 0),
        cost_source=_text(record.get("cost_source"), 32),
        usage_estimated=_boolean(record.get("usage_estimated")),
        dispatched=dispatched,
        budget_scope=_text(record.get("budget_scope"), 128),
        content_mode=content_mode,
        arguments=arguments,
        result=_content(record.get("result")) if full_content else None,
        evidence=_evidence(record),
    )


def _evidence(record):
    evidence = {}
    raw_ev = record.get("evidence") if isinstance(record.get("evidence"), dict) else {}
    for field in _EVIDENCE_FIELDS:
        value = record.get(field)
        if value is None or value == "":
            value = raw_ev.get(field)
        if value is None or value == "":
            continue
        if field in ("account_label", "end_user", "gateway_id", "virtual_server_slug"):
            value = _text(value, 256)
            if not value:
                continue
        elif not isinstance(value, dict):
            continue
        evidence[field] = _sanitize_json(value)
    for qty_key in ("units", "quantity"):
        val = record.get(qty_key)
        if val is None:
            val = raw_ev.get(qty_key)
        if val is not None and not isinstance(val, bool):
            try:
                num = float(val)
                if num > 0:
                    evidence[qty_key] = (
                        val if isinstance(val, (int, float)) else str(val)
                    )
            except (TypeError, ValueError):
                pass
    return evidence or None


def _started_at(record):
    """Return a non-null timestamp for cursor pagination."""
    parsed = _parse_datetime(record.get("started_at"))
    if parsed is not None:
        return parsed
    ts_ms = _non_negative_int(record.get("ts_ms"))
    if ts_ms is not None:
        try:
            return datetime.fromtimestamp(ts_ms / 1000, UTC)
        except (OverflowError, OSError, ValueError):
            pass
    return timezone.now()


def _parse_datetime(value):
    if not value:
        return None
    if isinstance(value, datetime):
        parsed = value
    else:
        try:
            parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        except (TypeError, ValueError):
            return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed


def _identifier(value, max_length):
    text = _text(value, None)
    return text if text and len(text) <= max_length else ""


def _text(value, max_length):
    if value is None or isinstance(value, bool | dict | list):
        return ""
    text = _sanitize_text(str(value))
    if not text:
        return ""
    if max_length is not None and len(text) > max_length:
        return ""
    return text


def _approval_reference(value):
    text = _text(value, None)
    if len(text) > 64:
        return hashlib.sha256(text.encode()).hexdigest()
    return text


def _error_message(value):
    """Upstream error text cut to the column; callers keep it only in full mode.

    A cut text ends with "…", as the gateway's own cut does.
    """
    text = _text(value, None)
    return text if len(text) <= 512 else text[:511] + "…"


def _non_negative_int(value, default=None):
    if value is None or isinstance(value, bool):
        return default
    try:
        number = int(value)
    except (TypeError, ValueError, OverflowError):
        return default
    return number if number >= 0 else default


def _boolean(value):
    if isinstance(value, bool):
        return value
    if isinstance(value, int | float):
        return value != 0
    return str(value).strip().lower() in {"1", "true", "yes"}


def _content(value):
    """Store gateway content as sent; the gateway owns the 16 KiB policy."""
    value = _dict_or_value(value)
    return _sanitize_json(value) if value is not None else None


def _sanitize_text(value):
    """Replace PostgreSQL-invalid NULs and lone UTF-16 surrogates."""
    return "".join(
        "\ufffd" if char == "\x00" or 0xD800 <= ord(char) <= 0xDFFF else char
        for char in value
    )


def _sanitize_json(value):
    """Sanitize JSON-compatible values without consuming Python recursion depth."""
    if isinstance(value, str):
        return _sanitize_text(value)
    if not isinstance(value, (dict, list, tuple)):
        return value

    def new_container(container):
        return {} if isinstance(container, dict) else []

    sanitized = new_container(value)
    stack = [(value, sanitized)]
    while stack:
        current, target = stack.pop()
        if isinstance(current, dict):
            for key, item in current.items():
                safe_key = _sanitize_text(key) if isinstance(key, str) else key
                if isinstance(item, str):
                    target[safe_key] = _sanitize_text(item)
                elif isinstance(item, (dict, list, tuple)):
                    child = new_container(item)
                    target[safe_key] = child
                    stack.append((item, child))
                else:
                    target[safe_key] = item
            continue

        for item in current:
            if isinstance(item, str):
                target.append(_sanitize_text(item))
            elif isinstance(item, (dict, list, tuple)):
                child = new_container(item)
                target.append(child)
                stack.append((item, child))
            else:
                target.append(item)
    return sanitized


def _dict_or_none(value):
    return _sanitize_json(value) if isinstance(value, dict) else None


def _dict_or_value(value):
    if isinstance(value, (dict, list, str, int, float, bool)):
        return value
    return None
