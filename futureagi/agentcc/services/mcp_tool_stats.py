"""Per-tool MCP stats for the Tools list, from the org's own tool-call log.

The gateway's in-memory tool counters reset when it restarts and are not kept
per organization, so the Tools list reads the calls the app stored instead
(``AgentccToolCall``, the table Logs > Tool calls reads), over the last
``WINDOW_DAYS`` days.

A stored call counts for a listed tool by its server and upstream name: the
``tool`` column holds the name the client called, and a virtual server can
expose a tool under another name. Counts and recency include gateway refusals;
the error rate is dispatched failures divided by all attempts.
"""

import datetime

import structlog
from django.db import DatabaseError, transaction
from django.db.models import Avg, Count, Max, Q
from django.utils import timezone

from agentcc.models import AgentccToolCall
from tfc.temporal.common.db_limits import local_limits

logger = structlog.get_logger(__name__)

WINDOW_DAYS = 30
# The Tools list waits this long for the counts at most.
READ_LIMIT_MS = 3_000

Outcome = AgentccToolCall.Outcome
# Dispatched calls can fail with the tool's own error, a transport error, or
# a timeout. Cancelled and denied outcomes count as attempts, not errors.
ERROR_OUTCOMES = (Outcome.IS_ERROR, Outcome.ERROR, Outcome.TIMEOUT)


def with_tool_stats(organization, tools, *, user_id=None):
    """``tools`` with ``stats`` set on each item, replacing any the gateway
    sent. ``user_id`` counts that person's calls alone, for a reader who sees
    no others in the tool-call log. One grouped query for the whole list, none
    for an empty one. A tool the gateway names without its server or upstream
    name gets no ``stats``, and neither does any when the read fails or takes
    longer than ``READ_LIMIT_MS``: not known is not zero."""
    server_ids = {tool["server_id"] for tool in tools if tool.get("server_id")}
    if not server_ids:
        return tools
    calls = AgentccToolCall.objects.filter(
        organization=organization,
        server_id__in=server_ids,
        started_at__gte=timezone.now() - datetime.timedelta(days=WINDOW_DAYS),
    )
    if user_id is not None:
        calls = calls.filter(user_id=user_id)
    try:
        with (
            transaction.atomic(),
            local_limits(statement_ms=READ_LIMIT_MS, lock_ms=READ_LIMIT_MS),
        ):
            usage = _usage(calls)
    except DatabaseError as exc:
        logger.warning(
            "mcp_tool_stats_read_failed",
            organization_id=str(organization.pk),
            error_type=type(exc).__name__,
        )
        return tools
    return [
        {
            **tool,
            "stats": usage.get((tool["server_id"], tool["upstream_name"])) or _stats(),
        }
        if tool.get("server_id") and tool.get("upstream_name")
        else tool
        for tool in tools
    ]


def _usage(calls):
    """Per (server id, upstream name): the stats of ``calls``.

    Their organization and start-time filter is served by the tool-call
    table's ``agentcc_tc_org_started_idx`` (organization, -started_at)."""
    denied = Q(outcome=Outcome.DENIED)
    rows = (
        calls.exclude(upstream_tool="")
        .values("server_id", "upstream_tool")
        .annotate(
            call_count=Count("id"),
            error_count=Count(
                "id", filter=Q(dispatched=True, outcome__in=ERROR_OUTCOMES)
            ),
            denied_count=Count("id", filter=denied),
            # Keep gateway refusals out of the latency average.
            avg_latency_ms=Avg("latency_ms", filter=~denied),
            last_called=Max("started_at"),
        )
        .order_by()
    )
    return {
        (row["server_id"], row["upstream_tool"]): _stats(
            calls=row["call_count"],
            errors=row["error_count"],
            denied=row["denied_count"],
            avg_latency_ms=row["avg_latency_ms"],
            last_called=row["last_called"],
        )
        for row in rows
    }


def _stats(*, calls=0, errors=0, denied=0, avg_latency_ms=None, last_called=None):
    return {
        "call_count": calls,
        "error_count": errors,
        "denied_count": denied,
        "avg_latency_ms": (
            round(avg_latency_ms, 2) if avg_latency_ms is not None else None
        ),
        "error_rate": round(errors / calls, 4) if calls else 0,
        "last_called": last_called.isoformat() if last_called else None,
        "window_days": WINDOW_DAYS,
    }
