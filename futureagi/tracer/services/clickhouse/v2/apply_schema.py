#!/usr/bin/env python3
"""
apply_schema.py — Idempotent ClickHouse schema runner.

Reads files from schema/*.sql in lexical order, applies each, records the
content sha256 + applied_at in the `schema_versions` table inside whichever
database --ch-database points at (default: `default`). Re-runs are no-ops
unless a file's content has drifted (then we error out unless --force).

Schema files use UNQUALIFIED table names (`spans`, not `default.spans`) so
that --ch-database is the single switch for choosing a dev / test / prod
database without editing SQL.

Design decisions (DECISIONS.md #004):
    • Append-only: schema files are never deleted or edited after apply.
    • Hash-tracked: drift = file changed after apply = manual decision required.
    • DDL is statement-by-statement (CH doesn't have multi-statement transactions).
    • Each file is split on `;\n` and each statement is sent individually so we
      get precise error locations.
    • Empty / comment-only statements are skipped.
    • XML config files (001_storage_policy.xml, _local_overrides.xml) are NOT
      handled here — they're loaded by the CH server at boot via volume mount.

Usage:
    apply_schema.py --schema-dir schema --ch-host 127.0.0.1 --ch-http-port 19001
    apply_schema.py --status                                  # show applied versions
    apply_schema.py --force --files 002_spans_v2.sql ...      # bypass hash check

Exit codes:
    0   success or no-op
    1   user error (bad flags, file missing)
    2   drift detected without --force
    3   CH error during apply
"""

from __future__ import annotations

import argparse
import hashlib
import os
import re
import sys
import time
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path

import clickhouse_connect  # HTTP — easier to debug than native here
import structlog

from tfc.utils.redaction import redact_secret
from tracer.services.clickhouse.v2.apply_schema_rewriter import (
    extract_table_name as _extract_table_name,
)
from tracer.services.clickhouse.v2.apply_schema_rewriter import (
    rewrite_for_replicated,
    split_statements,
    with_dictionary_credentials,
)
from tracer.services.clickhouse.v2.schema_topology import (
    CATALOG_TOPOLOGY_GUARD_TABLES,
    SchemaTopology,
    SchemaTopologyError,
    is_hosted_production,
)

# ──────────────────────────────────────────────────────────────────────────────
# Logging — structured, machine-parseable, never print()
# ──────────────────────────────────────────────────────────────────────────────
log = structlog.get_logger("apply_schema")


def _configure_logging() -> None:
    """Configure structlog for CLI runs. Called from main(), not at import, so
    importing this module never mutates the process's global structlog config."""
    structlog.configure(
        processors=[
            structlog.processors.TimeStamper(fmt="iso"),
            structlog.processors.add_log_level,
            structlog.processors.JSONRenderer(),
        ],
    )


