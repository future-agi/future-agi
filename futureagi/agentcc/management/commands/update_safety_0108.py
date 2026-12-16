"""Operator CLI for the byte-pinned 0108 foreign key remedy."""

import sys
from pathlib import Path

from django.core.management.base import BaseCommand

from agentcc import update_safety_0108


class Command(BaseCommand):
    help = "Run the pinned UPDATE-SAFETY-0108 SQL on the default database."
    requires_system_checks = []

    def add_arguments(self, parser):
        parser.add_argument(
            "--sql", required=True, help="Release SQL path, or - for stdin."
        )

    def handle(self, *args, **options):
        path = options["sql"]
        try:
            sql_bytes = (
                sys.stdin.buffer.read() if path == "-" else Path(path).read_bytes()
            )
        except (OSError, ValueError):
            # No verified bytes are available; do not expose the path or errno.
            outcome = "stopped-sql-changed"
        else:
            outcome = update_safety_0108.run_remedy(sql_bytes)

        self.stdout.write(update_safety_0108.OUTCOME_PREFIX + outcome)
        if outcome.startswith("stopped-"):
            raise SystemExit(3)
