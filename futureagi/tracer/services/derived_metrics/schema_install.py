"""The TrajectDB tables Metrics needs: schema file 004 and its extra columns.

``--apply`` is a step of every install path (bootstrap_install). It does nothing
while METRICS_ENABLED is off, so turning Metrics on later applies it on the next
bootstrap. The schema runner (tracer.services.trajectdb.apply_schema) records a
receipt per file and skips files whose receipt matches; the added columns use
``IF NOT EXISTS``. Every rerun is a no-op.

004 has no column for part of a field value, a frozen run or a source dependency
(storage.MetricTable.extensions). TrajectDB answers a SELECT of an unknown column
with NULL instead of an error, so a missing one would read as missing data. The
probe therefore checks every column the engine stores.

``--check`` only reads: with Metrics on, it exits 1 while the schema is missing.
Install paths pass ``--advisory``: a failure is reported and the exit code is 0,
so the rest of the product still starts. The API and the refresh worker run the
same probe (:func:`ensure_installed`) and answer ``metric_schema_not_installed``
instead of reporting "recalculating" indefinitely.
"""

from __future__ import annotations

import argparse
import os
import sys
import time
from collections.abc import Callable, Iterable

from tracer.services.derived_metrics.storage import ALL_TABLES, extension_statements

# 001 adds the columns of ``spans`` the metrics read, 002 the id remaps and
# deleted_traces; 004 holds the metric tables and the ``derived_metrics`` view.
FILES = (
    "001_builtin_extensions.sql",
    "002_core_tables.sql",
    "004_derived_metrics.sql",
)
VIEW = "derived_metrics"
TABLES = tuple(ALL_TABLES)

CAUSES = {
    1: "schema_missing",
    2: "drift_detected",
    3: "apply_aborted_or_trajectdb_unreachable",
}

MESSAGE = "Metrics schema not installed"
COMMAND = "python -m tracer.services.derived_metrics.schema_install --apply"
HINT = f"Run `{COMMAND}` in the backend image, or set METRICS_ENABLED=0."
# A missing schema is checked again after this many seconds; a present one
# never is (nothing removes it while the process runs).
RECHECK_SECONDS = 30.0


class _Readiness:
    """Per-process probe cache: a found schema is final, a missing one is
    reused until ``recheck_at``."""

    installed = False
    recheck_at = 0.0
    absent: tuple[str, ...] = ()


_cache = _Readiness()


class MetricSchemaNotInstalled(Exception):
    code = "metric_schema_not_installed"

    def __init__(self, absent: Iterable[str] = ()):
        self.absent = tuple(absent)
        super().__init__(f"{MESSAGE}. {HINT}")


def missing(client=None) -> list[str]:
    """Every table the store lacks, and ``table.column`` for a missing column.

    ``system.columns`` cannot answer this: it silently omits a table the
    credential does not own.
    """
    from tracer.services.derived_metrics.publication import described
    from tracer.services.trajectdb import get_trajectdb_client

    client = client or get_trajectdb_client()
    absent = []
    for table in ALL_TABLES.values():
        found = described(client, table.name)
        if found is None:
            absent.append(table.name)
        else:
            absent.extend(
                f"{table.name}.{column}"
                for column in table.physical_columns
                if column not in found
            )
    if described(client, VIEW) is None:
        absent.append(VIEW)
    return absent


def ensure_installed(
    client=None, *, clock: Callable[[], float] = time.monotonic
) -> None:
    """Raise MetricSchemaNotInstalled while the Metrics schema is missing.

    Without a client the process's own one is asked. A probe that cannot reach
    TrajectDB raises its own error and caches nothing."""
    if _cache.installed:
        return
    if clock() < _cache.recheck_at:
        raise MetricSchemaNotInstalled(_cache.absent)
    absent = missing(client)
    if absent:
        _cache.absent, _cache.recheck_at = tuple(absent), clock() + RECHECK_SECONDS
        raise MetricSchemaNotInstalled(absent)
    _cache.installed = True


