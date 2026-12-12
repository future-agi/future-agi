"""Count collector spans ingestion would link to end users, by project and reason."""

import math
import uuid
from datetime import UTC, datetime, timedelta

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError, CommandParser
from django.utils.dateparse import parse_datetime

_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
_PARITY_REASONS = frozenset(
    {
        "ok",
        "unkeyed",
        "absent",
        "absent_peer",
        "mismatch",
        "conflict",
        "unshared",
        "read_failed",
    }
)
_STOP_REASONS = frozenset({"deadline", "ch_error", "pii_engines", "pii_scrub"})


def _timestamp(raw: str) -> datetime:
    parsed = parse_datetime(raw)
    if parsed is None:
        raise ValueError("expected an ISO 8601 date-time")
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def _positive_float(raw: str) -> float:
    value = float(raw)
    if not math.isfinite(value) or value <= 0:
        raise ValueError("must be finite and positive")
    return value


def _micros(moment: datetime | None) -> int | None:
    if moment is None:
        return None
    return (moment - _EPOCH) // timedelta(microseconds=1)


def _counts(values: dict) -> str:
    return " ".join(
        f"{name}={value}"
        for name, value in sorted(values.items())
        if isinstance(value, int) and not isinstance(value, bool)
    )


class Command(BaseCommand):
    help = (
        "Count collector spans ingestion would link to an end user (would_stamp). "
        "Reports counts by project and reason without changing any data."
    )

    def add_arguments(self, parser: CommandParser) -> None:
        scope = parser.add_mutually_exclusive_group()
        scope.add_argument(
            "--project",
            dest="projects",
            action="append",
            type=uuid.UUID,
            default=[],
            help="Project id; repeat for more.",
        )
        scope.add_argument("--all-projects", action="store_true", help="Default scope.")
        parser.add_argument(
            "--since", type=_timestamp, help="created_at lower bound (ISO 8601)."
        )
        parser.add_argument(
            "--until",
            type=_timestamp,
            help="Exclusive created_at upper bound (ISO 8601); at most now minus lag.",
        )
        parser.add_argument(
            "--max-seconds",
            type=_positive_float,
            default=3600.0,
            help="Wall-clock cap in seconds (default 3600).",
        )

    def handle(self, *args, **options) -> None:
        since, until = options["since"], options["until"]
        if since and until and since >= until:
            raise CommandError("--since must be before --until")
        # Numeric settings are populated dynamically from the validated specs.
        lag_name = "TRACER_COLLECTOR_END_USER_LAG_S"
        lag = timedelta(seconds=int(getattr(settings, lag_name)))
        if until and until > datetime.now(UTC) - lag:
            raise CommandError("--until must be at most now minus the lag")

        from tracer.services.clickhouse.v2 import collector_end_users as resolver

        failure = None
        try:
            result = resolver.resolve_range(
                project_ids=options["projects"] or None,
                since_us=_micros(since),
                until_us=_micros(until),
                max_seconds=options["max_seconds"],
            )
        except resolver.CollectorEndUserResolveError as exc:
            failure = f"count failed ({exc})"
        except Exception as exc:  # noqa: BLE001 - strip exception text and context
            failure = f"count failed ({type(exc).__name__})"
        if failure is not None:
            raise CommandError(failure) from None
        self._print(result)

    def _print(self, result: dict) -> None:
        parity = result.get("parity")
        if parity in _PARITY_REASONS:
            self.stdout.write(f"key parity: {parity}")
        self.stdout.write(f"totals: {_counts(result) or 'none'}")
        self._print_projects("project", result.get("projects", {}))
        for stop in result.get("stopped_at", []):
            reason = stop["reason"]
            floor = stop["floor_us"]
            if reason in _STOP_REASONS and isinstance(floor, int):
                pid = uuid.UUID(str(stop["project_id"]))
                self.stdout.write(f"stopped project {pid}: floor_us={floor} {reason}")
        if result.get("stopped_at"):
            self.stdout.write("Partial count; rerun with --since from the floors.")
        gauge = result.get("gauge")
        if gauge is not None:
            self.stdout.write(f"gauge: completed={gauge['completed'] is True}")
            self._print_projects("gauge project", gauge["projects"])
        self.stdout.write("Counted only.")

    def _print_projects(self, prefix: str, projects: dict) -> None:
        for project_id, counts in sorted(projects.items()):
            label = "_all" if project_id == "_all" else str(uuid.UUID(str(project_id)))
            self.stdout.write(f"{prefix} {label}: {_counts(counts) or 'none'}")
