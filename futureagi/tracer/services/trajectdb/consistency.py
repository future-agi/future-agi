"""State of the PostgreSQL mirror and of the TrajectDB tables it fills.

``trajectdb pg-mirror`` copies the relational tables in ``MIRRORED_TABLES`` into
TrajectDB as ``pg_<table>``. Its own status listener says how far it is behind:
no table is scanned here. Exact row counts are the mirror's job too
(``trajectdb pg-mirror --verify-parity``).

``--verify-parity-deep`` compares keys with their type. In a store whose
``pg_usage_apicalllog.id`` is still text it calls every row of that table missing
and extra, and ``--heal-drift`` would act on all of them: never use that there.
The migration's V6 compares such a table by content instead.

Checks report an error's type and never its text. The mirror's ``last_error``
quotes hosts and statements, so it is left out as well.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, fields
from datetime import UTC, datetime, timedelta
from typing import Literal

from tracer.services.trajectdb.client import TrajectDbClient, get_trajectdb_client
from tracer.services.trajectdb.health import PgMirrorHealth, PgMirrorHealthClient

CdcStatus = Literal["healthy", "degraded", "unhealthy", "disabled"]

# The mirror's --target-prefix. Without it tracer_eval_logger, model_hub_score
# and others are names of TrajectDB's built-in tables, which would answer.
TARGET_PREFIX = "pg_"
USAGE_TABLE = "usage_apicalllog"
# PostgreSQL tables behind the relational reads. Spans, traces, end users and
# sessions are written to TrajectDB directly and are not mirrored.
MIRRORED_TABLES = (
    "tracer_eval_logger",
    "trace_annotation",
    "model_hub_score",
    "model_hub_dataset",
    "model_hub_column",
    "model_hub_row",
    "model_hub_cell",
    "model_hub_promptversion",
    "model_hub_prompttemplate",
    "model_hub_promptlabel",
    "simulate_test_execution",
    "simulate_call_execution",
    "simulate_scenarios",
    "simulate_agent_definition",
    "simulate_agent_version",
    "simulate_run_test",
    USAGE_TABLE,
)

# A continuous eval task reads its last five minutes again on every pass, so a
# mirror that is less than this behind hides nothing from it.
LAG_TOLERANCE = timedelta(minutes=2)

_METRIC = re.compile(
    r"^trajectdb_pg_mirror_(?P<name>\w+)(?:\{[^}\n]*\})?[ \t]+(?P<value>-?\d+)[ \t]*$",
    re.M,
)


class MirrorNotReadyError(RuntimeError):
    """The mirror cannot say which committed changes it has applied."""


def mirrored_tables(*, include_usage: bool | None = None) -> tuple[str, ...]:
    """PostgreSQL tables to mirror. Only an EE install has the usage table."""
    if include_usage is None:
        from tfc.ee_loader import has_ee

        include_usage = has_ee("ee.usage")
    return tuple(t for t in MIRRORED_TABLES if include_usage or t != USAGE_TABLE)


def mirror_target(table: str) -> str:
    """The TrajectDB table that ``table`` is mirrored into."""
    return TARGET_PREFIX + table


def configured_status_url() -> str:
    from django.conf import settings

    return settings.TRAJECTDB["TRAJECTDB_PG_MIRROR_STATUS_URL"]


@dataclass(frozen=True)
class MirrorProgress:
    """The gauges and counters of the mirror's ``/metrics``.

    ``confirmed_flush_lsn`` is the checkpoint: everything before it is stored.
    ``None`` is a value this mirror version does not publish.
    """

    confirmed_flush_lsn: int | None = None
    server_wal_end_lsn: int | None = None
    wal_lag_bytes: int | None = None
    replication_lag_ms: int | None = None
    snapshot_rows_total: int | None = None
    tx_committed_total: int | None = None
    dlq_rows_total: int | None = None
    errors_total: int | None = None
    reconnects_total: int | None = None

    @classmethod
    def from_metrics(cls, text: str) -> MirrorProgress:
        """Raises ``ValueError`` when the text is not a mirror's metrics."""
        found = {m["name"]: int(m["value"]) for m in _METRIC.finditer(text)}
        known = {f.name: found[f.name] for f in fields(cls) if f.name in found}
        if not known:
            raise ValueError("no pg-mirror metrics in the reply")
        return cls(**known)


@dataclass(frozen=True)
class CdcHealth:
    """One check of the mirror and its tables.

    ``unhealthy`` means that changes do not arrive: the mirror is down, or a
    table's name is taken by something it cannot write to. ``degraded`` means
    that they arrive late or that some are missing.
    """

    status: CdcStatus
    problems: tuple[str, ...]
    mirror: PgMirrorHealth
    progress: MirrorProgress | None = None
    missing_tables: tuple[str, ...] = ()
    blocked_tables: tuple[str, ...] = ()


