"""Prepare PostgreSQL and TrajectDB for ``trajectdb pg-mirror``.

The mirror itself is a separate process (a Compose service or a Deployment).
This module prepares what it needs and says what is still missing:

  1. PostgreSQL: logical WAL, the replication slot, the publication and a
     primary key on every mirrored table. Read only: the mirror creates its own
     slot and publication.
  2. TrajectDB: one table per mirrored PostgreSQL table, and the dictionaries
     and views that read them, all from ``006_cdc_dicts_and_views.sql``.
  3. The mirror's status listener.

An earlier ``006`` declared the tables' names as views over ``*_source`` tables
that nothing fills. The mirror cannot write to a view: it fails with "ALTER
TABLE is not supported" and starts over for ever. A store that ran it is
repaired here, since ``IF NOT EXISTS`` leaves an object of that name alone.

An install runs this before the mirror has started, so an absent slot,
publication or listener is *pending*. Only what the mirror can never get past
by itself is *blocked*.
"""

from __future__ import annotations

import os
import re
import time
from collections.abc import Callable, Iterable, Sequence
from contextlib import AbstractContextManager
from dataclasses import asdict, dataclass
from typing import Any, Literal

from tracer.services.trajectdb.apply_schema import (
    DEFAULT_SCHEMA_DIR,
    SchemaApplier,
    TrajectDBHTTP,
    split_statements,
)
from tracer.services.trajectdb.client import TrajectDbClient
from tracer.services.trajectdb.consistency import (
    mirror_problems,
    mirror_target,
    mirrored_tables,
    split_targets,
    table_engines,
    writable_by_mirror,
)
from tracer.services.trajectdb.health import PgMirrorHealth, PgMirrorHealthClient

CdcState = Literal["ready", "pending", "blocked"]

CDC_SCHEMA_FILE = "006_cdc_dicts_and_views.sql"
CDC_VIEWS = ("dataset_cells", "simulate_calls")

_CREATE_TABLE = re.compile(r"\bCREATE TABLE IF NOT EXISTS (pg_\w+) \(")
_PLACEHOLDER_SOURCE = re.compile(r"\bFROM\s+(pg_\w+_source)\s*;?\s*\Z", re.I)
_DICTIONARY_SOURCE = re.compile(r"(pg_\w+_source)\s*\Z")

# What the in-app capture that pg-mirror replaces left in PostgreSQL.
RETIRED_TRIGGERS = ("fi_cdc_ins", "fi_cdc_upd", "fi_cdc_del", "fi_cdc_trunc")
RETIRED_FUNCTIONS = (
    "fi_cdc_capture_new",
    "fi_cdc_capture_old",
    "fi_cdc_capture_truncate",
)
RETIRED_TABLES = ("fi_cdc_outbox", "fi_cdc_state", "fi_cdc_deadletter")
_LOCK_NOT_AVAILABLE = "55P03"
_LOCK_TIMEOUT_MS = 3_000


@dataclass(frozen=True)
class SourceState:
    """What PostgreSQL offers the mirror."""

    blocked: tuple[str, ...] = ()
    pending: tuple[str, ...] = ()
    warnings: tuple[str, ...] = ()


@dataclass(frozen=True)
class PreparedTargets:
    created: tuple[str, ...] = ()
    replaced_views: tuple[str, ...] = ()


@dataclass(frozen=True)
class CdcBootstrapResult:
    """``ready`` means that the mirror is copying changes into every table."""

    state: CdcState
    blocked: tuple[str, ...] = ()
    pending: tuple[str, ...] = ()
    warnings: tuple[str, ...] = ()
    created_tables: tuple[str, ...] = ()
    replaced_views: tuple[str, ...] = ()
    schema_status: str = ""

    def as_dict(self) -> dict[str, Any]:
        """Only the fields that say something, for one log line."""
        return {key: value for key, value in asdict(self).items() if value}


# -- PostgreSQL --------------------------------------------------------------


