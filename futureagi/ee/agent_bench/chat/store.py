"""Writes a world into the databases, notes every later change, and takes it back."""

from __future__ import annotations

import contextlib
import json
from collections.abc import Iterator
from datetime import UTC, datetime
from decimal import Decimal
from itertools import groupby
from typing import TYPE_CHECKING, Any
from uuid import UUID

from ee.agent_bench.chat import changes
from ee.agent_bench.chat.world import World, link_evals_to_tasks

if TYPE_CHECKING:
    from django.db.models import Model

TRAFFIC = ("spans", "trace_sessions", "end_users")


@contextlib.contextmanager
def own_times(models: list[type[Model]]) -> Iterator[None]:
    """Django stamps ``created_at`` itself. A world has its own times."""
    changed = []
    for model in models:
        for field in model._meta.concrete_fields:
            for name in ("auto_now", "auto_now_add"):
                if getattr(field, name, False):
                    setattr(field, name, False)
                    changed.append((field, name))
    try:
        yield
    finally:
        for field, name in changed:
            setattr(field, name, True)


def clickhouse() -> Any:
    import clickhouse_connect

    from tracer.services.clickhouse.v2 import get_v2_config

    config = get_v2_config()
    return clickhouse_connect.get_client(
        host=config["host"],
        port=config["http_port"],
        username=config["user"],
        password=config["password"],
        database=config["database"],
    )


def _model_of(row: Model) -> type[Model]:
    return type(row)


def write(world: World) -> None:
    from django.db import connection, transaction

    moment = changes.now()
    models = list({type(row) for row in world.rows})
    with own_times(models), transaction.atomic(), connection.cursor() as cursor:
        for model, rows in groupby(world.rows, key=_model_of):
            model._base_manager.bulk_create(list(rows), batch_size=1000)
        link_evals_to_tasks(world)
        cursor.execute("SET CONSTRAINTS ALL IMMEDIATE")
        changes.remember(world.seed, moment)
        # A trigger of the product keeps the history of dataset rows. It begins when
        # the row was made, not today.
        cursor.execute("SET LOCAL session_replication_role = replica")
        cursor.execute(
            "UPDATE model_hub_rowactivity a SET at = r.created_at FROM model_hub_row r "
            "WHERE r.id = a.row_id AND r.id::text = ANY(%s)",
            [[str(r.pk) for r in world.rows if r._meta.db_table == "model_hub_row"]],
        )
    client = clickhouse()
    try:
        write_traffic(world, client)
        mirror(world, client)
    finally:
        client.close()


def write_traffic(world: World, client: Any) -> None:
    """Through the product's own adapter, so that attributes land in the typed maps."""
    from tracer.services.clickhouse.v2.adapter import (
        CH_INSERT_COLUMNS,
        adapt,
        row_to_tuple,
    )
    from tracer.services.clickhouse.v2.curated_writer import (
        _END_USER_COLUMNS,
        _TRACE_SESSION_COLUMNS,
    )

    version = datetime.combine(world.anchor, datetime.min.time(), tzinfo=UTC)
    spans = [
        (*row_to_tuple(adapt(span)), int(version.timestamp()) * 10**9)
        for span in world.spans
    ]
    client.insert("spans", spans, column_names=[*CH_INSERT_COLUMNS, "_version"])
    client.insert(
        "trace_sessions",
        [
            (
                s["project_id"],
                str(s["trace_session_id"]),
                s["external_session_id"],
                s["first_seen"],
                version,
                0,
            )
            for s in world.sessions
        ],
        column_names=list(_TRACE_SESSION_COLUMNS),
    )
    client.insert(
        "end_users",
        [
            (
                u["project_id"],
                str(u["end_user_id"]),
                u["organization_id"],
                u["user_id"],
                "custom",
                "",
                "{}",
                u["first_seen"],
                version,
                0,
            )
            for u in world.end_users
        ],
        column_names=list(_END_USER_COLUMNS),
    )