def table_engines(client: TrajectDbClient, names: Iterable[str]) -> dict[str, str]:
    """``{name: engine}`` of the ``names`` that exist.

    Asks the catalog: ``DESCRIBE`` answers 200 with no columns for some views,
    and a wrong column in a ``SELECT`` is no error either.
    """
    result = client.query(
        "SELECT name, engine FROM system.tables "
        "WHERE database = {database:String} AND name IN {names:Array(String)}",
        {"database": client.database, "names": list(names)},
    )
    return {str(name): str(engine) for name, engine in result.rows}


def writable_by_mirror(engine: str) -> bool:
    """The mirror needs a real table that keeps the newest version of a row."""
    return engine == "ReplacingMergeTree"


def split_targets(
    engines: Mapping[str, str], tables: Iterable[str]
) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """``(missing, blocked)`` targets of the PostgreSQL ``tables``."""
    targets = [mirror_target(table) for table in tables]
    return (
        tuple(t for t in targets if t not in engines),
        tuple(
            t for t in targets if t in engines and not writable_by_mirror(engines[t])
        ),
    )


def mirror_problems(health: PgMirrorHealth) -> list[str]:
    """What keeps the mirror from being up to date, as fixed codes."""
    if health.status == "disabled":
        return ["mirror_not_configured"]
    if health.status == "unhealthy":
        return ["mirror_unreachable"]
    # A mirror that never started reports no lag at all, so readiness is
    # looked at before lag.
    return [
        problem
        for problem, active in (
            ("mirror_not_ready", not health.ready),
            ("snapshot_incomplete", not health.snapshot_complete),
            ("lag_alert", health.lag_alert_active),
        )
        if active
    ]


def check_cdc_health(
    *,
    client: TrajectDbClient | None = None,
    mirror: PgMirrorHealthClient | None = None,
    include_usage: bool | None = None,
) -> CdcHealth:
    """Check the mirror, its lag and its tables. Never raises."""
    try:
        mirror = mirror or PgMirrorHealthClient(configured_status_url())
        health = mirror.check()
    except Exception as exc:  # noqa: BLE001 - bad settings are a failed check
        health = PgMirrorHealth("unhealthy", error_type=type(exc).__name__)
    problems = mirror_problems(health)

    progress = None
    if mirror is not None and health.status not in ("disabled", "unhealthy"):
        try:
            progress = MirrorProgress.from_metrics(mirror.metrics())
        except Exception:  # noqa: BLE001 - reported, and never the reason text
            problems.append("metrics_unreadable")
        else:
            if progress.dlq_rows_total:
                problems.append("rows_dead_lettered")

    missing: tuple[str, ...] = ()
    blocked: tuple[str, ...] = ()
    try:
        client = client or get_trajectdb_client("reader")
        tables = mirrored_tables(include_usage=include_usage)
        engines = table_engines(client, map(mirror_target, tables))
        missing, blocked = split_targets(engines, tables)
    except Exception:  # noqa: BLE001 - an unreadable store is a failed check
        problems.append("tables_unreadable")
    if missing:
        problems.append("tables_missing")
    if blocked:
        problems.append("tables_not_writable")

    status: CdcStatus = "healthy"
    if {"mirror_unreachable", "tables_not_writable", "tables_unreadable"} & set(
        problems
    ):
        status = "unhealthy"
    elif health.status == "disabled":
        status = "disabled"
    elif problems:
        status = "degraded"
    return CdcHealth(status, tuple(problems), health, progress, missing, blocked)


def mirrored_through(
    ceiling: datetime,
    *,
    mirror: PgMirrorHealthClient | None = None,
    now: datetime | None = None,
) -> datetime:
    """The latest time up to ``ceiling`` whose committed changes are stored.

    The mirror stamps ``_peerdb_synced_at`` with the PostgreSQL commit time, not
    with the time a row lands. A reader that moves its watermark to "now" while
    the mirror is behind therefore never sees the rows that land later.

    Returns ``ceiling`` when no mirror is configured, since nothing can be
    checked then. Raises ``MirrorNotReadyError`` when the mirror is unreachable,
    not streaming, still copying or past its own lag alert.

    Not covered: the mirror sets its time lag when it applies a change. While it
    works on one transaction for minutes, the lag still says what it was before,
    until the backlog reaches the alert (``--max-slot-lag-mb``).
    """
    health = (mirror or PgMirrorHealthClient(configured_status_url())).check()
    if health.status == "disabled":
        return ceiling
    if problems := mirror_problems(health):
        raise MirrorNotReadyError(problems[0])
    # On an idle database the time lag stays at its last value. It only counts
    # while there is WAL to read.
    lag = timedelta(milliseconds=max(0, health.replication_lag_ms or 0))
    if not health.wal_lag_bytes or lag <= LAG_TOLERANCE:
        return ceiling
    return min(ceiling, (now or datetime.now(UTC)) - lag)


__all__ = [
    "LAG_TOLERANCE",
    "MIRRORED_TABLES",
    "TARGET_PREFIX",
    "CdcHealth",
    "MirrorNotReadyError",
    "MirrorProgress",
    "check_cdc_health",
    "configured_status_url",
    "mirror_problems",
    "mirror_target",
    "mirrored_tables",
    "mirrored_through",
    "split_targets",
    "table_engines",
    "writable_by_mirror",
]
