"""Trace-list rollup fallback rules, without a ClickHouse.

The SQL itself is executed in test_openrouter_broadcast_list_rollups_ch25.py;
this pins the row-merge rules and which statements carry the rollup.
"""

from datetime import UTC, datetime, timedelta

import pytest

from tracer.services.clickhouse.v2.query_builders.trace_list import (
    TRACE_ROLLUP_COLUMNS,
    TraceListQueryBuilderV2,
    apply_trace_rollup,
)

pytestmark = pytest.mark.unit

PROJECT = "11111111-1111-4111-8111-111111111111"
NOW = datetime(2026, 10, 26, 0, 17, 2, tzinfo=UTC)


@pytest.fixture(autouse=True, scope="session")
def _drop_legacy_ch_spans_mvs():
    yield


@pytest.fixture(autouse=True, scope="session")
def _ensure_test_score_tenant_column():
    yield


def _rollup(**changes):
    return {
        "trace_rollup_present": 1,
        "trace_rollup_cost": 3.054e-05,
        "trace_rollup_total_tokens": 61,
        "trace_rollup_prompt_tokens": 17,
        "trace_rollup_completion_tokens": 44,
        "first_llm_model": "openai/gpt-4o-mini",
        "first_llm_provider": "OpenAI",
        "first_llm_input": '[{"role":"user","content":"Summarise Hamlet."}]',
        "last_llm_output": '{"role":"assistant","content":"Revenge."}',
        **changes,
    }


def _root_row(**changes):
    return {
        "cost": 0.0,
        "total_tokens": 0,
        "prompt_tokens": 0,
        "completion_tokens": 0,
        "model": "",
        "provider": "",
        "input": "",
        "output": "",
        **changes,
    }


def test_empty_root_takes_usage_content_and_model_from_the_trace():
    row = _root_row()
    apply_trace_rollup(row, _rollup())
    assert row == {
        "cost": 3.054e-05,
        "total_tokens": 61,
        "prompt_tokens": 17,
        "completion_tokens": 44,
        "model": "openai/gpt-4o-mini",
        "provider": "OpenAI",
        "input": '[{"role":"user","content":"Summarise Hamlet."}]',
        "output": '{"role":"assistant","content":"Revenge."}',
        "cost_status": "known",
        "price_known": True,
    }


@pytest.mark.parametrize(
    "root_content",
    [
        {"input": "root question", "output": ""},
        {"input": "", "output": "root answer"},
        {"input": "root question", "output": "root answer"},
    ],
)
def test_a_root_with_any_content_keeps_it(root_content):
    row = _root_row(model="gpt-4o", provider="openai", **root_content)
    apply_trace_rollup(row, _rollup())
    assert {key: row[key] for key in root_content} == root_content
    assert (row["model"], row["provider"]) == ("gpt-4o", "openai")
    # Usage is still the whole-trace total.
    assert row["total_tokens"] == 61


def test_a_row_without_a_rollup_is_untouched():
    for rollup in (
        {},
        _rollup(trace_rollup_present=0),
        _rollup(trace_rollup_present=None),
    ):
        row = _root_row(cost=0.5, total_tokens=7)
        apply_trace_rollup(row, rollup)
        assert row == _root_row(cost=0.5, total_tokens=7)


def test_null_rollup_values_never_blank_a_row():
    # join_use_nulls=1 turns an unmatched or empty column into NULL.
    row = _root_row(cost=0.25, total_tokens=8, model="m")
    apply_trace_rollup(
        row,
        dict.fromkeys(TRACE_ROLLUP_COLUMNS) | {"trace_rollup_present": 1},
    )
    assert row == _root_row(cost=0.25, total_tokens=8, model="m")


@pytest.mark.parametrize("root_cost", [0.0, 0.5])
def test_unknown_coverage_replaces_zero_or_partial_root_cost(root_cost):
    row = _root_row(cost=root_cost)
    apply_trace_rollup(
        row, _rollup(trace_rollup_cost=None, trace_rollup_cost_unknown=1)
    )
    assert row["cost"] is None
    assert row["total_tokens"] == 61
    # The missing price is reported apart from the amount.
    assert (row["cost_status"], row["price_known"]) == ("unknown", False)


@pytest.mark.parametrize("cost", [0.0, 0.50])
def test_known_rollup_never_becomes_unknown(cost):
    row = _root_row(cost=None)
    apply_trace_rollup(
        row, _rollup(trace_rollup_cost=cost, trace_rollup_cost_unknown=0)
    )
    assert row["cost"] == cost
    # A known zero (explicit or estimated) is free usage, not a missing price.
    assert (row["cost_status"], row["price_known"]) == ("known", True)


def test_absent_rollup_cost_reports_no_price_status():
    row = _root_row(cost=0.25)
    apply_trace_rollup(row, _rollup(trace_rollup_cost=None))
    assert row["cost"] == 0.25
    assert "cost_status" not in row
    assert "price_known" not in row