def _say(message: str) -> None:
    sys.stdout.write(f"[metrics-schema] {message}\n")
    sys.stdout.flush()


def _apply() -> int:
    from django.conf import settings

    from tfc.utils.trajectdb_auth import credential_from
    from tracer.services.trajectdb import get_trajectdb_client
    from tracer.services.trajectdb.apply_schema import SchemaApplier, TrajectDBHTTP

    config = settings.TRAJECTDB
    credential = credential_from(
        config["TRAJECTDB_ADMIN_API_KEY"], config["TRAJECTDB_ADMIN_API_KEY_FILE"]
    ) or credential_from(config["TRAJECTDB_API_KEY"], config["TRAJECTDB_API_KEY_FILE"])
    runner = TrajectDBHTTP(
        config["TRAJECTDB_URL"],
        api_key=credential() if credential else "",
        ca_cert=config["TRAJECTDB_CA_CERT"],
    )
    _say(f"applying {', '.join(FILES)}")
    try:
        SchemaApplier(runner).apply(selected=FILES)
        client = get_trajectdb_client("admin")
        for statement in extension_statements():
            client.command(statement)
    except Exception as exc:
        if "schema drift" in str(exc):
            _say(
                "a schema file changed after it was applied. Review that change; "
                "set METRICS_ENABLED=0 to start without Metrics meanwhile."
            )
            return 2
        # The message can quote a statement or the endpoint; the type is enough.
        _say(
            f"TrajectDB refused a Metrics schema statement ({type(exc).__name__}). "
            "Check that its credential may change the schema."
        )
        return 3
    return 0


def _check() -> int:
    try:
        absent = missing()
    except Exception as exc:  # noqa: BLE001 - any unreadable probe is reported as exit 3
        # Client messages can carry connection details; the type is enough.
        _say(f"could not read the metric tables ({type(exc).__name__})")
        return 3
    if absent:
        _say(f"{MESSAGE}: missing {', '.join(absent)}. {HINT}")
        return 1
    _say("Metrics schema installed")
    return 0


def main(argv: list[str] | None = None) -> int:
    os.environ.setdefault("DJANGO_SETTINGS_MODULE", "tfc.settings.settings")
    parser = argparse.ArgumentParser(
        prog="schema_install",
        description="Apply or check the TrajectDB schema Metrics needs.",
    )
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--apply", action="store_true", help="apply missing files")
    mode.add_argument("--check", action="store_true", help="only verify (read-only)")
    parser.add_argument(
        "--advisory",
        action="store_true",
        help="report a failure but exit 0, so startup continues without Metrics",
    )
    args = parser.parse_args(argv)
    try:
        code = _run(args)
    except Exception as exc:
        if not args.advisory:
            raise
        # Client messages can carry connection details; the type is enough.
        _say(f"the Metrics schema step failed ({type(exc).__name__})")
        code = 3
    if code:
        # Never silent: one ERROR record names the step and the cause, whether
        # or not startup continues.
        import structlog

        structlog.get_logger(__name__).error(
            "metrics_schema_step_failed",
            step="apply" if args.apply else "check",
            cause=CAUSES.get(code, f"exit_{code}"),
            exit_code=code,
            advisory=args.advisory,
        )
    if code and args.advisory:
        _say(
            "continuing without Metrics: its pages and refreshes answer "
            f"metric_schema_not_installed until this is fixed (exit {code})"
        )
        return 0
    return code


def _run(args: argparse.Namespace) -> int:
    from tracer.services.derived_metrics.feature_flag import metrics_enabled

    if not metrics_enabled():
        _say("METRICS_ENABLED is off; nothing to do")
        return 0
    from django.apps import apps

    if not apps.ready:
        # The probe imports the metric models. As a command of its own (HINT, the
        # Compose job) nothing has loaded the apps yet.
        import django

        django.setup()
    if args.apply:
        code = _apply()
        if code:
            return code
    return _check()


if __name__ == "__main__":
    sys.exit(main())
