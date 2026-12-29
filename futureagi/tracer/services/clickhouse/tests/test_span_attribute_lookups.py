"""Tests for span_attribute_lookups — v2 schema compliance + project scoping."""

import json
from unittest.mock import patch

import pytest
from structlog.testing import capture_logs

from tracer.services.clickhouse import span_attribute_lookups
from tracer.services.clickhouse.span_attribute_lookups import (
    TraceAttributesUnavailable,
    aggregate_attribute_over_traces,
    list_attribute_keys_for_traces,
    list_attributes_for_trace,
    scoped_trace_ids,
    spans_by_eval_attribute_call_execution_ids,
    trace_ids_with_simulator_call_execution_id,
)
from tracer.services.clickhouse.v2.trajectory_hydration import (
    TrajectoryContentUnavailable,
    TrajectoryHydrationUnavailable,
)


@pytest.fixture
def mock_ch():
    """Patch ClickHouseClient and is_clickhouse_enabled."""
    with (
        patch(
            "tracer.services.clickhouse.span_attribute_lookups.is_clickhouse_enabled",
            return_value=True,
        ),
        patch(
            "tracer.services.clickhouse.span_attribute_lookups.ClickHouseClient"
        ) as MockClient,
        patch(
            "tracer.services.clickhouse.span_attribute_lookups.get_clickhouse_client"
        ) as get_client,
    ):
        instance = MockClient.return_value
        instance.is_configured = True
        get_client.return_value = instance
        yield instance


def assert_guarded_read(mock_ch, *, max_result_rows):
    kwargs = mock_ch.execute_read.call_args.kwargs
    assert kwargs["timeout_ms"] == 9_500
    assert kwargs["settings"] == {
        "max_threads": 1,
        "read_overflow_mode": "throw",
        "max_bytes_to_read": 36 * 1024 * 1024 * 1024,
        "max_memory_usage": 36 * 1024 * 1024 * 1024,
        "max_result_bytes": 64 * 1024 * 1024,
        "result_overflow_mode": "throw",
        "timeout_overflow_mode": "throw",
        # Room for a large cluster's trace ids, rendered into the statement.
        "max_query_size": 16 * 1024 * 1024,
        "max_result_rows": max_result_rows,
    }
    assert "max_rows_to_read" not in kwargs["settings"]


class TestAggregateAttributeOverTraces:
    def test_requires_project_id(self, mock_ch):
        mock_ch.execute_read.return_value = ([], [], 0)
        aggregate_attribute_over_traces("proj-1", ["t1", "t2"], "llm.model")
        query = mock_ch.execute_read.call_args[0][0]
        assert "project_id = %(pid)s" in query

    def test_filters_soft_deleted(self, mock_ch):
        mock_ch.execute_read.return_value = ([], [], 0)
        aggregate_attribute_over_traces("proj-1", ["t1"], "key")
        query = mock_ch.execute_read.call_args[0][0]
        assert "is_deleted = 0" in query

    def test_uses_v2_column_names(self, mock_ch):
        mock_ch.execute_read.return_value = ([], [], 0)
        aggregate_attribute_over_traces("proj-1", ["t1"], "key")
        query = mock_ch.execute_read.call_args[0][0]
        assert "attrs_string" in query
        assert "attrs_number" in query
        assert "attrs_bool" in query
        assert "span_attr_str" not in query
        assert "span_attr_num" not in query
        assert "span_attr_bool" not in query

    def test_empty_trace_ids_returns_empty(self, mock_ch):
        result = aggregate_attribute_over_traces("proj-1", [], "key")
        assert result == []
        mock_ch.execute_read.assert_not_called()

    def test_empty_attr_key_returns_empty(self, mock_ch):
        result = aggregate_attribute_over_traces("proj-1", ["t1"], "")
        assert result == []

    def test_returns_attribute_buckets(self, mock_ch):
        mock_ch.execute_read.return_value = (
            [("us-east-1", 5), ("eu-west-1", 3)],
            ["value", "cnt"],
            42,
        )
        result = aggregate_attribute_over_traces("proj-1", ["t1", "t2"], "region")
        assert len(result) == 2
        assert result[0].value == "us-east-1"
        assert result[0].count == 5

    def test_uses_guarded_read_policy(self, mock_ch):
        mock_ch.execute_read.return_value = ([], [], 0)
        aggregate_attribute_over_traces("proj-1", ["t1"], "region")
        assert_guarded_read(mock_ch, max_result_rows=100_000)

    @pytest.mark.parametrize(
        "key",
        ["fi.skill.files_read.path", "x.fi.skill.files_read", "fi.skill", "fi"],
    )
    def test_a_file_read_evidence_key_reads_nothing(self, mock_ch, key):
        assert aggregate_attribute_over_traces("proj-1", ["t1"], key) == []
        mock_ch.execute_read.assert_not_called()

    def test_bucket_values_are_served_without_file_read_evidence(self, mock_ch):
        evidence = json.dumps({"fi.skill.files_read.path": ["a.md"], "score": 1})
        mock_ch.execute_read.return_value = (
            [(evidence, 4), (json.dumps({"score": 2}), 2)],
            ["value", "cnt"],
            3,
        )
        result = aggregate_attribute_over_traces("proj-1", ["t1"], "eval_attributes")

        assert [bucket.count for bucket in result] == [4, 2]
        assert json.loads(result[0].value) == {"score": 1}
        assert json.loads(result[1].value) == {"score": 2}


