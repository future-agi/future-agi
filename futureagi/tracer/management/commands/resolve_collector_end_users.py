"""Count, apply or revert end users on collector spans (Users-view parity).

Counts only by default: without ``--apply`` the command issues reads and
prints counts. Every mode takes the resolver's lease first, so it never counts
in the middle of a scheduled pass's writes, and the scheduled passes skip while
it runs; ``--max-seconds`` bounds how long that lasts. The command never moves
the scheduled pass's watermark, pending map or round-robin cursor.

* Resolve (default): ``--apply`` needs ``--project`` or ``--all-projects``,
  ``TRACER_COLLECTOR_END_USER_RESOLVE_ENABLED`` on (no override), and key
  parity ``ok`` when a selected project may redact. ``--since`` may reach
  further back than the scheduled pass does; that is the remedy for its
  ``pending_expired`` alarm. As in the scheduled pass, only a project that
  redacts now is resolved: one that does not is counted as
  ``skipped_not_redacting_now``, with or without ``--apply`` and whatever
  ``--since`` is, and nothing is derived or written for it.
* ``--revert --version-min V1 --version-max V2``: rebuilds, as the latest
  version, spans the resolver stamped with a version in [V1, V2], with no end
  user. Allowed with the flag off. With ``--apply`` it fails when it wrote fewer
  rows than it selected, and when ``--max-seconds`` stopped it early; the same
  range is then run again to finish. ``--max-rows`` does not apply to it.
* ``--retire-end-users`` (with ``--revert``): also retires the end users the
  resolver created for those versions that no other span references. They are
  selected under the same lease, and each project's are retired before any of
  its spans is reverted, so a run stopped at any point can be finished by
  running the same range again: the spans not yet reverted still name their
  end users, which are then either retired already or retired by the rerun.
  The command fails when it retired fewer than it selected, less the ones a
  live span still carries, which are kept on purpose; that project's spans
  are then left as they were.

Output is counts per project id, the parity reason and the value-free ledger.
It never prints an end user id, token or attribute value.
"""

import math
import re
import uuid
from datetime import UTC, date, datetime, timedelta

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError, CommandParser
from django.utils.dateparse import parse_datetime

# The ledger fields a chunk records; every one is an id, a day, a version or a
# count.
_LEDGER_FIELDS = (
    "pass_id",
    "project_id",
    "day",
    "version_min",
    "version_max",
    "rows",
    "end_users_inserted",
)
# A run's id: hex digits only.
_PASS_ID = re.compile(r"[0-9a-f]{1,32}")
# The parity reasons ``id_signer_parity`` returns, and the reasons a project
# can be stopped at; any other text is not printed.
_PARITY_REASONS = frozenset(
    {"ok", "absent", "absent_peer", "mismatch", "conflict", "unshared", "read_failed"}
)
_STOP_REASONS = frozenset({"share_reached", "cap_reached", "deadline", "ch_error"})
_HELD_REASONS = frozenset({"setting_unresolved", "pii_engines", "pii_scrub"})
_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)


def _timestamp(raw: str) -> datetime:
    """A ``created_at`` bound: an ISO 8601 date-time, UTC when it has no zone."""
    parsed = parse_datetime(raw)
    if parsed is None:
        raise ValueError("expected an ISO 8601 date-time")
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed


def _positive_float(raw: str) -> float:
    value = float(raw)
    if value <= 0:
        raise ValueError("must be positive")
    return value


def _non_negative_float(raw: str) -> float:
    value = float(raw)
    if value < 0:
        raise ValueError("must not be negative")
    return value


def _positive_int(raw: str) -> int:
    value = int(raw)
    if value < 1:
        raise ValueError("must be at least 1")
    return value