def test_privacy_mode_generation_leaves_content_empty():
    row = _root_row()
    apply_trace_rollup(row, _rollup(first_llm_input="", last_llm_output=""))
    assert (row["input"], row["output"]) == ("", "")
    assert row["total_tokens"] == 61


@pytest.mark.parametrize(
    ("first_input", "last_output", "expected_input", "expected_output"),
    [
        ("user prompt", "final answer", "user prompt", "final answer"),
        ("user prompt", "", "user prompt", ""),
        ("", "final answer", "", "final answer"),
    ],
)
def test_empty_root_pairs_first_llm_input_with_last_llm_output(
    first_input, last_output, expected_input, expected_output
):
    row = _root_row()
    apply_trace_rollup(
        row, _rollup(first_llm_input=first_input, last_llm_output=last_output)
    )
    assert (row["input"], row["output"]) == (expected_input, expected_output)


def _identity():
    start = NOW - timedelta(minutes=1)
    start_us = int(start.timestamp() * 1_000_000)
    return (
        PROJECT,
        "trace",
        "root",
        start_us,
        "chain",
        "openrouter",
        start_us // 3_600_000_000 * 3_600_000_000,
        1,
    )


def _builder():
    return TraceListQueryBuilderV2(
        project_id=PROJECT,
        filters=[
            {
                "column_id": "created_at",
                "filter_config": {
                    "col_type": "SYSTEM_METRIC",
                    "filter_type": "datetime",
                    "filter_op": "between",
                    "filter_value": [NOW - timedelta(days=7), NOW],
                },
            }
        ],
    )


def test_only_the_opted_in_content_replay_carries_the_rollup():
    plain, plain_params = _builder().build_content_query(
        ["trace"], root_identities=[_identity()]
    )
    rolled, params = _builder().build_content_query(
        ["trace"], root_identities=[_identity()], include_trace_rollup=True
    )
    assert "trace_rollup" not in plain
    assert "content_rollup_trace_identities" not in plain_params
    for column in TRACE_ROLLUP_COLUMNS:
        assert column in rolled
    assert params["content_rollup_trace_identities"] == ((PROJECT, "trace"),)
    # The span pass is bounded by the page identities and reads lengths, not
    # content; content is read once, by exact key, for LLM spans only.
    assert (
        "(toString(project_id), trace_id) IN %(content_rollup_trace_identities)s"
        in rolled
    )
    assert "input_length" in rolled and "output_length" in rolled
    assert rolled.count("argMax(tuple(input, output), _version)") == 1
    assert "AS rollup_first_llm_key" in rolled
    assert "AS rollup_last_llm_key" in rolled
    assert "AND observation_type = 'llm'" in rolled
    assert "AS rollup_error_count" in rolled
    assert "tupleElement(rollup_row, 17) AS trace_rollup_error_count" in rolled
    assert rolled.count(") AS trace_rollup_rows") == 1


def test_rollup_rides_on_content_replay_only():
    with pytest.raises(ValueError, match="content replay only"):
        _builder()._root_replay_query([_identity()], content=False, trace_rollup=True)


@pytest.mark.parametrize("root_status", ["OK", "UNSET", ""])
@pytest.mark.parametrize(
    "error_rollup",
    [
        {"trace_rollup_error_count": 1},
        {
            "trace_rollup_error_count": 1,
            "trace_rollup_tool_count": 2,
            "trace_rollup_failed_tool_count": 1,
        },
        {
            "trace_rollup_error_count": 2,
            "trace_rollup_tool_count": 2,
            "trace_rollup_failed_tool_count": 2,
        },
        {"trace_rollup_tool_count": 2, "trace_rollup_failed_tool_count": 1},
        {"trace_rollup_tool_count": 2, "trace_rollup_failed_tool_count": 2},
    ],
)
def test_any_failed_span_marks_trace_status_error(root_status, error_rollup):
    row = _root_row(status=root_status)
    apply_trace_rollup(row, _rollup(**error_rollup))
    assert row["status"] == "ERROR"


@pytest.mark.parametrize(
    ("error_count", "tool_count", "failed_tool_count"),
    [
        (0, 0, 0),
        (0, 2, 0),
        (None, None, None),
    ],
)
def test_error_free_trace_preserves_root_status(
    error_count, tool_count, failed_tool_count
):
    row = _root_row(status="OK")
    apply_trace_rollup(
        row,
        _rollup(
            trace_rollup_error_count=error_count,
            trace_rollup_tool_count=tool_count,
            trace_rollup_failed_tool_count=failed_tool_count,
        ),
    )
    assert row["status"] == "OK"


def test_explicit_root_error_status_preserved_when_rollup_reports_zero_errors():
    row = _root_row(status="ERROR")
    apply_trace_rollup(
        row,
        _rollup(
            trace_rollup_error_count=0,
            trace_rollup_tool_count=2,
            trace_rollup_failed_tool_count=0,
        ),
    )
    assert row["status"] == "ERROR"
