"""Unit tests for ClickHouse query log fingerprinting and SQL literal omission."""

import threading
from unittest.mock import MagicMock, patch

import pytest
from clickhouse_driver.errors import Error as CHError

from tracer.services.clickhouse.client import ClickHouseClient, _query_log_metadata


def _make_client() -> ClickHouseClient:
    client = ClickHouseClient.__new__(ClickHouseClient)
    client.server_enforced_readonly = False
    client.allow_query_settings_with_server_readonly = False
    client.read_timeout_ceiling_ms = 5000
    client._read_admission = threading.BoundedSemaphore(1)
    client._retained_lookup_admission = threading.BoundedSemaphore(1)
    return client


@pytest.mark.unit
def test_query_log_metadata_fingerprints_normalized_sql_and_extracts_tables():
    q1 = (
        "/* fetch spans */ SELECT span_id FROM default.spans "
        "JOIN trace_evals ON spans.id = trace_evals.span_id "
        "WHERE user_email = 'alice@example.com' AND latency_ms > 250"
    )
    q2 = (
        "SELECT span_id\nFROM default.spans\n"
        "JOIN trace_evals ON spans.id = trace_evals.span_id\n"
        "WHERE user_email = 'bob@other.org' AND latency_ms > 9999 -- trailing"
    )

    meta1 = _query_log_metadata(q1)
    meta2 = _query_log_metadata(q2)

    assert meta1["query_fingerprint"] == meta2["query_fingerprint"]
    assert len(meta1["query_fingerprint"]) == 16
    assert meta1["query_tables"] == ["default.spans", "trace_evals"]
    assert "alice@example.com" not in str(meta1)
    assert "bob@other.org" not in str(meta2)


@pytest.mark.unit
def test_query_log_metadata_ignores_from_inside_string_literals():
    query = (
        "SELECT span_id FROM spans "
        "WHERE body = 'sent from secret_person@example.com into private_box'"
    )

    meta = _query_log_metadata(query)

    assert meta["query_tables"] == ["spans"]
    assert "secret_person" not in str(meta)
    assert "private_box" not in str(meta)


@pytest.mark.unit
def test_execute_logs_fingerprint_and_tables_without_sql_literals():
    client = _make_client()
    raw_client = MagicMock()
    raw_client.execute.return_value = [("s1",)]
    query = "SELECT span_id FROM spans WHERE text = 'sensitive-filter-literal'"

    with (
        patch.object(client, "_get_client", return_value=raw_client),
        patch.object(client, "_return_client"),
        patch("tracer.services.clickhouse.client.logger") as mock_logger,
    ):
        result = client.execute(query)

    assert result == [("s1",)]
    expected_meta = _query_log_metadata(query)

    debug_kwargs = mock_logger.debug.call_args.kwargs
    info_kwargs = mock_logger.info.call_args.kwargs
    for kwargs in (debug_kwargs, info_kwargs):
        assert "query" not in kwargs
        assert kwargs["query_fingerprint"] == expected_meta["query_fingerprint"]
        assert kwargs["query_tables"] == ["spans"]
        assert "sensitive-filter-literal" not in str(kwargs)


@pytest.mark.unit
def test_execute_read_logs_fingerprint_and_tables_without_sql_literals():
    client = _make_client()
    raw_client = MagicMock()
    query = "SELECT span_id FROM spans WHERE text = 'secret-read-literal'"

    with (
        patch.object(client, "_get_client", return_value=raw_client),
        patch.object(client, "_return_client"),
        patch.object(
            client,
            "_execute_native_read_with_remaining_timeout",
            return_value=([("s1",)], [("span_id", "String")]),
        ),
        patch("tracer.services.clickhouse.client.logger") as mock_logger,
    ):
        rows, columns, _elapsed = client.execute_read(query)

    assert rows == [("s1",)]
    assert columns == [("span_id", "String")]
    expected_meta = _query_log_metadata(query)

    debug_kwargs = mock_logger.debug.call_args.kwargs
    info_kwargs = mock_logger.info.call_args.kwargs
    for kwargs in (debug_kwargs, info_kwargs):
        assert "query" not in kwargs
        assert kwargs["query_fingerprint"] == expected_meta["query_fingerprint"]
        assert kwargs["query_tables"] == ["spans"]
        assert "secret-read-literal" not in str(kwargs)


@pytest.mark.unit
def test_execute_iter_error_logs_fingerprint_without_sql_literals():
    client = _make_client()
    raw_client = MagicMock()
    raw_client.execute_iter.side_effect = CHError("boom")
    query = "SELECT span_id FROM spans WHERE text = 'iter-secret-literal'"

    with (
        patch.object(client, "_get_client", return_value=raw_client),
        patch("tracer.services.clickhouse.client.logger") as mock_logger,
        pytest.raises(CHError),
    ):
        client.execute_iter(query)

    error_kwargs = mock_logger.error.call_args.kwargs
    expected_meta = _query_log_metadata(query)
    assert "query" not in error_kwargs
    assert error_kwargs["query_fingerprint"] == expected_meta["query_fingerprint"]
    assert error_kwargs["query_tables"] == ["spans"]
    assert "iter-secret-literal" not in str(error_kwargs)
