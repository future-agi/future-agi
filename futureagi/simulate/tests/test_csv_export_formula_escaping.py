"""Tests for formula escaping in legacy simulation CSVExportView."""

from __future__ import annotations

import csv
import io
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from rest_framework.test import APIRequestFactory

from simulate.views.run_test import CSVExportView, _escape_csv_cell


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("=SUM(A1:A2)", "'=SUM(A1:A2)"),
        ("+1+1", "'+1+1"),
        ("-2+3", "'-2+3"),
        ("@cmd", "'@cmd"),
        ("\tformula", "'\tformula"),
        ("\rformula", "'\rformula"),
        ("normal text", "normal text"),
        (42, 42),
        (None, ""),
    ],
)
def test_escape_csv_cell(raw, expected):
    assert _escape_csv_cell(raw) == expected


def test_csv_export_view_escapes_formula_headers_and_cells():
    call_exec = SimpleNamespace(
        id="call-1",
        created_at=datetime(2026, 12, 21, 12, 0, tzinfo=UTC),
        call_type="outbound",
        status="completed",
        duration_seconds=12,
        scenario=SimpleNamespace(name='=HYPERLINK("https://example.com")'),
        overall_score=0.9,
        response_time_ms=500,
        recording_url="",
        customer_call_id="+1234567890",
        eval_outputs={
            "cfg-1": {
                "name": "=EvalHeader",
                "output": "@eval_value",
                "reason": "-bad reason",
            }
        },
        tool_outputs={
            "tool-1": {
                "name": "+ToolHeader",
                "value": "\ttool_value",
                "reason": "\rtool_reason",
            }
        },
    )

    qs = MagicMock()
    qs.select_related.return_value = qs
    qs.order_by.return_value = [call_exec]

    eval_cfg_qs = MagicMock()
    eval_cfg_qs.values_list.return_value = ["cfg-1"]

    factory = APIRequestFactory()
    request = factory.get("/simulate/export/run-1/?type=runtest")
    request.query_params = request.GET
    request.organization = SimpleNamespace(id="org-1")
    request.user = SimpleNamespace(
        is_authenticated=True,
        organization=request.organization,
    )

    view = CSVExportView()
    with (
        patch(
            "simulate.views.run_test.get_object_or_404",
            return_value=SimpleNamespace(id="run-1"),
        ),
        patch("simulate.views.run_test._readable_run_tests", return_value=MagicMock()),
        patch(
            "simulate.views.run_test.CallExecution.objects.filter",
            return_value=qs,
        ),
        patch("simulate.views.run_test.user_executions", return_value=MagicMock()),
        patch("simulate.views.run_test._run_keeps_recordings", return_value=True),
        patch(
            "simulate.views.run_test.SimulateEvalConfig.objects.filter",
            return_value=eval_cfg_qs,
        ),
    ):
        response = view.get(request, item_id="run-1")

    assert response.status_code == 200
    rows = list(csv.reader(io.StringIO(response.content.decode("utf-8"))))
    assert len(rows) == 2

    header, data_row = rows
    assert "'=EvalHeader" in header
    assert "'=EvalHeader_reason" in header
    assert "'+ToolHeader" in header
    assert "'+ToolHeader_reason" in header

    row_by_col = dict(zip(header, data_row, strict=True))
    assert row_by_col["Scenario"] == '\'=HYPERLINK("https://example.com")'
    assert row_by_col["Provider call ID"] == "'+1234567890"
    assert row_by_col["'=EvalHeader"] == "'@eval_value"
    assert row_by_col["'=EvalHeader_reason"] == "'-bad reason"
    assert row_by_col["'+ToolHeader"] == "'\ttool_value"
    assert row_by_col["'+ToolHeader_reason"] == "'\rtool_reason"
