from __future__ import annotations

from types import SimpleNamespace

import pytest


@pytest.fixture
def runner(monkeypatch):
    from django.conf import settings

    if not settings.configured:
        settings.configure(
            TRAJECTDB={
                "TRAJECTDB_URL": "http://127.0.0.1:4318",
                "TRAJECTDB_DATABASE": "default",
                "TRAJECTDB_OIDC_HS256_SECRET": "x" * 32,
            }
        )
    import tracer.sql_workbench.runner as module

    return module


def test_columns_fallback_keeps_empty_atql_types(runner):
    result = SimpleNamespace(
        columns=("trace_id", "report"), column_types=("String", "")
    )
    assert runner._columns(result) == [
        {"name": "trace_id", "type": "String"},
        {"name": "report", "type": "String"},
    ]


def test_run_dispatches_tier2_to_atql_and_preserves_diagnostics(runner, monkeypatch):
    class Client:
        def atql(self, statement, **kwargs):
            assert statement == "SHOW TREE 'aaaaaaaaaaaaaaaa'"
            assert kwargs["query_id"] == "job-1"
            return SimpleNamespace(
                columns=("trace_id",),
                column_types=(),
                rows=[("aaaaaaaaaaaaaaaa",)],
                text="tree text",
                detail={"depth": 1},
                elapsed_ms=2,
            )

        def kill_query(self, query_id):
            return False

    monkeypatch.setattr(runner, "get_trajectdb_client", lambda role: Client())
    payload = runner.run(
        "SHOW TREE 'aaaaaaaaaaaaaaaa'",
        "job-1",
        lambda: False,
        project_id="11111111-1111-1111-1111-111111111111",
        dialect="atql",
        tier=2,
    )
    assert payload["columns"] == [{"name": "trace_id", "type": "String"}]
    assert payload["rows"] == [["aaaaaaaaaaaaaaaa"]]
    assert payload["text"] == "tree text"
    assert payload["detail"] == {"depth": 1}
    assert payload["dialect"] == "atql"


def test_run_uses_typed_sql_columns(runner, monkeypatch):
    calls = []

    class Client:
        def query(self, statement, **kwargs):
            calls.append(kwargs)
            return SimpleNamespace(
                columns=("value",),
                column_types=("UInt64",),
                rows=[(2**53,)],
                text=None,
                detail=None,
                elapsed_ms=1,
            )

        def kill_query(self, query_id):
            return False

    monkeypatch.setattr(runner, "get_trajectdb_client", lambda role: Client())
    payload = runner.run(
        "SELECT 1",
        "job-2",
        lambda: False,
        project_id="11111111-1111-1111-1111-111111111111",
    )
    assert payload["rows"] == [[str(2**53)]]
    assert calls[0]["dialect"] == "standard"
