"""Workspace email alerts when continuous evals are blocked by plan limits or credits.

Runs on a 15-minute Temporal schedule and sends at most one email per
(workspace, cause) per 7-day window; a reminder goes out only when the cause
blocked an eval in the current tick's window. Separate causes (rate limit vs
insufficient credits) notify independently. Durable notification state lives
in Postgres (``WorkspaceEvalBlockNotification``), never cache.
"""

from __future__ import annotations

import json
from collections import defaultdict
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID

import structlog
from django.conf import settings
from django.db.models import Q
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from accounts.models.organization_membership import OrganizationMembership
from accounts.models.workspace import (
    Workspace,
    WorkspaceMembership,
    seat_admits_workspace_admin,
)
from tfc.constants.api_calls import APICallStatusChoices
from tfc.constants.levels import Level
from tfc.utils.email import email_delivery_configured, email_helper
from tfc.utils.email_unsubscribe import EVAL_BLOCKED_BY_PLAN
from tfc.utils.error_codes import get_usage_error_code
from tfc.utils.evaluation_denials import DENIAL_CODE_KEY
from tracer.models.eval_block_notification import (
    EvalBlockCause,
    WorkspaceEvalBlockNotification,
)
from tracer.models.eval_task import EvalTask, EvalTaskStatus, RunType
from tracer.models.observation_span import EvalEntryStatus, EvalLogger
from tracer.services.eval_tasks.run_entry import USAGE_LIMIT_SKIP

logger = structlog.get_logger(__name__)

FIRST_RUN_LOOKBACK = timedelta(minutes=15)
RENOTIFY_INTERVAL = timedelta(days=7)
SCAN_PAGE_SIZE = 1000
EMAIL_TEMPLATE = "billing/continuous_eval_blocked.html"
ALLOWED_LIMIT_WINDOWS = frozenset({"minute", "hour", "day", "month"})
DEFAULT_INTERNAL_ORG_NAMES = frozenset({"future agi", "futureagi"})
DEFAULT_INTERNAL_DOMAINS = frozenset({"futureagi.com"})
RATE_LIMIT_CODES = frozenset({"RATE_LIMITED"})
CREDIT_CODES = frozenset(
    {
        "FREE_TIER_LIMIT",
        "DEVELOPER_CREDITS_EXHAUSTED",
        "INSUFFICIENT_CREDITS",
        "BALANCE_EXHAUSTED",
    }
)


@dataclass(frozen=True)
class TaskBlockSummary:
    task_id: str
    task_name: str
    project_id: UUID
    project_name: str
    blocked_count: int
    first_blocked_at: datetime
    latest_blocked_at: datetime
    task_url: str

    @property
    def first_blocked_str(self) -> str:
        return self.first_blocked_at.strftime("%Y-%m-%d %H:%M UTC")

    @property
    def latest_blocked_str(self) -> str:
        return self.latest_blocked_at.strftime("%Y-%m-%d %H:%M UTC")


def _classify_code(code: Any) -> str | None:
    """Map a usage refusal code to an ``EvalBlockCause``, or None."""
    if not isinstance(code, str):
        return None
    normalized = code.strip().upper()
    if normalized in RATE_LIMIT_CODES:
        return EvalBlockCause.RATE_LIMIT
    if normalized in CREDIT_CODES:
        return EvalBlockCause.INSUFFICIENT_CREDITS
    return None


def _classify_composite_children(metadata: Any) -> str | None:
    """Return a cause when a composite eval's children were ALL refused by plan."""
    if not isinstance(metadata, dict):
        return None
    children = metadata.get("children")
    if not isinstance(children, list) or not children:
        return None

    causes: set[str] = set()
    for child in children:
        if not isinstance(child, dict) or child.get("status") != "failed":
            return None
        cause = _classify_code(child.get("error"))
        if cause is None:
            return None
        causes.add(cause)

    if len(causes) == 1:
        return next(iter(causes))
    return EvalBlockCause.INSUFFICIENT_CREDITS