def _mirror_name(health: PgMirrorHealth, detail: str, variable: str) -> str | None:
    """A running mirror says which slot and publication it uses; otherwise its
    own environment variable does, where this process has it."""
    return str(health.details.get(detail) or os.environ.get(variable) or "") or None


def check_source(
    cursor: Any, *, tables: Sequence[str], health: PgMirrorHealth
) -> SourceState:
    """Read the catalogs through a DB-API ``cursor``. Changes nothing."""

    def rows(sql: str, params: Sequence[Any] = ()) -> list[tuple]:
        cursor.execute(sql, params)
        return cursor.fetchall()

    blocked: list[str] = []
    pending: list[str] = []
    warnings: list[str] = []

    [(wal_level,)] = rows("SELECT current_setting('wal_level')")
    if wal_level != "logical":
        blocked.append(f"PostgreSQL has wal_level={wal_level}; it must be logical")

    keyed = {
        name
        for (name,) in rows(
            """
            SELECT c.relname::text
            FROM pg_catalog.pg_class AS c
            JOIN pg_catalog.pg_index AS i ON i.indrelid = c.oid AND i.indisprimary
            WHERE c.oid = ANY (
                SELECT to_regclass('public.' || quote_ident(t))
                FROM unnest(%s::text[]) AS t
            )
            """,
            (list(tables),),
        )
    }
    if unkeyed := [t for t in tables if t not in keyed]:
        blocked.append(f"no PostgreSQL table with a primary key: {', '.join(unkeyed)}")

    slot = _mirror_name(health, "slot", "TRAJECTDB_PG_SLOT")
    if slot is None:
        pending.append("the mirror's replication slot is not known yet")
    else:
        found = rows(
            "SELECT active, wal_status::text FROM pg_catalog.pg_replication_slots "
            "WHERE slot_name = %s",
            (slot,),
        )
        if not found:
            pending.append(f"replication slot {slot} does not exist yet")
        elif found[0][1] == "lost":
            blocked.append(
                f"replication slot {slot} lost WAL it still needed; start the "
                "mirror with --rebootstrap and a new slot"
            )
        elif not found[0][0]:
            pending.append(f"replication slot {slot} has no reader")

    publication = _mirror_name(health, "publication", "TRAJECTDB_PG_PUBLICATION")
    if publication is None:
        pending.append("the mirror's publication is not known yet")
    elif not rows(
        "SELECT 1 FROM pg_catalog.pg_publication WHERE pubname = %s", (publication,)
    ):
        pending.append(f"publication {publication} does not exist yet")
    else:
        published = {
            name
            for (name,) in rows(
                "SELECT tablename::text FROM pg_catalog.pg_publication_tables "
                "WHERE pubname = %s AND schemaname = 'public'",
                (publication,),
            )
        }
        if absent := [t for t in tables if t in keyed and t not in published]:
            # --auto-create-publication never adds to one that exists.
            blocked.append(
                f"publication {publication} lacks {', '.join(absent)}; add them "
                "with ALTER PUBLICATION ... ADD TABLE"
            )

    # Not dropped here: whoever operates the replaced mirrors has to confirm
    # that they are off. An abandoned slot keeps WAL until the disk is full.
    leftovers = rows(
        "SELECT slot_name::text FROM pg_catalog.pg_replication_slots "
        "WHERE starts_with(slot_name, 'peerflow_') AND NOT active ORDER BY 1"
    )
    if leftovers:
        warnings.append(
            "unused replication slots keep WAL on disk; drop them once their "
            f"mirrors are gone: {', '.join(name for (name,) in leftovers)}"
        )
    return SourceState(tuple(blocked), tuple(pending), tuple(warnings))


def _is_lock_timeout(error: BaseException) -> bool:
    # Django wraps the driver's error, which holds the SQLSTATE.
    return any(
        getattr(candidate, "sqlstate", None) == _LOCK_NOT_AVAILABLE
        for candidate in (error, error.__cause__)
    )


