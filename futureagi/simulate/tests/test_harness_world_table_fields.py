"""Regression unit tests for world.tables[].fields schema normalization."""

from __future__ import annotations

import pytest

from simulate.serializers.harness_environment import (
    HarnessEnvironmentTableFieldSerializer,
    HarnessEnvironmentWorldTableSerializer,
)
from simulate.services.harness_actor_rules import actor_rules
from simulate.services.harness_environment import _world_tables


def _store(*tables: dict) -> list[dict]:
    return [
        {
            "capability": "sessions",
            "engine": "postgres",
            "tables": list(tables),
            "total_rows": sum(t["rows"] for t in tables),
        }
    ]


def _fields(table_name, spec):
    stores = _store({"name": table_name, "rows": 1})
    contract = {"data_schema": {table_name: spec}}
    (table,) = _world_tables(stores, contract, actor_rules({}))
    return table["fields"]


def test_world_tables_unwraps_nested_fields_and_primary_key_descriptors():
    stores = _store(
        {"name": "agent_sessions", "rows": 12},
        {"name": "_alk_actors", "rows": 3},
        {"name": "harness_seed_sentinel", "rows": 1},
    )
    contract = {
        "data_schema": {
            "agent_sessions": {
                "fields": {
                    "session_id": "TEXT",
                    "agent_id": "TEXT",
                    "state": "JSONB",
                },
                "primary_key": ["session_id", "agent_id"],
                "foreign_keys": [
                    {
                        "columns": ["agent_id"],
                        "referenced_table": "agents",
                        "referenced_columns": ["id"],
                    }
                ],
            }
        }
    }

    tables = _world_tables(stores, contract, actor_rules({}))

    assert tables == [
        {
            "name": "agent_sessions",
            "rows": 12,
            "note": "sessions · postgres",
            "fields": [
                {"name": "session_id", "type": "TEXT"},
                {"name": "agent_id", "type": "TEXT"},
                {"name": "state", "type": "JSONB"},
            ],
        }
    ]
    serialized = HarnessEnvironmentWorldTableSerializer(tables, many=True).data
    assert serialized[0]["fields"] == [
        {"name": "session_id", "type": "TEXT"},
        {"name": "agent_id", "type": "TEXT"},
        {"name": "state", "type": "JSONB"},
    ]
    for field in serialized[0]["fields"]:
        assert not field["type"].startswith(("{", "["))


def test_world_tables_preserves_flat_column_type_mappings():
    stores = _store({"name": "orders", "rows": 3}, {"name": "refunds", "rows": 2})
    contract = {
        "data_schema": {
            "orders": {
                "id": "TEXT PRIMARY KEY",
                "total": "INTEGER",
                "fields": "JSONB",
                "primary_key": "TEXT",
                "type": "TEXT",
            }
        }
    }

    tables = _world_tables(stores, contract, actor_rules({}))

    assert tables == [
        {
            "name": "orders",
            "rows": 3,
            "note": "sessions · postgres",
            "fields": [
                {"name": "id", "type": "TEXT PRIMARY KEY"},
                {"name": "total", "type": "INTEGER"},
                {"name": "fields", "type": "JSONB"},
                {"name": "primary_key", "type": "TEXT"},
                {"name": "type", "type": "TEXT"},
            ],
        },
        {
            "name": "refunds",
            "rows": 2,
            "note": "sessions · postgres",
            "fields": [],
        },
    ]


