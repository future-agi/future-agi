"""Print the RL billing lane preflight as JSON and stop on a named blocker."""

from __future__ import annotations

import json

from django.core.management.base import BaseCommand, CommandError

from simulate.services.rl_billing_preflight import run_rl_billing_preflight


class Command(BaseCommand):
    help = (
        "Report deployment mode, billing state, supported RL models and callback "
        "readiness. Exits non-zero and names each blocker when one is missing."
    )

    def add_arguments(self, parser) -> None:
        parser.add_argument(
            "--report-only",
            action="store_true",
            help="Print the report and exit 0 even when a blocker is present.",
        )

    def handle(self, *args, **options) -> None:
        report = run_rl_billing_preflight()
        self.stdout.write(json.dumps(report.to_dict(), indent=2, sort_keys=True))
        if report.blockers and not options["report_only"]:
            raise CommandError(
                "RL billing preflight blocked: " + "; ".join(report.blockers)
            )
