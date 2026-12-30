"""Managed tool usage queries and managed-tools settings toggle.

Usage rows combine two stores already ingested by the backend:
- REST capability calls on ``AgentccRequestLog`` (``metadata.tool_settlement_id``)
- MCP tool calls on ``AgentccToolCall`` metered with ``billing_mode=managed``

Rows default to ``pending`` until ``is_booked`` reports their idempotency key
as booked. ``capability`` and ``vendor`` are tenant-chosen text capped at
``MAX_NAME_LENGTH`` characters.

The managed-tools switch is stored under ``AgentccOrgConfig.tools["managed"]``
(reading legacy ``tool_policy.managed`` as a fallback): ``enabled`` (default True)
and per-workspace boolean overrides under ``workspaces.<workspace_id>``.
"""

from __future__ import annotations

import base64
import binascii
import copy
import importlib
import json
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from typing import TYPE_CHECKING, TypedDict

from django.db import transaction
from django.db.models import Max, Q
from django.db.models.fields.json import KeyTextTransform

from accounts.models.audit_log import AuditScope
from agentcc.models.api_key import AgentccAPIKey
from agentcc.models.mcp_tool_call import AgentccToolCall
from agentcc.models.org_config import AgentccOrgConfig
from agentcc.models.request_log import AgentccRequestLog
from agentcc.org_config_defaults import default_cost_tracking_config
from agentcc.services.config_push import (
    lock_org_payload,
    push_org_config,
    validate_org_config,
)
from agentcc.services.guardrail_sync import lock_org_config_writer
from agentcc.services.org_config_writer import lock_org
from tfc.ee_gating import is_oss
from tfc.utils.audit import log_audit

if TYPE_CHECKING:
    from accounts.models import Organization, User
    from accounts.models.workspace import Workspace

DEFAULT_LIMIT = 50
MAX_LIMIT = 200
MAX_NAME_LENGTH = 128

PENDING = "pending"
BOOKED = "booked"
PRICED = "priced"
PRICE_UNKNOWN = "price_unknown"
BYO = "byo"
MANAGED = "managed"
BYOK = "byok"
SETTLEMENT_KEY = "tool_settlement_id"
AUDIT_SETTINGS_CHANGED = "agentcc.managed_tools.settings_changed"

_UNPRICED_SOURCES = frozenset({"", "unpriced", "unknown"})


class ManagedToolUsageRow(TypedDict, total=False):
    occurred_at: str
    idempotency_key: str
    workspace_id: str
    capability: str
    vendor: str
    sku: str | None
    units: int | str | None
    unit: str | None
    cost_usd: str
    cost_source: str
    charge_state: str
    credential_type: str
    status: str
    agent_run_id: str
    conversation_id: str
    deployment_id: str


class ManagedToolSettings(TypedDict):
    workspace_id: str
    org_enabled: bool
    workspace_override: bool | None
    enabled: bool


class ManagedToolSettingsChange(TypedDict, total=False):
    enabled: bool
    workspace_override: bool | None


class _InternalRecord(TypedDict, total=False):
    at: datetime
    key: str
    capability: str
    vendor: str
    sku: str | None
    units: int | str | None
    unit: str | None
    cost_usd: str
    cost_source: str
    charge_state: str
    credential_type: str
    agent_run_id: str
    conversation_id: str
    deployment_id: str


class UsageQueryError(ValueError):
    """Validation error raised for invalid usage or settings request parameters."""

    def __init__(self, attr: str, message: str):
        super().__init__(message)
        self.attr = attr
        self.message = message


class GatewayPushError(RuntimeError):
    """Raised when a saved settings change could not be pushed to the gateway."""


def is_booked(idempotency_keys: Iterable[str]) -> set[str]:
    """Return idempotency keys durably booked by the settlement ledger."""
    keys = [str(key) for key in idempotency_keys if key]
    if not keys:
        return set()
    lookup = None
    if not is_oss():
        try:
            module = importlib.import_module("ee.usage.services.tool_credit_settlement")
            lookup = getattr(module, "booked_tool_settlement_keys", None)
        except ImportError:
            lookup = None
    if callable(lookup):
        return set(lookup(keys))
    return set(
        AgentccToolCall.objects.filter(
            event_id__in=keys,
            billing_mode=AgentccToolCall.BillingMode.MANAGED,
            evidence__settlement_booked=True,
        ).values_list("event_id", flat=True)
    )


