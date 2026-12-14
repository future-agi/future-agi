"""
Tests for the row_type-aware ``get_eval_attributes_list`` endpoint.

Pin three things:

  1. ``row_type=spans`` (and the implicit default) returns the legacy flat
     list of span_attribute keys — no behavioural change for existing
     callers.
  2. ``row_type=traces`` returns trace-level model fields plus
     ``spans.<n>.<key>`` paths where ``n`` runs 0 .. observed-max-spans-1.
  3. ``row_type=sessions`` returns session-level model fields plus
     ``traces.<i>.<trace_field>`` and ``traces.<i>.spans.<j>.<key>``
     paths sized to the observed maxes.

Plus an end-to-end check: a saved mapping using one of the new dotted
paths actually resolves through the trace evaluator's
``_process_trace_mapping`` and writes a non-error EvalLogger row.
"""

import json

import pytest

# Cycle-breaker — same rationale as the runtime test file.
import model_hub.tasks  # noqa: F401, E402


@pytest.mark.integration
@pytest.mark.api
class TestGetEvalAttributesListSpans:
    """Legacy span behaviour — returned shape unchanged."""

    def test_spans_default_returns_flat_list(
        self, auth_client, populated_observe_project
    ):
        project = populated_observe_project["project"]
        response = auth_client.get(
            "/tracer/observation-span/get_eval_attributes_list/",
            {"filters": json.dumps({"project_id": str(project.id)})},
        )
        assert response.status_code == 200
        result = response.json().get("result", [])
        assert isinstance(result, list)
        # populated_observe_project's spans set ``input`` and ``output`` in
        # span_attributes, so those keys must appear.
        assert "input" in result
        assert "output" in result
        # No dotted paths — the spans surface is flat.
        assert not any("." in path for path in result)

    def test_spans_explicit_row_type_returns_flat_list(
        self, auth_client, populated_observe_project
    ):
        project = populated_observe_project["project"]
        response = auth_client.get(
            "/tracer/observation-span/get_eval_attributes_list/",
            {
                "filters": json.dumps({"project_id": str(project.id)}),
                "row_type": "spans",
            },
        )
        assert response.status_code == 200
        result = response.json().get("result", [])
        assert "input" in result
        assert not any("." in path for path in result)


@pytest.mark.integration
@pytest.mark.api
class TestGetEvalAttributesListTraces:
    """``row_type=traces`` returns trace fields + indexed ``spans.<n>.<key>`` paths."""

    @pytest.mark.xfail(
        reason="Production CH query references span_attr_str (v1 column) not yet migrated to v2 schema",
        strict=False,
    )
    def test_includes_trace_public_fields(self, auth_client, populated_observe_project):
        project = populated_observe_project["project"]
        response = auth_client.get(
            "/tracer/observation-span/get_eval_attributes_list/",
            {
                "filters": json.dumps({"project_id": str(project.id)}),
                "row_type": "traces",
            },
        )
        assert response.status_code == 200
        result = response.json().get("result", [])
        # All allow-list trace fields surface as bare scalar paths.
        for field in (
            "input",
            "output",
            "name",
            "error",
            "tags",
            "metadata",
            "external_id",
        ):
            assert field in result

    def test_includes_indexed_span_paths_per_observed_key(
        self, auth_client, populated_observe_project
    ):
        """``spans.<n>.<key>`` for n in 0..(max-spans-per-trace − 1).

        ``populated_observe_project`` builds 3-span traces, so we expect
        indices 0, 1, 2 to appear. ``span_attributes`` carries ``input``
        and ``output`` keys, so each index has both.
        """
        project = populated_observe_project["project"]
        response = auth_client.get(
            "/tracer/observation-span/get_eval_attributes_list/",
            {
                "filters": json.dumps({"project_id": str(project.id)}),
                "row_type": "traces",
            },
        )
        result = response.json().get("result", [])
        for i in range(3):
            assert f"spans.{i}.input" in result
            assert f"spans.{i}.output" in result
        # No phantom positions beyond the observed max
        assert "spans.3.input" not in result

    def test_does_not_expose_first_last_aliases(
        self, auth_client, populated_observe_project
    ):
        """Position aliases (``first``/``last``) are resolver-supported
        but intentionally not surfaced in the picker — only indexed
        positions appear, sized to the observed max."""
        project = populated_observe_project["project"]
        response = auth_client.get(
            "/tracer/observation-span/get_eval_attributes_list/",
            {
                "filters": json.dumps({"project_id": str(project.id)}),
                "row_type": "traces",
            },
        )
        result = response.json().get("result", [])
        assert not any(p.startswith("spans.first.") for p in result)
        assert not any(p.startswith("spans.last.") for p in result)


