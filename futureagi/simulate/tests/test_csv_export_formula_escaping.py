"""Tests for formula escaping and numeric preservation in simulate CSV exports."""

from __future__ import annotations

import csv
import io
from datetime import UTC, datetime
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from rest_framework.test import APIRequestFactory

from simulate.models import CallExecution, HostedHarnessScenario, Scenarios
from simulate.utils.csv_export import (
    escape_csv_cell,
    escape_csv_cell_unless_plain,
    prepare_csv_cell,
)
from simulate.views import run_results_v3
from simulate.views.run_test import CSVExportView


def _run_csv_export(
    call_execs: list[SimpleNamespace],
    eval_cfg_ids: list[str],
    *,
    keeps_recordings: bool = True,
    api_key: object | None = None,
    harness_scenarios: dict[str, HostedHarnessScenario] | None = None,
) -> list[list[str]]:
    qs = MagicMock()
    qs.select_related.return_value = qs
    qs.order_by.return_value = call_execs

    eval_cfg_qs = MagicMock()
    eval_cfg_qs.values_list.return_value = eval_cfg_ids

    factory = APIRequestFactory()
    request = factory.get("/simulate/export/run-1/?type=runtest")
    request.query_params = request.GET
    request.organization = SimpleNamespace(id="org-1")
    request.user = SimpleNamespace(
        is_authenticated=True,
        organization=request.organization,
    )
    request.org_api_key = api_key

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
        patch(
            "simulate.views.run_test._run_keeps_recordings",
            return_value=keeps_recordings,
        ),
        patch(
            "simulate.views.run_test.SimulateEvalConfig.objects.filter",
            return_value=eval_cfg_qs,
        ),
        patch(
            "simulate.services.run_results_v3._harness_scenarios",
            return_value=harness_scenarios or {},
        ),
    ):
        response = view.get(request, item_id="run-1")

    assert response.status_code == 200
    return list(csv.reader(io.StringIO(response.content.decode("utf-8"))))


def test_shared_escape_csv_cell_helper():
    assert run_results_v3._escape_csv_cell is escape_csv_cell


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
        (-0.5, -0.5),
        (Decimal("-0.25"), Decimal("-0.25")),
        (None, ""),
    ],
)
def test_escape_csv_cell(raw, expected):
    assert escape_csv_cell(raw) == expected


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("-5", "-5"),
        ("+14155550100", "+14155550100"),
        ("@cf/meta/llama-3.1-8b", "@cf/meta/llama-3.1-8b"),
        ("- too long", "- too long"),
        ("=SUM(A1:A2)", "'=SUM(A1:A2)"),
        ("-2+3", "'-2+3"),
        ("- x|' /C calc'!A0", "'- x|' /C calc'!A0"),
        ("\tformula", "'\tformula"),
        ("normal text", "normal text"),
        (-0.5, -0.5),
        (None, ""),
    ],
)
def test_escape_csv_cell_unless_plain(raw, expected):
    assert escape_csv_cell_unless_plain(raw) == expected


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (None, ""),
        (-0.5, -0.5),
        (-10, -10),
        (0, 0),
        (0.0, 0.0),
        (Decimal("-0.25"), Decimal("-0.25")),
        (True, "True"),
        (False, "False"),
        ("-0.5", "-0.5"),
        ("=SUM(A1:A2)", "=SUM(A1:A2)"),
        (["a"], "['a']"),
    ],
)
def test_prepare_csv_cell(raw, expected):
    result = prepare_csv_cell(raw)
    assert result == expected
    assert type(result) is type(expected)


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
                "output": "@SUM(1)",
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

    rows = _run_csv_export([call_exec], ["cfg-1"])
    assert len(rows) == 2

    header, data_row = rows
    assert "'=EvalHeader" in header
    assert "'=EvalHeader_reason" in header
    assert "'+ToolHeader" in header
    assert "'+ToolHeader_reason" in header

    row_by_col = dict(zip(header, data_row, strict=True))
    assert row_by_col["Scenario"] == '\'=HYPERLINK("https://example.com")'
    # A phone number is no formula.
    assert row_by_col["Provider call ID"] == "+1234567890"
    assert row_by_col["'=EvalHeader"] == "'@SUM(1)"
    assert row_by_col["'=EvalHeader_reason"] == "'-bad reason"
    assert row_by_col["'+ToolHeader"] == "'\ttool_value"
    assert row_by_col["'+ToolHeader_reason"] == "'\rtool_reason"

    # A program with an API key reads the values themselves.
    header, data_row = _run_csv_export([call_exec], ["cfg-1"], api_key=object())
    row_by_col = dict(zip(header, data_row, strict=True))
    assert row_by_col["Scenario"] == '=HYPERLINK("https://example.com")'
    assert row_by_col["=EvalHeader"] == "@SUM(1)"
    assert row_by_col["=EvalHeader_reason"] == "-bad reason"
    assert row_by_col["+ToolHeader"] == "\ttool_value"


