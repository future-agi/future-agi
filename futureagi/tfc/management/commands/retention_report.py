"""What the nightly retention jobs would delete, for each organization.

Usage:
    python manage.py retention_report
    python manage.py retention_report --json

Changes nothing, whether ``RETENTION_DELETES_DATA`` is on or off: what a look-up stores on
its way, such as a first free subscription, is rolled back. ``hidden`` rows are out of the
customers' sight already, and no job deletes them.
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from dataclasses import asdict

from django.conf import settings
from django.core.management.base import BaseCommand
from django.db import transaction

from tfc.retention_switch import Expired

_STATES = {
    True: "ON: the nightly jobs delete the rows below for good.",
    False: "OFF: the nightly jobs delete nothing.",
    None: (
        "not set: the nightly jobs only count. On a self-hosted server they delete "
        "gateway logs by the days that were saved in the gateway settings there."
    ),
}


def _all_expired(failed: set[str]) -> Iterator[Expired]:
    from agentcc.services.retention import expired_request_logs

    yield from expired_request_logs(failed)
    try:
        from ee.usage.services.data_retention_enforcement import expired_org_data
    except ImportError:
        return
    yield from expired_org_data(failed)


class Command(BaseCommand):
    help = "Show what the nightly retention jobs would delete. Deletes nothing."

    def add_arguments(self, parser):
        parser.add_argument(
            "--json", action="store_true", help="One JSON object for each line"
        )

    def handle(self, *args, **options):
        with transaction.atomic():
            self._report(options)
            transaction.set_rollback(True)

    def _report(self, options) -> None:
        failed: set[str] = set()
        windows = 0
        total = 0
        if not options["json"]:
            self._line(
                "This report changed nothing. It stands for the nightly jobs "
                "agentcc-log-retention and org-data-retention-enforcement, and on Cloud "
                "for retention-soft-delete."
            )
            self._line(
                f"RETENTION_DELETES_DATA {_STATES[settings.RETENTION_DELETES_DATA]}"
            )
            self._line(
                self._row("organization", "data", "days", "rows", "oldest", "hidden")
            )
        for expired in _all_expired(failed):
            windows += 1
            if expired.rows == 0 and expired.hidden == 0:
                continue
            total += expired.rows or 0
            oldest = expired.oldest.date().isoformat() if expired.oldest else None
            if options["json"]:
                self._line(json.dumps({**asdict(expired), "oldest": oldest}))
                continue
            self._line(
                self._row(
                    expired.organization_id,
                    expired.data,
                    expired.days,
                    "too many to count" if expired.rows is None else expired.rows,
                    oldest or "-",
                    "?" if expired.hidden is None else expired.hidden,
                )
            )
        if options["json"]:
            for org_id in sorted(failed):
                self._line(json.dumps({"organization_id": org_id, "unread": True}))
            return
        self._line(f"{total} rows would go, found in {windows} counts.")
        if failed:
            self._line(
                "For these organizations some days cannot be read. What is not listed "
                "above would stay: " + ", ".join(sorted(failed))
            )

    def _line(self, text: str) -> None:
        self.stdout.write(text)

    @staticmethod
    def _row(org, data, days, rows, oldest, hidden) -> str:
        return f"{org:<38}{data:<24}{days!s:>6}{rows!s:>20}  {oldest:<12}{hidden!s:>10}"