@pytest.mark.integration
@pytest.mark.api
class TestGetEvalAttributesListSessions:
    """``row_type=sessions`` returns session fields + indexed ``traces.<i>.<...>`` paths."""

    @pytest.mark.xfail(
        reason="Production CH query references span_attr_str (v1 column) not yet migrated to v2 schema",
        strict=False,
    )
    def test_includes_session_public_fields(
        self, auth_client, populated_observe_project
    ):
        project = populated_observe_project["project"]
        response = auth_client.get(
            "/tracer/observation-span/get_eval_attributes_list/",
            {
                "filters": json.dumps({"project_id": str(project.id)}),
                "row_type": "sessions",
            },
        )
        result = response.json().get("result", [])
        for field in ("name", "bookmarked"):
            assert field in result

    @pytest.mark.xfail(
        reason="Production CH query references span_attr_str (v1 column) not yet migrated to v2 schema",
        strict=False,
    )
    def test_includes_indexed_traces_with_trace_fields(
        self, auth_client, populated_observe_project
    ):
        """``traces.<i>.<trace_field>`` for i in 0..(max-traces-per-session − 1).

        ``populated_observe_project`` builds 2 traces per session, so
        indices 0 and 1 should appear with each trace field.
        """
        project = populated_observe_project["project"]
        response = auth_client.get(
            "/tracer/observation-span/get_eval_attributes_list/",
            {
                "filters": json.dumps({"project_id": str(project.id)}),
                "row_type": "sessions",
            },
        )
        result = response.json().get("result", [])
        for i in range(2):
            assert f"traces.{i}.input" in result
            assert f"traces.{i}.output" in result
            assert f"traces.{i}.metadata" in result
            assert f"traces.{i}.tags" in result
        # No phantom positions beyond the observed max
        assert "traces.2.input" not in result

    def test_includes_nested_traces_spans_paths(
        self, auth_client, populated_observe_project
    ):
        """``traces.<i>.spans.<j>.<key>`` for the full observed grid.

        2 traces × 3 spans × 2 keys = 12 nested paths in the test data.
        """
        project = populated_observe_project["project"]
        response = auth_client.get(
            "/tracer/observation-span/get_eval_attributes_list/",
            {
                "filters": json.dumps({"project_id": str(project.id)}),
                "row_type": "sessions",
            },
        )
        result = response.json().get("result", [])
        for i in range(2):
            for j in range(3):
                assert f"traces.{i}.spans.{j}.input" in result
                assert f"traces.{i}.spans.{j}.output" in result
        # No phantom positions
        assert "traces.0.spans.3.input" not in result
        assert "traces.2.spans.0.input" not in result
        # The whole conversation is offered, so a session evaluator need not
        # map a bare "traces" list or type the path by hand.
        assert result[2:4] == ["transcript", "transcript_full"]