@dataclass(frozen=True)
class Page:
    rows: list[ManagedToolUsageRow]
    next_cursor: str | None


def parse_limit(raw: str | int | None) -> int:
    """Parse and bound a pagination limit to ``1..MAX_LIMIT``."""
    if raw is None or raw == "":
        return DEFAULT_LIMIT
    raw_str = str(raw)
    if not raw_str.isascii() or not raw_str.isdigit():
        raise UsageQueryError("limit", f"limit must be a whole number 1..{MAX_LIMIT}.")
    limit = int(raw_str)
    if not 1 <= limit <= MAX_LIMIT:
        raise UsageQueryError("limit", f"limit must be a whole number 1..{MAX_LIMIT}.")
    return limit


def parse_time(attr: str, raw: str | None) -> datetime | None:
    """Parse an optional ISO 8601 timestamp parameter into an aware UTC datetime."""
    if raw is None or raw == "":
        return None
    try:
        parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except (ValueError, AttributeError):
        raise UsageQueryError(attr, f"{attr} must be an ISO 8601 time.") from None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed


def encode_cursor(started_at: datetime, event_id: str) -> str:
    """Encode an opaque keyset pagination cursor from ``(started_at, event_id)``."""
    raw = json.dumps(
        [started_at.astimezone(UTC).isoformat(), event_id],
        separators=(",", ":"),
    )
    return base64.urlsafe_b64encode(raw.encode()).decode().rstrip("=")


def decode_cursor(cursor: str) -> tuple[datetime, str]:
    """Decode an opaque pagination cursor or raise ``UsageQueryError``."""
    bad = UsageQueryError("cursor", "cursor is not one this route gave.")
    try:
        padded = cursor + "=" * (-len(cursor) % 4)
        decoded = json.loads(base64.urlsafe_b64decode(padded.encode()))
        stamp, event_id = decoded
        if not isinstance(stamp, str) or not isinstance(event_id, str) or not event_id:
            raise bad
        at = datetime.fromisoformat(stamp)
    except (ValueError, TypeError, binascii.Error, UnicodeError):
        raise bad from None
    if at.tzinfo is None:
        raise bad
    return at, event_id


def _micros_to_usd(micros: int | None) -> str:
    return str(
        (Decimal(int(micros or 0)) / Decimal(1_000_000)).quantize(Decimal("0.000001"))
    )


def _usd(text: object) -> str:
    try:
        return str(Decimal(str(text)).quantize(Decimal("0.000001")))
    except (ArithmeticError, ValueError):
        return "0.000000"


def _charge_state(credential_type: str, cost_source: str) -> str:
    if credential_type == BYOK:
        return BYO
    if (cost_source or "") in _UNPRICED_SOURCES:
        return PRICE_UNKNOWN
    return PRICED


def _tool_call_record(call: AgentccToolCall) -> _InternalRecord:
    credential = BYOK if call.credential_type == BYOK else MANAGED
    started_at = call.started_at
    if started_at is None:
        raise ValueError("Tool call row is missing started_at.")
    record: _InternalRecord = {
        "at": started_at,
        "key": call.event_id,
        "capability": call.tool,
        "vendor": call.server_id,
        "sku": None,
        "units": 1,
        "unit": "call",
        "cost_usd": _micros_to_usd(call.billed_cost_micros),
        "cost_source": call.cost_source or "",
        "charge_state": _charge_state(credential, call.cost_source or ""),
        "credential_type": credential,
    }
    if call.agent_run_id:
        record["agent_run_id"] = call.agent_run_id
    if call.session_id:
        record["conversation_id"] = call.session_id
    return record


