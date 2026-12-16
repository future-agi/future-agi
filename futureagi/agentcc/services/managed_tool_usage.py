"""Managed tool usage and the managed-tools switch, for the EE Console (T9).

The usage rows come from two stores FA already ingests: the request log's REST
capability calls (T2's ``tool_*`` metadata, keyed by ``tool_settlement_id``,
the settlement idempotency key the ledger books by) of the workspace, and the
MCP tool calls (``AgentccToolCall``) of the workspace's keys metered as managed. A row is
``pending`` until a ledger says its idempotency key is booked: ``is_booked``
is that hook, and by default nothing is booked (fi-observe's drain replaces
it). A row never carries a key, a payload or a URL query string: it is built
from named columns only.

``capability`` and ``vendor`` are tenant-chosen text (a tenant names its own MCP
servers and tools): untrusted. They are capped at ``MAX_NAME_LENGTH``
characters here, and a consumer (the EE Console) must render them as plain text
only, never as markup or a link.

The switch is read from the org's active config ``tools`` section, T3's schema:
``tools.managed.enabled`` (default ON) and ``tools.managed.workspaces.<id>`` (a
boolean override of the org's switch for one workspace).
"""

import base64
import binascii
import json
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal

from django.db.models import Q
from django.db.models.fields.json import KeyTextTransform

from agentcc.models.api_key import AgentccAPIKey
from agentcc.models.mcp_tool_call import AgentccToolCall
from agentcc.models.org_config import AgentccOrgConfig
from agentcc.models.request_log import AgentccRequestLog

DEFAULT_LIMIT = 50
MAX_LIMIT = 200

PENDING = "pending"
BOOKED = "booked"
PRICED = "priced"
PRICE_UNKNOWN = "price_unknown"
BYO = "byo"
MANAGED = "managed"
BYOK = "byok"
# A managed call the gateway could not price: its cost_source says so, or
# states nothing.
_UNPRICED_SOURCES = frozenset({"", "unpriced", "unknown"})


class UsageQueryError(ValueError):
    """A request the route refuses with 400; the message names the field."""

    def __init__(self, attr: str, message: str):
        super().__init__(message)
        self.attr = attr
        self.message = message


def is_booked(idempotency_keys) -> set:
    """The subset of ``idempotency_keys`` the ledger has booked. The default
    books nothing; the drain that books usage replaces this function."""
    return set()


@dataclass(frozen=True)
class Page:
    rows: list
    next_cursor: str | None


def parse_limit(raw) -> int:
    if raw is None:
        return DEFAULT_LIMIT
    if not isinstance(raw, str) or not raw.isascii() or not raw.isdigit():
        raise UsageQueryError("limit", f"limit must be a whole number 1..{MAX_LIMIT}.")
    limit = int(raw)
    if not 1 <= limit <= MAX_LIMIT:
        raise UsageQueryError("limit", f"limit must be a whole number 1..{MAX_LIMIT}.")
    return limit


def parse_time(attr: str, raw) -> datetime | None:
    if raw is None:
        return None
    try:
        parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except (ValueError, AttributeError):
        raise UsageQueryError(attr, f"{attr} must be an ISO 8601 time.") from None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed


def encode_cursor(started_at: datetime, event_id: str) -> str:
    raw = json.dumps(
        [started_at.astimezone(UTC).isoformat(), event_id],
        separators=(",", ":"),
    )
    return base64.urlsafe_b64encode(raw.encode()).decode().rstrip("=")


def decode_cursor(cursor: str) -> tuple[datetime, str]:
    bad = UsageQueryError("cursor", "cursor is not one this route gave.")
    try:
        padded = cursor + "=" * (-len(cursor) % 4)
        decoded = json.loads(
            base64.urlsafe_b64decode(
                padded.encode(),
            )
        )
        stamp, event_id = decoded
        if not isinstance(stamp, str) or not isinstance(event_id, str) or not event_id:
            raise bad
        at = datetime.fromisoformat(stamp)
    except (ValueError, TypeError, binascii.Error, UnicodeError):
        raise bad from None
    if at.tzinfo is None:
        raise bad
    return at, event_id


def _cost_usd(micros) -> str:
    return str(
        (Decimal(int(micros or 0)) / Decimal(1_000_000)).quantize(Decimal("0.000001"))
    )