# ──────────────────────────────────────────────────────────────────────────────
# CLI
# ──────────────────────────────────────────────────────────────────────────────
def build_argparser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    p.add_argument(
        "--schema-dir",
        type=Path,
        # Default is THIS module's schema dir (v2). Earlier the default pointed
        # to ../schema which resolved to the legacy CH 24.10 schema directory
        # — codex review P1 finding. Tests sweep the v2 dir explicitly so they
        # didn't catch this, but a CLI user could have applied legacy SQL to
        # CH 25.3 by accident.
        default=Path(__file__).parent / "schema",
        help="Directory containing *.sql files (default: this module's v2 schema/)",
    )
    p.add_argument("--ch-host", default="127.0.0.1")
    p.add_argument("--ch-http-port", type=int, default=19001)
    p.add_argument("--ch-user", default="default")
    p.add_argument("--ch-password", default=os.environ.get("CH_PASSWORD", ""))
    p.add_argument("--ch-database", default="default")
    p.add_argument("--status", action="store_true", help="Show applied versions, exit")
    p.add_argument(
        "--force",
        action="store_true",
        help="Apply even if hash drift detected (requires DECISIONS.md justification)",
    )
    p.add_argument(
        "--files",
        nargs="+",
        default=None,
        help="Apply only these files (relative to --schema-dir). "
        "Default: all *.sql in order, except gated files.",
    )
    p.add_argument(
        ALLOW_GATED_FLAG,
        dest="allow_gated",
        action="store_true",
        help=(
            "Allow gated schema files (040_trajectory_items.sql). A plain run skips "
            f"them, and naming one in --files without this flag (or {ALLOW_GATED_ENV}=1"
            ", which counts for named files only) is refused before anything runs."
        ),
    )
    p.add_argument(
        "--replicated",
        action="store_true",
        help=(
            "Rewrite engine declarations to their Replicated* variants and append "
            "ON CLUSTER to CREATE TABLE / CREATE MATERIALIZED VIEW. Use in production "
            "where tables are coordinated via ZooKeeper / ClickHouse Keeper. The local "
            "test rig (single-node, no Keeper) does NOT use this flag."
        ),
    )
    p.add_argument(
        "--cluster",
        default=None,
        help="Cluster name for --replicated. Must be supplied explicitly and match "
        "the remote_servers config on the target CH cluster.",
    )
    p.add_argument(
        "--zk-table-path-prefix",
        default=None,
        help=(
            "ZooKeeper/Keeper path prefix for Replicated tables. Must be supplied "
            "explicitly. Each table gets "
            "<prefix>/{shard}/<table>. {shard} and {replica} are resolved by "
            "CH macros server-side. The '/ch25' segment namespaces v2 tables "
            "away from the legacy '/clickhouse/tables/{shard}/<table>' paths "
            "used by the existing CH 24.10 tables (per schema.py:760). Sharing "
            "the path would cause replica-metadata collisions on the same "
            "Keeper instance — codex review P0 finding."
        ),
    )
    return p


# ──────────────────────────────────────────────────────────────────────────────
# DDL helpers
# ──────────────────────────────────────────────────────────────────────────────
@dataclass(frozen=True)
class SchemaFile:
    path: Path
    sha256: str

    @classmethod
    def from_path(cls, p: Path) -> SchemaFile:
        return cls(path=p, sha256=hashlib.sha256(p.read_bytes()).hexdigest())


@dataclass(frozen=True)
class LocalMergeTreeConflict:
    """A table that would make replicated CREATE IF NOT EXISTS unsafe."""

    host: str
    table: str
    engine: str

    def as_log_dict(self) -> dict[str, str]:
        return {
            "host": self.host,
            "table": self.table,
            "engine": self.engine,
        }


def find_local_merge_tree_conflicts(
    client,
    *,
    database: str,
    cluster: str,
) -> list[LocalMergeTreeConflict]:
    """Find local catalog/version tables across every target replica.

    A replicated ``CREATE TABLE IF NOT EXISTS`` silently preserves an existing
    local MergeTree. Refuse before the first DDL instead of leaving a mixed
    topology whose rows and schema history diverge by replica.
    """

    guarded_names = ", ".join(
        f"'{name}'" for name in sorted(CATALOG_TOPOLOGY_GUARD_TABLES)
    )
    rows = client.query(
        f"""
        SELECT hostName(), name, engine
        FROM clusterAllReplicas(%(cluster)s, system.tables)
        WHERE database = %(database)s
          AND name IN ({guarded_names})
        ORDER BY hostName(), name
        """,
        parameters={"cluster": cluster, "database": database},
    ).result_rows
    conflicts = []
    for host, table, engine in rows:
        normalized_table = str(table)
        if normalized_table not in CATALOG_TOPOLOGY_GUARD_TABLES:
            continue
        normalized_engine = str(engine or "")
        lowered_engine = normalized_engine.lower()
        if lowered_engine.endswith("mergetree") and not lowered_engine.startswith(
            "replicated"
        ):
            conflicts.append(
                LocalMergeTreeConflict(
                    host=str(host),
                    table=normalized_table,
                    engine=normalized_engine,
                )
            )
    return sorted(conflicts, key=lambda item: (item.host, item.table, item.engine))