def _request_log_record(log: AgentccRequestLog) -> _InternalRecord:
    meta = log.metadata if isinstance(log.metadata, dict) else {}
    credential = BYOK if meta.get("tool_credential_type") == BYOK else MANAGED
    cost_source = str(meta.get("tool_cost_source") or "")
    started_at = log.started_at
    if started_at is None:
        raise ValueError("Request log row is missing started_at.")
    record: _InternalRecord = {
        "at": started_at,
        "key": str(meta[SETTLEMENT_KEY]),
        "capability": str(meta.get("tool_capability") or ""),
        "vendor": str(meta.get("tool_vendor") or ""),
        "sku": str(meta["tool_sku"]) if meta.get("tool_sku") else None,
        "units": str(meta["tool_units"]) if meta.get("tool_units") else None,
        "unit": None,
        "cost_usd": _usd(meta.get("tool_cost_usd")),
        "cost_source": cost_source,
        "charge_state": _charge_state(credential, cost_source),
        "credential_type": credential,
    }
    if log.session_id:
        record["conversation_id"] = log.session_id
    return record


def _name(value: object) -> str:
    return str(value)[:MAX_NAME_LENGTH]


def _row(
    record: _InternalRecord, workspace_id: str, booked: set[str]
) -> ManagedToolUsageRow:
    row: ManagedToolUsageRow = {
        "occurred_at": record["at"].astimezone(UTC).isoformat(),
        "idempotency_key": record["key"],
        "workspace_id": workspace_id,
        "capability": _name(record["capability"]),
        "vendor": _name(record["vendor"]),
        "sku": record["sku"],
        "units": record["units"],
        "unit": record["unit"],
        "cost_usd": record["cost_usd"],
        "cost_source": record["cost_source"],
        "charge_state": record["charge_state"],
        "credential_type": record["credential_type"],
        "status": BOOKED if record["key"] in booked else PENDING,
    }
    if record.get("agent_run_id"):
        row["agent_run_id"] = record["agent_run_id"]
    if record.get("conversation_id"):
        row["conversation_id"] = record["conversation_id"]
    if record.get("deployment_id"):
        row["deployment_id"] = record["deployment_id"]
    return row


def usage_page(
    org: Organization | None,
    workspace: Workspace | None,
    *,
    start: datetime | None = None,
    end: datetime | None = None,
    cursor: str | None = None,
    limit: int = DEFAULT_LIMIT,
) -> Page:
    """Return one oldest-first page of managed tool calls scoped to ``org`` and ``workspace``."""
    if org is None or workspace is None or workspace.organization_id != org.pk:
        return Page(rows=[], next_cursor=None)

    bounded_limit = max(1, min(int(limit), MAX_LIMIT))
    at: datetime | None = None
    key: str | None = None
    if cursor is not None and cursor != "":
        at, key = decode_cursor(cursor)

    key_ids = AgentccAPIKey.no_workspace_objects.filter(
        organization=org, workspace=workspace, deleted=False
    ).values("gateway_key_id")
    calls = AgentccToolCall.objects.filter(
        organization=org, billing_mode=AgentccToolCall.BillingMode.MANAGED
    ).filter(api_key_id__in=key_ids)
    logs = (
        AgentccRequestLog.no_workspace_objects.filter(
            organization=org, workspace=workspace, deleted=False
        )
        .exclude(started_at__isnull=True)
        .annotate(settlement=KeyTextTransform(SETTLEMENT_KEY, "metadata"))
        .exclude(settlement__isnull=True)
        .exclude(settlement="")
    )

    if start is not None:
        calls = calls.filter(started_at__gte=start)
        logs = logs.filter(started_at__gte=start)
    if end is not None:
        calls = calls.filter(started_at__lt=end)
        logs = logs.filter(started_at__lt=end)
    if at is not None and key is not None:
        calls = calls.filter(Q(started_at__gt=at) | Q(started_at=at, event_id__gt=key))
        logs = logs.filter(Q(started_at__gt=at) | Q(started_at=at, settlement__gt=key))

    window: list[_InternalRecord] = [
        _tool_call_record(c)
        for c in calls.order_by("started_at", "event_id")[: bounded_limit + 1]
    ] + [
        _request_log_record(log)
        for log in logs.order_by("started_at", "settlement")[: bounded_limit + 1]
    ]
    window.sort(key=lambda r: (r["at"], r["key"]))
    window = window[: bounded_limit + 1]
    page_items, has_more = window[:bounded_limit], len(window) > bounded_limit
    booked = (
        set(is_booked({r["key"] for r in page_items}) or ()) if page_items else set()
    )
    rows = [_row(r, str(workspace.pk), booked) for r in page_items]
    next_cursor = (
        encode_cursor(page_items[-1]["at"], page_items[-1]["key"]) if has_more else None
    )
    return Page(rows=rows, next_cursor=next_cursor)


