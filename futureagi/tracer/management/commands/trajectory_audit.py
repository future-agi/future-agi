"""Report-only reference audit of the trajectory item store.

Samples recent ``items_v1`` spans (up to 2,000 per partition bucket) and counts
referenced items that are missing (dangling pointers), or whose newest copy is
older than the collector's reuse bound allows (over-age reuse). Prints counts
only and exits non-zero when it finds either.

It never changes data: every ClickHouse statement it sends is a SELECT, and it
opens no Redis connection. Trajectory items are never deleted; a soft-deleted
span keeps its items, so it can be restored.

After a restore, run it with ``--since <backup time>``; it should report 0.
On replicated ClickHouse the audit reads every replica; it refuses on a
topology it cannot read that way (more than one shard, a Distributed table,
or a cluster it cannot identify).

Project mode, ``--project <project uuid> [--max-spans <n>]``, audits the full
history of one project instead of a sample. It reads every day of
``start_time`` that holds a span of the project, newest first, with the same
missing and over-age checks, and counts the project's span, item and trace
rows on every replica. Every statement filters on the project and runs with
``readonly = 2`` and ``log_queries = 0`` under statement time, memory and read
limits. It never reads Postgres, so it also works for a project whose Postgres
row is gone; it opens no Redis connection and writes no file. It prints one
JSON line of counts. The output never holds the project id, a scope id or an
item hash, and no ClickHouse error text is printed; the ClickHouse driver's
loggers stay at WARNING during the run. ``--since`` cannot be combined with
``--project``. A missing item whose every reference that day comes from a span
created less than 15 minutes before the run started is counted as
``missing_unsettled``: its item may still be replicating, so it is not a
violation. There is no option that changes data.

Project mode exit codes: 0 for ``ok`` (every day read, no violation, whatever
``missing_unsettled`` is) or ``absent`` (the item store is not installed); 1
for ``violations``; 2 for ``refused`` (topology or usage); 3 for ``partial``
(``--max-spans``, the per-day key limit or the run time budget was reached
first, with no violation found); 4 for ``error`` (a ClickHouse error or
limit).
"""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime
from typing import Any

from django.core.management.base import BaseCommand, CommandError

from tracer.services.clickhouse.v2.trajectory_lifecycle import (
    PROJECT_MAX_SPANS,
    run_audit,
    run_project_audit,
)

# Project mode: exit code per status; ``ok`` and ``absent`` exit 0.
PROJECT_EXIT_CODES = {"violations": 1, "refused": 2, "partial": 3, "error": 4}
PROJECT_USAGE_REFUSAL = {
    "mode": "project",
    "status": "refused",
    "reason": "invalid_arguments",
}


def _since_us(value: str) -> int:
    try:
        moment = datetime.fromisoformat(value)
    except ValueError:
        raise CommandError("--since must be an ISO 8601 timestamp") from None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)
    return int(moment.timestamp() * 1_000_000)


def _project_id(value: Any) -> str | None:
    """The project UUID in lowercase dashed form, or None when it is not one."""
    if value is None:
        return None
    try:
        return str(uuid.UUID(str(value)))
    except ValueError:
        return None


def _project_message(report: dict[str, Any]) -> str:
    """The error message for a non-zero exit; counts and reason codes only."""
    status = report.get("status")
    if status == "violations":
        message = f"{report['violations']} trajectory item reference violation(s)"
        if not report.get("complete"):
            message += "; not every window was read"
        return message
    if status == "partial":
        return "trajectory audit stopped before every window was read"
    if status == "refused":
        return f"trajectory audit refused: {report.get('reason')}"
    return f"trajectory audit failed: {report.get('reason')}"


class Command(BaseCommand):
    help = (
        "Count missing or over-age trajectory item references (report only; "
        "changes no data)."
    )

    def add_arguments(self, parser):
        parser.add_argument(
            "--since",
            help="Audit spans created at or after this ISO 8601 time "
            "(default: the last two days).",
        )
        parser.add_argument(
            "--project",
            help="Audit the full history of this project (a project UUID). "
            "Prints counts only.",
        )
        parser.add_argument(
            "--max-spans",
            type=int,
            help="With --project: span rows to read before the run stops as "
            f"partial (default: {PROJECT_MAX_SPANS:,}).",
        )

    def handle(self, *args, **options):
        if options.get("project") is not None or options.get("max_spans") is not None:
            self._handle_project(options)
            return
        since = _since_us(options["since"]) if options.get("since") else None
        report = run_audit(since_us=since)
        self.stdout.write(json.dumps(report, sort_keys=True))
        if report.get("status") == "refused":
            raise CommandError(f"trajectory audit refused: {report.get('reason')}")
        if report.get("violations"):
            raise CommandError(
                f"{report['violations']} trajectory item reference violation(s)"
            )

    def _handle_project(self, options: dict[str, Any]) -> None:
        """Project mode. The project id is never written to output or errors."""
        project = _project_id(options.get("project"))
        max_spans = options.get("max_spans")
        problem = None
        if options.get("project") is None:
            problem = "--max-spans needs --project"
        elif project is None:
            problem = "invalid --project"
        elif options.get("since") is not None:
            problem = "--since cannot be used with --project"
        elif max_spans is not None and max_spans < 1:
            problem = "--max-spans must be at least 1"
        if problem is not None or project is None:
            self.stdout.write(json.dumps(PROJECT_USAGE_REFUSAL, sort_keys=True))
            raise CommandError(problem or "invalid --project", returncode=2)
        report = run_project_audit(project, max_spans=max_spans)
        self.stdout.write(json.dumps(report, sort_keys=True))
        status = report.get("status")
        if status in ("ok", "absent"):
            return
        raise CommandError(
            _project_message(report),
            returncode=PROJECT_EXIT_CODES.get(str(status), 4),
        )