@pytest.mark.integration
@pytest.mark.api
class TestSpanAttributeKeysNormalisation:
    """``_get_span_attribute_keys`` must hand callers bare strings.

    The CH-backed ``get_span_attribute_keys_ch`` returns ``{key, type}`` dicts
    so the legacy spans picker can render type chips. The trace/session
    path builders f-string into ``spans.<n>.<key>`` — without unwrapping,
    paths become ``spans.0.{'key': '…', 'type': 'text'}`` garbage.

    Pin the unwrap behaviour and the regression at the live endpoint:
    no path in the trace/session response should contain ``{`` or ``}``.
    """

    def test_normalises_dict_and_string_inputs(self, monkeypatch):
        """Pure unit test on ``_get_span_attribute_keys`` itself.

        Forces the CH analytics service to return mixed input — dicts
        with ``key``, dicts without ``key``, bare strings, and empty
        sentinels — and asserts the helper hands callers only the
        usable bare-string keys. Empty / malformed entries are dropped
        entirely; nothing gets stringified into the path output.
        """
        from tracer.services.clickhouse.query_service import (
            AnalyticsQueryService,
        )
        from tracer.views.observation_span import ObservationSpanView

        raw_input = [
            {"key": "gen_ai.input.foo", "type": "text"},
            "bare_string_key",
            {"key": "gen_ai.output.bar", "type": "text"},
            {"type": "text"},  # no key — must be dropped
            {"key": "", "type": "text"},  # empty key — must be dropped
            "",  # empty string — must be dropped
        ]

        monkeypatch.setattr(
            AnalyticsQueryService,
            "get_span_attribute_keys_ch",
            lambda self, pid: raw_input,
        )

        view = ObservationSpanView()
        result = view._get_span_attribute_keys("any-project-id")

        assert result == [
            "gen_ai.input.foo",
            "bare_string_key",
            "gen_ai.output.bar",
        ]

    def test_no_curly_braces_in_traces_response(
        self, auth_client, populated_observe_project
    ):
        """End-to-end pin: the live row_type=traces response NEVER contains
        ``{`` or ``}`` characters in any path. Catches a regression of the
        original dict-stringify bug at the live endpoint, regardless of
        what shape the underlying CH/PG helper returns."""
        project = populated_observe_project["project"]
        response = auth_client.get(
            "/tracer/observation-span/get_eval_attributes_list/",
            {
                "filters": json.dumps({"project_id": str(project.id)}),
                "row_type": "traces",
            },
        )
        result = response.json().get("result", [])
        bad = [p for p in result if "{" in p or "}" in p]
        assert bad == [], f"Found malformed paths: {bad[:5]}"

    def test_no_curly_braces_in_sessions_response(
        self, auth_client, populated_observe_project
    ):
        """End-to-end pin for row_type=sessions, same rationale as the
        traces version above."""
        project = populated_observe_project["project"]
        response = auth_client.get(
            "/tracer/observation-span/get_eval_attributes_list/",
            {
                "filters": json.dumps({"project_id": str(project.id)}),
                "row_type": "sessions",
            },
        )
        result = response.json().get("result", [])
        bad = [p for p in result if "{" in p or "}" in p]
        assert bad == [], f"Found malformed paths: {bad[:5]}"