def classify_eval_logger_block(entry: EvalLogger) -> str | None:
    """Classify an ``EvalLogger`` row into an ``EvalBlockCause``, or None."""
    if entry.status == EvalEntryStatus.SKIPPED:
        reason = entry.skipped_reason or ""
        prefix = f"{USAGE_LIMIT_SKIP}:"
        if not reason.startswith(prefix):
            return None
        rest = reason[len(prefix) :].strip()
        cause = _classify_code(rest.split(":", 1)[0])
        if cause is not None:
            return cause
        code = get_usage_error_code(ValueError(rest))
        if code == "RATE_LIMITED":
            return EvalBlockCause.RATE_LIMIT
        if code == "FREE_TIER_LIMIT":
            return EvalBlockCause.INSUFFICIENT_CREDITS
        return None

    metadata = entry.output_metadata
    if (entry.error or entry.status == EvalEntryStatus.ERRORED) and isinstance(
        metadata, dict
    ):
        cause = _classify_code(metadata.get(DENIAL_CODE_KEY))
        if cause is not None:
            return cause

    return _classify_composite_children(metadata)


def _rollout_cutoff() -> datetime | None:
    raw = getattr(settings, "EVAL_BLOCK_EMAIL_CUTOFF", None)
    if not raw:
        return None
    dt: datetime | None
    if isinstance(raw, datetime):
        dt = raw
    else:
        dt = parse_datetime(str(raw))
    if dt is None:
        return None
    if timezone.is_naive(dt):
        dt = timezone.make_aware(dt, UTC)
    return dt


def _first_run_floor(now: datetime) -> datetime:
    floor = now - FIRST_RUN_LOOKBACK
    cutoff = _rollout_cutoff()
    if cutoff is not None and cutoff > floor:
        return cutoff
    return floor


def _internal_domains() -> frozenset[str]:
    configured = getattr(settings, "EVAL_BLOCK_EMAIL_INTERNAL_DOMAINS", None)
    if configured:
        return frozenset(str(d).strip().lower() for d in configured if str(d).strip())
    return DEFAULT_INTERNAL_DOMAINS


def _is_internal_org(org) -> bool:
    """Skip internal / Future AGI organizations."""
    name = (getattr(org, "name", "") or "").strip().lower()
    display_name = (getattr(org, "display_name", "") or "").strip().lower()
    if name in DEFAULT_INTERNAL_ORG_NAMES or display_name in DEFAULT_INTERNAL_ORG_NAMES:
        return True

    internal_domains = _internal_domains()
    owners = list(
        OrganizationMembership.no_workspace_objects.select_related("user").filter(
            organization_id=org.id,
            is_active=True,
            user__is_active=True,
        )
    )
    owner_emails = [
        (m.user.email or "").strip().lower()
        for m in owners
        if m.level_or_legacy >= Level.OWNER and (m.user.email or "").strip()
    ]
    if not owner_emails:
        return False
    return all(
        email.rpartition("@")[2] in internal_domains
        for email in owner_emails
        if "@" in email
    )


def _org_plan_info(org_id: UUID) -> tuple[str | None, str | None]:
    """Return ``(plan_value, plan_label)`` for the org, or ``(None, None)``
    without the billing module. An org with no subscription row is on the
    free plan, as billing reads it."""
    try:
        from ee.usage.models.usage import PlanChoices
        from ee.usage.services.metering import get_cached_plan
    except ImportError:
        return None, None

    plan = get_cached_plan(str(org_id))
    try:
        label = PlanChoices(plan).label
    except ValueError:
        label = None
    return plan, label


def _is_enterprise_or_custom_plan(plan: str | None) -> bool:
    if not plan:
        return False
    try:
        from ee.usage.models.usage import PlanChoices
    except ImportError:
        return plan.lower() in ("enterprise", "custom")
    return plan in (PlanChoices.ENTERPRISE.value, PlanChoices.CUSTOM.value)


def _format_rate_limit_summary(
    org_id: UUID,
    workspace_id: UUID,
    since: datetime,
    plan_label: str | None,
) -> str | None:
    """Read real ``window`` and ``limit`` from the API call log; omit if absent."""
    try:
        from ee.usage.models.usage import APICallLog
    except ImportError:
        return None

    base_qs = APICallLog.all_objects.filter(
        organization_id=org_id,
        status=APICallStatusChoices.RATE_LIMITED.value,
        created_at__gte=since,
    ).order_by("-created_at")

    log = base_qs.filter(workspace_id=workspace_id).only("config").first()
    if log is None:
        log = base_qs.only("config").first()
    if log is None:
        return None

    cfg = log.config
    if isinstance(cfg, str):
        try:
            cfg = json.loads(cfg)
        except ValueError:
            return None
    if not isinstance(cfg, dict):
        return None

    window = cfg.get("window") or cfg.get("duration")
    limit = cfg.get("limit")
    if (
        not isinstance(window, str)
        or window not in ALLOWED_LIMIT_WINDOWS
        or not isinstance(limit, int)
        or isinstance(limit, bool)
        or limit <= 0
    ):
        return None

    unit = "eval" if limit == 1 else "evals"
    summary = f"{limit:,} {unit} per {window}"
    if plan_label:
        summary = f"{summary} on the {plan_label} plan"
    return summary