@pytest.mark.parametrize(
    ("spec", "expected"),
    [
        (
            {
                "fields": [
                    {"name": "session_id", "type": "TEXT", "pk": True},
                    {"name": "agent_id"},
                ],
                "primary_key": ["session_id"],
            },
            [
                {"name": "session_id", "type": "TEXT"},
                {"name": "agent_id", "type": "unknown"},
            ],
        ),
        (
            {"columns": ["order_id", "status"]},
            [
                {"name": "order_id", "type": "unknown"},
                {"name": "status", "type": "unknown"},
            ],
        ),
        (
            {
                "key": "order_id (str)",
                "fields": {"item": "str", "return": "str or None"},
            },
            [
                {"name": "item", "type": "str"},
                {"name": "return", "type": "str or None"},
            ],
        ),
        (
            {
                "columns": {"order_id": "TEXT", "status": "TEXT"},
                "primary_key": ["order_id"],
            },
            [
                {"name": "order_id", "type": "TEXT"},
                {"name": "status", "type": "TEXT"},
            ],
        ),
        (
            {
                "type": "object",
                "properties": {
                    "email": {"type": "string"},
                    "relevance": {"type": ["integer", "null"]},
                    "meta": {},
                },
                "description": "Qualified leads",
            },
            [
                {"name": "email", "type": "string"},
                {"name": "relevance", "type": "integer | null"},
                {"name": "meta", "type": "unknown"},
            ],
        ),
        (
            {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "id": {"type": "string"},
                        "total": {"type": "number"},
                    },
                },
            },
            [
                {"name": "id", "type": "string"},
                {"name": "total", "type": "number"},
            ],
        ),
        ({"type": "object"}, []),
        ({"type": "object", "description": "Empty table"}, []),
        (
            {
                "id": {"type": "TEXT", "primary_key": True, "nullable": False},
                "status": {"type": "TEXT", "enum": ["open", "closed"]},
            },
            [
                {"name": "id", "type": "TEXT"},
                {"name": "status", "type": "TEXT"},
            ],
        ),
        (
            {
                "session_id": "TEXT",
                "agent_id": "TEXT",
                "primary_key": ["session_id", "agent_id"],
                "indexes": {"idx_session": ["session_id"]},
            },
            [
                {"name": "session_id", "type": "TEXT"},
                {"name": "agent_id", "type": "TEXT"},
            ],
        ),
        (
            {
                "product_id": "string",
                "offers": {"auto_coupon": "integer"},
                "status": ["open", "closed"],
                "total": {"description": "order total"},
                "note": None,
            },
            [
                {"name": "product_id", "type": "string"},
                {"name": "offers", "type": "object"},
                {"name": "status", "type": "unknown"},
                {"name": "total", "type": "unknown"},
                {"name": "note", "type": "unknown"},
            ],
        ),
        ({"fields": {}, "primary_key": ["id"]}, []),
        (
            {
                "properties": {"id": {"type": "string"}, "total": {"type": "number"}},
                "required": ["id"],
            },
            [{"name": "id", "type": "string"}, {"name": "total", "type": "number"}],
        ),
        (
            {
                "properties": {"id": {"type": "string"}, "total": {"type": "number"}},
                "title": "Orders",
            },
            [{"name": "id", "type": "string"}, {"name": "total", "type": "number"}],
        ),
        (
            {
                "properties": {"id": {"type": "string"}, "total": {"type": "number"}},
                "additionalProperties": False,
            },
            [{"name": "id", "type": "string"}, {"name": "total", "type": "number"}],
        ),
        (
            {
                "properties": {"id": {"type": "string"}, "total": {"type": "number"}},
                "type": ["object", "null"],
            },
            [{"name": "id", "type": "string"}, {"name": "total", "type": "number"}],
        ),
        (
            {
                "properties": {"id": {"type": "string"}, "total": {"type": "number"}},
                "type": "Object",
            },
            [{"name": "id", "type": "string"}, {"name": "total", "type": "number"}],
        ),
        (
            {
                "properties": {"id": {"type": "string"}, "total": {"type": "number"}},
                "type": "table",
            },
            [{"name": "id", "type": "string"}, {"name": "total", "type": "number"}],
        ),
        (
            {
                "items": {
                    "properties": {
                        "id": {"type": "string"},
                        "total": {"type": "number"},
                    }
                }
            },
            [{"name": "id", "type": "string"}, {"name": "total", "type": "number"}],
        ),
        (
            {"properties": {"id": "TEXT"}, "required": ["id"]},
            [{"name": "id", "type": "TEXT"}],
        ),
        ({"type": "array", "items": {"id": "TEXT"}}, [{"name": "id", "type": "TEXT"}]),
        ({"type": "array", "items": {"type": "string"}}, []),
        (
            {"event_id": "text", "properties": {"plan": {"type": "text"}}},
            [
                {"name": "event_id", "type": "text"},
                {"name": "properties", "type": "object"},
            ],
        ),
        (
            {"title": {"type": "text"}, "properties": {"plan": {"type": "text"}}},
            [
                {"name": "title", "type": "text"},
                {"name": "properties", "type": "object"},
            ],
        ),
        (None, []),
        ("TEXT", []),
        (42, []),
    ],
)
def test_world_tables_reads_every_declared_table_shape(spec, expected):
    fields = _fields("records", spec)
    assert fields == expected
    response = HarnessEnvironmentTableFieldSerializer(data=fields, many=True)
    assert response.is_valid(), response.errors


@pytest.mark.parametrize("column", ["properties", "fields", "columns", "items"])
@pytest.mark.parametrize(
    ("declaration", "kind"),
    [({"plan": "text"}, "object"), ({"type": "jsonb"}, "jsonb")],
)
def test_world_tables_keeps_a_table_whose_object_column_is_named_like_a_wrapper(
    column, declaration, kind
):
    assert _fields("events", {"event_id": "text", column: declaration}) == [
        {"name": "event_id", "type": "text"},
        {"name": column, "type": kind},
    ]


def test_world_tables_keeps_a_type_column_beside_an_object_column():
    assert _fields("events", {"type": "text", "properties": {"plan": "text"}}) == [
        {"name": "type", "type": "text"},
        {"name": "properties", "type": "object"},
    ]


def test_world_tables_falls_back_to_the_store_columns():
    stores = _store(
        {
            "name": "invoices",
            "rows": 7,
            "columns": [
                {"name": "invoice_id", "type": "uuid", "pk": True},
                {"name": "total", "type": "numeric", "pk": False},
            ],
        },
    )

    tables = _world_tables(stores, {"data_schema": {}}, actor_rules({}))

    assert tables == [
        {
            "name": "invoices",
            "rows": 7,
            "note": "sessions · postgres",
            "fields": [
                {"name": "invoice_id", "type": "uuid"},
                {"name": "total", "type": "numeric"},
            ],
        },
    ]


@pytest.mark.parametrize("kind", ["INTEGER", {"type": "INTEGER"}])
def test_world_tables_keeps_a_table_named_tables(kind):
    assert _fields("tables", {"table_id": kind, "seats": kind}) == [
        {"name": "table_id", "type": "INTEGER"},
        {"name": "seats", "type": "INTEGER"},
    ]
