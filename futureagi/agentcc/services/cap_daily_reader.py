"""Read-only daily cap counters for one organization.

The gateway's Redis ledger holds what each daily model-spend cap level admitted
and holds on a UTC day; it is read once through the gateway client. This module
adds what the gateway does not know: the org's configured levels and their
limits in micros (converted as the gateway converts them), and how many calls
the request log recorded as refused at each level that day.

It only reads. No write reaches the gateway, the ledger or the database, and a
gateway that cannot answer is an error, never zeros.
"""

import math
from datetime import UTC, date, datetime, timedelta

from django.db.models import Count, Max
from django.db.models.fields.json import KeyTextTransform

from agentcc.contracts.gateway_admin import AdmissionCapConfig, BudgetsConfig
from agentcc.models import AgentccRequestLog
from agentcc.models.org_config import AgentccOrgConfig
from agentcc.services.cap_ledger_status import caps_enabled
from agentcc.services.gateway_client import get_gateway_client

MAX_DAYS_BACK = 7
REFUSAL_CODE = "org_budget_exceeded"
LEVEL_KINDS = {"agent:": "agent", "key_id:": "key"}
_MICROS_PER_USD = 1_000_000
_MAX_MICROS = (2**63 - 1) // 2


class InvalidCapDay(ValueError):
    """The day is not one UTC day, today or up to MAX_DAYS_BACK days back."""


class CapStateUnavailable(Exception):
    """The gateway could not give the day's counters, or gave malformed ones."""


def parse_day(text, *, today=None):
    """The UTC day named by ``YYYY-MM-DD``, as the gateway validates it."""
    if not isinstance(text, str) or len(text) != 10:
        raise InvalidCapDay(text)
    try:
        day = date.fromisoformat(text)
    except ValueError:
        raise InvalidCapDay(text) from None
    if day.isoformat() != text:
        raise InvalidCapDay(text)
    today = today or datetime.now(UTC).date()
    if day > today or day < today - timedelta(days=MAX_DAYS_BACK):
        raise InvalidCapDay(text)
    return day


def usd_to_micros(usd):
    """A cap limit in whole micros, as the gateway's billing.SpendCapMicros.

    Zero is unset; a value that is not a finite positive number, or rounds to
    zero micros, is no cap. Rounds half up, in the same float operations.
    """
    if (
        isinstance(usd, bool)
        or not isinstance(usd, (int, float))
        or not math.isfinite(usd)
        or usd <= 0
    ):
        return 0
    scaled = usd * _MICROS_PER_USD * 1e6
    rounded = math.floor(scaled)
    if scaled - rounded >= 0.5:
        rounded += 1
    micros = min(math.floor(rounded / 1e6 + 0.5), _MAX_MICROS)
    return micros if micros > 0 else 0


def _kind(level):
    for prefix, kind in LEVEL_KINDS.items():
        if level.startswith(prefix) and len(level) > len(prefix):
            return kind
    return None


def _count(value):
    """A non-negative whole number the gateway answered, never a float or text."""
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise CapStateUnavailable("malformed counter")
    return value


def _gateway_levels(answer, day):
    if (
        not isinstance(answer, dict)
        or answer.get("day") != day.isoformat()
        or answer.get("day_boundary") != "UTC"
        or not isinstance(answer.get("levels"), list)
    ):
        raise CapStateUnavailable("malformed answer")
    levels = {}
    for row in answer["levels"]:
        if not isinstance(row, dict) or not isinstance(row.get("level"), str):
            raise CapStateUnavailable("malformed level")
        level = row["level"]
        activated = row.get("activated_at")
        if level in levels or not (activated is None or isinstance(activated, str)):
            raise CapStateUnavailable("malformed level")
        parsed = {
            "admitted_micros": _count(row.get("admitted_micros")),
            "held_micros": _count(row.get("held_micros")),
            "limit_micros": _count(row.get("limit_micros")),
            "activated_at": activated,
        }
        # A level kind this reader does not know is not reported.
        if _kind(level) is not None:
            levels[level] = parsed
    return levels


def _configured_levels(organization_id):
    """(enabled, revision, {level: (limit micros, activated_at)}) of the active
    saved config; an org with none has no configured level."""
    config = AgentccOrgConfig.no_workspace_objects.filter(
        organization_id=organization_id, is_active=True, deleted=False
    ).first()
    if config is None:
        return False, 0, {}
    budgets = BudgetsConfig._normalize_input_aliases(config.budgets or {})  # type: ignore[operator]
    if not isinstance(budgets, dict):
        return False, 0, {}
    revision = budgets.get("policy_revision")
    revision = revision if isinstance(revision, int) and revision > 0 else 0
    levels = {}
    for name, prefix in (("agents", "agent:"), ("key_ids", "key_id:")):
        caps = budgets.get(name)
        for identity, cap in caps.items() if isinstance(caps, dict) else ():
            if not isinstance(cap, dict):
                continue
            cap = AdmissionCapConfig._normalize_input_aliases(dict(cap))  # type: ignore[operator]
            activated = cap.get("activated_at")
            levels[prefix + str(identity)] = (
                usd_to_micros(cap.get("limit")),
                activated if isinstance(activated, str) else None,
            )
    return caps_enabled(config), revision, levels


def _refusals(organization_id, day, levels):
    """{level: (count, last refused at)} from one aggregate over the request log
    for the UTC day: this org's rows refused with the cap code at that level."""
    start = datetime(day.year, day.month, day.day, tzinfo=UTC)
    rows = (
        AgentccRequestLog.no_workspace_objects.filter(
            organization_id=organization_id,
            deleted=False,
            started_at__gte=start,
            started_at__lt=start + timedelta(days=1),
        )
        .annotate(
            refusal_code=KeyTextTransform("error_code", "metadata"),
            refused_level=KeyTextTransform("budget_exceeded_level", "metadata"),
        )
        .filter(refusal_code=REFUSAL_CODE, refused_level__in=list(levels))
        .order_by()
        .values("refused_level")
        .annotate(refusals=Count("id"), last=Max("started_at"))
    )
    return {row["refused_level"]: (row["refusals"], row["last"]) for row in rows}


def _utc_text(moment):
    return moment.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ") if moment else None


def read_cap_daily(organization_id, day):
    """The org's cap levels for the UTC ``day``: one gateway read and one
    aggregate over the request log, however many levels there are."""
    try:
        answer = get_gateway_client().get_cap_daily(
            str(organization_id), day.isoformat()
        )
    except Exception as error:  # noqa: BLE001 - any gateway failure is "unavailable"
        raise CapStateUnavailable("gateway unavailable") from error
    gateway = _gateway_levels(answer, day)
    enabled, revision, configured = _configured_levels(organization_id)
    names = sorted({*configured, *gateway})
    refused = _refusals(organization_id, day, names) if names else {}
    rows = []
    for level in names:
        counters = gateway.get(level, {})
        limit, configured_activation = configured.get(level, (None, None))
        count, last = refused.get(level, (0, None))
        rows.append(
            {
                "level": level,
                "kind": _kind(level),
                "limit_micros": limit,
                "admitted_micros": counters.get("admitted_micros", 0),
                "held_micros": counters.get("held_micros", 0),
                "activated_at": counters.get("activated_at") or configured_activation,
                "refusals": count,
                "last_refusal_at": _utc_text(last),
            }
        )
    return {
        "day": day.isoformat(),
        "enabled": enabled,
        "revision": revision,
        "levels": rows,
    }