class TestListAttributeKeysForTraces:
    def test_uses_v2_columns(self, mock_ch):
        mock_ch.execute_read.return_value = ([], [], 0)
        list_attribute_keys_for_traces("proj-1", ["t1"])
        query = mock_ch.execute_read.call_args[0][0]
        assert "attrs_string" in query
        assert "attrs_number" in query
        assert "attrs_bool" in query
        assert "span_attr_str" not in query

    def test_project_scoped(self, mock_ch):
        mock_ch.execute_read.return_value = ([], [], 0)
        list_attribute_keys_for_traces("proj-1", ["t1"])
        query = mock_ch.execute_read.call_args[0][0]
        assert "project_id = %(pid)s" in query

    def test_soft_delete_filtered(self, mock_ch):
        mock_ch.execute_read.return_value = ([], [], 0)
        list_attribute_keys_for_traces("proj-1", ["t1"])
        query = mock_ch.execute_read.call_args[0][0]
        assert "is_deleted = 0" in query

    def test_empty_traces_returns_empty(self, mock_ch):
        result = list_attribute_keys_for_traces("proj-1", [])
        assert result == []
        mock_ch.execute_read.assert_not_called()

    def test_returns_attribute_keys(self, mock_ch):
        mock_ch.execute_read.return_value = (
            [("gen_ai.span.kind", "string", 5), ("cost_breakdown", "string", 3)],
            ["key", "type", "trace_count"],
            10,
        )
        result = list_attribute_keys_for_traces("proj-1", ["t1", "t2"])
        assert len(result) == 2
        assert result[0].key == "gen_ai.span.kind"
        assert result[0].count == 5