# What change capture copies from Postgres to ClickHouse for the dashboards. Traffic
# is not among them: the collector writes that itself.
MIRRORED = (
    "tracer_eval_logger",
    "model_hub_score",
    "model_hub_promptversion",
    "model_hub_prompttemplate",
    "model_hub_promptlabel",
    "model_hub_dataset",
    "model_hub_column",
    "model_hub_row",
    "model_hub_cell",
    "simulate_scenarios",
    "simulate_agent_definition",
    "simulate_agent_version",
    "simulate_run_test",
    "simulate_test_execution",
    "simulate_call_execution",
)


def mirror(world: World, client: Any) -> None:
    by_table: dict[str, list[Any]] = {}
    for row in world.rows:
        by_table.setdefault(row._meta.db_table, []).append(row)
    for table in MIRRORED:
        rows = by_table.get(table)
        if not rows:
            continue
        kinds = {
            name: kind
            for name, kind, *_ in client.query(f"DESCRIBE TABLE {table}").result_rows
        }
        fields = {f.column: f.attname for f in rows[0]._meta.concrete_fields}
        columns = [name for name in kinds if name in fields]
        client.insert(
            table,
            [
                [_plain(getattr(row, fields[name]), kinds[name]) for name in columns]
                + [0, 1]
                for row in rows
            ],
            column_names=[*columns, "_peerdb_is_deleted", "_peerdb_version"],
        )


def _plain(value: Any, kind: str) -> Any:
    """A Postgres value in the form its mirror column takes."""
    if value is None:
        return (
            None
            if "Nullable" in kind
            else {"String": "", "UUID": UUID(int=0)}.get(kind, 0)
        )
    if "String" in kind and not isinstance(value, str):
        return (
            json.dumps(value, default=str)
            if isinstance(value, (dict, list))
            else str(value)
        )
    if isinstance(value, bool):
        return int(value)
    if isinstance(value, Decimal) and "Decimal" not in kind:
        return float(value)
    return value


def erase(seed: int) -> None:
    """Take a world out again, from both databases, whatever version it was."""
    rows = changes.rows_of(seed)
    changes.erase(seed)
    client = clickhouse()
    try:
        for table, column, ids in (
            *((t, "project_id", rows.get("tracer_project")) for t in TRAFFIC),
            *((t, "id", rows.get(t)) for t in MIRRORED),
        ):
            if ids:
                client.command(
                    f"ALTER TABLE {table} DELETE WHERE toString({column}) IN %(ids)s "
                    "SETTINGS mutations_sync = 2",
                    parameters={"ids": ids},
                )
    finally:
        client.close()


# The platform's own notes. No world has rows there.
_LOGS = ("schema_versions", "falcon_analysis_log", "usage_apicalllog")


def fingerprint() -> dict[str, Any]:
    """Every column of every row of the worlds in ClickHouse, as one number per table,
    and how many rows the tables hold that no world fills. No trigger notes a change
    there, so it is compared after every case."""
    client = clickhouse()
    try:
        found = client.query(
            " UNION ALL ".join(
                # Without the time at which the row was written there.
                f"SELECT '{table}', count(), "
                "sum(cityHash64(toString(tuple(* EXCEPT(_peerdb_synced_at))))) "
                f"FROM {table} FINAL"
                for table in (*TRAFFIC, *MIRRORED)
            )
        ).result_rows
        others = client.query(
            "SELECT name, total_rows FROM system.tables WHERE database = currentDatabase() "
            "AND engine IN ('MergeTree', 'ReplacingMergeTree') AND total_rows > 0 "
            "AND name NOT IN %(known)s",
            parameters={"known": [*TRAFFIC, *MIRRORED, *_LOGS]},
        ).result_rows
        return {name: tuple(rest) for name, *rest in (*found, *others)}
    finally:
        client.close()


def rewrite(worlds: list[World]) -> None:
    """The worlds once more, into empty tables, after something changed them."""
    client = clickhouse()
    try:
        filled = client.query(
            "SELECT name FROM system.tables WHERE database = currentDatabase() "
            "AND engine LIKE '%%MergeTree' AND total_rows > 0"
        ).result_rows
        for (table,) in filled:
            if table not in _LOGS:
                client.command(f"TRUNCATE TABLE {table}")
        for world in worlds:
            write_traffic(world, client)
            mirror(world, client)
    finally:
        client.close()
