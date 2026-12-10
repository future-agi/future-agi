"""Evaluate the spans of a continuous eval task that arrived in a past window.

Each window is a half-open interval ``[start, end)`` on arrival time, the clock
the task's ``continuous_cursor`` is kept on. Candidates are resolved the way the
reconciler resolves them (``resolve_desired_rows`` on an in-memory copy of the
task whose cursor is the window start and whose ceiling is the window end). A
span that already has any eval entry for the task and its eval configs, live or
soft-deleted, in any status, is left alone, so a result that was removed on
purpose is not recreated.

The command is a dry run unless ``--apply`` is given. It prints counts only.
It never saves the task and never writes ``continuous_cursor`` or ``last_run``;
the live task workflow claims and runs the pending entries it creates.
"""

from __future__ import annotations

import uuid
from copy import copy
from dataclasses import dataclass, field
from datetime import UTC, datetime

from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.db.models import Count

from tracer.models.eval_task import EvalTask, EvalTaskStatus, RowType, RunType
from tracer.models.observation_span import EvalLogger
from tracer.selectors.eval_tasks.row_resolver import resolve_desired_rows
from tracer.services.eval_tasks.entries import materialize_pending

DEFAULT_MAX_SPANS = 100
HARD_MAX_SPANS = 500
_ID_CHUNK = 1000


@dataclass
class _TaskPlan:
    task: EvalTask
    tag: str
    cursor0: datetime
    to_create: list[str] = field(default_factory=list)


def _tag(task_id) -> str:
    return str(task_id)[:8]


def _aware(value: datetime) -> datetime:
    return value if value.tzinfo is not None else value.replace(tzinfo=UTC)


def _parse_window(raw: str) -> tuple[datetime, datetime]:
    start_raw, sep, end_raw = raw.partition("/")
    if not sep:
        raise CommandError("A window must look like <startISO>/<endISO>.")
    try:
        start = _aware(datetime.fromisoformat(start_raw.strip()))
        end = _aware(datetime.fromisoformat(end_raw.strip()))
    except ValueError:
        raise CommandError("A window bound is not an ISO 8601 timestamp.") from None
    if start >= end:
        raise CommandError("A window must start before it ends.")
    return start, end


def _load_task(raw: str) -> EvalTask:
    try:
        task_id = uuid.UUID(str(raw))
    except ValueError:
        raise CommandError("A task id is not a valid UUID.") from None
    task = EvalTask.objects.filter(id=task_id).first()
    if task is None:
        raise CommandError(f"Task {_tag(task_id)}: not found.")
    return task


def _refusal(task: EvalTask) -> str | None:
    """Why the task cannot be backfilled, or None when it can."""
    if task.run_type != RunType.CONTINUOUS:
        return "run type is not continuous"
    if task.status != EvalTaskStatus.RUNNING:
        return "status is not running"
    if task.row_type != RowType.SPANS:
        return "row type is not spans"
    if not task.evals.exists():
        return "the task has no evals"
    if getattr(task, "sampling_policy", None):
        return "the task has a sampling policy"
    if task.continuous_cursor is None:
        return "the task has no continuous cursor"
    return None


def _already_attempted(task: EvalTask, ids: list[str]) -> set[str]:
    """Spans with any entry for the task and its eval configs.

    Soft-deleted entries count, and so does every status. Read from the primary,
    as the reconciler does.
    """
    config_ids = list(task.evals.values_list("id", flat=True))
    found: set[str] = set()
    for offset in range(0, len(ids), _ID_CHUNK):
        chunk = ids[offset : offset + _ID_CHUNK]
        found.update(
            str(span_id)
            for span_id in EvalLogger.all_objects.using("default")
            .filter(
                eval_task_id=str(task.id),
                custom_eval_config_id__in=config_ids,
                observation_span_id__in=chunk,
            )
            .values_list("observation_span_id", flat=True)
        )
    return found


