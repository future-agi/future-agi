"""Run the dashboard's time-to-first-token expression against real ClickHouse.

Three spans: one without TTFT, one with 400 ms, one with 0.4 s marked by the
unit attribute. Only the two that carry TTFT count, both as 400 ms.
"""

import pytest

from tracer.services.clickhouse.query_builders.dashboard import SYSTEM_METRICS

pytestmark = [pytest.mark.integration, pytest.mark.slow]

TTFT = SYSTEM_METRICS["time_to_first_token"][1]

_NO_TTFT = (
    "CAST(map(), 'Map(String, Float64)') AS span_attr_num, "
    "CAST(map(), 'Map(String, String)') AS span_attr_str"
)
_MS_TTFT = (
    "CAST(map('gen_ai.server.time_to_first_token', 400), "
    "'Map(String, Float64)') AS span_attr_num, "
    "CAST(map(), 'Map(String, String)') AS span_attr_str"
)
_SECONDS_TTFT = (
    "CAST(map('gen_ai.server.time_to_first_token', 0.4), "
    "'Map(String, Float64)') AS span_attr_num, "
    "CAST(map('traceai.timing.server_ttft.unit', 's'), "
    "'Map(String, String)') AS span_attr_str"
)


def _spans(*rows: str) -> str:
    return " UNION ALL ".join(f"SELECT {row}" for row in rows)


def _aggregate(ch_client, select: str, *rows: str, where: str = "1"):
    return ch_client.command(f"SELECT {select} FROM ({_spans(*rows)}) WHERE {where}")


def test_spans_without_ttft_do_not_count_and_seconds_read_as_ms(ch_client):
    rows = (_NO_TTFT, _MS_TTFT, _SECONDS_TTFT)

    assert _aggregate(ch_client, f"avg({TTFT})", *rows) == pytest.approx(400)
    assert _aggregate(ch_client, f"quantileExact(0.5)({TTFT})", *rows) == pytest.approx(
        400
    )
    assert _aggregate(ch_client, "count()", *rows, where=f"isNotNull({TTFT})") == 2


def test_a_window_with_no_ttft_has_no_value_not_zero(ch_client):
    assert _aggregate(ch_client, f"avg({TTFT})", _NO_TTFT, _NO_TTFT) is None


def test_negated_filters_leave_spans_without_ttft_out(ch_client):
    rows = (_NO_TTFT, _MS_TTFT, _SECONDS_TTFT)

    assert (
        _aggregate(ch_client, "count()", *rows, where=f"{TTFT} NOT BETWEEN 0 AND 500")
        == 0
    )
    assert _aggregate(ch_client, "count()", *rows, where=f"{TTFT} = 0") == 0