def _read_tools_section(config: AgentccOrgConfig | None) -> dict[str, object]:
    if config is None:
        return {}
    tools_attr = getattr(config, "tools", None)
    if isinstance(tools_attr, dict) and "managed" in tools_attr:
        return tools_attr
    if isinstance(config.tool_policy, dict):
        return config.tool_policy
    return {}


def settings_for(
    org: Organization | None, workspace: Workspace | None
) -> ManagedToolSettings:
    """Return the org managed-tools switch (default True) and workspace override."""
    if org is None or workspace is None or workspace.organization_id != org.pk:
        raise UsageQueryError("workspace", "Workspace not found in organization.")
    config = AgentccOrgConfig.no_workspace_objects.filter(
        organization=org, is_active=True, deleted=False
    ).first()
    tools_section = _read_tools_section(config)
    managed = tools_section.get("managed")
    org_enabled_raw = managed.get("enabled") if isinstance(managed, dict) else None
    org_enabled = org_enabled_raw if isinstance(org_enabled_raw, bool) else True
    workspaces_map = managed.get("workspaces") if isinstance(managed, dict) else None
    override_raw = (
        workspaces_map.get(str(workspace.pk))
        if isinstance(workspaces_map, dict)
        else None
    )
    override = override_raw if isinstance(override_raw, bool) else None
    return {
        "workspace_id": str(workspace.pk),
        "org_enabled": org_enabled,
        "workspace_override": override,
        "enabled": org_enabled if override is None else override,
    }


def parse_settings_change(body: Mapping[str, object]) -> ManagedToolSettingsChange:
    """Validate a managed-tools settings update payload."""
    if not isinstance(body, Mapping) or not body:
        raise UsageQueryError("body", "send enabled and/or workspace_override.")
    unknown = sorted(set(body.keys()) - {"enabled", "workspace_override"})
    if unknown:
        raise UsageQueryError(unknown[0], f"{unknown[0]} is not a setting.")
    change: ManagedToolSettingsChange = {}
    if "enabled" in body:
        if not isinstance(body["enabled"], bool):
            raise UsageQueryError("enabled", "enabled must be true or false.")
        change["enabled"] = body["enabled"]
    if "workspace_override" in body:
        value = body["workspace_override"]
        if value is not None and not isinstance(value, bool):
            raise UsageQueryError(
                "workspace_override",
                "workspace_override must be true, false or null.",
            )
        change["workspace_override"] = value
    return change


def tool_policy_switch_error(tool_policy: object, stored: object) -> str | None:
    """Why a save may not set ``tool_policy.managed``, or None.

    The gateway reads the switch from ``tools.managed``. A value the active
    version still holds may be sent back unchanged."""
    sent = tool_policy.get("managed") if isinstance(tool_policy, Mapping) else None
    kept = stored.get("managed") if isinstance(stored, Mapping) else None
    if sent is None or sent == kept:
        return None
    return (
        "tool_policy.managed cannot be set here. Turn managed tools on or off with "
        "PUT /agentcc/managed-tools/settings/?workspace=<workspace id>."
    )


