"""
ch25_backfill — copy historical `tracer_observation_span` rows from PG into the
new CH 25.3 `spans` table.

Resumable: state lives in CH `backfill_checkpoints`. Killing and re-running
picks up where it left off; ReplacingMergeTree handles dedup of any rows that
were already inserted.

Operator UX:
    python manage.py ch25_backfill                              # everything
    python manage.py ch25_backfill --project-id <UUID>          # one project
    python manage.py ch25_backfill --since 2026-04-09T00:00:00 --until 2026-04-10
    python manage.py ch25_backfill --dry-run                    # count only
    python manage.py ch25_backfill --status                     # progress check

Memory-constrained nodes:
    python manage.py ch25_backfill --optimize-every 500 --max-memory-per-query 4000000000

Environment / release pass (schema 028), opt-in and dry-run unless --execute:
    python manage.py ch25_backfill --environment-release --project-id <UUID>            # dry run
    python manage.py ch25_backfill --environment-release --project-id <UUID> --execute  # writes
Never run it against real or staging data without the owner's explicit approval.
It reads the project's spans still at the 028 column DEFAULT ('default' / ''),
re-derives environment / release from attrs_* and resource_attrs with the
adapter's derive_environment / derive_release, and sets them with a
parameterised ``ALTER TABLE spans UPDATE`` per batch.
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError

from tracer.services.clickhouse.v2 import get_v2_config
from tracer.services.clickhouse.v2.adapter import (
    DEFAULT_ENVIRONMENT,
    ENVIRONMENT_ATTR_KEYS,
    RELEASE_ATTR_KEYS,
    derive_environment,
    derive_release,
)

ENVIRONMENT_RELEASE_HELP = (
    "Opt-in pass for the schema 028 environment / release columns: re-derive "
    "them from attrs_string / attrs_number / attrs_bool / resource_attrs for "
    "the --project-id spans still at the column DEFAULT, and set them with "
    "ALTER TABLE spans UPDATE in --batch-size batches. Requires --project-id. "
    "Dry run (counts only) unless --execute is given; --dry-run always wins. "
    "Never run it against real or staging data without the owner's explicit "
    "approval."
)

# Every key the adapter derivation reads, in a fixed order (no duplicates).
_DIMENSION_KEYS: tuple[str, ...] = tuple(
    dict.fromkeys(ENVIRONMENT_ATTR_KEYS + RELEASE_ATTR_KEYS)
)


def _resource_path_expr(key: str) -> str:
    """Read one resource attribute from the typed-JSON column as a string.

    The typed JSON column stores a dotted key ("deployment.environment") as a
    nested path, so each segment is quoted separately. Keys are the constant
    adapter keys above, never user input.
    """
    path = ".".join(f"`{part}`" for part in key.split("."))
    return f"CAST(resource_attrs.{path} AS Nullable(String))"


_ENV_REL_SELECT_SQL = (
    "SELECT id, attrs_string, attrs_number, attrs_bool, "
    + ", ".join(_resource_path_expr(key) for key in _DIMENSION_KEYS)
    + " FROM spans FINAL"
    " WHERE project_id = %(project_id)s"
    " AND environment = %(default_environment)s AND release = ''"
    " AND id > %(after_id)s"
    " ORDER BY id LIMIT %(limit)s"
)

_ENV_REL_UPDATE_SQL = (
    "ALTER TABLE spans UPDATE environment = %(environment)s, release = %(release)s"
    " WHERE project_id = %(project_id)s AND id IN %(ids)s"
    " AND environment = %(default_environment)s AND release = ''"
)


# Ids are inlined into the ALTER text; ClickHouse parses at most 256 KiB of it.
# Same bound as the outbox reconcile (RECONCILE_CHUNK).
_ENV_REL_UPDATE_CHUNK = 2000


def derive_environment_release(row) -> tuple[str, str]:
    """(environment, release) for one selected span row, via the adapter."""
    _span_id, strings, numbers, bools, *resource_values = row
    span_attrs: dict = {}
    span_attrs.update({k: bool(v) for k, v in (bools or {}).items()})
    span_attrs.update(numbers or {})
    span_attrs.update(strings or {})
    resource_attrs = {
        key: value
        for key, value in zip(_DIMENSION_KEYS, resource_values, strict=False)
        if value is not None
    }
    return (
        derive_environment(span_attrs, resource_attrs),
        derive_release(span_attrs, resource_attrs),
    )


class Command(BaseCommand):
    help = (
        "Backfill PG tracer_observation_span → CH 25.3 spans (resumable). "
        "--environment-release: opt-in, tenant-scoped, dry-run-by-default pass "
        "for the schema 028 environment / release columns; never run it against "
        "real or staging data without the owner's explicit approval."
    )

    def add_arguments(self, parser):
        # Run controls
        parser.add_argument("--batch-size", type=int, default=50_000)
        parser.add_argument("--project-id", action="append", default=None,
                            help="Limit to this project (repeatable). Default: all projects.")
        parser.add_argument("--since", default=None,
                            help="Only windows where start_time >= this (ISO8601 UTC)")
        parser.add_argument("--until", default=None,
                            help="Only windows where start_time < this (ISO8601 UTC)")
        parser.add_argument("--dry-run", action="store_true",
                            help="Discover + count rows without writing to CH")
        parser.add_argument("--max-windows", type=int, default=None,
                            help="Cap windows per run (smoke testing)")
        parser.add_argument("--status", action="store_true",
                            help="Print checkpoint summary and exit")
        # Memory tunables (per DECISIONS #021/#025)
        parser.add_argument("--optimize-every", type=int, default=0,
                            help="Run OPTIMIZE TABLE every N windows (default 0=off). "
                                 "Bounds active-part count on small CH nodes.")
        parser.add_argument("--max-memory-per-query", type=int, default=0,
                            help="Apply max_memory_usage setting to every CH connection (bytes).")
        # Environment / release pass (schema 028). Opt-in, dry run by default.
        parser.add_argument("--environment-release", action="store_true",
                            help=ENVIRONMENT_RELEASE_HELP)
        parser.add_argument("--execute", action="store_true",
                            help="With --environment-release: apply the updates. "
                                 "Without it the pass is a dry run. Never run it "
                                 "against real or staging data without the "
                                 "owner's explicit approval.")

    def _ch_client(self):
        import clickhouse_connect

        cfg = get_v2_config()
        return clickhouse_connect.get_client(
            host=cfg["host"], port=cfg["http_port"],
            username=cfg["user"], password=cfg["password"] or "",
            database=cfg["database"],
            send_receive_timeout=300,
        )

    def _environment_release(self, opts) -> None:
        project_ids = opts["project_id"] or []
        if not project_ids:
            raise CommandError(
                "--environment-release requires an explicit --project-id "
                "(repeatable); it never runs across every tenant."
            )
        batch_size = opts["batch_size"]
        if batch_size <= 0:
            raise CommandError("--batch-size must be positive.")
        dry_run = opts["dry_run"] or not opts["execute"]
        self.stdout.write(self.style.WARNING(
            "environment/release backfill — never run against real or staging "
            "data without the owner's explicit approval."))
        self.stdout.write(f"mode: {'DRY RUN (no writes)' if dry_run else 'EXECUTE'}")

        client = self._ch_client()
        for project_id in project_ids:
            scanned = changed = 0
            after_id = ""
            while True:
                rows = client.query(
                    _ENV_REL_SELECT_SQL,
                    parameters={
                        "project_id": project_id,
                        "default_environment": DEFAULT_ENVIRONMENT,
                        "after_id": after_id,
                        "limit": batch_size,
                    },
                ).result_rows
                if not rows:
                    break
                scanned += len(rows)
                after_id = rows[-1][0]
                groups: dict[tuple[str, str], list[str]] = {}
                for row in rows:
                    values = derive_environment_release(row)
                    if values != (DEFAULT_ENVIRONMENT, ""):
                        groups.setdefault(values, []).append(row[0])
                for (environment, release), ids in groups.items():
                    changed += len(ids)
                    if dry_run:
                        continue
                    for start in range(0, len(ids), _ENV_REL_UPDATE_CHUNK):
                        client.command(
                            _ENV_REL_UPDATE_SQL,
                            parameters={
                                "environment": environment,
                                "release": release,
                                "project_id": project_id,
                                "ids": tuple(ids[start : start + _ENV_REL_UPDATE_CHUNK]),
                                "default_environment": DEFAULT_ENVIRONMENT,
                            },
                            settings={"mutations_sync": 1},
                        )
                if len(rows) < batch_size:
                    break
            verb = "would update" if dry_run else "updated"
            self.stdout.write(
                f"project {project_id}: scanned {scanned} default span(s), "
                f"{verb} {changed}."
            )

    def handle(self, *args, **opts):
        if opts["environment_release"]:
            self._environment_release(opts)
            return
        if opts["execute"]:
            raise CommandError("--execute only applies to --environment-release.")
        # Import here so `manage.py help` doesn't require CH driver to be installed.
        # The backfill orchestrator script lives next to v2/ for now; it's the
        # validated implementation. After full integration it'll move into
        # tracer/services/clickhouse/v2/backfill.py as a proper module.
        # For this phase we shell out so we don't have to refactor the script's
        # main() into a callable with kwargs.
        import subprocess

        cfg = get_v2_config()
        pg = settings.DATABASES["default"]

        # Locate the orchestrator. Phase 1: still in planning/.../scripts/.
        # Phase 2 (next): copy it next to v2/ and call its main() directly.
        from tracer.services.clickhouse import v2 as v2_pkg
        candidate = Path(v2_pkg.__file__).resolve().parent / "backfill.py"
        if not candidate.is_file():
            # Fall back to the migration-repo source until the copy lands.
            candidate = Path(settings.BASE_DIR).parent.parent / "planning" / "clickhouse-rearch" / "migration" / "scripts" / "backfill_pg_to_ch.py"
        if not candidate.is_file():
            raise CommandError(f"backfill script not found at {candidate}")

        argv = [
            sys.executable, str(candidate),
            # Coerce passwords to str — None (e.g. legacy CLICKHOUSE.CH_PASSWORD
            # unset) makes subprocess.call raise "expected str, not NoneType".
            "--pg-host", pg["HOST"], "--pg-port", str(pg["PORT"]),
            "--pg-user", pg["USER"], "--pg-pass", pg["PASSWORD"] or "", "--pg-db", pg["NAME"],
            "--ch-host", cfg["host"],
            "--ch-http-port", str(cfg["http_port"]),
            "--ch-tcp-port", str(cfg["tcp_port"]),
            "--ch-user", cfg["user"],
            "--ch-pass", cfg["password"] or "",
            "--ch-db", cfg["database"],
            "--batch-size", str(opts["batch_size"]),
        ]
        if opts["status"]:
            argv.append("--status")
        if opts["dry_run"]:
            argv.append("--dry-run")
        if opts["project_id"]:
            for pid in opts["project_id"]:
                argv.extend(["--project-id", pid])
        if opts["since"]:
            argv.extend(["--since", opts["since"]])
        if opts["until"]:
            argv.extend(["--until", opts["until"]])
        if opts["max_windows"] is not None:
            argv.extend(["--max-windows", str(opts["max_windows"])])
        if opts["optimize_every"]:
            argv.extend(["--optimize-every", str(opts["optimize_every"])])
        if opts["max_memory_per_query"]:
            argv.extend(["--max-memory-per-query", str(opts["max_memory_per_query"])])

        rc = subprocess.call(argv)
        if rc != 0:
            raise CommandError(f"ch25_backfill exited {rc} — see structured logs above. "
                               f"3=at-least-one-window-raised, 4=count-mismatch (failed_validation).")
        self.stdout.write(self.style.SUCCESS("✓ backfill clean."))