def retire_outbox_capture(
    cursor: Any,
    atomic: Callable[[], AbstractContextManager],
    *,
    attempts: int = 5,
    sleep: Callable[[float], None] = time.sleep,
) -> tuple[str, ...]:
    """Remove the in-app capture of an earlier release from PostgreSQL.

    Nothing drains ``fi_cdc_outbox`` any more, so triggers left behind would
    grow it on every write. They go first: a trigger whose table is gone fails
    every write of the application. Returns the removed triggers.

    ``atomic`` opens a transaction on the cursor's connection. The lock timeout
    is ``SET LOCAL``, which also holds behind a transaction pooler.
    """

    def ddl(statements: Sequence[str]) -> None:
        for attempt in range(1, attempts + 1):
            try:
                with atomic():
                    cursor.execute(f"SET LOCAL lock_timeout = '{_LOCK_TIMEOUT_MS}ms'")
                    for statement in statements:
                        cursor.execute(statement)
                return
            except Exception as exc:
                if attempt == attempts or not _is_lock_timeout(exc):
                    raise
                sleep(min(0.5 * 2**attempt, 5.0))

    cursor.execute(
        """
        SELECT quote_ident(n.nspname) || '.' || quote_ident(c.relname),
               quote_ident(t.tgname)
        FROM pg_catalog.pg_trigger AS t
        JOIN pg_catalog.pg_class AS c ON c.oid = t.tgrelid
        JOIN pg_catalog.pg_namespace AS n ON n.oid = c.relnamespace
        JOIN pg_catalog.pg_proc AS p ON p.oid = t.tgfoid
        WHERE NOT t.tgisinternal
          AND t.tgname = ANY(%s) AND p.proname = ANY(%s)
        ORDER BY 1, 2
        """,
        (list(RETIRED_TRIGGERS), list(RETIRED_FUNCTIONS)),
    )
    triggers = [(str(table), str(name)) for table, name in cursor.fetchall()]
    for table in dict.fromkeys(table for table, _ in triggers):
        ddl(
            [
                f"DROP TRIGGER IF EXISTS {name} ON {owner}"
                for owner, name in triggers
                if owner == table
            ]
        )
    ddl(
        [
            *(f"DROP FUNCTION IF EXISTS public.{name}()" for name in RETIRED_FUNCTIONS),
            *(f"DROP TABLE IF EXISTS public.{name}" for name in RETIRED_TABLES),
        ]
    )
    return tuple(f"{table}.{name}" for table, name in triggers)


# -- TrajectDB ---------------------------------------------------------------


def target_statements() -> dict[str, str]:
    """``{table: CREATE TABLE statement}`` of the mirror's tables in ``006``."""
    text = (DEFAULT_SCHEMA_DIR / CDC_SCHEMA_FILE).read_text(encoding="utf-8")
    return {
        match[1]: statement
        for statement in split_statements(text)
        if (match := _CREATE_TABLE.search(statement))
    }


def _view_source(client: TrajectDbClient, view: str) -> str | None:
    """The ``*_source`` table a view reads, ``None`` for any other view."""
    statement = str(client.query(f"SHOW CREATE VIEW {view}").scalar(""))
    match = _PLACEHOLDER_SOURCE.search(statement)
    return match[1] if match else None


def prepare_targets(client: TrajectDbClient, tables: Iterable[str]) -> PreparedTargets:
    """Create the tables the mirror writes to, unless they exist.

    A view that an earlier ``006`` created under one of the names holds no rows
    of its own and is replaced, but only while the table it reads is empty as
    well. Any other object is left alone; the caller reports it as blocked.
    """
    statements = target_statements()
    targets = [mirror_target(table) for table in tables]
    engines = table_engines(client, targets)
    created: list[str] = []
    replaced: list[str] = []
    for target in targets:
        engine = engines.get(target)
        if engine is not None and writable_by_mirror(engine):
            continue
        if engine is not None:
            source = _view_source(client, target) if engine == "View" else None
            if source is None or client.query(f"SELECT count() FROM {source}").scalar(
                0
            ):
                continue
            client.command(f"DROP VIEW IF EXISTS {target}")
            replaced.append(target)
        client.command(statements[target])
        created.append(target)
    return PreparedTargets(tuple(created), tuple(replaced))


