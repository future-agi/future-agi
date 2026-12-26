"""Delete ClickHouse trace data past retention. A dry run unless --apply."""

from __future__ import annotations

import uuid

from django.core.management.base import BaseCommand, CommandError

from tracer.services.clickhouse.v2 import retention

GIB = 1024**3


class Command(BaseCommand):
    help = (
        "Plan (default, --check) or apply (--apply) ClickHouse trace retention: "
        "drop or delete partitions past each organization's window plus the grace."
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
            help="Run the planned drops and deletes, one at a time.",
        )
        parser.add_argument(
            "--table",
            action="append",
            choices=sorted(retention.TABLES_BY_NAME),
            help="Limit to this table (repeatable). Default: every table.",
        )
        parser.add_argument("--partition", help="Limit to this partition id.")
        parser.add_argument(
            "--org",
            help="Limit to this organization id (policy mode; fixed windows skip).",
        )
        parser.add_argument(
            "--max-gb",
            type=int,
            default=50,
            help="Stop before drops and deletes would remove more than this many GiB.",
        )
        parser.add_argument(
            "--oldest-first",
            action="store_true",
            help="Order actions by partition date across tables.",
        )
        parser.add_argument(
            "--cluster",
            default=None,
            help="Cluster for the replica-wide guards. Default: TRACE_RETENTION_CH_CLUSTER.",
        )

    def handle(self, *args, **opts):
        partition = opts["partition"]
        if partition is not None and not retention.PARTITION_ID.fullmatch(partition):
            raise CommandError(f"invalid --partition {partition!r}")
        if opts["max_gb"] < 1:
            raise CommandError("--max-gb must be at least 1")
        org = opts["org"]
        if org is not None:
            try:
                org = str(uuid.UUID(org))
            except ValueError as exc:
                raise CommandError(f"invalid --org {org!r}") from exc
        names = opts["table"] or [table.name for table in retention.TABLES]
        summary = retention.run(
            apply=opts["apply"],
            max_bytes=opts["max_gb"] * GIB,
            tables=[retention.TABLES_BY_NAME[name] for name in names],
            partition=partition,
            org=org,
            oldest_first=opts["oldest_first"],
            cluster=opts["cluster"],
        )
        self.stdout.write(f"mode: {summary['mode']}")
        for row in summary["actions"]:
            self.stdout.write(
                "{table} {partition} {action} orgs={orgs} "
                "bytes={bytes} rewrite_bytes={rewrite_bytes}".format(**row)
            )
            for org_id, window, cutoff in row["windows"]:
                self.stdout.write(
                    f"  org={org_id} window={window}d cutoff={cutoff} UTC"
                )
        self.stdout.write(
            "unconfigured_orgs={unconfigured_orgs} unresolved_orgs={unresolved_orgs} "
            "unknown_projects={unknown_projects}".format(**summary)
        )
        if not opts["apply"]:
            self.stdout.write("check only: nothing changed. Re-run with --apply.")
            return
        self.stdout.write(
            f"applied: {summary['applied']} of {len(summary['actions'])}, "
            f"skipped (window changed): {summary['skipped']}, "
            f"pg_traces_deleted: {summary['pg_traces_deleted']}"
        )
        if summary["stopped"] == "budget":
            self.stdout.write("stopped: the --max-gb budget is used up")
        elif summary["stopped"]:
            raise CommandError(f"stopped: {summary['stopped']}")