def _charge_state(call) -> str:
    if call.credential_type == BYOK:
        return BYO
    if (call.cost_source or "") in _UNPRICED_SOURCES:
        return PRICE_UNKNOWN
    return PRICED


# T2's gateway logs a settled managed tool call (a REST capability call) on its
# request-log row, in these metadata keys. ``tool_settlement_id`` is the
# settlement record's idempotency key (``tool:<attempt id>``): the key the
# ledger books by, so it is the row's key here.
SETTLEMENT_KEY = "tool_settlement_id"


def _micros_to_usd(micros) -> str:
    return str(
        (Decimal(int(micros or 0)) / Decimal(1_000_000)).quantize(Decimal("0.000001"))
    )


def _usd(text) -> str:
    try:
        return str(Decimal(str(text)).quantize(Decimal("0.000001")))
    except (ArithmeticError, ValueError):
        return "0.000000"


def _charge_state(credential_type: str, cost_source: str) -> str:  # type: ignore[no-redef]
    if credential_type == BYOK:
        return BYO
    if (cost_source or "") in _UNPRICED_SOURCES:
        return PRICE_UNKNOWN
    return PRICED


def _tool_call_record(call) -> dict:
    """A row source: an MCP tool call (``AgentccToolCall``). It carries no sku
    or units of its own, so those are null and 1 call."""
    credential = BYOK if call.credential_type == BYOK else MANAGED
    record = {
        "at": call.started_at,
        "key": call.event_id,
        "capability": call.tool,
        "vendor": call.server_id,
        "sku": None,
        "units": 1,
        "unit": "call",
        "cost_usd": _micros_to_usd(call.billed_cost_micros),
        "cost_source": call.cost_source or "",
        "charge_state": _charge_state(credential, call.cost_source),  # type: ignore[call-arg]
        "credential_type": credential,
    }
    if call.agent_run_id:
        record["agent_run_id"] = call.agent_run_id
    if call.session_id:
        record["conversation_id"] = call.session_id
    return record


def _request_log_record(log) -> dict:
    """A row source: a REST capability call, as T2 logs it on the request log's
    metadata (``tool_*`` keys). The log has no unit, so ``unit`` is null."""
    meta = log.metadata if isinstance(log.metadata, dict) else {}
    credential = BYOK if meta.get("tool_credential_type") == BYOK else MANAGED
    cost_source = str(meta.get("tool_cost_source") or "")
    record = {
        "at": log.started_at,
        "key": str(meta[SETTLEMENT_KEY]),
        "capability": str(meta.get("tool_capability") or ""),
        "vendor": str(meta.get("tool_vendor") or ""),
        "sku": str(meta["tool_sku"]) if meta.get("tool_sku") else None,
        "units": str(meta["tool_units"]) if meta.get("tool_units") else None,
        "unit": None,
        "cost_usd": _usd(meta.get("tool_cost_usd")),
        "cost_source": cost_source,
        "charge_state": _charge_state(credential, cost_source),  # type: ignore[call-arg]
        "credential_type": credential,
    }
    if log.session_id:
        record["conversation_id"] = log.session_id
    return record


# Tenant-chosen names are untrusted text; a row carries at most this many characters of one.
MAX_NAME_LENGTH = 128


def _name(value) -> str:
    return str(value)[:MAX_NAME_LENGTH]