def _unfed(client: TrajectDbClient) -> dict[str, str]:
    """``{name: kind}`` of the readers of an earlier ``006`` that read a
    ``*_source`` table. They answer HTTP 200 with empty values."""
    dictionaries = [
        str(name)
        for name, source in client.query(
            "SELECT name, source FROM system.dictionaries ORDER BY name"
        ).rows
        if _DICTIONARY_SOURCE.search(str(source))
    ]
    existing = table_engines(client, CDC_VIEWS)
    views = [v for v in CDC_VIEWS if v in existing and _view_source(client, v)]
    return {
        **dict.fromkeys(dictionaries, "DICTIONARY"),
        **dict.fromkeys(views, "VIEW"),
    }


def unfed_readers(client: TrajectDbClient) -> tuple[str, ...]:
    """Dictionaries and views that read a table nothing writes to."""
    return tuple(_unfed(client))


def retire_unfed_readers(client: TrajectDbClient) -> tuple[str, ...]:
    """Drop them, so that ``006`` makes them again over the mirror's tables.
    They hold no rows of their own. Returns the dropped names."""
    unfed = _unfed(client)
    for name, kind in unfed.items():
        client.command(f"DROP {kind} IF EXISTS {name}")
    return tuple(unfed)


def bootstrap_cdc(
    *,
    client: TrajectDbClient,
    schema: TrajectDBHTTP,
    cursor: Any,
    mirror: PgMirrorHealthClient,
    include_usage: bool | None = None,
) -> CdcBootstrapResult:
    """Prepare both ends and report. Safe to run again at any time.

    ``client`` and ``schema`` need a key that may run DDL. Raises when a
    database cannot be reached or refuses a statement; what the mirror still
    waits for is in the result.
    """
    tables = mirrored_tables(include_usage=include_usage)
    health = mirror.check()
    source = check_source(cursor, tables=tables, health=health)

    prepared = prepare_targets(client, tables)
    retire_unfed_readers(client)
    # ``force``: a store that ran an earlier 006 has another checksum on record.
    # Every statement of the file is IF NOT EXISTS, so it is safe to run again.
    [applied] = SchemaApplier(schema).apply(selected=(CDC_SCHEMA_FILE,), force=True)
    missing, unwritable = split_targets(
        table_engines(client, map(mirror_target, tables)), tables
    )

    blocked = [*source.blocked]
    if missing:
        blocked.append(f"TrajectDB tables missing: {', '.join(missing)}")
    if unwritable:
        blocked.append(f"the mirror cannot write to {', '.join(unwritable)}")
    pending = [*source.pending, *mirror_problems(health)]
    warnings = [*source.warnings]
    if unfed := unfed_readers(client):
        warnings.append(
            f"{CDC_SCHEMA_FILE} reads tables that the mirror does not fill, so "
            f"these stay empty: {', '.join(unfed)}"
        )
    return CdcBootstrapResult(
        state="blocked" if blocked else "pending" if pending else "ready",
        blocked=tuple(blocked),
        pending=tuple(pending),
        warnings=tuple(warnings),
        created_tables=prepared.created,
        replaced_views=prepared.replaced_views,
        schema_status=str(applied["status"]),
    )


__all__ = [
    "CDC_SCHEMA_FILE",
    "CDC_VIEWS",
    "CdcBootstrapResult",
    "PreparedTargets",
    "SourceState",
    "bootstrap_cdc",
    "check_source",
    "prepare_targets",
    "retire_outbox_capture",
    "retire_unfed_readers",
    "target_statements",
    "unfed_readers",
]