class Command(BaseCommand):
    help = (
        "Create pending eval entries for spans of a running continuous eval task "
        "that arrived in the given half-open arrival-time window(s) [start, end). "
        "Spans that already have any entry for the task are skipped. Dry run "
        "unless --apply is given. Prints counts only."
    )

    def add_arguments(self, parser):
        parser.add_argument(
            "--task",
            action="append",
            required=True,
            help="Eval task UUID. Repeat for several tasks.",
        )
        parser.add_argument(
            "--window",
            action="append",
            required=True,
            help=(
                "Arrival-time window <startISO>/<endISO>, half-open [start, end), "
                "ending at or before the task's continuous cursor. Repeatable."
            ),
        )
        parser.add_argument(
            "--max-spans",
            type=int,
            default=DEFAULT_MAX_SPANS,
            help=(
                f"Most spans to create across all tasks and windows "
                f"(default {DEFAULT_MAX_SPANS}, at most {HARD_MAX_SPANS})."
            ),
        )
        parser.add_argument(
            "--apply",
            action="store_true",
            help="Create the pending entries. Without it nothing is written.",
        )

    def handle(self, *args, **options):
        max_spans = options["max_spans"]
        if not 1 <= max_spans <= HARD_MAX_SPANS:
            raise CommandError(f"--max-spans must be between 1 and {HARD_MAX_SPANS}.")
        windows = [_parse_window(raw) for raw in options["window"]]
        task_ids = list(dict.fromkeys(str(raw).strip() for raw in options["task"]))

        plans = [self._plan_task(_load_task(raw), windows) for raw in task_ids]
        total = sum(len(plan.to_create) for plan in plans)
        self.stdout.write(f"total to_create={total} max_spans={max_spans}")

        if not options["apply"]:
            note = " (exceeds --max-spans)" if total > max_spans else ""
            self.stdout.write(f"dry run: nothing written{note}")
            return
        if total > max_spans:
            raise CommandError(
                f"Aborted: to_create {total} exceeds --max-spans {max_spans}; "
                "nothing was written."
            )

        for plan in plans:
            if plan.to_create:
                with transaction.atomic():
                    submitted = materialize_pending(plan.task, list(plan.to_create))
                self.stdout.write(f"task {plan.tag}: entries submitted={submitted}")
        for plan in plans:
            self._report(plan)

    def _plan_task(self, task: EvalTask, windows) -> _TaskPlan:
        tag = _tag(task.id)
        reason = _refusal(task)
        if reason is not None:
            raise CommandError(f"Task {tag}: refused, {reason}.")
        plan = _TaskPlan(task=task, tag=tag, cursor0=task.continuous_cursor)
        seen: set[str] = set()
        for start, end in windows:
            if end > plan.cursor0:
                raise CommandError(
                    f"Task {tag}: refused, window ends after the continuous "
                    "cursor; the live loop owns that range."
                )
            if task.start_time is not None and start < task.start_time:
                raise CommandError(
                    f"Task {tag}: refused, window starts before the task start."
                )
            # An in-memory copy: the cursor is the window floor and the ceiling
            # is the window end. It is never saved.
            resolver_task = copy(task)
            resolver_task.continuous_cursor = start
            resolved = resolve_desired_rows(resolver_task, ceiling=end)
            covered = resolved.covered_through
            if resolved.full_state or (covered is not None and _aware(covered) < end):
                raise CommandError(
                    f"Task {tag}: refused, the window is too dense to resolve "
                    "in one pass; use a shorter window."
                )
            matched = list(dict.fromkeys(str(value) for value in resolved.matched_ids))
            already = _already_attempted(task, matched)
            fresh = [
                span_id
                for span_id in matched
                if span_id not in already and span_id not in seen
            ]
            seen.update(fresh)
            plan.to_create.extend(fresh)
            self.stdout.write(
                f"task {tag} window {start.isoformat()}/{end.isoformat()}: "
                f"matched={len(matched)} already={len(already)} "
                f"to_create={len(fresh)}"
            )
        return plan

    def _report(self, plan: _TaskPlan) -> None:
        current = EvalTask.objects.get(id=plan.task.id).continuous_cursor
        if current == plan.cursor0:
            cursor_line = "unchanged"
        elif current is not None and current > plan.cursor0:
            cursor_line = "advanced by the live loop"
        else:
            cursor_line = "MOVED BACKWARD"
        self.stdout.write(f"task {plan.tag}: continuous_cursor {cursor_line}")
        counts = {
            row["status"]: row["n"]
            for row in EvalLogger.objects.using("default")
            .filter(eval_task_id=str(plan.task.id))
            .values("status")
            .annotate(n=Count("id"))
        }
        summary = " ".join(f"{status}={counts[status]}" for status in sorted(counts))
        self.stdout.write(f"task {plan.tag}: entry status counts {summary or 'none'}")
