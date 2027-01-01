"""Unit tests for shared ExportService and agentcc CSV export delegation."""

from __future__ import annotations

import csv
import io
import json
from datetime import UTC, datetime
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from agentcc.services import export as agentcc_export
from tfc.services.csv_export import (
    ExportColumn,
    ExportService,
    sanitize_csv_cell,
    sanitize_export_filename,
    wants_exact_csv_values,
)


def _parse_csv(chunks: list[str]) -> list[list[str]]:
    return list(csv.reader(io.StringIO("".join(chunks))))


def test_sanitize_csv_cell_escapes_prefixes_and_preserves_numbers() -> None:
    assert sanitize_csv_cell("=SUM(A1:A2)") == "'=SUM(A1:A2)"
    assert sanitize_csv_cell("+1+1") == "'+1+1"
    assert sanitize_csv_cell("-2+3") == "'-2+3"
    assert sanitize_csv_cell("@SUM(1,2)") == "'@SUM(1,2)"
    assert sanitize_csv_cell("\t=1") == "'\t=1"
    assert sanitize_csv_cell("\r=1") == "'\r=1"
    assert sanitize_csv_cell("\n=1") == "'\n=1"
    assert sanitize_csv_cell("  =cmd") == "'  =cmd"
    assert sanitize_csv_cell("normal text") == "normal text"
    assert sanitize_csv_cell(None) == ""
    assert sanitize_csv_cell(-42) == -42
    assert sanitize_csv_cell(-3.14) == -3.14
    assert sanitize_csv_cell(Decimal("-0.25")) == Decimal("-0.25")
    assert sanitize_csv_cell(True) is True


@pytest.mark.parametrize(
    "text",
    [
        "-5",
        "-1,234.50",
        "+4915",
        "-5%",
        "1e-3",
        "-",
        "+14155550100",
        "+1 (415) 555-0100",
        "@cf/meta/llama-3.1-8b",
        "- Paris",
        "- too long\n- too vague",
    ],
)
def test_sanitize_csv_cell_leaves_plain_text_and_numbers_alone(text: str) -> None:
    assert sanitize_csv_cell(text) == text


@pytest.mark.parametrize(
    "text",
    [
        "=1+1",
        "+1+1",
        "-2+3",
        "@SUM(1)",
        "-cmd",
        "- x|' /C calc'!A0",
        '- HYPERLINK("https://example.com")',
        "- 1=1",
        "\t-5",
        "\r-5",
        "-٥",
        "-5\n=1+1",
    ],
)
def test_sanitize_csv_cell_still_escapes_what_may_be_a_formula(text: str) -> None:
    assert sanitize_csv_cell(text) == f"'{text}"


def test_exact_values_are_for_requests_with_an_api_key() -> None:
    assert wants_exact_csv_values(SimpleNamespace(org_api_key=object())) is True
    assert wants_exact_csv_values(SimpleNamespace(org_api_key=None)) is False
    assert wants_exact_csv_values(SimpleNamespace()) is False


def test_stream_csv_emits_header_and_stops_lazily_at_max_rows() -> None:
    consumed = 0

    def row_gen():
        nonlocal consumed
        for i in range(10):
            consumed += 1
            yield {"id": i, "label": f"row-{i}"}

    svc = ExportService(max_rows=3)
    chunks = list(svc.stream_csv(row_gen(), ["id", "label"]))
    rows = _parse_csv(chunks)

    assert rows == [
        ["id", "label"],
        ["0", "row-0"],
        ["1", "row-1"],
        ["2", "row-2"],
    ]
    assert svc.rows_written == 3
    assert svc.truncated is True
    # Reads at most max_rows + 1 items to detect truncation without materializing all.
    assert consumed == 4


def test_stream_csv_supports_dicts_objects_and_callable_columns() -> None:
    items = [SimpleNamespace(id="r1", value=5)]
    svc = ExportService(max_rows=10)
    chunks = list(
        svc.stream_csv(
            items,
            [
                ExportColumn("ID", "id"),
                ("Doubled", lambda r: r.value * 2),
                ("Formula", lambda _r: "=1+1"),
            ],
        )
    )
    rows = _parse_csv(chunks)
    assert rows == [["ID", "Doubled", "Formula"], ["r1", "10", "'=1+1"]]