def ensure_versions_table(
    client,
    *,
    replicated: bool = False,
    cluster: str = "default",
    zk_prefix: str = "/clickhouse/tables",
) -> None:
    """Create schema_versions if it doesn't exist. Bootstrap; not tracked itself.

    Uses unqualified table name so it lands in the connection's current database
    (set via --ch-database). Schema files use the same convention so dev / test /
    prod can use whichever DB they need without editing SQL.

    In `replicated` mode we MUST use ReplicatedMergeTree for this table too —
    otherwise each replica would track its own apply history and they'd
    diverge. ON CLUSTER ensures the DDL fans out atomically.
    """
    on_cluster = f" ON CLUSTER '{cluster}'" if replicated else ""
    if replicated:
        engine = (
            f"ReplicatedMergeTree('{zk_prefix}/{{shard}}/schema_versions', "
            f"'{{replica}}')"
        )
    else:
        engine = "MergeTree"
    client.command(f"""
        CREATE TABLE IF NOT EXISTS schema_versions{on_cluster} (
            filename   String,
            sha256     FixedString(64),
            applied_at DateTime64(3, 'UTC') DEFAULT now64(3, 'UTC'),
            applied_by String DEFAULT '',
            notes      String DEFAULT ''
        ) ENGINE = {engine} ORDER BY (filename, applied_at)
    """)


def fetch_applied(
    client,
    *,
    topology: SchemaTopology | None = None,
) -> dict[str, str]:
    """Return the most recent hashes for one exact schema topology.

    NOTE: CH `FixedString(64)` round-trips as Python `bytes` via clickhouse-connect.
    Decode to str so comparisons against `hashlib.sha256(...).hexdigest()` work.
    The cast also handles the case where CH ever returns str directly (no-op).

    Historical local applies stored blank ``notes``. They remain part of the
    local identity only; a replicated apply can never inherit their skip/drift
    decisions.
    """
    topology = topology or SchemaTopology.from_options(replicated=False)
    rows = client.query(
        """
        SELECT filename, argMax(sha256, applied_at) AS sha256
        FROM   schema_versions
        WHERE  notes = %(topology_identity)s
           OR (%(include_legacy_local)s = 1 AND notes = '')
        GROUP  BY filename
        """,
        parameters={
            "topology_identity": topology.version_identity,
            "include_legacy_local": int(topology.includes_legacy_local_versions),
        },
    ).result_rows
    out: dict[str, str] = {}
    for fn, sha in rows:
        if isinstance(sha, bytes):
            sha = sha.decode("ascii")
        out[fn] = sha
    return out


# ──────────────────────────────────────────────────────────────────────────────
# Gated schema files
# ──────────────────────────────────────────────────────────────────────────────
# Files that must never be applied as a side effect of an ordinary schema run.
# 040 creates the trajectory store and alters `spans`; it is applied only as a
# deliberate, separately approved step. Listed by exact name on purpose: a new
# file is gated only when it is added here.
GATED_SCHEMA_FILES: frozenset[str] = frozenset({"040_trajectory_items.sql"})

# Flag and environment variable that allow a gated file to be applied.
ALLOW_GATED_FLAG = "--allow-trajectory-store-schema"
ALLOW_GATED_ENV = "FI_ALLOW_TRAJECTORY_STORE_SCHEMA"


class GatedSchemaFileError(Exception):
    """A gated schema file was requested without the explicit allow flag."""


def _is_gated(name: str) -> bool:
    return Path(name).name.lower() in GATED_SCHEMA_FILES


def gated_files_allowed(
    flag: bool,
    environ: Mapping[str, str] | None = None,
    *,
    named: bool = False,
) -> bool:
    """True when the caller explicitly allowed gated files.

    The flag allows them. The environment variable allows them only for files
    named with ``--files`` (``named=True``), and only when it is "1", "true" or
    "yes" (any case); unset, empty, "0" and anything else keep them gated. A
    stray environment variable therefore never makes a plain run (migration
    0078, the cutover schema phase) apply a gated file.
    """
    if flag:
        return True
    if not named:
        return False
    env = os.environ if environ is None else environ
    return env.get(ALLOW_GATED_ENV, "").strip().lower() in ("1", "true", "yes")


