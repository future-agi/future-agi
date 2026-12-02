"""ClickHouse query log lines describe the statement, never its text or values."""

import pytest
from clickhouse_driver.errors import ServerException as DriverServerException
from structlog.testing import capture_logs

from tfc.utils.sql_fingerprint import sql_fingerprint

LITERAL = "person-lit-5be1@x.test"
QUERY = f"SELECT count() FROM spans WHERE email = '{LITERAL}' AND n IN (1, 2, 3)"
# Pieces of the statement text that must not reach a log line.
TEXT_PIECES = (LITERAL, "IN (1, 2, 3)", "WHERE", "FROM spans", "email =")


class _Driver:
    """A native client that answers without a server."""

    def __init__(self, error=None):
        self.error = error

    def execute(self, query, params=None, *, with_column_types=False, settings=None):
        if self.error is not None:
            raise self.error
        rows = [(3,)]
        return (rows, [("count()", "UInt64")]) if with_column_types else rows


def _client(monkeypatch, driver):
    from tracer.services.clickhouse.client import ClickHouseClient

    client = ClickHouseClient(server_enforced_readonly=False)
    monkeypatch.setattr(client, "_create_client", lambda **_: driver)
    return client


def _assert_described_without_text(entry):
    assert "query" not in entry
    assert "error" not in entry
    assert entry["query_fingerprint"] == sql_fingerprint(QUERY).digest
    assert entry["query_tables"] == ["spans"]
    assert entry["query_kind"] == "SELECT"


def _assert_no_text(logs):
    rendered = repr(logs)
    for piece in TEXT_PIECES:
        assert piece not in rendered


@pytest.mark.unit
def test_read_query_line_carries_fingerprint_and_tables_only(monkeypatch):
    client = _client(monkeypatch, _Driver())

    with capture_logs() as logs:
        rows, _, _ = client.execute_read(QUERY)

    assert rows == [(3,)]
    completed = [e for e in logs if e["event"] == "ClickHouse read query completed"]
    assert len(completed) == 1
    _assert_described_without_text(completed[0])
    assert completed[0]["rows_returned"] == 1
    _assert_no_text(logs)


@pytest.mark.unit
def test_failed_read_query_line_omits_driver_text(monkeypatch):
    error = DriverServerException(f"Syntax error near '{LITERAL}' in {QUERY}", 62)
    client = _client(monkeypatch, _Driver(error))

    with capture_logs() as logs, pytest.raises(DriverServerException):
        client.execute_read(QUERY)

    failed = [e for e in logs if e["event"] == "ClickHouse read query failed"]
    assert len(failed) == 1
    _assert_described_without_text(failed[0])
    assert failed[0]["error_type"] == "ServerException"
    assert failed[0]["error_code"] == 62
    _assert_no_text(logs)


@pytest.mark.unit
def test_query_lines_omit_text(monkeypatch):
    client = _client(monkeypatch, _Driver())

    with capture_logs() as logs:
        client.execute(QUERY)

    completed = [e for e in logs if e["event"] == "ClickHouse query completed"]
    assert len(completed) == 1
    _assert_described_without_text(completed[0])
    _assert_no_text(logs)


@pytest.mark.unit
def test_failed_query_line_omits_driver_text(monkeypatch):
    error = DriverServerException(f"Unknown column near '{LITERAL}'", 47)
    client = _client(monkeypatch, _Driver(error))

    with capture_logs() as logs, pytest.raises(DriverServerException):
        client.execute(QUERY)

    failed = [e for e in logs if e["event"] == "ClickHouse query failed"]
    assert len(failed) == 1
    _assert_described_without_text(failed[0])
    assert failed[0]["error_type"] == "ServerException"
    _assert_no_text(logs)


@pytest.mark.unit
def test_maintenance_client_lines_omit_text_and_params(monkeypatch):
    from tfc.utils import clickhouse as maintenance

    error = DriverServerException(f"Cannot parse '{LITERAL}'", 6)
    # Skip __init__: it would connect. execute only needs the native client.
    client = maintenance.ClickHouseClientSingleton.__new__(
        maintenance.ClickHouseClientSingleton
    )
    client._client = _Driver(error)
    query = f"ALTER TABLE spans DELETE WHERE note = '{LITERAL}' AND n = 7"

    with capture_logs() as logs, pytest.raises(DriverServerException):
        client.execute(query, {"bound_param_name": LITERAL})

    failed = [e for e in logs if e["event"] == "ClickHouse query failed"]
    assert len(failed) == 1
    assert failed[0]["query_fingerprint"] == sql_fingerprint(query).digest
    assert failed[0]["query_kind"] == "ALTER"
    assert failed[0]["query_tables"] == ["spans"]
    assert failed[0]["error_type"] == "ServerException"
    rendered = repr(logs)
    for piece in (LITERAL, "bound_param_name", "note =", "DELETE WHERE"):
        assert piece not in rendered
