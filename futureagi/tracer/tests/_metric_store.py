"""The metric store of the tests: the real one, with its writes noted.

Every test has a project of its own, so the tables look empty to it.
"""

from __future__ import annotations

from datetime import UTC, datetime
from functools import cache
from typing import Any
from uuid import UUID

from tracer.services.derived_metrics.publication import MetricStore
from tracer.services.derived_metrics.schema_install import extension_statements
from tracer.services.trajectdb import get_trajectdb_client

AT = datetime(2026, 10, 31, 11, tzinfo=UTC)


@cache
def _install_columns() -> None:
    """What ``schema_install --apply`` adds to the schema files' tables."""
    client = get_trajectdb_client("admin")
    for statement in extension_statements():
        client.command(statement)


class RecordingStore(MetricStore):
    """``writes`` holds ``(table, digest)`` of every batch that was stored.
    With ``fail_after`` the write after that many fails, before it is sent."""

    def __init__(self, client=None, **kwargs):
        super().__init__(client, **kwargs)
        _install_columns()
        self.writes: list[tuple[str, str]] = []
        self.fail_after: int | None = None

    def insert(self, table, payload):
        if self.fail_after == len(self.writes):
            raise RuntimeError("injected write failure")
        super().insert(table, payload)
        self.writes.append((table.name, payload.digest))


def field_value(unit_id: str = "unit", **fields: Any) -> dict[str, Any]:
    """A logical row of ``FIELD_VALUES``; the writer adds the attempt to it."""
    return {
        "field_id": UUID(int=1),
        "field_version": 1,
        "level": "conversation",
        "unit_id": unit_id,
        "session_id": "",
        "user_id": "",
        "unit_start": AT,
        "bucket_start": AT,
        "last_arrival_ns": 1,
        "settled_at": None,
        "status": "ok",
        "no_value_reason": "",
        "value_bool": None,
        "value_number": 1.0,
        "value_text": None,
        "part_n": None,
        "part_d": None,
        "inputs": {},
        "sample_probability": None,
        "sampling_scope": "",
        "sampling_stratum": "",
        "sampling_design": "",
        "population_size": None,
        "invalid_probability": 0,
        "group_key": "",
        "row_deleted": 0,
        "inputs_bool": {},
        "inputs_text": {},
        **fields,
    }


def unit_state(unit_id: str = "unit", **fields: Any) -> dict[str, Any]:
    """A logical row of ``UNIT_STATE``."""
    return {
        "level": "conversation",
        "unit_id": unit_id,
        "last_arrival_ns": 1,
        "first_seen": AT,
        "reopened": 0,
        "row_deleted": 0,
        "due_at": AT,
        **fields,
    }
