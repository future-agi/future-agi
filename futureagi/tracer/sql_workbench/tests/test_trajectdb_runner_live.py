"""TrajectDB v1.14.2 wire-contract tests.

They start a throwaway server, or use the disposable listener named by
``SQL_WORKBENCH_LIVE_URL``. The tests intentionally use the shared HTTP client, since that is the
same JSONCompact and ``/api/v1/query`` contract used by the workbench runner.
"""

from __future__ import annotations

import os

import pytest

from tracer.services.trajectdb import TrajectDbClient, TrajectDbError
from tracer.services.trajectdb.query_builders.tests.live_server import trajectdb


LIVE_URL = os.environ.get("SQL_WORKBENCH_LIVE_URL")


@pytest.fixture(scope="module")
def url():
    if LIVE_URL:
        yield LIVE_URL
        return
    with trajectdb("sql-wire") as server:
        yield server._base_url


@pytest.fixture
def client(url):
    instance = TrajectDbClient(url, read_only=True, timeout_seconds=5)
    try:
        yield instance
    finally:
        instance.close()


def test_sql_jsoncompact_returns_typed_columns_even_for_empty_results(client):
    result = client.query("SELECT toInt64(1) AS value WHERE 0", dialect="standard")
    assert result.columns == ("value",)
    assert result.column_types == ("Int64",)
    assert result.rows == []


def test_sql_duplicate_columns_remain_positional(client):
    result = client.query("SELECT 1 AS value, 2 AS value", dialect="standard")
    assert result.columns == ("value", "value")
    assert result.rows == [(1, 2)]


def test_atql_diagnostic_keeps_rows_and_detail_fields(client):
    result = client.atql("CLUSTER FAILURES K = 2")
    assert isinstance(result.columns, tuple)
    assert isinstance(result.rows, list)
    assert result.detail is not None


def test_read_only_header_rejects_mutation(client):
    with pytest.raises(TrajectDbError) as caught:
        client.query("CREATE TABLE sql_workbench_live_denied (id Int64)", dialect="standard")
    assert caught.value.status == 403
