"""Regression unit tests for world.tables[].fields schema normalization."""

from __future__ import annotations

import pytest

from simulate.serializers.harness_environment import (
    HarnessEnvironmentWorldTableSerializer,
)
from simulate.services.harness_actor_rules import actor_rules
from simulate.services.harness_environment import _table_fields, _world_tables


def _store(*tables: dict) -> list[dict]:
    return [
        {
            "capability": "sessions",
            "engine": "postgres",
            "tables": list(tables),
            "total_rows": sum(
                t["rows"]
                for t in tables
                if isinstance(t.get("rows"), int)
                and not isinstance(t.get("rows"), bool)
            ),
        }
    ]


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
                    {"name": "agent_id", "native_type": "UUID"},
                ],
                "primary_key": ["session_id"],
            },
            [
                {"name": "session_id", "type": "TEXT"},
                {"name": "agent_id", "type": "UUID"},
            ],
        ),
        (
            {
                "columns": [
                    {"name": "order_id", "data_type": "string"},
                    {"name": "amount", "sql_type": "NUMERIC(10,2)"},
                ],
                "primary_key": ["order_id"],
            },
            [
                {"name": "order_id", "type": "string"},
                {"name": "amount", "type": "NUMERIC(10,2)"},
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
                {"name": "meta", "type": ""},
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
            [{"name": "id", "type": "TEXT"}, "created_at"],
            [{"name": "id", "type": "TEXT"}, {"name": "created_at", "type": ""}],
        ),
        ({"fields": {}, "primary_key": ["id"]}, []),
        (None, []),
        ("TEXT", []),
        (42, []),
    ],
)
def test_table_fields_handles_all_contract_data_schema_shapes(spec, expected):
    assert _table_fields(spec) == expected


def test_world_tables_resolves_qualified_schema_key_and_store_columns_fallback():
    stores = _store(
        {"name": "orders", "rows": 4},
        {
            "name": "invoices",
            "rows": 7,
            "columns": [
                {"name": "invoice_id", "type": "uuid", "pk": True},
                {"name": "total", "type": "numeric", "pk": False},
            ],
        },
        {"name": "bool_rows", "rows": True},
    )
    contract = {
        "data_schema": {
            "public.orders": {
                "fields": {"order_id": "TEXT", "status": "TEXT"},
                "primary_key": ["order_id"],
            }
        }
    }

    tables = _world_tables(stores, contract, actor_rules({}))

    assert tables == [
        {
            "name": "orders",
            "rows": 4,
            "note": "sessions · postgres",
            "fields": [
                {"name": "order_id", "type": "TEXT"},
                {"name": "status", "type": "TEXT"},
            ],
        },
        {
            "name": "invoices",
            "rows": 7,
            "note": "sessions · postgres",
            "fields": [
                {"name": "invoice_id", "type": "uuid"},
                {"name": "total", "type": "numeric"},
            ],
        },
        {
            "name": "bool_rows",
            "rows": 0,
            "note": "sessions · postgres",
            "fields": [],
        },
    ]


def test_world_tables_unwraps_top_level_tables_dict_wrapper():
    stores = _store(
        {"name": "Album", "rows": 347},
        {"name": "Artist", "rows": 275},
    )
    contract = {
        "data_schema": {
            "tables": {
                "Album": {
                    "AlbumId": "INTEGER PRIMARY KEY",
                    "Title": "NVARCHAR(160)",
                    "ArtistId": "INTEGER",
                },
                "Artist": {
                    "fields": {"ArtistId": "INTEGER", "Name": "NVARCHAR(120)"},
                    "primary_key": ["ArtistId"],
                },
            }
        }
    }

    tables = _world_tables(stores, contract, actor_rules({}))

    assert tables == [
        {
            "name": "Album",
            "rows": 347,
            "note": "sessions · postgres",
            "fields": [
                {"name": "AlbumId", "type": "INTEGER PRIMARY KEY"},
                {"name": "Title", "type": "NVARCHAR(160)"},
                {"name": "ArtistId", "type": "INTEGER"},
            ],
        },
        {
            "name": "Artist",
            "rows": 275,
            "note": "sessions · postgres",
            "fields": [
                {"name": "ArtistId", "type": "INTEGER"},
                {"name": "Name", "type": "NVARCHAR(120)"},
            ],
        },
    ]


def test_world_tables_unwraps_top_level_tables_list_wrapper():
    stores = _store({"name": "tracks", "rows": 12})
    contract = {
        "data_schema": {
            "tables": [
                {
                    "name": "public.tracks",
                    "columns": [
                        {"name": "track_id", "type": "INTEGER"},
                        {"name": "name", "type": "TEXT"},
                    ],
                }
            ]
        }
    }

    tables = _world_tables(stores, contract, actor_rules({}))

    assert tables == [
        {
            "name": "tracks",
            "rows": 12,
            "note": "sessions · postgres",
            "fields": [
                {"name": "track_id", "type": "INTEGER"},
                {"name": "name", "type": "TEXT"},
            ],
        }
    ]


def test_world_tables_keeps_real_table_named_tables():
    stores = _store({"name": "tables", "rows": 8})
    contract = {
        "data_schema": {
            "tables": {"table_id": "INTEGER", "seats": "INTEGER"},
        }
    }

    tables = _world_tables(stores, contract, actor_rules({}))

    assert tables == [
        {
            "name": "tables",
            "rows": 8,
            "note": "sessions · postgres",
            "fields": [
                {"name": "table_id", "type": "INTEGER"},
                {"name": "seats", "type": "INTEGER"},
            ],
        }
    ]


def test_world_tables_unwraps_nested_table_literally_named_tables():
    stores = _store({"name": "tables", "rows": 8})
    contract = {
        "data_schema": {
            "tables": {
                "tables": {"table_id": "INTEGER", "seats": "INTEGER"},
                "reservations": {"reservation_id": "INTEGER"},
            }
        }
    }

    tables = _world_tables(stores, contract, actor_rules({}))

    assert tables == [
        {
            "name": "tables",
            "rows": 8,
            "note": "sessions · postgres",
            "fields": [
                {"name": "table_id", "type": "INTEGER"},
                {"name": "seats", "type": "INTEGER"},
            ],
        }
    ]
