from __future__ import annotations

import os
from types import SimpleNamespace

import pytest

from tracer.sql_workbench.compiler import UnsafeQuery


TRAJECTDB = {
    "TRAJECTDB_URL": "http://127.0.0.1:4318",
    "TRAJECTDB_DATABASE": "default",
    "TRAJECTDB_OIDC_HS256_SECRET": "x" * 32,
}


@pytest.fixture
def runner(monkeypatch):
    from django.conf import settings

    if not settings.configured and not os.environ.get("DJANGO_SETTINGS_MODULE"):
        settings.configure()
    monkeypatch.setattr(settings, "TRAJECTDB", TRAJECTDB, raising=False)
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


@pytest.mark.parametrize("secret", ["", None, "too-short"])
def test_without_a_usable_token_secret_a_run_is_not_offered(runner, monkeypatch, secret):
    from django.conf import settings

    monkeypatch.setitem(settings.TRAJECTDB, "TRAJECTDB_OIDC_HS256_SECRET", secret)
    monkeypatch.setattr(
        runner, "get_trajectdb_client", lambda role: pytest.fail("asked the server")
    )
    assert runner.sql_connection_availability() == (False, runner.SECRET_MISSING)
    with pytest.raises(runner.QueryUnavailable, match="TRAJECTDB_OIDC_HS256_SECRET"):
        runner.connection_config()


PROJECT = "11111111-1111-1111-1111-111111111111"
TREE ="SHOW TREE 'aaaaaaaaaaaaaaaa'"


class Store:
    """A server whose ``spans`` hold ``own`` of ``total`` spans of the trace."""

    def __init__(self, own=2, total=2, shown=2):
        self.own, self.total, self.shown, self.sent = own, total, shown, []

    def query(self, sql, params=None, **kwargs):
        self.sent.append(("query", kwargs.get("auth_token")))
        return SimpleNamespace(rows=[(self.own, self.total)])

    def atql(self, statement, **kwargs):
        self.sent.append((statement, kwargs.get("auth_token")))
        assert kwargs["query_id"] == "job-1"
        return SimpleNamespace(
            columns=("trace_id", "spans"),
            column_types=(),
            rows=[("aaaaaaaaaaaaaaaa", self.shown)],
            text="tree text",
            detail={"depth": 1},
            elapsed_ms=2,
        )

    def kill_query(self, query_id):
        return False


def _atql(runner, monkeypatch, store, statement=TREE):
    roles = []
    monkeypatch.setattr(
        runner, "get_trajectdb_client", lambda role: roles.append(role) or store
    )
    try:
        payload = runner.run(
            statement,
            "job-1",
            lambda: False,
            project_id=PROJECT,
            dialect="atql",
            tier=2,
        )
    except UnsafeQuery as exc:
        payload = str(exc)
    return payload, roles


def test_run_dispatches_tier2_to_atql_and_preserves_diagnostics(runner, monkeypatch):
    store = Store()
    payload, roles = _atql(runner, monkeypatch, store)
    assert payload["columns"][0] == {"name": "trace_id", "type": "String"}
    assert payload["rows"] == [["aaaaaaaaaaaaaaaa", 2]]
    assert payload["text"] == "tree text"
    assert payload["detail"] == {"depth": 1}
    assert payload["dialect"] == "atql"
    # The service's own key, and ownership is checked on both sides of it.
    assert roles == ["admin"]
    assert store.sent == [("query", None), (TREE, None), ("query", None)]


@pytest.mark.parametrize(
    "store",
    [Store(own=1), Store(own=0), Store(own=0, total=0, shown=0), Store(shown=3)],
    ids=["shared", "foreign", "unknown", "stored meanwhile"],
)
def test_a_trace_that_is_not_only_the_projects_is_never_shown(
    runner, monkeypatch, store
):
    assert _atql(runner, monkeypatch, store)[0] == "Trace not found"


@pytest.mark.parametrize(
    "statement",
    [
        "DIFF TRAJECTORIES 'aaaaaaaaaaaaaaaa' VS 'bbbbbbbbbbbbbbbb'",
        "CLUSTER SPANS K = 3 WHERE project_id = 'x'",
        # Not the whole anchored form.
        TREE + " ",
        TREE + "; DROP TABLE spans",
        "PURGE TRACE 'aaaaaaaaaaaaaaaa'",
    ],
)
def test_every_other_statement_keeps_the_project_token(runner, monkeypatch, statement):
    store = Store()
    _, roles = _atql(runner, monkeypatch, store, statement)
    assert roles == ["sql_workbench"]
    [(sent, token)] = store.sent
    assert sent == statement and token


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