class TestListAttributesForTrace:
    def test_project_scoped(self, mock_ch):
        mock_ch.execute_read.return_value = ([], [], 0)
        list_attributes_for_trace("proj-1", "t1")
        query, params = mock_ch.execute_read.call_args[0][:2]
        assert "project_id = %(pid)s" in query
        assert params == {"pid": "proj-1", "trace_id": "t1"}

    def test_reads_the_newest_live_version_of_each_span(self, mock_ch):
        mock_ch.execute_read.return_value = ([], [], 0)
        list_attributes_for_trace("proj-1", "t1")
        query = mock_ch.execute_read.call_args[0][0]
        assert "argMax(attrs_string, _version)" in query
        assert "argMax(is_deleted, _version) AS latest_deleted" in query
        assert "WHERE latest_deleted = 0" in query

    def test_missing_trace_reads_nothing(self, mock_ch):
        # A missing project raises: TestTraceKeyedReadsArePinnedToAProject.
        assert list_attributes_for_trace("proj-1", "") == []
        assert list_attributes_for_trace("proj-1", None) == []
        mock_ch.execute_read.assert_not_called()

    def test_returns_trace_attributes(self, mock_ch):
        mock_ch.execute_read.return_value = (
            [("region", "string", ["eu", "us"]), ("retries", "number", ["2"])],
            [],
            5,
        )
        result = list_attributes_for_trace("proj-1", "t1")
        assert [(a.key, a.type, a.values) for a in result] == [
            ("region", "string", ["eu", "us"]),
            ("retries", "number", ["2"]),
        ]
        assert_guarded_read(mock_ch, max_result_rows=100_000)

    def test_a_failed_read_raises_a_typed_error_and_logs_it(self, mock_ch):
        # An empty list would read as a trace that carries no attributes.
        mock_ch.execute_read.side_effect = RuntimeError("Code: 241")
        with capture_logs() as logs, pytest.raises(TraceAttributesUnavailable) as err:
            list_attributes_for_trace("proj-1", "t1")

        assert err.value.code == "trace_attributes_read_failed"
        assert isinstance(err.value.__cause__, RuntimeError)
        (logged,) = [
            log for log in logs if log["event"] == "ch_trace_attributes_lookup_failed"
        ]
        assert logged["log_level"] == "error"
        assert logged["error_code"] == "trace_attributes_read_failed"

    def test_file_read_evidence_is_never_returned(self, mock_ch):
        container = json.dumps({"files_read": {"path": "a.md"}, "name": "s"})
        mock_ch.execute_read.return_value = (
            [
                ("fi.skill", "string", [container]),
                ("fi.skill.files_read.ordinal", "number", ["1"]),
                ("fi.skill.files_read.path", "string", ["secret.md"]),
                ("region", "string", ["eu", "us"]),
            ],
            [],
            5,
        )
        result = {a.key: a.values for a in list_attributes_for_trace("proj-1", "t1")}

        assert set(result) == {"fi.skill", "region"}
        assert result["region"] == ["eu", "us"]
        (skill,) = result["fi.skill"]
        assert json.loads(skill) == {"name": "s"}

    @pytest.mark.parametrize(
        "refusal",
        [
            TrajectoryHydrationUnavailable("items_not_yet_visible"),
            TrajectoryContentUnavailable(surface="cluster_rca"),
        ],
        ids=["hydration_unavailable", "content_unavailable"],
    )
    def test_a_trajectory_refusal_keeps_its_type(self, mock_ch, refusal):
        mock_ch.execute_read.side_effect = refusal
        with pytest.raises(type(refusal)) as err:
            list_attributes_for_trace("proj-1", "t1")
        assert err.value is refusal


@pytest.mark.parametrize(
    "read",
    [
        lambda: aggregate_attribute_over_traces("proj-1", ["t1"], "region"),
        lambda: list_attribute_keys_for_traces("proj-1", ["t1"]),
    ],
    ids=["aggregate_attribute_over_traces", "list_attribute_keys_for_traces"],
)
def test_a_failed_trace_set_read_is_not_an_empty_answer(mock_ch, read):
    mock_ch.execute_read.side_effect = RuntimeError("Max query size exceeded")
    with pytest.raises(TraceAttributesUnavailable) as failure:
        read()
    assert failure.value.code == span_attribute_lookups.TRACE_ATTRIBUTES_READ_FAILED


class TestSimulatorTraceLookup:
    def test_uses_input_bounded_guarded_read(self, mock_ch):
        mock_ch.execute_read.return_value = ([("t1",), ("t2",)], [], 3)

        result = trace_ids_with_simulator_call_execution_id("proj-1", ["t1", "t2"])

        assert result == {"t1", "t2"}
        assert_guarded_read(mock_ch, max_result_rows=2)
        mock_ch.execute.assert_not_called()

    def test_eval_attribute_lookup_uses_guarded_read(self, mock_ch):
        mock_ch.execute_read.return_value = (
            [("s1", "t1", "call-1", '{"ok": true}')],
            [],
            4,
        )

        result = spans_by_eval_attribute_call_execution_ids("proj-1", ["call-1"])

        assert result["call-1"][0]["id"] == "s1"
        assert_guarded_read(mock_ch, max_result_rows=100_000)
        mock_ch.execute.assert_not_called()

    def test_reads_v2_columns_in_the_given_project(self, mock_ch):
        mock_ch.execute_read.return_value = ([], [], 0)
        trace_ids_with_simulator_call_execution_id("proj-1", ["t1"])
        query, params = mock_ch.execute_read.call_args[0][:2]
        assert "span_attributes_raw" not in query
        assert "JSONExtractRaw(attributes_extra, %(key)s)" in query
        assert "project_id = %(pid)s" in query
        assert "argMax(is_deleted, _version) AS latest_deleted" in query
        assert params == {
            "key": "fi.simulator.call_execution_id",
            "pid": "proj-1",
            "trace_ids": ("t1",),
        }

    def test_without_a_trace_reads_nothing(self, mock_ch):
        # A missing project raises: TestTraceKeyedReadsArePinnedToAProject.
        result = trace_ids_with_simulator_call_execution_id("proj-1", [])
        assert result == set()
        mock_ch.execute_read.assert_not_called()

    def test_a_failed_read_raises(self, mock_ch):
        mock_ch.execute_read.side_effect = RuntimeError("Code: 47")
        with pytest.raises(RuntimeError):
            trace_ids_with_simulator_call_execution_id("proj-1", ["t1"])

    def test_large_id_sets_are_read_in_bounded_batches(self, mock_ch):
        mock_ch.execute_read.return_value = ([], [], 0)
        trace_ids_with_simulator_call_execution_id(
            "proj-1", [f"t{i}" for i in range(2_501)]
        )
        calls = mock_ch.execute_read.call_args_list
        assert [len(c.args[1]["trace_ids"]) for c in calls] == [2_500, 1]
        assert [c.kwargs["settings"]["max_result_rows"] for c in calls] == [2_500, 1]