def discover_files(
    schema_dir: Path,
    only: Iterable[str] | None,
    *,
    allow_gated: bool = False,
) -> list[SchemaFile]:
    """Return the schema files to consider, in lexical order.

    Without ``only`` (a plain run), gated files are left out and every other
    top-level ``*.sql`` file is returned. With ``only``, naming a gated file
    without ``allow_gated`` raises :class:`GatedSchemaFileError`.
    """
    if only:
        names = list(only)
        refused = sorted(n for n in names if _is_gated(n))
        if refused and not allow_gated:
            raise GatedSchemaFileError(
                f"refusing gated schema file(s) {refused}: pass {ALLOW_GATED_FLAG} "
                f"(or set {ALLOW_GATED_ENV}=1) only for an approved apply"
            )
        files = [schema_dir / name for name in names]
        missing = [p for p in files if not p.exists()]
        if missing:
            log.error("missing_files", missing=[str(m) for m in missing])
            sys.exit(1)
    else:
        files = sorted(
            p for p in schema_dir.glob("*.sql") if not p.name.startswith("_")
        )
        if not allow_gated:
            gated = [p.name for p in files if _is_gated(p.name)]
            if gated:
                log.info(
                    "schema_file_gated",
                    files=gated,
                    hint=f"not applied by a plain run; needs {ALLOW_GATED_FLAG}",
                )
            files = [p for p in files if not _is_gated(p.name)]
    return [SchemaFile.from_path(p) for p in files]


def apply_file(
    client,
    sf: SchemaFile,
    applied_by: str,
    *,
    replicated: bool = False,
    cluster: str = "default",
    zk_prefix: str = "/clickhouse/tables",
    topology: SchemaTopology | None = None,
    ch_user: str = "default",
    ch_password: str = "",
) -> int:
    """Apply one file. Returns the number of statements executed.

    When `replicated=True`, each statement is passed through
    `rewrite_for_replicated` to swap engines and append ON CLUSTER. The
    rewrite is deterministic — the schema_versions row records the
    ORIGINAL file sha256 (not the rewritten content), so re-applying with
    the same validated topology continues to be a no-op via the existing
    drift-detection path. Local and replicated histories never share an
    identity.

    Dictionaries with a local `SOURCE(CLICKHOUSE(...))` get `ch_user` /
    `ch_password` (the credentials this run connects with) at execution time
    only, when a password is set; the file, its sha256 and every log line keep
    the packaged, credential-free text.
    """
    expected_topology = SchemaTopology.from_options(
        replicated=replicated,
        cluster=cluster if replicated else None,
        zk_table_path_prefix=zk_prefix if replicated else None,
    )
    if topology is not None and topology != expected_topology:
        raise SchemaTopologyError(
            "schema apply topology identity does not match rewrite topology"
        )
    topology = topology or expected_topology
    sql = sf.path.read_text()
    statements = split_statements(sql)
    log.info(
        "apply_file_begin",
        file=sf.path.name,
        sha256=sf.sha256[:12],
        statements=len(statements),
        replicated=replicated,
    )
    for i, stmt in enumerate(statements, 1):
        if replicated:
            table_name = _extract_table_name(stmt)
            if table_name:
                stmt = rewrite_for_replicated(
                    stmt,
                    table_name=table_name,
                    cluster=cluster,
                    zk_prefix=zk_prefix,
                )
        first_line = stmt.splitlines()[0][:80]
        log.info(
            "apply_statement",
            file=sf.path.name,
            n=i,
            of=len(statements),
            preview=first_line,
        )
        try:
            client.command(with_dictionary_credentials(stmt, ch_user, ch_password))
        except Exception as e:
            log.error(
                "statement_failed",
                file=sf.path.name,
                n=i,
                statement_preview=stmt[:500],
                err=redact_secret(str(e), ch_password),
            )
            raise
    # Record successful apply
    client.insert(
        "schema_versions",
        [[sf.path.name, sf.sha256, applied_by, topology.version_identity]],
        column_names=["filename", "sha256", "applied_by", "notes"],
    )
    log.info(
        "apply_file_complete",
        file=sf.path.name,
        statements=len(statements),
        topology=topology.version_identity,
    )
    return len(statements)


