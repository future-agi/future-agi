"""Read-only checks before and after applying 040_trajectory_items.sql.

    python manage.py trajectory_store_preflight --snapshot /tmp/spans-parts.json \\
        [--cluster <name> [--zk-table-path-prefix <prefix>]]
    python manage.py trajectory_store_preflight --postflight /tmp/spans-parts.json

The preflight checks the version, the ``spans`` engine and its Keeper path,
that 040 is the only pending schema file under the topology you will apply
with, unfinished mutations and DDL, free disk, and writes a snapshot of the
``spans`` parts. Apply 040 with the printed topology, then run the postflight
with that snapshot: exact columns, the ``trajectory_items`` engine and Keeper
path, the recorded sha256, and that no ``spans`` part was rewritten and no
``spans`` mutation was created.

Every statement is a SELECT sent with readonly=2. Prints one JSON report and
exits non-zero unless every check passed.
"""

from __future__ import annotations

import json
from pathlib import Path

from django.core.management.base import BaseCommand, CommandError

from tracer.services.clickhouse.v2 import get_v2_config
from tracer.services.clickhouse.v2 import trajectory_preflight as preflight


class Command(BaseCommand):
    help = "Read-only checks before (--snapshot) and after (--postflight) applying 040."

    def add_arguments(self, parser):
        action = parser.add_mutually_exclusive_group(required=True)
        action.add_argument(
            "--snapshot",
            help="Run the preflight and write the spans parts snapshot to this file.",
        )
        action.add_argument(
            "--postflight",
            help="Run the postflight against this preflight snapshot.",
        )
        parser.add_argument(
            "--cluster",
            default="",
            help="Preflight: the cluster 040 is applied ON (reads every replica).",
        )
        parser.add_argument(
            "--zk-table-path-prefix",
            default=None,
            help="Preflight: the Keeper prefix you will apply with; must match spans.",
        )

    def handle(self, *args, **options):
        execute, close = preflight.open_readonly_executor()
        try:
            if options.get("postflight"):
                path = Path(options["postflight"])
                try:
                    snapshot = json.loads(path.read_text())
                except (OSError, ValueError) as exc:
                    raise CommandError(f"cannot read the snapshot: {exc}") from exc
                report = preflight.run_postflight(execute, snapshot=snapshot)
            else:
                report = preflight.run_preflight(
                    execute,
                    database=str(get_v2_config()["database"]),
                    cluster=(options.get("cluster") or "").strip(),
                    zk_prefix=options.get("zk_table_path_prefix"),
                    snapshot_path=Path(options["snapshot"]),
                )
        finally:
            close()
        self.stdout.write(json.dumps(report.as_dict(), sort_keys=True, default=str))
        if not report.clean:
            failed = [c.name for c in report.checks if c.ok is False]
            raise CommandError(
                f"trajectory store {report.kind} failed: " + ", ".join(failed)
            )