def resolve_workspace_recipients(
    workspace: Workspace,
    affected_project_creator_ids: set[UUID],
) -> list[str]:
    """Resolve active, deduped emails for org Owners, workspace Admins, and
    active project creators who are still active members of the workspace."""
    seen: dict[str, str] = {}

    def _add(email: str | None) -> None:
        cleaned = (email or "").strip()
        if not cleaned:
            return
        seen.setdefault(cleaned.lower(), cleaned)

    org_memberships = OrganizationMembership.no_workspace_objects.select_related(
        "user"
    ).filter(
        organization_id=workspace.organization_id,
        is_active=True,
        user__is_active=True,
    )
    for membership in org_memberships:
        if membership.level_or_legacy >= Level.OWNER:
            _add(membership.user.email)

    ws_memberships = list(
        WorkspaceMembership.no_workspace_objects.select_related("user").filter(
            workspace_id=workspace.id,
            is_active=True,
            user__is_active=True,
        )
    )
    active_ws_user_ids: dict[UUID, str] = {}
    for seat in ws_memberships:
        active_ws_user_ids[seat.user_id] = seat.user.email
        if seat_admits_workspace_admin(seat):
            _add(seat.user.email)

    for creator_id in affected_project_creator_ids:
        if creator_id in active_ws_user_ids:
            _add(active_ws_user_ids[creator_id])

    return sorted(seen.values(), key=str.lower)


def _subject_for(workspace_name: str, cause: str) -> str:
    if cause == EvalBlockCause.RATE_LIMIT:
        return f"Evals in {workspace_name} are paused by your plan's rate limit"
    return f"Evals in {workspace_name} stopped: out of credits"


def _candidate_logger_q() -> Q:
    return (
        Q(error=True)
        | Q(status=EvalEntryStatus.ERRORED)
        | Q(
            status=EvalEntryStatus.SKIPPED,
            skipped_reason__startswith=f"{USAGE_LIMIT_SKIP}:",
        )
        | Q(output_metadata__has_key="children")
    )


@dataclass
class _BlockedStats:
    count: int
    first: datetime
    latest: datetime

    def add(self, ts: datetime) -> None:
        self.count += 1
        self.first = min(self.first, ts)
        self.latest = max(self.latest, ts)


CauseBounds = dict[str, tuple[datetime, bool]]


def _scan_blocked(
    task_ids: list[str], bounds: CauseBounds
) -> dict[str, dict[str, _BlockedStats]]:
    """Per cause and task, the blocked rows updated after each cause's bound.

    Reads each task's rows from the earliest bound on, in ``(updated_at, id)``
    order a page at a time, over ``eval_logger_task_updated_idx``.
    """
    since = min(bound for bound, _ in bounds.values())
    blocked: dict[str, dict[str, _BlockedStats]] = defaultdict(dict)
    for task_id in task_ids:
        rows = (
            EvalLogger.no_workspace_objects.filter(
                eval_task_id=task_id,
                updated_at__gte=since,
            )
            .filter(_candidate_logger_q())
            .only(
                "id",
                "eval_task_id",
                "status",
                "error",
                "error_message",
                "skipped_reason",
                "output_metadata",
                "updated_at",
            )
            .order_by("updated_at", "id")
        )
        after: tuple[datetime, UUID] | None = None
        while True:
            page_q = rows
            if after is not None:
                page_q = rows.filter(
                    Q(updated_at__gt=after[0])
                    | Q(updated_at=after[0], id__gt=after[1]),
                    updated_at__gte=after[0],
                )
            page = list(page_q[:SCAN_PAGE_SIZE])
            for entry in page:
                cause = classify_eval_logger_block(entry)
                if cause is None or cause not in bounds:
                    continue
                bound, strictly_after = bounds[cause]
                ts = entry.updated_at
                if ts < bound or (strictly_after and ts == bound):
                    continue
                stats = blocked[cause].get(task_id)
                if stats is None:
                    blocked[cause][task_id] = _BlockedStats(1, ts, ts)
                else:
                    stats.add(ts)
            if len(page) < SCAN_PAGE_SIZE:
                break
            after = (page[-1].updated_at, page[-1].id)
    return blocked


