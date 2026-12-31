"""Run summaries of Observe projects: runs, errors, latency, estimated USD.

One read shared by the Deployments list, the deployment Runs tab and the agent
record. The caller resolves which projects the request may see; this module
only reads ClickHouse, in one statement for any number of projects.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from django.utils import timezone

from tracer.services.public_query.service import _execute
from tracer.services.trajectdb.query_builders.run_summary import (
    RunSummaryQueryBuilderV2,
    run_summary_rows,
)

RUN_SUMMARY_WINDOWS: dict[str, timedelta] = {
    "24h": timedelta(hours=24),
    "7d": timedelta(days=7),
    "30d": timedelta(days=30),
}
DEFAULT_RUN_SUMMARY_WINDOW = "24h"
MAX_RUN_SUMMARY_PROJECTS = 50
COST_SOURCE = "traces"


@dataclass(frozen=True)
class RunSummaryWindow:
    name: str
    start: datetime
    end: datetime


def resolve_window(name: str) -> RunSummaryWindow:
    """The rolling window ``name`` ending now (whole seconds, UTC).

    Raises ``KeyError`` for a name outside ``RUN_SUMMARY_WINDOWS``.
    """

    length = RUN_SUMMARY_WINDOWS[name]
    end = timezone.now().astimezone(UTC).replace(microsecond=0)
    return RunSummaryWindow(name=name, start=end - length, end=end)


def _iso(value: datetime | None) -> str | None:
    if value is None:
        return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=UTC)
    return value.astimezone(UTC).isoformat().replace("+00:00", "Z")


def _summary(project_id: str, window: RunSummaryWindow, row: dict | None) -> dict:
    runs = int((row or {}).get("runs") or 0)
    errors = int((row or {}).get("errors") or 0) if runs else 0
    usd_span_count = int((row or {}).get("usd_span_count") or 0) if runs else 0
    return {
        "project_id": project_id,
        "window": window.name,
        "window_start": _iso(window.start),
        "window_end": _iso(window.end),
        "runs": runs,
        "errors": errors,
        "error_rate": (errors / runs) if runs else None,
        "latency_ms": (
            {"p50": row["latency_p50"], "p95": row["latency_p95"]}
            if row is not None and runs
            else None
        ),
        "cost": (
            {"estimated_usd": float(row["usd_total"]), "source": COST_SOURCE}
            if row is not None and usd_span_count
            else None
        ),
        "last_run_at": _iso(row["last_run_at"]) if row is not None and runs else None,
    }


def project_run_summaries(
    project_ids: list[str], window: RunSummaryWindow
) -> list[dict[str, Any]]:
    """One summary per project id, in the given order, from one statement.

    A project without a run in the window is present with zero counts and
    null rate, latency, estimated USD and last run.
    """

    project_ids = [str(project_id) for project_id in project_ids]
    if not project_ids:
        return []
    query, params = RunSummaryQueryBuilderV2(
        project_ids=project_ids,
        window_start=window.start,
        window_end=window.end,
    ).build_run_summary()
    found = _execute(query, params, max_result_rows=len(project_ids))
    rows = {str(row["project_id_text"]): row for row in run_summary_rows(found)}
    return [
        _summary(project_id, window, rows.get(project_id)) for project_id in project_ids
    ]
