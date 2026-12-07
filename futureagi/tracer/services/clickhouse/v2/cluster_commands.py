"""Management-command guard for operations with no reviewed cluster form."""

from __future__ import annotations

import logging
from contextlib import contextmanager

from clickhouse_connect.driver.exceptions import DatabaseError
from django.core.management.base import CommandError
from urllib3.exceptions import HTTPError

from .cluster_runtime import ClusterModeUnsupported, refuse_in_cluster_mode

# Expected driver/transport failures only; programmer errors still surface.
TRANSPORT_ERRORS = (DatabaseError, HTTPError, OSError)


@contextmanager
def quiet_driver_errors():
    """CLI reports replace raw driver diagnostics that can contain credentials.

    Scope suppression to the transport loggers and restore their previous state;
    do not disable application logging or change persistent logging settings.
    """
    loggers = [
        logging.getLogger(name)
        for name in (
            "clickhouse_connect.driver.httpclient",
            "clickhouse_connect.driver.client",
            "urllib3.connectionpool",
        )
    ]
    previous = [logger.disabled for logger in loggers]
    try:
        for logger in loggers:
            logger.disabled = True
        yield
    finally:
        for logger, disabled in zip(loggers, previous, strict=True):
            logger.disabled = disabled


def close_operator_client(client):
    """Best-effort cleanup must not replace a sanitized failure with driver text."""
    if client is not None:
        try:
            client.close()
        except TRANSPORT_ERRORS:
            pass


# Commands that touch ClickHouse but must not run against a sharded cluster:
# each would execute on one coordinator only, or against tables the cluster
# schema does not own. The guard test keeps this registry complete.
UNSUPPORTED_IN_CLUSTER_MODE = {
    "ch25_cutover": (
        "it orchestrates the single-node ch25_apply_schema/backfill flow; use "
        "ch25_cluster_schema and ch25_cluster_migrate"
    ),
    "ch25_remove_pg": (
        "it drops legacy single-node CDC objects through one coordinator; a cluster "
        "database never contains them"
    ),
    "recreate_clickhouse_mv": (
        "DROP/CREATE of a materialized view on one coordinator leaves every other "
        "node unchanged; cluster views are versioned ch25_cluster_schema steps"
    ),
    "backfill_eval_score": (
        "MODIFY/MATERIALIZE on the legacy eval table is a single-node mutation; "
        "Distributed tables reject it and the cluster schema forbids MODIFY"
    ),
    "provision_grouping_features": (
        "--apply creates single-node tables; a cluster table needs a reviewed shard "
        "key in a packaged cluster schema file"
    ),
    "convert_vector_table_to_replicated": (
        "vector tables are not part of the sharded schema; this conversion targets "
        "a single-shard replicated layout"
    ),
    "migrate_ch_vector_tables": ("vector tables are not part of the sharded schema"),
    "migrate_legacy_default_tables_to_replicated": (
        "legacy default-database tables are not part of the sharded schema"
    ),
    "backfill_missing_kb_embeddings": (
        "knowledge-base vectors are not part of the sharded schema"
    ),
    "gt_roundtrip_test": "it round-trips vector tables that are not part of the sharded schema",
}


def refuse_command_in_cluster_mode(command: str, env=None) -> None:
    """Raise ``CommandError`` before any connection when cluster mode is on."""
    try:
        refuse_in_cluster_mode(command, UNSUPPORTED_IN_CLUSTER_MODE[command], env=env)
    except ClusterModeUnsupported as exc:
        raise CommandError(str(exc)) from None


def _declared_readonly(value) -> bool:
    return str(value).strip().lower() in {"1", "true", "yes"}


def application_principals():
    """The logins the backend's Python writers and readers authenticate as.

    A login configured as server-enforced read-only (``CH25_`` / ``CH_SERVER_
    ENFORCED_READONLY``: a locked reader profile that rejects per-query
    settings) is a reader: it must carry the read profile on the server and
    prove it is read-only. Every other application login writes and reads.
    """
    from django.conf import settings

    from tracer.services.clickhouse.v2 import get_v2_config
    from tracer.services.clickhouse.v2.cluster_apply import Principal

    cfg = get_v2_config()
    legacy = getattr(settings, "CLICKHOUSE", {}) or {}
    v2_readonly = bool(cfg.get("server_enforced_readonly"))
    legacy_readonly = _declared_readonly(
        legacy.get("CH_SERVER_ENFORCED_READONLY", False)
    )
    # Explicit direct-write destinations. Do not substitute database.* or the
    # entire schema (which also contains MV outputs, dictionaries and receipts).
    # v2: trace/curated writers, tombstones and the native backfill/remap tools.
    v2_tables = (
        "traces",
        "end_users",
        "trace_sessions",
        "spans",
        "end_user_id_remap",
        "trace_session_id_remap",
        "backfill_checkpoints",
        "spans_v2_dead_letter",
    )
    # Legacy ClickHouseClient: dual-write and error analysis. These use the
    # settings CLICKHOUSE database, not necessarily CH25_DATABASE. Vector and
    # clustering clients have separate configuration and are not this principal.
    legacy_tables = ("observation_spans", "evaluation_events", "falcon_analysis_log")
    legacy_database = legacy.get("CH_DATABASE", "default")
    return [
        Principal(
            "v2-application",
            cfg["user"],
            cfg["password"] or "",
            writes=not v2_readonly,
            reads=True,
            readonly=v2_readonly,
            insert_destinations=()
            if v2_readonly
            else tuple((cfg["database"], table) for table in v2_tables),
        ),
        Principal(
            "legacy-application",
            legacy.get("CH_USERNAME") or cfg["user"],
            (
                legacy.get("CH_PASSWORD")
                if legacy.get("CH_USERNAME")
                else cfg["password"]
            )
            or "",
            writes=not legacy_readonly,
            reads=True,
            readonly=legacy_readonly,
            insert_destinations=()
            if legacy_readonly
            else tuple((legacy_database, table) for table in legacy_tables),
        ),
    ]