_DB_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


def ensure_database(args, *, replicated: bool, cluster: str | None) -> int:
    """CREATE DATABASE IF NOT EXISTS for the target database.

    Uses a bootstrap connection with no ``database=`` (the server-side
    ``default`` database always exists): a client bound to a missing database
    fails its first command with UNKNOWN_DATABASE (81), so a fresh stack whose
    v2 database is not ``default`` could never apply its schema.
    Returns 0 on success or skip, 1 on an invalid identifier.
    """
    db = args.ch_database
    if not _DB_NAME_RE.match(db or ""):
        log.error("invalid_database_name", database=db)
        return 1
    if db == "default":
        return 0  # always exists; also avoids needing a CREATE grant
    bootstrap = clickhouse_connect.get_client(
        host=args.ch_host,
        port=args.ch_http_port,
        username=args.ch_user,
        password=args.ch_password,
        send_receive_timeout=120,
    )
    # Replicated: the database must exist on every replica before the
    # versions table's ON CLUSTER DDL fans out.
    on_cluster = f" ON CLUSTER '{cluster or 'default'}'" if replicated else ""
    try:
        bootstrap.command(f"CREATE DATABASE IF NOT EXISTS `{db}`{on_cluster}")
        log.info("database_ensured", database=db, replicated=replicated)
    except Exception as exc:  # noqa: BLE001 - best effort, the bound client fails loudly
        # e.g. no CREATE DATABASE grant on a pre-provisioned database. The
        # real connection below fails loudly if it is genuinely missing.
        log.warning(
            "database_ensure_failed",
            database=db,
            error_type=type(exc).__name__,
        )
    finally:
        bootstrap.close()
    return 0


