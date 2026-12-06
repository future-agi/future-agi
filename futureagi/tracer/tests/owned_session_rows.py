"""Seed and remove individual cases within an owned session-test database."""

import uuid
from datetime import UTC, datetime


def _count(client, sql):
    return int(client.query(sql).result_rows[0][0])


def _insert_session(client, project_id, sid, external, first_seen):
    client.insert(
        "trace_sessions",
        [(project_id, sid, external, first_seen, first_seen, 0)],
        column_names=[
            "project_id",
            "trace_session_id",
            "external_session_id",
            "first_seen",
            "version",
            "is_deleted",
        ],
    )


def _insert_remap(client, old_id, new_id, version):
    client.insert(
        "trace_session_id_remap",
        [(old_id, new_id, version)],
        column_names=["old_id", "new_id", "version"],
    )


def _insert_span(client, project_id, sid, trace_id=None, *, start_time=None):
    client.insert(
        "spans",
        [
            (
                project_id,
                "agent",
                start_time or datetime(2025, 1, 1, tzinfo=UTC),
                str(trace_id or uuid.uuid4()),
                str(uuid.uuid4()),
                "fixture-span",
                sid,
            )
        ],
        column_names=[
            "project_id",
            "observation_type",
            "start_time",
            "trace_id",
            "id",
            "name",
            "trace_session_id",
        ],
    )


def _delete_sync(client, table, where, params):
    client.command(
        f"ALTER TABLE {table} DELETE WHERE {where} SETTINGS mutations_sync=2",
        parameters=params,
    )
