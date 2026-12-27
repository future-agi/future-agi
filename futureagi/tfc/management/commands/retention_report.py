"""What the nightly retention jobs would delete, for each organization.

Usage:
    python manage.py retention_report
    python manage.py retention_report --json

Changes nothing, whether ``RETENTION_DELETES_DATA`` is on or off: what a look-up stores on
its way, such as a first free subscription, is rolled back. ``hidden`` logs, eval results
and recordings are out of the customers' sight already, and no job deletes them. A deleted
Insight report that still holds its text is counted under ``rows``: its text would go.

``contract`` stands beside every line whose days are fewer than those that the active
contract of the organization promises. By such a line nothing may be deleted.

Only the report goes to the output; the log goes to the error output (``manage.py``).
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from dataclasses import asdict

import structlog
from django.conf import settings
from django.core.management.base import BaseCommand
from django.db import transaction

from tfc.retention_switch import Expired

logger = structlog.get_logger(__name__)

_STATES = {
    True: "ON: the nightly jobs delete the rows below for good.",
    False: "OFF: the nightly jobs delete nothing.",
    None: (
        "not set: the nightly jobs only count. On a self-hosted server they delete "
        "gateway logs by the days that were saved in the gateway settings there."
    ),
}


# What is written about traces goes by the days of the traces.
_OWN_DAYS = {
    "gateway_logs": "gateway_logs",
    "gateway_outcomes": "gateway_logs",
    "eval_results": "eval_results",
    "simulation_recordings": "simulation_recordings",
}


def _promised_days(expired: Expired) -> int | None:
    """The days of the organization's contract when they are more than the line's."""
    try:
        from ee.usage.services.retention_policy import days_promised_by_contract
    except ImportError:
        return None
    with transaction.atomic():
        days = days_promised_by_contract(
            expired.organization_id, _OWN_DAYS.get(expired.data, "traces")
        )
    return days if days is not None and days > expired.days else None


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
        promised_more: set[str] = set()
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
                self._row(
                    "organization",
                    "data",
                    "days",
                    "rows",
                    "oldest",
                    "hidden",
                    "contract",
                )
            )
        for expired in _all_expired(failed):
            windows += 1
            promised = None
            try:
                promised = _promised_days(expired)
            except Exception:  # noqa: BLE001 - the other organizations are still shown
                logger.exception(
                    "retention_contract_unread", org_id=expired.organization_id
                )
                failed.add(expired.organization_id)
            if promised is not None:
                promised_more.add(expired.organization_id)
            elif expired.rows == 0 and expired.hidden == 0:
                continue
            total += expired.rows or 0
            oldest = expired.oldest.date().isoformat() if expired.oldest else None
            if options["json"]:
                line = {**asdict(expired), "oldest": oldest, "contract_days": promised}
                self._line(json.dumps(line))
                continue
            self._line(
                self._row(
                    expired.organization_id,
                    expired.data,
                    expired.days,
                    "too many to count" if expired.rows is None else expired.rows,
                    oldest or "-",
                    "?" if expired.hidden is None else expired.hidden,
                    promised or "",
                )
            )
        if options["json"]:
            for org_id in sorted(failed):
                self._line(json.dumps({"organization_id": org_id, "unread": True}))
            return
        self._line(f"{total} rows would go, found in {windows} counts.")
        self._line(
            "An Insight report goes by the age of the text it read itself. A younger one "
            "keeps the names and descriptions of its categories, also those that an "
            "older report found."
        )
        if promised_more:
            self._line(
                "DO NOT TURN THE DELETION ON. The contract of these organizations "
                'promises more days (last column, "contract") than the jobs go by: '
                + ", ".join(sorted(promised_more))
            )
        if failed:
            self._line(
                "For these organizations some days cannot be read. What is not listed "
                "above would stay: " + ", ".join(sorted(failed))
            )

    def _line(self, text: str) -> None:
        self.stdout.write(text)

    @staticmethod
    def _row(org, data, days, rows, oldest, hidden, contract) -> str:
        return (
            f"{org:<38}{data:<24}{days!s:>6}{rows!s:>20}  {oldest:<12}{hidden!s:>10}"
            f"{contract!s:>10}"
        ).rstrip()