def _row(record: dict, workspace_id: str, booked: set) -> dict:
    row = {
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
    for optional in ("agent_run_id", "conversation_id", "deployment_id"):
        if record.get(optional):
            row[optional] = record[optional]
    return row


def usage_page(
    org, workspace, *, start=None, end=None, cursor=None, limit=DEFAULT_LIMIT
) -> Page:
    """One page of ``workspace``'s managed tool calls, oldest first, by
    (started_at, idempotency key), from both sources: MCP tool calls and the
    request log's REST capability calls."""
    at = key = None
    if cursor is not None:
        at, key = decode_cursor(cursor)

    key_ids = AgentccAPIKey.no_workspace_objects.filter(
        organization=org, workspace=workspace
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

    def bounded(qs, key_field):
        if start is not None:
            qs = qs.filter(started_at__gte=start)
        if end is not None:
            qs = qs.filter(started_at__lt=end)
        if cursor is not None:
            qs = qs.filter(
                Q(started_at__gt=at) | Q(started_at=at, **{key_field + "__gt": key})
            )
        return qs

    calls = bounded(calls, "event_id")
    logs = bounded(logs, "settlement")
    window = [
        _tool_call_record(c)
        for c in calls.order_by("started_at", "event_id")[: limit + 1]
    ] + [
        _request_log_record(log)
        for log in logs.order_by("started_at", "settlement")[: limit + 1]
    ]
    window.sort(key=lambda r: (r["at"], r["key"]))
    window = window[: limit + 1]
    page, more = window[:limit], len(window) > limit
    booked = set(is_booked({r["key"] for r in page}) or ()) if page else set()
    rows = [_row(r, str(workspace.pk), booked) for r in page]
    next_cursor = encode_cursor(page[-1]["at"], page[-1]["key"]) if more else None
    return Page(rows, next_cursor)


def settings_for(org, workspace) -> dict:
    """The org's managed-tools switch (default ON) and the workspace's
    override; ``enabled`` is the override when there is one, else the org's."""
    config = AgentccOrgConfig.no_workspace_objects.filter(
        organization=org, is_active=True, deleted=False
    ).first()
    tools = (
        config.tools if config is not None and isinstance(config.tools, dict) else {}
    )
    managed = tools.get("managed")
    org_enabled = managed.get("enabled") if isinstance(managed, dict) else None
    org_enabled = org_enabled if isinstance(org_enabled, bool) else True
    workspaces = managed.get("workspaces") if isinstance(managed, dict) else None
    override = (
        workspaces.get(str(workspace.pk)) if isinstance(workspaces, dict) else None
    )
    override = override if isinstance(override, bool) else None
    return {
        "workspace_id": str(workspace.pk),
        "org_enabled": org_enabled,
        "workspace_override": override,
        "enabled": org_enabled if override is None else override,
    }


AUDIT_SETTINGS_CHANGED = "agentcc.managed_tools.settings_changed"
_UNSET = object()


def parse_settings_change(body) -> dict:
    """The change a settings write asks for: ``enabled`` (a boolean, the
    org's switch) and/or ``workspace_override`` (a boolean, or null to clear
    the workspace's override). Anything else is refused, naming the field."""
    if not isinstance(body, dict) or not body:
        raise UsageQueryError("body", "send enabled and/or workspace_override.")
    unknown = sorted(set(body) - {"enabled", "workspace_override"})
    if unknown:
        raise UsageQueryError(unknown[0], f"{unknown[0]} is not a setting.")
    change = {}
    if "enabled" in body:
        if not isinstance(body["enabled"], bool):
            raise UsageQueryError("enabled", "enabled must be true or false.")
        change["enabled"] = body["enabled"]
    if "workspace_override" in body:
        value = body["workspace_override"]
        if value is not None and not isinstance(value, bool):
            raise UsageQueryError(
                "workspace_override", "workspace_override must be true, false or null."
            )
        change["workspace_override"] = value  # type: ignore[assignment]
    return change


def apply_settings_change(org, workspace, change: dict, person, credential) -> None:
    """Write ``change`` as a new active org config version and audit it,
    value-free: the person, the credential's public id, the workspace and the
    switches written; never an assertion."""
    from accounts.models.audit_log import AuditScope
    from agentcc.services.org_config_writer import write_config_version_with
    from tfc.utils.audit import log_audit

    def updater(config):
        tools = dict(config.tools) if isinstance(config.tools, dict) else {}
        managed = dict(tools.get("managed") or {})
        if "enabled" in change:
            managed["enabled"] = change["enabled"]
        if "workspace_override" in change:
            overrides = dict(managed.get("workspaces") or {})
            if change["workspace_override"] is None:
                overrides.pop(str(workspace.pk), None)
            else:
                overrides[str(workspace.pk)] = change["workspace_override"]
            if overrides:
                managed["workspaces"] = overrides
            else:
                managed.pop("workspaces", None)
        tools["managed"] = managed
        config.tools = tools

    write_config_version_with(
        org,
        updater,
        description="managed tools switch changed by an organization admin",
        user=person,
    )
    log_audit(
        organization=org,
        action=AUDIT_SETTINGS_CHANGED,
        scope=AuditScope.ORGANIZATION,
        target_id=workspace.pk,
        actor=person,
        metadata={
            "actor": "omega-ee",
            "service_credential": credential.api_key,
            "workspace": str(workspace.pk),
            **change,
        },
    )
