"""Re-run trace_session QueueItem project stamping from ClickHouse.

Stamps ``project_id`` on ``trace_session`` queue items whose ``project`` is still
NULL (for example, when ClickHouse was unreachable during migration ``0117``).
Safe to re-run: selects only rows with ``project__isnull=True``, enforces
organization ownership on every stamp, operates on the chosen database alias,
prints counts only, and exits non-zero when a ClickHouse lookup fails.
"""

import inspect
import logging

from django.core.management.base import BaseCommand, CommandError
from django.db import DEFAULT_DB_ALIAS
from model_hub.models.annotation_queues import QueueItem
from tracer.models.project import Project

logger = logging.getLogger(__name__)

_BATCH = 500


def _resolve_session_fields_compat(resolve_fn, session_ids):
    """Call ``resolve_session_fields`` with ``include_overlay=True`` when supported."""
    try:
        sig = inspect.signature(resolve_fn)
    except (TypeError, ValueError):
        return resolve_fn(session_ids)
    if "include_overlay" in sig.parameters or any(
        p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
    ):
        return resolve_fn(session_ids, include_overlay=True)
    return resolve_fn(session_ids)


def backfill_session_queueitems(
    *,
    using: str = DEFAULT_DB_ALIAS,
    batch_size: int = _BATCH,
    resolve_fn=None,
) -> dict:
    """Stamp ``project_id`` on un-stamped ``trace_session`` QueueItems on ``using``."""
    if resolve_fn is None:
        from tracer.services.clickhouse.v2.trace_session_dict_reader import (
            resolve_session_fields,
        )

        resolve_fn = resolve_session_fields

    stats = {
        "stamped": 0,
        "unresolvable": 0,
        "org_mismatch": 0,
        "failed_batches": 0,
    }
    last_id = None

    while True:
        qs = (
            QueueItem._base_manager.using(using)
            .filter(
                source_type="trace_session",
                project__isnull=True,
                trace_session_id__isnull=False,
            )
            .exclude(trace_session_id="")
            .select_related("queue")
            .order_by("id")
        )
        if last_id is not None:
            qs = qs.filter(id__gt=last_id)
        batch = list(qs[:batch_size])
        if not batch:
            break
        last_id = batch[-1].id

        session_items: dict[str, list] = {}
        for item in batch:
            session_items.setdefault(str(item.trace_session_id), []).append(item)

        try:
            fields_by_session = _resolve_session_fields_compat(
                resolve_fn, list(session_items)
            )
        except Exception:  # noqa: BLE001
            logger.warning(
                "rebackfill_queueitem_session_project: ClickHouse session resolve failed",
                exc_info=True,
            )
            stats["failed_batches"] += 1
            continue

        resolved: dict = {}
        for session_id, fields in (fields_by_session or {}).items():
            project_id = (fields or {}).get("project_id")
            if project_id:
                for item in session_items.get(str(session_id), []):
                    resolved[item.id] = str(project_id)

        resolved_pids = set(resolved.values())
        project_org = (
            {
                str(pid): org_id
                for pid, org_id in Project._base_manager.using(using)
                .filter(id__in=resolved_pids)
                .values_list("id", "organization_id")
            }
            if resolved_pids
            else {}
        )

        to_update = []
        for item in batch:
            pid = resolved.get(item.id)
            if not pid:
                stats["unresolvable"] += 1
                continue
            item_org_id = getattr(item.queue, "organization_id", None)
            if project_org.get(str(pid)) != item_org_id:
                stats["org_mismatch"] += 1
                continue
            item.project_id = pid
            to_update.append(item)

        if to_update:
            QueueItem._base_manager.using(using).bulk_update(
                to_update, ["project_id"], batch_size=batch_size
            )
            stats["stamped"] += len(to_update)

    return stats


class Command(BaseCommand):
    help = (
        "Stamp the project of trace_session queue items whose project is NULL "
        "by resolving session projects from ClickHouse. Safe to re-run; prints "
        "counts only; exits with an error when a ClickHouse lookup fails."
    )

    def add_arguments(self, parser):
        parser.add_argument(
            "--database",
            default=DEFAULT_DB_ALIAS,
            help="Database alias to update (default: default).",
        )

    def handle(self, *args, **options):
        stats = backfill_session_queueitems(using=options["database"])
        self.stdout.write(
            f"stamped={stats['stamped']} unresolvable={stats['unresolvable']} "
            f"org_mismatch={stats['org_mismatch']} "
            f"failed_batches={stats['failed_batches']}"
        )
        failed = stats["failed_batches"]
        if failed:
            raise CommandError(
                f"The ClickHouse lookup failed for {failed} "
                f"{'batch' if failed == 1 else 'batches'} of trace sessions, so "
                "their queue items still have no project. Run this command "
                "again; it stamps only the items that still have none."
            )
