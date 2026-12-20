"""Backfill TraceErrorGroup.last_seen from member call/trace timestamps.

Dry-run by default; pass ``--apply`` to write updates.
"""

from django.core.management.base import BaseCommand
from django.db.models import Max

from tracer.models.trace_error_analysis import ErrorClusterTraces, TraceErrorGroup


class Command(BaseCommand):
    help = (
        "Recompute Error Feed TraceErrorGroup.last_seen from member occurred_at "
        "timestamps (dry-run by default; pass --apply to persist)."
    )

    def add_arguments(self, parser):
        parser.add_argument(
            "--apply",
            action="store_true",
            default=False,
            help="Persist updated last_seen timestamps (default is dry-run).",
        )
        parser.add_argument(
            "--project-id",
            type=str,
            default=None,
            help="Optional project UUID to scope the backfill.",
        )

    def handle(self, *args, **options):
        apply_changes = bool(options["apply"])
        project_id = options["project_id"]

        qs = TraceErrorGroup.no_workspace_objects.filter(
            deleted=False, target_type="error_feed"
        ).order_by("id")
        if project_id:
            qs = qs.filter(project_id=project_id)

        latest_by_cluster = dict(
            ErrorClusterTraces.no_workspace_objects.filter(
                cluster__in=qs, occurred_at__isnull=False
            )
            .values("cluster_id")
            .annotate(latest=Max("occurred_at"))
            .values_list("cluster_id", "latest")
        )

        scanned = 0
        changed = 0
        for cluster in qs.iterator(chunk_size=500):
            scanned += 1
            member_last = latest_by_cluster.get(cluster.pk)
            if member_last is None or cluster.last_seen == member_last:
                continue
            changed += 1
            if apply_changes:
                TraceErrorGroup.no_workspace_objects.filter(pk=cluster.pk).update(
                    last_seen=member_last
                )

        mode = "APPLIED" if apply_changes else "DRY-RUN"
        self.stdout.write(f"[{mode}] scanned={scanned} updated={changed}")
