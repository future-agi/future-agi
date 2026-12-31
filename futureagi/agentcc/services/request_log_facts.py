"""What the gateway recorded about a request, kept in the log row's metadata.

A gateway log entry carries typed facts beside the caller's own metadata: the
agent context (``x-agentcc-run-id`` and the other agent headers), why the
request failed and which routing policy variant served it. Ingestion stores them
together under one key that only it writes, so a caller's own property named
``error_category`` neither reads as the gateway's nor is lost, and the GIN index
on ``metadata`` serves every filter on them.

A row stored before the facts were kept has no such key. Its agent context was
not recorded, which is not the same as a request that sent none.

Ingestion, the log filters, the serializers, the runs list and the analytics all
read the shape from here.
"""

from typing import Any

from django.db.models import Case, Count, Max, Min, Q, TextField, Value, When
from django.db.models.fields.json import KeyTextTransform, KeyTransform
from django.db.models.functions import Coalesce

FACTS_KEY = "gateway_log"

AGENT_TEXT_FIELDS = (
    "agent_id",
    "agent_version",
    "framework",
    "run_id",
    "parent_run_id",
    "root_run_id",
    "task_id",
    "trace_id",
    "workflow",
    "step",
    "step_source",
    "env",
    "budget_scope",
)
AGENT_STEPS = (
    "plan",
    "act",
    "tool",
    "extract",
    "verify",
    "reflect",
    "memory",
    "coordinate",
    "summarize",
    "final",
    "other",
)
ERROR_FIELDS = ("error_category", "error_source", "error_code")

DENIED = "denied"
# The categories of a request the gateway itself refused.
REFUSED_CATEGORIES = (DENIED, "budget", "rate_limit")
# A denied MCP tool call as its projection has always marked itself.
_DENIED_TOOL_CALL = {"request_kind": "mcp_tool_call", "error_category": DENIED}

# The gateway marks a request that carried an agent context with this key, which
# a caller cannot set.
_AGENT_TAGGED = {"agent_tagged": "true"}

# The gateway's own ids are at most 128 characters. A longer value is left out
# rather than cut: two runs cut to one id would read as the same run.
MAX_FACT_LENGTH = 255


def _text(value: Any) -> str:
    if not isinstance(value, str) or len(value) > MAX_FACT_LENGTH or "\x00" in value:
        return ""
    try:
        value.encode()
    except UnicodeEncodeError:
        return ""
    return value


def _dict(value: Any) -> dict:
    return value if isinstance(value, dict) else {}


def agent_facts(agent: Any) -> dict[str, Any]:
    """The agent context to store, from a log entry's ``agent`` block."""
    agent = _dict(agent)
    stored: dict[str, Any] = {
        field: value
        for field in AGENT_TEXT_FIELDS
        if (value := _text(agent.get(field)))
    }
    turn = agent.get("turn")
    if isinstance(turn, int) and not isinstance(turn, bool):
        stored["turn"] = turn
    return stored


def entry_facts(entry: dict) -> dict[str, Any]:
    """The facts to store for one gateway log entry; empty when it has none."""
    facts: dict[str, Any] = {}
    if agent := agent_facts(entry.get("agent")):
        facts["agent"] = agent
    for field in ERROR_FIELDS:
        if value := _text(entry.get(field)):
            facts[field] = value
    attempts = entry.get("attempts")
    classes = dict.fromkeys(
        value
        for attempt in (attempts if isinstance(attempts, list) else [])
        if (value := _text(_dict(attempt).get("error_class")))
    )
    if classes:
        facts["error_classes"] = list(classes)
    routing = _dict(entry.get("routing"))
    for field in ("policy_variant", "policy_version"):
        if value := _text(routing.get(field)):
            facts[field] = value
    return facts


def with_facts(metadata: dict, facts: dict[str, Any]) -> dict:
    """``metadata`` with the facts as its only value under their key."""
    kept = {key: value for key, value in metadata.items() if key != FACTS_KEY}
    return {**kept, FACTS_KEY: facts} if facts else kept


# --- reading one row ---------------------------------------------------------


def read_facts(metadata: Any) -> dict[str, Any]:
    return _dict(_dict(metadata).get(FACTS_KEY))


def agent_context_of(metadata: Any) -> dict[str, Any]:
    return _dict(read_facts(metadata).get("agent"))


def agent_recorded(metadata: Any) -> bool | None:
    """Whether the row holds its request's agent context.

    False for a request that sent one before it was kept; None for a request
    the gateway did not mark as an agent's.
    """
    if agent_context_of(metadata):
        return True
    return False if _dict(metadata).get("agent_tagged") == "true" else None


def error_fact_of(metadata: Any, field: str) -> str | None:
    """One of ERROR_FIELDS; a caller's own property of that name is not one."""
    value = read_facts(metadata).get(field)
    if value:
        return value  # type: ignore[no-any-return]  # stored as text
    metadata = _dict(metadata)
    if all(metadata.get(key) == wanted for key, wanted in _DENIED_TOOL_CALL.items()):
        return metadata.get(field)  # type: ignore[no-any-return]  # stored as text
    return None


# --- SQL ---------------------------------------------------------------------


def facts_q(facts: dict[str, Any]) -> Q:
    """Rows that hold these facts, as containment the GIN index serves."""
    return Q(metadata__contains={FACTS_KEY: facts})


def agent_q(field: str, values) -> Q:
    """Rows whose agent ``field`` is one of ``values``."""
    match = Q()
    for value in values:
        match |= facts_q({"agent": {field: value}})
    return match


def error_class_q(values) -> Q:
    """Rows with at least one upstream attempt that failed in one of ``values``."""
    match = Q()
    for value in values:
        match |= facts_q({"error_classes": [value]})
    return match


def policy_variant_q(values) -> Q:
    match = Q()
    for value in values:
        match |= facts_q({"policy_variant": value})
    return match


def error_category_q(values) -> Q:
    """Failed requests by who stopped them; every value is one of ``values``."""
    match = Q()
    for value in values:
        match |= facts_q({"error_category": value})
        if value == DENIED:
            match |= Q(metadata__contains=_DENIED_TOOL_CALL)
    return match


def within_own_period(queryset):
    """The same rows, limited to the time they cover.

    For few rows the metadata index finds among many: a page of them, read in
    time order, could otherwise walk the organization's whole history to find
    the last one.
    """
    # The count keeps Postgres from answering the two times by that same walk.
    period = queryset.order_by().aggregate(
        rows=Count("id"), first=Min("started_at"), last=Max("started_at")
    )
    if period["first"] is None:
        return queryset.none()
    return queryset.filter(
        started_at__gte=period["first"], started_at__lte=period["last"]
    )


def agent_text(field: str) -> KeyTextTransform:
    """The agent ``field`` of a row as text; NULL when the row has none."""
    return KeyTextTransform(
        field, KeyTransform("agent", KeyTransform(FACTS_KEY, "metadata"))
    )


def error_category_expression(missing: str) -> Coalesce:
    """The row's error category, or ``missing`` when none was recorded."""
    return Coalesce(
        KeyTextTransform("error_category", KeyTransform(FACTS_KEY, "metadata")),
        Case(
            When(metadata__contains=_DENIED_TOOL_CALL, then=Value(DENIED)),
            default=Value(missing),
            output_field=TextField(),
        ),
        output_field=TextField(),
    )


# A request that carried an agent context which was not kept.
UNRECORDED_AGENT_Q = Q(metadata__contains=_AGENT_TAGGED) & ~Q(
    metadata__has_key=FACTS_KEY
)