def test_build_streaming_csv_response_sets_headers_and_sanitizes_filename() -> None:
    svc = ExportService(max_rows=50)
    response = svc.build_streaming_csv_response(
        [{"name": "alice"}],
        ["name"],
        filename='../bad\r\n"name',
    )
    assert response["Content-Type"] == "text/csv; charset=utf-8"
    assert response["X-Export-Max-Rows"] == "50"
    assert response["Content-Disposition"] == 'attachment; filename="bad_name.csv"'
    assert sanitize_export_filename("report.csv") == "report.csv"
    body = b"".join(response.streaming_content).decode("utf-8")
    assert _parse_csv([body]) == [["name"], ["alice"]]


def test_agentcc_export_csv_uses_shared_service_and_escapes_cells() -> None:
    log = SimpleNamespace(
        started_at="2026-12-20T00:00:00Z",
        request_id="req-1",
        model="gpt-4o-mini",
        provider="openai",
        status_code=200,
        latency_ms=120,
        input_tokens=10,
        output_tokens=5,
        total_tokens=15,
        cost=Decimal("0.001"),
        is_error=False,
        error_message="=HYPERLINK()",
        cache_hit=False,
        fallback_used=False,
        guardrail_triggered=False,
        user_id="+user-1",
        session_id="sess-1",
        routing_strategy="default",
        failed_attempt_rows=[],
    )

    class _FakeQS:
        def iterator(self, chunk_size: int = 1000):
            yield log

    with (
        patch.object(agentcc_export, "log_cost_source", return_value="estimated"),
        patch.object(agentcc_export, "is_cost_unknown_log", return_value=True),
    ):
        rows = _parse_csv(list(agentcc_export.export_csv(_FakeQS())))

    assert rows[0] == agentcc_export.CSV_COLUMNS
    row_map = dict(zip(rows[0], rows[1], strict=True))
    assert row_map["cost"] == ""
    assert row_map["cost_source"] == "estimated"
    assert row_map["error_message"] == "'=HYPERLINK()"
    assert row_map["user_id"] == "'+user-1"


def test_agentcc_export_csv_enforces_max_export_rows() -> None:
    class _FakeQS:
        def iterator(self, chunk_size: int = 1000):
            for idx in range(5):
                yield SimpleNamespace(
                    request_id=f"req-{idx}", cost=0, failed_attempt_rows=[]
                )

    with (
        patch.object(agentcc_export, "MAX_EXPORT_ROWS", 2),
        patch.object(agentcc_export, "log_cost_source", return_value=""),
        patch.object(agentcc_export, "is_cost_unknown_log", return_value=False),
    ):
        rows = _parse_csv(list(agentcc_export.export_csv(_FakeQS())))

    assert len(rows) == 3  # 1 header + 2 rows


def test_agentcc_export_json_streams_one_array() -> None:
    log = SimpleNamespace(
        started_at=datetime(2026, 12, 20, 1, 0, tzinfo=UTC),
        request_id="req-2",
        model="gpt-4o",
        provider="openai",
        status_code=200,
        latency_ms=50,
        input_tokens=10,
        output_tokens=20,
        total_tokens=30,
        cost=Decimal("0.0125"),
        is_error=False,
        error_message=None,
        cache_hit=True,
        fallback_used=False,
        guardrail_triggered=False,
        user_id="u1",
        session_id="s1",
        routing_strategy="primary",
        failed_attempt_rows=[],
    )

    class _FakeQS:
        def iterator(self, chunk_size: int = 1000):
            yield from (log, log)

    with (
        patch.object(agentcc_export, "log_cost_source", return_value="reported"),
        patch.object(agentcc_export, "is_cost_unknown_log", return_value=False),
    ):
        chunks = list(agentcc_export.export_json(_FakeQS()))

    assert len(chunks) == 3  # one for each row, then the end of the array
    parsed, second = json.loads("".join(chunks))
    assert second == parsed
    with pytest.raises(json.JSONDecodeError):
        json.loads("".join(chunks[:-1]))  # stopped early: not a complete file
    assert parsed["started_at"] == "2026-12-20T01:00:00+00:00"
    assert parsed["cost"] == 0.0125
    assert parsed["cost_source"] == "reported"
    assert parsed["error_message"] is None


def test_agentcc_export_json_without_rows_is_an_empty_array() -> None:
    class _NoRows:
        def iterator(self, chunk_size: int = 1000):
            return iter(())

    assert json.loads("".join(agentcc_export.export_json(_NoRows()))) == []
