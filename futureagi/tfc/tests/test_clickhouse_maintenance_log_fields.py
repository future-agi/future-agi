"""The maintenance ClickHouse client logs a statement by its shape only.

The debug line carries the fingerprint, not the statement text or its
parameters, and the failure line carries the error type and code, not the
driver's message, which can repeat the statement or its values. The client is
built without a connection and given a stub driver.
"""

import logging

import pytest
from structlog.testing import capture_logs

from tfc.utils import clickhouse as maintenance
from tfc.utils.sql_fingerprint import query_log_fields

pytestmark = pytest.mark.unit

LITERAL = "person-lit-3d0a@example.test"
PARAM = "param-value-91c4@example.test"
# Not a read, so execute() takes the direct driver path with its own log lines.
STATEMENT = f"SET custom_fixture_note = '{LITERAL}'"
PARAMS = {"note": PARAM}
DRIVER_TEXT = f"Code: 115. DB::Exception: Unknown setting near '{LITERAL}' ({PARAM})"


class _DriverError(Exception):
    code = 115


class _Driver:
    def __init__(self, error=None):
        self.error = error
        self.calls = []

    def execute(self, query, params=None, settings=None):
        self.calls.append((query, params))
        if self.error is not None:
            raise self.error
        return []


def _client(driver):
    client = maintenance.ClickHouseClientSingleton.__new__(
        maintenance.ClickHouseClientSingleton
    )
    client._client = driver
    return client


def _assert_no_statement_values(logs):
    rendered = repr(logs)
    assert LITERAL not in rendered
    assert PARAM not in rendered
    assert "custom_fixture_note =" not in rendered


def test_debug_line_carries_a_fingerprint_not_the_statement(caplog):
    # The line is built only when the module logger is at DEBUG.
    caplog.set_level(logging.DEBUG, logger=maintenance.__name__)
    driver = _Driver()

    with capture_logs() as logs:
        assert _client(driver).execute(STATEMENT, PARAMS) == []

    assert driver.calls == [(STATEMENT, PARAMS)]
    executing = [e for e in logs if e["event"] == "Executing ClickHouse query"]
    assert len(executing) == 1
    expected = query_log_fields(STATEMENT)
    assert expected["query_kind"] == "SET"
    assert len(expected["query_fingerprint"]) == 16
    assert {k: executing[0][k] for k in expected} == expected
    assert set(executing[0]) == {"event", "log_level", *expected}
    _assert_no_statement_values(logs)


def test_failure_line_carries_error_type_and_code_not_the_driver_message(caplog):
    caplog.set_level(logging.DEBUG, logger=maintenance.__name__)
    driver = _Driver(_DriverError(DRIVER_TEXT))

    with capture_logs() as logs, pytest.raises(_DriverError):
        _client(driver).execute(STATEMENT, PARAMS)

    failed = [e for e in logs if e["event"] == "ClickHouse query failed"]
    assert len(failed) == 1
    line = failed[0]
    assert line["log_level"] == "error"
    assert line["error_type"] == "_DriverError"
    assert line["error_code"] == 115
    assert line["query_fingerprint"] == query_log_fields(STATEMENT)["query_fingerprint"]
    # No traceback either: the driver message ends it.
    assert "exc_info" not in line
    assert "exception" not in line
    assert "DB::Exception" not in repr(logs)
    _assert_no_statement_values(logs)