# ──────────────────────────────────────────────────────────────────────────────
# Main
# ──────────────────────────────────────────────────────────────────────────────
def main(argv: list[str] | None = None) -> int:
    _configure_logging()
    args = build_argparser().parse_args(argv)
    # The environment variable counts only for files named with --files.
    allow_gated = gated_files_allowed(args.allow_gated, named=bool(args.files))

    # Refuse a named gated file before connecting, so nothing at all runs.
    if args.files and not args.status:
        try:
            discover_files(args.schema_dir, args.files, allow_gated=allow_gated)
        except GatedSchemaFileError as exc:
            log.error("gated_schema_file_refused", error=str(exc))
            return 1

    try:
        topology = SchemaTopology.from_options(
            replicated=args.replicated,
            cluster=args.cluster,
            zk_table_path_prefix=args.zk_table_path_prefix,
            require_replicated=is_hosted_production(
                os.environ.get("ENV_TYPE", ""),
                os.environ.get("CLOUD_DEPLOYMENT", ""),
            ),
        )
    except SchemaTopologyError as exc:
        log.error("invalid_schema_topology", error=str(exc))
        return 1

    rc = ensure_database(
        args,
        replicated=topology.replicated,
        cluster=str(topology.cluster) if topology.cluster else None,
    )
    if rc:
        return rc

    log.info(
        "connect",
        host=args.ch_host,
        port=args.ch_http_port,
        database=args.ch_database,
        topology=topology.version_identity,
    )
    client = clickhouse_connect.get_client(
        host=args.ch_host,
        port=args.ch_http_port,
        username=args.ch_user,
        password=args.ch_password,
        database=args.ch_database,
        # Sane request settings for DDL
        send_receive_timeout=120,
    )

    if topology.replicated:
        try:
            conflicts = find_local_merge_tree_conflicts(
                client,
                database=args.ch_database,
                cluster=str(topology.cluster),
            )
        except Exception as exc:
            log.error(
                "replicated_topology_preflight_failed",
                database=args.ch_database,
                cluster=topology.cluster,
                error_type=type(exc).__name__,
            )
            return 3
        if conflicts:
            log.error(
                "replicated_local_mergetree_conflict",
                database=args.ch_database,
                topology=topology.version_identity,
                conflicts=[conflict.as_log_dict() for conflict in conflicts],
                hint=(
                    "refusing CREATE IF NOT EXISTS over local catalog/version "
                    "tables; migrate or remove only those explicit targets first"
                ),
            )
            return 3

    # Always make sure the versions table exists. In replicated mode this
    # also fans out via ON CLUSTER so all replicas share an apply history.
    ensure_versions_table(
        client,
        replicated=topology.replicated,
        cluster=str(topology.cluster or "default"),
        zk_prefix=str(topology.zk_table_path_prefix or "/clickhouse/tables"),
    )

    if args.status:
        applied = fetch_applied(client, topology=topology)
        log.info("status_topology", topology=topology.version_identity)
        if not applied:
            log.info("status_empty", topology=topology.version_identity)
        for fn, sha in sorted(applied.items()):
            log.info(
                "status_applied",
                file=fn,
                sha256=sha[:12],
                topology=topology.version_identity,
            )
        return 0

    try:
        files = discover_files(args.schema_dir, args.files, allow_gated=allow_gated)
    except GatedSchemaFileError as exc:
        log.error("gated_schema_file_refused", error=str(exc))
        return 1
    if not files:
        log.warning("no_schema_files", dir=str(args.schema_dir))
        return 0

    applied = fetch_applied(client, topology=topology)

    user = os.environ.get("FI_MIGRATION_USER", os.environ.get("USER", "unknown"))

    # Walk files in their (already lexically sorted) order from discover_files.
    # Decide per-file: skip / apply-as-new / drifted. With --force, drifted files
    # are queued IN PLACE so the final to_apply list is still in lexical order
    # (codex P2: appending drifted at the end caused 002 to run after 005).
    drift = []
    to_apply: list[SchemaFile] = []
    for sf in files:
        prior_sha = applied.get(sf.path.name)
        if prior_sha is None:
            to_apply.append(sf)
        elif prior_sha != sf.sha256:
            drift.append((sf, prior_sha))
            if args.force:
                to_apply.append(sf)
        else:
            log.info("skip_already_applied", file=sf.path.name, sha256=sf.sha256[:12])

    if drift and not args.force:
        for sf, prior in drift:
            log.error(
                "drift_detected",
                file=sf.path.name,
                prior_sha=prior[:12],
                current_sha=sf.sha256[:12],
                hint="rerun with --force after writing a DECISIONS.md entry justifying the schema edit",
            )
        return 2

    if not to_apply:
        log.info("nothing_to_apply")
        return 0

    if topology.replicated:
        log.info(
            "replicated_mode",
            cluster=topology.cluster,
            zk_prefix=topology.zk_table_path_prefix,
            topology=topology.version_identity,
            note="engines will be rewritten to Replicated* and ON CLUSTER appended",
        )

    total_stmts = 0
    t0 = time.time()
    for sf in to_apply:
        try:
            total_stmts += apply_file(
                client,
                sf,
                user,
                replicated=topology.replicated,
                cluster=str(topology.cluster or "default"),
                zk_prefix=str(topology.zk_table_path_prefix or "/clickhouse/tables"),
                topology=topology,
                ch_user=args.ch_user,
                ch_password=args.ch_password,
            )
        except Exception as e:
            log.error(
                "apply_aborted",
                file=sf.path.name,
                err=redact_secret(str(e), args.ch_password),
            )
            return 3
    log.info(
        "apply_complete",
        files=len(to_apply),
        statements=total_stmts,
        elapsed_sec=round(time.time() - t0, 2),
        topology=topology.version_identity,
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