def _build_task_summaries(
    stats_by_task: dict[str, _BlockedStats],
    tasks_by_id: dict[str, EvalTask],
    app_base_url: str,
) -> tuple[list[TaskBlockSummary], set[UUID]]:
    summaries: list[TaskBlockSummary] = []
    creator_ids: set[UUID] = set()
    for task_id, stats in stats_by_task.items():
        task = tasks_by_id[task_id]
        project = task.project
        if project.user_id is not None:
            creator_ids.add(project.user_id)
        summaries.append(
            TaskBlockSummary(
                task_id=task_id,
                task_name=(task.name or "").strip() or f"Eval Task {task_id}",
                project_id=project.id,
                project_name=project.name,
                blocked_count=stats.count,
                first_blocked_at=stats.first,
                latest_blocked_at=stats.latest,
                task_url=f"{app_base_url}/dashboard/tasks/{task_id}",
            )
        )
    summaries.sort(key=lambda s: (-s.blocked_count, s.task_name.lower(), s.task_id))
    return summaries, creator_ids


def check_and_notify_blocked_continuous_evals(
    *, now: datetime | None = None
) -> dict[str, int]:
    """Scan continuous eval tasks for plan-blocked entries and email workspaces.

    Does nothing unless ``EVAL_BLOCK_EMAILS_ENABLED`` is on. Nothing is recorded
    while it is off, so the first run after it is first turned on looks back
    only ``FIRST_RUN_LOOKBACK`` and does not report older blocks.

    Returns counters: ``emails_sent``, ``workspaces_skipped``, ``errors``.
    """
    summary = {"emails_sent": 0, "workspaces_skipped": 0, "errors": 0}
    if not getattr(settings, "EVAL_BLOCK_EMAILS_ENABLED", False):
        return summary
    if not email_delivery_configured():
        logger.info("continuous_eval_block_email_skipped_unconfigured")
        return summary

    now = now or timezone.now()
    first_floor = _first_run_floor(now)
    renotify_cutoff = now - RENOTIFY_INTERVAL
    app_base_url = (
        getattr(settings, "FRONTEND_BASE_URL", "")
        or getattr(settings, "APP_BASE_URL", "")
    ).rstrip("/")
    pricing_url = f"{app_base_url}/dashboard/settings/pricing"

    continuous_tasks = list(
        EvalTask.no_workspace_objects.select_related(
            "project",
            "project__workspace",
            "project__organization",
        )
        .filter(
            run_type=RunType.CONTINUOUS,
            project__workspace__isnull=False,
        )
        .exclude(status=EvalTaskStatus.DELETED)
    )
    if not continuous_tasks:
        return summary

    tasks_by_workspace: dict[UUID, dict[str, EvalTask]] = defaultdict(dict)
    workspaces_by_id: dict[UUID, Workspace] = {}
    for task in continuous_tasks:
        ws = task.project.workspace
        if ws is None:
            continue
        workspaces_by_id[ws.id] = ws
        tasks_by_workspace[ws.id][str(task.id)] = task

    existing_state: dict[tuple[UUID, str], WorkspaceEvalBlockNotification] = {
        (row.workspace_id, row.cause): row
        for row in WorkspaceEvalBlockNotification.objects.filter(
            workspace_id__in=workspaces_by_id.keys()
        )
    }

    for workspace_id, tasks_by_id in tasks_by_workspace.items():
        workspace = workspaces_by_id[workspace_id]
        try:
            org = workspace.organization
            if _is_internal_org(org):
                summary["workspaces_skipped"] += 1
                continue

            plan_value, plan_label = _org_plan_info(org.id)
            is_enterprise_or_custom = _is_enterprise_or_custom_plan(plan_value)

            first_bounds: CauseBounds = {}
            reminder_bounds: CauseBounds = {}
            causes: tuple[str, ...] = (
                EvalBlockCause.RATE_LIMIT,
                EvalBlockCause.INSUFFICIENT_CREDITS,
            )
            for cause in causes:
                if cause == EvalBlockCause.RATE_LIMIT and is_enterprise_or_custom:
                    continue
                state = existing_state.get((workspace_id, cause))
                if state is not None and state.last_notified_at is not None:
                    if state.last_notified_at > renotify_cutoff:
                        continue
                    reminder_bounds[cause] = (state.last_notified_at, True)
                elif state is not None and state.pending_since is not None:
                    first_bounds[cause] = (
                        min(state.pending_since, first_floor),
                        False,
                    )
                else:
                    first_bounds[cause] = (first_floor, False)

            if not first_bounds and not reminder_bounds:
                continue

            task_ids = list(tasks_by_id.keys())
            blocked_by_cause = _scan_blocked(
                task_ids,
                {
                    **first_bounds,
                    **dict.fromkeys(reminder_bounds, (first_floor, False)),
                },
            )
            still_blocked = {
                cause: bound
                for cause, bound in reminder_bounds.items()
                if blocked_by_cause.get(cause)
            }
            if still_blocked:
                blocked_by_cause.update(_scan_blocked(task_ids, still_blocked))
            eligible_bounds = {**first_bounds, **reminder_bounds}

            workspace_name = (
                workspace.display_name or workspace.name or str(workspace.id)
            )

            for cause, stats_by_task in blocked_by_cause.items():
                task_summaries, creator_ids = _build_task_summaries(
                    stats_by_task, tasks_by_id, app_base_url
                )
                try:
                    recipients = resolve_workspace_recipients(workspace, creator_ids)
                    if not recipients:
                        logger.info(
                            "continuous_eval_block_no_recipients",
                            workspace_id=str(workspace_id),
                            cause=cause,
                        )
                        continue

                    bound, _ = eligible_bounds[cause]
                    limit_summary = (
                        _format_rate_limit_summary(
                            org.id, workspace_id, bound, plan_label
                        )
                        if cause == EvalBlockCause.RATE_LIMIT
                        else None
                    )
                    total_blocked = sum(t.blocked_count for t in task_summaries)
                    subject = _subject_for(workspace_name, cause)
                    preheader = (
                        f"{total_blocked} continuous eval(s) in {workspace_name} "
                        f"were blocked."
                    )

                    delivered = email_helper(
                        subject,
                        EMAIL_TEMPLATE,
                        {
                            "subject": subject,
                            "preheader": preheader,
                            "cause": cause,
                            "workspace_name": workspace_name,
                            "total_blocked": total_blocked,
                            "limit_summary": limit_summary,
                            "tasks": task_summaries,
                            "pricing_url": pricing_url,
                        },
                        recipients,
                        notification_category=EVAL_BLOCKED_BY_PLAN,
                    )
                    if delivered and delivered > 0:
                        WorkspaceEvalBlockNotification.objects.update_or_create(
                            workspace_id=workspace_id,
                            cause=cause,
                            defaults={
                                "last_notified_at": now,
                                "pending_since": None,
                            },
                        )
                        summary["emails_sent"] += 1
                except Exception:
                    summary["errors"] += 1
                    logger.exception(
                        "continuous_eval_block_notify_failed",
                        workspace_id=str(workspace_id),
                        cause=cause,
                    )
                    state = existing_state.get((workspace_id, cause))
                    if state is None or state.last_notified_at is None:
                        earliest = min(t.first_blocked_at for t in task_summaries)
                        pending = (
                            min(state.pending_since, earliest)
                            if state is not None and state.pending_since is not None
                            else earliest
                        )
                        try:
                            WorkspaceEvalBlockNotification.objects.update_or_create(
                                workspace_id=workspace_id,
                                cause=cause,
                                defaults={"pending_since": pending},
                            )
                        except Exception:
                            logger.exception(
                                "continuous_eval_block_pending_persist_failed",
                                workspace_id=str(workspace_id),
                                cause=cause,
                            )
        except Exception:
            summary["errors"] += 1
            logger.exception(
                "continuous_eval_block_workspace_failed",
                workspace_id=str(workspace_id),
            )

    return summary