class TestSpanAttributeKeysPartitionPruning:
    """The CH25 discovery facade emits bounded partition-pruned reads."""

    def _capture_calls(self, monkeypatch, *, recent_days=7):
        from tracer.services.clickhouse import query_service
        from tracer.services.clickhouse.attribute_reads import (
            AttributeQueryPage,
            AttributeReadSelector,
            V2AttributeQueryExecutor,
        )
        from tracer.services.clickhouse.query_service import AnalyticsQueryService

        calls = []

        def _capture(self, query, params, *, timeout_ms, settings):
            calls.append((query, params, timeout_ms, settings))
            return AttributeQueryPage(data=[], query_time_ms=0)

        # These tests inspect generated SQL only. The selector checks its
        # whole-operation wall budget before each statement, so a slow runner
        # could exhaust the facade's real-time budget before the captured
        # call. Build the real selector through its injectable clock with a
        # constant reading: the facade's own budget and every other argument
        # are unchanged, and remaining time is always the full budget, which
        # also keeps the per-statement timeout deterministic.
        def _frozen_clock_selector(*args, **kwargs):
            kwargs["clock"] = lambda: 0.0
            return AttributeReadSelector(*args, **kwargs)

        monkeypatch.setattr(
            query_service, "AttributeReadSelector", _frozen_clock_selector
        )
        monkeypatch.setattr(V2AttributeQueryExecutor, "execute", _capture)
        AnalyticsQueryService().get_span_attribute_keys_ch_for_projects(
            ["c4de3065-12b5-488c-a814-aa1c8e3f856f"], recent_days=recent_days
        )
        return calls

    def test_windows_by_start_time_with_streaming_identity_limit(self, monkeypatch):
        calls = self._capture_calls(monkeypatch, recent_days=7)
        assert len(calls) == 1
        sql, params, _, settings = calls[0]
        # start_time is the partition key -> CH can prune to the window.
        assert "start_time >= fromUnixTimestamp64Micro(%(segment_start_us)s)" in sql
        assert "start_time < fromUnixTimestamp64Micro(%(segment_end_us)s)" in sql
        assert isinstance(params["segment_start_us"], int)
        assert isinstance(params["segment_end_us"], int)
        assert params["segment_start_us"] < params["segment_end_us"]
        # Picker reads are explicitly sampled. The initial probe follows the
        # storage key so LIMIT can stop early; latest-state replay still
        # verifies every retained physical identity before it is exposed.
        assert "LIMIT 1 BY project_id, trace_id, id, start_time" not in sql
        assert "GROUP BY" not in sql
        for storage_key in (
            "attribute_source.project_id ASC",
            "attribute_source.observation_type ASC",
            "attribute_source.service_name ASC",
            "toStartOfHour(attribute_source.start_time) ASC",
            "attribute_source.trace_id ASC",
            "attribute_source.id ASC",
        ):
            assert storage_key in sql
        assert settings["optimize_read_in_order"] == 1

    def test_reads_keys_subcolumn_not_whole_map(self, monkeypatch):
        sql = self._capture_calls(monkeypatch, recent_days=7)[0][0]
        # keys-only endpoint -> read the Map .keys subcolumn, never the
        # (200-380 KB) map values via mapKeys().
        assert "attrs_string.keys" in sql
        assert "attrs_number.keys" in sql
        assert "attrs_bool.keys" in sql
        assert "mapKeys(" not in sql

    def test_preserves_hard_query_limits(self, monkeypatch):
        from tracer.services.clickhouse.attribute_reads import (
            ATTRIBUTE_READ_CANDIDATE_LIMIT,
            ATTRIBUTE_READ_QUERY_TIMEOUT_MS,
        )

        sql, params, timeout_ms, settings = self._capture_calls(
            monkeypatch, recent_days=7
        )[0]
        assert "LIMIT %(candidate_limit)s" in sql
        assert params["candidate_limit"] == ATTRIBUTE_READ_CANDIDATE_LIMIT + 1
        # The selector clock is frozen, so the remaining facade budget is
        # exactly its 1500 ms default; the statement timeout must be clamped to
        # it rather than fall back to the (larger) per-statement cap.
        assert timeout_ms == min(ATTRIBUTE_READ_QUERY_TIMEOUT_MS, 1500)
        assert settings["max_threads"] == 1
        assert settings["max_bytes_to_read"] == 36 * 1024 * 1024 * 1024
        assert "max_rows_to_read" not in settings
        assert settings["optimize_use_projections"] == 0
        assert settings["allow_experimental_projection_optimization"] == 0
        assert settings["use_skip_indexes"] == 0
        assert settings["max_block_size"] == 8_192

    def test_does_not_window_or_order_by_created_at(self, monkeypatch):
        sql = self._capture_calls(monkeypatch, recent_days=7)[0][0]
        # created_at defeats pruning; it must not gate the recent window.
        assert "created_at" not in sql

    def test_full_inventory_walks_five_adjacent_bounded_bands(self, monkeypatch):
        calls = self._capture_calls(monkeypatch, recent_days=None)
        assert len(calls) == 5
        windows = [
            (params["segment_start"], params["segment_end"])
            for _, params, _, _ in calls
        ]
        assert all(
            newer[0] == older[1]
            for newer, older in zip(windows, windows[1:], strict=False)
        )
        assert (windows[0][1] - windows[-1][0]).days == 365


@pytest.mark.integration
@pytest.mark.api
class TestGetEvalAttributesListUnknownRowType:
    def test_unknown_row_type_returns_400(self, auth_client, populated_observe_project):
        project = populated_observe_project["project"]
        response = auth_client.get(
            "/tracer/observation-span/get_eval_attributes_list/",
            {
                "filters": json.dumps({"project_id": str(project.id)}),
                "row_type": "made_up",
            },
        )
        assert response.status_code == 400