def apply_settings_change(
    org: Organization | None,
    workspace: Workspace | None,
    change: ManagedToolSettingsChange,
    actor: User | None,
) -> AgentccOrgConfig:
    """Persist ``change`` as a new active ``AgentccOrgConfig`` version and audit it.

    Raises ``OrgConfigRejected`` when the gateway cannot accept the result."""
    if org is None or workspace is None or workspace.organization_id != org.pk:
        raise UsageQueryError("workspace", "Workspace not found in organization.")

    with transaction.atomic():
        # Every config writer takes one of these, and some take two, in this order.
        lock_org(org.pk)
        lock_org_payload(org.pk)
        lock_org_config_writer(org)
        current = (
            AgentccOrgConfig.no_workspace_objects.select_for_update()
            .filter(organization=org, is_active=True, deleted=False)
            .first()
        )
        latest = AgentccOrgConfig.no_workspace_objects.filter(
            organization=org, deleted=False
        ).aggregate(Max("version"))["version__max"]
        next_version = (latest or 0) + 1

        base_tools = (
            copy.deepcopy(current.tools)
            if current is not None and isinstance(current.tools, dict)
            else {}
        )
        base_tool_policy = (
            copy.deepcopy(current.tool_policy)
            if current is not None and isinstance(current.tool_policy, dict)
            else {}
        )
        legacy_managed = base_tool_policy.pop("managed", None)
        raw_managed = (
            base_tools.get("managed")
            if isinstance(base_tools.get("managed"), dict)
            else legacy_managed
        )
        managed = dict(raw_managed) if isinstance(raw_managed, dict) else {}
        if "enabled" in change:
            managed["enabled"] = change["enabled"]
        if "workspace_override" in change:
            raw_overrides = managed.get("workspaces")
            overrides = dict(raw_overrides) if isinstance(raw_overrides, dict) else {}
            if change["workspace_override"] is None:
                overrides.pop(str(workspace.pk), None)
            else:
                overrides[str(workspace.pk)] = change["workspace_override"]
            if overrides:
                managed["workspaces"] = overrides
            else:
                managed.pop("workspaces", None)
        base_tools["managed"] = managed

        if current is not None:
            candidate = AgentccOrgConfig(
                organization=org,
                workspace=current.workspace,
                version=next_version,
                guardrails=copy.deepcopy(current.guardrails),
                routing=copy.deepcopy(current.routing),
                cache=copy.deepcopy(current.cache),
                rate_limiting=copy.deepcopy(current.rate_limiting),
                budgets=copy.deepcopy(current.budgets),
                cost_tracking=copy.deepcopy(current.cost_tracking),
                ip_acl=copy.deepcopy(current.ip_acl),
                alerting=copy.deepcopy(current.alerting),
                privacy=copy.deepcopy(current.privacy),
                tool_policy=base_tool_policy,
                mcp=copy.deepcopy(current.mcp),
                a2a=copy.deepcopy(current.a2a),
                audit=copy.deepcopy(current.audit),
                model_database=copy.deepcopy(current.model_database),
                model_map=copy.deepcopy(current.model_map),
                managed_models=copy.deepcopy(current.managed_models),
                tools=base_tools,
                identity=copy.deepcopy(current.identity),
                is_active=True,
                created_by=actor,
                change_description=(
                    "managed tools switch changed by an organization admin"
                ),
            )
            validate_org_config(candidate, stored_routing=current.routing)
            AgentccOrgConfig.no_workspace_objects.filter(pk=current.pk).update(
                is_active=False
            )
            candidate.save()
            new_config = candidate
        else:
            candidate = AgentccOrgConfig(
                organization=org,
                version=next_version,
                cost_tracking=default_cost_tracking_config(),
                tools=base_tools,
                is_active=True,
                created_by=actor,
                change_description=(
                    "managed tools switch changed by an organization admin"
                ),
            )
            validate_org_config(candidate)
            candidate.save()
            new_config = candidate

        org_id_str = str(org.pk)
        push_failed = False

        def _push_after_commit() -> None:
            nonlocal push_failed
            if not push_org_config(org_id_str, new_config):
                push_failed = True

        transaction.on_commit(_push_after_commit)

    log_audit(
        organization=org,
        action=AUDIT_SETTINGS_CHANGED,
        scope=AuditScope.ORGANIZATION,
        target_id=workspace.pk,
        actor=actor,
        metadata={
            "workspace": str(workspace.pk),
            **change,
        },
    )
    if push_failed:
        raise GatewayPushError(
            "Saved managed tools settings, but pushing the update to the "
            "gateway failed."
        )
    return new_config