def test_csv_export_view_escapes_a_formula_in_a_hosted_scenario_name():
    call_exec = CallExecution(
        scenario=Scenarios(
            name="Starter environment",
            scenario_type=Scenarios.ScenarioTypes.DATASET,
        ),
        status=CallExecution.CallStatus.COMPLETED,
        call_metadata={"harness_scenario_key": "refund"},
    )

    header, data_row = _run_csv_export(
        [call_exec],
        [],
        harness_scenarios={
            str(call_exec.id): HostedHarnessScenario(
                scenario_key="refund", name="=SUM(A1:A2)"
            )
        },
    )

    assert data_row[header.index("Scenario")] == "'=SUM(A1:A2)"


def test_csv_export_view_preserves_negative_numeric_eval_and_tool_values():
    call_exec = SimpleNamespace(
        id="call-2",
        created_at=datetime(2026, 12, 21, 12, 0, tzinfo=UTC),
        call_type="outbound",
        status="completed",
        duration_seconds=8,
        scenario=SimpleNamespace(name="Numeric score scenario"),
        overall_score=-0.25,
        response_time_ms=250,
        recording_url="",
        customer_call_id="",
        eval_outputs={
            "cfg-num": {
                "name": "NumericEval",
                "output": -0.5,
                "reason": -1,
            },
            "cfg-str": {
                "name": "StringEval",
                "output": "-0.5",
                "reason": "-text reason",
            },
        },
        tool_outputs={
            "tool-num": {
                "name": "NumericTool",
                "value": -10,
                "reason": Decimal("-0.25"),
            }
        },
    )

    rows = _run_csv_export([call_exec], ["cfg-num", "cfg-str"])
    header, data_row = rows
    row_by_col = dict(zip(header, data_row, strict=True))

    assert row_by_col["Overall Score"] == "-0.25"
    assert row_by_col["NumericEval"] == "-0.5"
    assert row_by_col["NumericEval_reason"] == "-1"
    assert row_by_col["NumericTool"] == "-10"
    assert row_by_col["NumericTool_reason"] == "-0.25"
    assert row_by_col["StringEval"] == "-0.5"
    assert row_by_col["StringEval_reason"] == "'-text reason"


def test_csv_export_view_escapes_after_recording_url_stripping():
    recording_url = "https://recordings.example.com/calls/call-3.wav"
    call_exec = SimpleNamespace(
        id="call-3",
        created_at=datetime(2026, 12, 21, 12, 0, tzinfo=UTC),
        call_type="outbound",
        status="completed",
        duration_seconds=5,
        scenario=SimpleNamespace(name="Withheld recording"),
        overall_score=0.5,
        response_time_ms=100,
        recording_url=recording_url,
        customer_call_id="",
        eval_outputs={
            "cfg-1": {
                "name": "Score",
                "output": -0.5,
                "reason": f"{recording_url}\t=CMD()",
            }
        },
        tool_outputs={
            "tool-1": {
                "name": "ToolCheck",
                "value": f"{recording_url}\r+SUM(1,2)",
                "reason": None,
            }
        },
    )

    rows = _run_csv_export([call_exec], ["cfg-1"], keeps_recordings=False)
    header, data_row = rows
    row_by_col = dict(zip(header, data_row, strict=True))

    assert row_by_col["Audio URL"] == ""
    assert row_by_col["Score"] == "-0.5"
    assert row_by_col["Score_reason"] == "'\t=CMD()"
    assert row_by_col["ToolCheck"] == "'\r+SUM(1,2)"
    assert row_by_col["ToolCheck_reason"] == ""


def test_csv_export_view_keeps_cells_distinct_when_escaped_headers_collide():
    call_exec = SimpleNamespace(
        id="call-4",
        created_at=datetime(2026, 12, 21, 12, 0, tzinfo=UTC),
        call_type="outbound",
        status="completed",
        duration_seconds=4,
        scenario=SimpleNamespace(name="Header collision"),
        overall_score=1.0,
        response_time_ms=100,
        recording_url="",
        customer_call_id="",
        eval_outputs={
            "cfg-1": {
                "name": "=Score",
                "output": -0.5,
                "reason": "from-formula-name",
            },
            "cfg-2": {
                "name": "'=Score",
                "output": 0.75,
                "reason": "from-quoted-name",
            },
        },
        tool_outputs={},
    )

    rows = _run_csv_export([call_exec], ["cfg-1", "cfg-2"])
    header, data_row = rows

    # Sorted raw names: "'=Score" precedes "=Score"; both escape to "'=Score".
    score_cols = [
        (idx, data_row[idx]) for idx, col in enumerate(header) if col == "'=Score"
    ]
    assert [val for _, val in score_cols] == ["0.75", "-0.5"]