def _is_count(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _is_number(value: object) -> bool:
    """A count, or a finite float such as an aggregated cost."""
    return _is_count(value) or (isinstance(value, float) and math.isfinite(value))


def _ledger_value(name: str, value: object) -> str | None:
    """*value* as printable text when it has the shape of its ledger field (a
    count, an id or a day), else None."""
    if _is_count(value):
        return str(value)
    if name == "pass_id":
        return value if isinstance(value, str) and _PASS_ID.fullmatch(value) else None
    try:
        if name == "project_id":
            return str(uuid.UUID(str(value)))
        if name == "day":
            if isinstance(value, date):
                return value.isoformat()
            return date.fromisoformat(str(value)).isoformat()
    except ValueError:
        return None
    return None


def _by_name(item: tuple) -> str:
    return str(item[0])


def _project_label(project_id: object) -> str | None:
    try:
        return str(uuid.UUID(str(project_id)))
    except ValueError:
        return None


def _setting_int(name: str) -> int:
    """The numeric setting *name*, read by name: settings import sets each of
    the resolver's knobs from its spec and validates them as a group."""
    return int(getattr(settings, name))


def _micros(moment: datetime | None) -> int | None:
    """*moment* as integer microseconds since the epoch, exactly."""
    if moment is None:
        return None
    return (moment - _EPOCH) // timedelta(microseconds=1)


class Command(BaseCommand):
    help = (
        "Count (default) or, with --apply, give collector spans the end user "
        "ingestion would give them. --revert undoes a range of resolver "
        "versions. Prints counts only."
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
        scope.add_argument("--all-projects", action="store_true")
        parser.add_argument(
            "--apply",
            action="store_true",
            help="Write. Without it the command only counts.",
        )
        parser.add_argument(
            "--since", type=_timestamp, help="created_at lower bound (ISO 8601)."
        )
        parser.add_argument(
            "--until",
            type=_timestamp,
            help="created_at upper bound (ISO 8601); at most now minus the lag.",
        )
        parser.add_argument(
            "--max-rows", type=_positive_int, help="Most span rows to write."
        )
        parser.add_argument(
            "--max-seconds",
            type=_positive_float,
            default=3600.0,
            help="Wall-clock cap; the run stops between chunks (default 3600).",
        )
        parser.add_argument(
            "--sleep-between-chunks",
            type=_non_negative_float,
            default=2.0,
            help="Pause between chunks in seconds (default 2).",
        )
        parser.add_argument(
            "--revert",
            action="store_true",
            help="Undo the resolver's versions in [--version-min, --version-max].",
        )
        parser.add_argument("--version-min", type=int)
        parser.add_argument("--version-max", type=int)
        parser.add_argument(
            "--retire-end-users",
            action="store_true",
            help="With --revert: also retire the end users those versions created.",
        )

    def handle(self, *args, **options) -> None:
        self._validate(options)
        # None selects every project: --all-projects, or a count with no scope.
        project_ids = [str(project_id) for project_id in options["projects"]] or None

        # Imported after the argument checks: these pull in the ClickHouse
        # clients and the cache.
        from tracer.services.clickhouse.v2 import collector_end_users as resolver

        token = uuid.uuid4().hex
        acquired = resolver.acquire_lease(
            resolver.LOCK_KEY,
            token,
            lease_s=_setting_int("TRACER_COLLECTOR_END_USER_LOCK_LEASE_S"),
        )
        if not acquired:
            raise CommandError("another resolve pass is running")
        failure = None
        try:
            if options["revert"]:
                self._revert(resolver, token, project_ids, options)
            else:
                self._resolve(resolver, token, project_ids, options)
        except CommandError:
            raise
        except resolver.LeaseLost:
            failure = "lease lost; stopped before the next write"
        except resolver.LeaseBusy:
            failure = "another resolve pass is running"
        except resolver.RevertShortfall as exc:
            # Its counts are value-free; they show what was and was not done.
            self._print(exc.result)
            failure = self._shortfall_message(exc)
        except resolver.CollectorEndUserResolveError as exc:
            # Its message is a fixed code, never a value.
            if str(exc) == "pii_engines_unavailable":
                failure = "PII engines unavailable; nothing counted or written"
            else:
                failure = f"resolve failed ({exc})"
        except Exception as exc:  # noqa: BLE001 - reported value-free below
            failure = f"resolve failed ({type(exc).__name__})"
        finally:
            self._release(resolver, token)
        if failure is not None:
            # Raised outside the handler, so no cause or context is attached.
            raise CommandError(failure) from None

    def _validate(self, options: dict) -> None:
        scoped = bool(options["projects"]) or options["all_projects"]
        revert = options["revert"]
        if options["retire_end_users"] and not revert:
            raise CommandError("--retire-end-users needs --revert")
        bounds = (options["version_min"], options["version_max"])
        if revert:
            if None in bounds:
                raise CommandError("--revert needs --version-min and --version-max")
            if bounds[0] > bounds[1]:
                raise CommandError("--version-min is above --version-max")
            if not scoped:
                raise CommandError("--revert needs --project or --all-projects")
            if options["since"] or options["until"]:
                raise CommandError("--since and --until do not apply to --revert")
            if options["max_rows"] is not None:
                raise CommandError("--max-rows does not apply to --revert")
            return
        if bounds != (None, None):
            raise CommandError("--version-min and --version-max need --revert")
        if options["apply"]:
            if not scoped:
                raise CommandError("--apply needs --project or --all-projects")
            if not settings.TRACER_COLLECTOR_END_USER_RESOLVE_ENABLED:
                raise CommandError(
                    "TRACER_COLLECTOR_END_USER_RESOLVE_ENABLED is off; "
                    "--apply is refused"
                )
        since, until = options["since"], options["until"]
        if since and until and since >= until:
            raise CommandError("--since must be before --until")
        # A first check on this host's clock; the resolver checks again against
        # the ClickHouse clock before it reads.
        lag = timedelta(seconds=_setting_int("TRACER_COLLECTOR_END_USER_LAG_S"))
        if until and until > datetime.now(UTC) - lag:
            raise CommandError("--until must be at most now minus the lag")

    def _resolve(self, resolver, token: str, project_ids, options: dict) -> None:
        from tracer.utils.id_signer_fingerprint import PARITY_OK, id_signer_parity

        # Every project, or any selected one that redacts or cannot be resolved.
        # A selection where none redacts needs neither the engines nor key
        # parity: the resolver skips each such project with nothing derived.
        may_redact = project_ids is None or self._any_redacts(project_ids)
        if may_redact:
            self._require_engines()
        # Read with this process's own roles: a command publishes no
        # fingerprint, so only a web or ingestion process's publication can
        # make this ok, never the resolver's own.
        parity = id_signer_parity()
        self.stdout.write(f"key parity: {parity}")
        if options["apply"] and may_redact and parity != PARITY_OK:
            raise CommandError(
                f"key parity is {parity}; a selected project may redact, so "
                "nothing was written"
            )
        # The resolver renews this command's lease before every statement and
        # never writes the scheduled pass's watermark, pending map or cursor.
        result = resolver.resolve_range(
            project_ids=project_ids,
            all_projects=options["all_projects"],
            since_us=_micros(options["since"]),
            until_us=_micros(options["until"]),
            apply=options["apply"],
            max_rows=options["max_rows"],
            max_seconds=options["max_seconds"],
            sleep_between_chunks=options["sleep_between_chunks"],
            lease_token=token,
        )
        self._print(result)
        stopped = result.get("stopped_at")
        if isinstance(stopped, list) and stopped:
            self.stdout.write("Stopped early; rerun with --since from the floors.")
        if not options["apply"]:
            self.stdout.write("Counted only; pass --apply to write.")

    def _revert(self, resolver, token: str, project_ids, options: dict) -> None:
        from tracer.utils.id_signer_fingerprint import id_signer_parity

        # Printed, never a refusal: parity not ok is itself a reason to revert.
        self.stdout.write(f"key parity: {id_signer_parity()}")
        retire = options["retire_end_users"]
        # The resolver selects the spans to revert and, with retire_end_users,
        # the end users to retire, all under this lease and before its first
        # write, so a merge that drops older versions cannot shrink either set.
        # It raises RevertShortfall when it did less than it selected.
        result = resolver.revert_range(
            project_ids=project_ids,
            all_projects=options["all_projects"],
            version_min=options["version_min"],
            version_max=options["version_max"],
            apply=options["apply"],
            retire_end_users=retire,
            max_seconds=options["max_seconds"],
            sleep_between_chunks=options["sleep_between_chunks"],
            lease_token=token,
        )
        self._print(result)
        if not options["apply"]:
            self.stdout.write("Counted only; pass --apply to write.")
            return
        # A second check of the counts the resolver already checked.
        self._require_complete(result, "revert_selected", ("reverted",), "reverted")
        if retire:
            self._require_complete(
                result,
                "retire_expected",
                ("retired", "retire_still_referenced"),
                "retired",
            )

    def _require_complete(
        self, result: dict, expected: str, done: tuple[str, ...], verb: str
    ) -> None:
        """Fail when the counts *done* add up to fewer than *expected*. A count
        the run does not report is 0; any other value fails."""
        values = [result.get(name, 0) for name in (expected, *done)]
        if not all(_is_count(value) for value in values):
            raise CommandError(f"the run reported {expected} in an unexpected shape")
        want, got = values[0], sum(values[1:])
        if got < want:
            raise CommandError(f"{verb} {got} of {want} selected; see the counts")

    def _shortfall_message(self, exc) -> str:
        """The error for a revert or retire that did less than it selected."""
        if exc.reason == "deadline":
            return "--max-seconds stopped the revert; rerun the same range to finish"
        if exc.reason == "nothing_collected":
            return "no end user was selected to retire; nothing was retired"
        if exc.reason == "retire":
            return (
                "retired fewer end users than selected, so that project's spans "
                "were not reverted; see the counts"
            )
        return "reverted fewer spans than selected; see the counts"

    def _any_redacts(self, project_ids: list) -> bool:
        """Whether any selected project redacts. A setting that cannot be
        resolved counts as redacting, and so does a project that is missing."""
        from tracer.models.project import Project
        from tracer.utils.pii_settings import pii_redaction_for_project

        projects = list(Project.with_simulation.filter(pk__in=project_ids))
        if len(projects) != len(set(project_ids)):
            raise CommandError("a selected project was not found")
        for project in projects:
            try:
                if pii_redaction_for_project(project):
                    return True
            except Exception:  # noqa: BLE001 - unresolved fails closed
                return True
        return False

    def _require_engines(self) -> None:
        from tracer.utils.pii_scrubber import require_engines

        failed = False
        try:
            require_engines()
        except Exception:  # noqa: BLE001 - reported value-free below
            failed = True
        if failed:
            raise CommandError("PII engines unavailable; nothing counted or written")

    def _release(self, resolver, token: str) -> None:
        try:
            resolver.release_lease(resolver.LOCK_KEY, token)
        except Exception as exc:  # noqa: BLE001 - the lease expires on its own
            self.stderr.write(
                f"lease release failed ({type(exc).__name__}); it expires on its own"
            )

    def _print(self, result: dict) -> None:
        """Print a run's numbers (counts and finite aggregates such as cost),
        the same per project id, the pass id, the parity reason, where a run
        stopped, the gauge's counts, and the ledger fields in
        ``_LEDGER_FIELDS``. Anything else is not printed but counted as
        ``skipped_fields``, so a result of an unexpected shape never reads as a
        clean run."""
        skipped = 0
        totals = []
        for name, value in sorted(result.items(), key=_by_name):
            if _is_number(value):
                totals.append(f"{name}={value}")
            elif name == "pass_id":
                text = _ledger_value(name, value)
                if text is None:
                    skipped += 1
                else:
                    totals.append(f"pass_id={text}")
            elif name == "parity":
                if value in _PARITY_REASONS:
                    totals.append(f"parity={value}")
                else:
                    skipped += 1
            elif name not in ("projects", "ledger", "stopped_at", "gauge"):
                skipped += 1
        self.stdout.write(f"totals: {' '.join(totals) or 'none'}")
        skipped += self._print_projects("project", result.get("projects"))
        skipped += self._print_stops(result.get("stopped_at"))
        gauge = result.get("gauge")
        if isinstance(gauge, dict):
            completed = gauge.get("completed")
            if isinstance(completed, bool):
                self.stdout.write(f"gauge: completed={completed}")
            else:
                skipped += 1
            skipped += self._print_projects("gauge project", gauge.get("projects"))
            truncated = gauge.get("truncated")
            if isinstance(truncated, list):
                self.stdout.write(f"gauge: truncated_slices={len(truncated)}")
            elif truncated is not None:
                skipped += 1
        elif gauge is not None:
            skipped += 1
        ledger = result.get("ledger")
        if isinstance(ledger, list):
            for row in ledger:
                if not isinstance(row, dict):
                    skipped += 1
                    continue
                fields = []
                for name in _LEDGER_FIELDS:
                    text = _ledger_value(name, row.get(name))
                    if text is not None:
                        fields.append(f"{name}={text}")
                self.stdout.write(f"ledger: {' '.join(fields)}")
        elif ledger is not None:
            skipped += 1
        if skipped:
            self.stdout.write(f"skipped_fields={skipped}")

    def _print_projects(self, prefix: str, projects: object) -> int:
        """Print each project's numbers; return how many fields were skipped.
        The gauge's counts for slices of no one project are under ``_all``."""
        if projects is None:
            return 0
        if not isinstance(projects, dict):
            return 1
        skipped = 0
        for project_id, counts in projects.items():
            label = "_all" if project_id == "_all" else _project_label(project_id)
            if label is None or not isinstance(counts, dict):
                skipped += 1
                continue
            line = []
            for name, value in sorted(counts.items(), key=_by_name):
                if _is_number(value):
                    line.append(f"{name}={value}")
                else:
                    skipped += 1
            self.stdout.write(f"{prefix} {label}: {' '.join(line)}")
        return skipped

    def _print_stops(self, stops: object) -> int:
        """Print where each unfinished project stopped (its created_at floor in
        microseconds and the reason); return how many entries were skipped."""
        if stops is None:
            return 0
        if not isinstance(stops, list):
            return 1
        skipped = 0
        for stop in stops:
            if not isinstance(stop, dict):
                skipped += 1
                continue
            label = _project_label(stop.get("project_id"))
            floor = stop.get("floor_us")
            reason = stop.get("reason")
            known = reason in _STOP_REASONS or reason in _HELD_REASONS
            if label is None or not _is_count(floor) or not known:
                skipped += 1
                continue
            self.stdout.write(f"stopped project {label}: floor_us={floor} {reason}")
        return skipped
