"""Delete trace data past retention from TrajectDB. A dry run unless --apply.

Each project keeps its organization's window plus a grace period; spans that
started before that go. An organization whose window cannot be resolved
strictly keeps everything. The grace counts from the data's age, not from a
plan change: after a downgrade, data older than the new window plus the grace
goes on the next ``--apply``.

The command keeps the name operators and ``model_hub.apps`` know it by.
"""

from __future__ import annotations

import uuid
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Literal

import structlog
from django.conf import settings
from django.core.management.base import BaseCommand, CommandError

from tfc.ee_loader import has_ee
from tracer.services.trajectdb.client import get_trajectdb_client
from tracer.services.trajectdb.writers import deletes
from tracer.services.trajectdb.writers.adapter import epoch_ns

logger = structlog.get_logger(__name__)

Mode = Literal["policy", "fixed", "off"]
UNLIMITED = -1
READ_TIMEOUT_SECONDS = 300.0
# One delete scans the project's spans under the server's write lock.
DELETE_TIMEOUT_SECONDS = 3600.0


class RetentionUnresolved(LookupError):
    """The organization's window is not known for certain, so nothing goes."""


@dataclass(frozen=True)
class Expiry:
    """The spans of one project that are past its window."""

    project_id: str
    org_id: str
    window_days: int
    cutoff: datetime
    spans: int


# -- windows ---------------------------------------------------------------------


def enforcement_mode() -> Mode:
    """``policy`` only on Cloud, where the plan read below is the real window."""
    from django.apps import apps

    if has_ee("ee.cloud.tasks.retention") and apps.is_installed(
        "ee.cloud.control_plane"
    ):
        return "policy"
    return "fixed" if settings.TRACE_RETENTION_DAYS > 0 else "off"


def subscription_plan(org_id: str) -> str | None:
    """The org's subscription plan from the primary, or None without one."""
    from ee.usage.models.usage import OrganizationSubscription

    return (
        OrganizationSubscription.objects.using("default")
        .filter(organization_id=org_id, deleted=False)
        .values_list("plan", flat=True)
        .first()
    )


def policy_window(org_id: str) -> int:
    """The longest of the org's entitlement, plan and active-contract windows,
    in days, or ``UNLIMITED``. Uncached. Raises ``RetentionUnresolved``, and
    lets lookup errors through."""
    from ee.usage.models.retention_policy import RetentionDataTypeChoices
    from ee.usage.services.entitlements import Entitlements
    from ee.usage.services.retention_policy import (
        PLAN_TO_RETENTION_TIER,
        _resolve_active_contract_retention_days,
        _resolve_plan_config_for_org_id,
    )

    plan = subscription_plan(org_id)
    if not plan:
        raise RetentionUnresolved("no subscription")
    if PLAN_TO_RETENTION_TIER.get(plan) is None:
        raise RetentionUnresolved("unknown plan")
    days = Entitlements.get_limit(org_id, "retention_traces_days", use_cache=False)
    if type(days) is not int or days == 0 or days < UNLIMITED:
        raise RetentionUnresolved("no strict entitlement")
    if days == UNLIMITED:
        return UNLIMITED
    plan_config = _resolve_plan_config_for_org_id(org_id, strict=True)
    if plan_config is None:
        raise RetentionUnresolved("unknown plan")
    windows = [days, plan_config.included_days]
    contract = _resolve_active_contract_retention_days(
        org_id, RetentionDataTypeChoices.TRACES, strict=True
    )
    if type(contract) is int:
        windows.append(contract)
    if UNLIMITED in windows:
        return UNLIMITED
    return max(windows)


def project_organizations(project_ids: Iterable[str]) -> dict[str, str]:
    """Project id -> org id, including soft-deleted and simulation projects."""
    from tracer.models.project import Project

    ids = []
    for project_id in project_ids:
        try:
            ids.append(uuid.UUID(project_id))
        except ValueError:
            continue
    rows = Project.with_simulation.filter(id__in=ids).values_list(
        "id", "organization_id"
    )
    return {str(project): str(org) for project, org in rows if org is not None}


# -- plan and run ------------------------------------------------------------------