def test_the_v1_column_lookups_are_gone():
    # It read a column the v2 spans table does not have and had no live caller.
    # The call-execution lookup stays: it reads the v2 attributes_extra column
    # and is pinned to a project (TestTraceKeyedReadsArePinnedToAProject).
    assert not hasattr(span_attribute_lookups, "span_id_by_provider_log_id")


_TRACE_KEYED_READS = [
    (list_attributes_for_trace, ("t1",)),
    (list_attribute_keys_for_traces, (["t1"],)),
    (scoped_trace_ids, (["t1"], [])),
    (aggregate_attribute_over_traces, (["t1"], "region")),
    (trace_ids_with_simulator_call_execution_id, (["t1"],)),
    (spans_by_eval_attribute_call_execution_ids, (["call-1"],)),
]


class TestTraceKeyedReadsArePinnedToAProject:
    """Trace ids are unique only within a project: another project can hold
    spans under the same id. Every trace-keyed read here carries the project,
    and one called without a project raises instead of reading every project."""

    def test_trace_attributes_pin_every_branch_to_the_project(self, mock_ch):
        mock_ch.execute_read.return_value = ([], [], 0)

        list_attributes_for_trace("proj-2", "t1")

        query, params = mock_ch.execute_read.call_args[0][:2]
        # The one read of spans is pinned to the project and trace.
        assert query.count("FROM spans") == 1
        assert "WHERE project_id = %(pid)s AND trace_id = %(trace_id)s" in query
        # One per typed Map branch (string / number / bool).
        assert query.count("FROM latest") == 3
        assert query.count("WHERE latest_deleted = 0") == 3
        # The trace key is compared bare, never through toString(): a wrapped
        # column defeats the primary-key and bloom-index pruning.
        assert "toString(trace_id) =" not in query
        assert params == {"pid": "proj-2", "trace_id": "t1"}

    def test_simulator_lookup_is_pinned_to_the_project(self, mock_ch):
        mock_ch.execute_read.return_value = ([], [], 0)

        trace_ids_with_simulator_call_execution_id("proj-2", ["t1"])

        query, params = mock_ch.execute_read.call_args[0][:2]
        assert "project_id = %(pid)s" in query
        assert "WHERE latest_deleted = 0" in query
        assert params == {
            "key": "fi.simulator.call_execution_id",
            "pid": "proj-2",
            "trace_ids": ("t1",),
        }

    def test_eval_attribute_lookup_is_pinned_to_the_project(self, mock_ch):
        mock_ch.execute_read.return_value = ([], [], 0)

        spans_by_eval_attribute_call_execution_ids("proj-2", ["call-1"])

        query, params = mock_ch.execute_read.call_args[0][:2]
        assert "project_id = %(pid)s" in query
        assert "is_deleted = 0" in query
        assert "attributes_extra" in query
        assert params == {"pid": "proj-2", "ids": ["call-1"]}

    @pytest.mark.parametrize("missing", [None, "", "  "])
    @pytest.mark.parametrize(
        ("read", "rest"),
        _TRACE_KEYED_READS,
        ids=[read.__name__ for read, _ in _TRACE_KEYED_READS],
    )
    def test_a_read_without_a_project_raises(self, mock_ch, read, rest, missing):
        mock_ch.execute_read.return_value = ([], [], 0)

        with pytest.raises(ValueError, match="project_id is required"):
            read(missing, *rest)

        mock_ch.execute_read.assert_not_called()