class Planner:
    """Finds what is past retention. Nothing is written here."""

    def __init__(
        self,
        client: Any,
        *,
        mode: Mode,
        now: datetime,
        window_of: Callable[[str], int] = policy_window,
        organizations: Callable[
            [Iterable[str]], Mapping[str, str]
        ] = project_organizations,
    ) -> None:
        self.client = client
        self.mode = mode
        self.now = now
        self.window_of = window_of
        self.organizations = organizations
        self.unresolved: set[str] = set()
        self.unknown_projects: set[str] = set()

    def window(self, org_id: str) -> int | None:
        """The org's window in days; None when its data stays."""
        if self.mode == "off":
            return None
        if self.mode == "fixed":
            return int(settings.TRACE_RETENTION_DAYS)
        try:
            days = self.window_of(org_id)
        except Exception as exc:  # noqa: BLE001 - an unknown window keeps the data
            logger.warning(
                "trace_retention_window_unresolved",
                org_id=org_id,
                error_type=type(exc).__name__,
            )
            self.unresolved.add(org_id)
            return None
        return days if days > 0 else None

    def cutoff(self, window_days: int) -> datetime:
        return self.now - timedelta(
            days=window_days + settings.TRACE_RETENTION_GRACE_DAYS
        )

    def plan(self, org: str | None = None) -> list[Expiry]:
        """One entry per project with expired spans, the oldest data first."""
        if self.mode == "off":
            return []
        projects = {
            str(project_id): int(oldest)
            for project_id, oldest in self.client.query(
                "SELECT project_id, min(start_ns) FROM spans GROUP BY project_id",
                timeout_seconds=READ_TIMEOUT_SECONDS,
            ).rows
            if project_id
        }
        owners = self.organizations(projects)
        self.unknown_projects = projects.keys() - owners.keys()
        windows = {
            org_id: self.window(org_id)
            for org_id in sorted(set(owners.values()))
            if org is None or org_id == org
        }
        found = []
        for project_id in sorted(owners, key=projects.__getitem__):
            org_id = owners[project_id]
            window = windows.get(org_id)
            if window is None:
                continue
            cutoff = self.cutoff(window)
            if projects[project_id] >= epoch_ns(cutoff):
                continue
            spans = self.client.query(
                "SELECT count() FROM spans WHERE project_id = {project_id:String}"
                " AND start_ns < {before:Int64}",
                {"project_id": project_id, "before": epoch_ns(cutoff)},
                timeout_seconds=READ_TIMEOUT_SECONDS,
            ).scalar(0)
            found.append(Expiry(project_id, org_id, window, cutoff, int(spans)))
        return found

    def still_due(self, expiry: Expiry) -> bool:
        """Whether the org's window is still the planned one. A delete can run
        for long, so each is read again just before its own."""
        return self.window(expiry.org_id) == expiry.window_days


class Command(BaseCommand):
    help = (
        "Plan (default, --check) or apply (--apply) trace retention in TrajectDB: "
        "delete spans past each organization's window plus the grace."
    )

    def add_arguments(self, parser):
        mode = parser.add_mutually_exclusive_group()
        mode.add_argument(
            "--check",
            action="store_true",
            help="Print the plan and change nothing (the default).",
        )
        mode.add_argument(
            "--apply",
            action="store_true",
            help="Run the planned deletes, one project at a time.",
        )
        parser.add_argument(
            "--org",
            help="Limit to this organization id.",
        )
        parser.add_argument(
            "--max-spans",
            type=int,
            default=10_000_000,
            help="Stop before deletes would remove more spans than this.",
        )

    def handle(self, *args, **opts):
        if opts["max_spans"] < 1:
            raise CommandError("--max-spans must be at least 1")
        org = opts["org"]
        if org is not None:
            try:
                org = str(uuid.UUID(org))
            except ValueError as exc:
                raise CommandError(f"invalid --org {org!r}") from exc
        client = get_trajectdb_client("admin")
        planner = Planner(client, mode=enforcement_mode(), now=datetime.now(UTC))
        expiries = planner.plan(org)
        self.stdout.write(f"mode: {planner.mode}")
        for due in expiries:
            self.stdout.write(
                f"project={due.project_id} org={due.org_id} "
                f"window={due.window_days}d cutoff={due.cutoff.isoformat()} "
                f"spans={due.spans}"
            )
        self.stdout.write(
            f"unresolved_orgs={len(planner.unresolved)} "
            f"unknown_projects={len(planner.unknown_projects)}"
        )
        if not opts["apply"]:
            self.stdout.write("check only: nothing changed. Re-run with --apply.")
            return
        removed = applied = skipped = 0
        for due in expiries:
            if removed + due.spans > opts["max_spans"]:
                self.stdout.write("stopped: the --max-spans budget is used up")
                break
            if not planner.still_due(due):
                logger.warning(
                    "trace_retention_window_changed", project_id=due.project_id
                )
                skipped += 1
                continue
            removed += deletes.expire_project(
                due.project_id,
                due.cutoff,
                timeout_seconds=DELETE_TIMEOUT_SECONDS,
                client=client,
            )
            applied += 1
            logger.info(
                "trace_retention_applied",
                project_id=due.project_id,
                cutoff=due.cutoff.isoformat(),
                spans=due.spans,
            )
        self.stdout.write(
            f"applied: {applied} of {len(expiries)}, {removed} spans, "
            f"skipped (window changed): {skipped}"
        )
