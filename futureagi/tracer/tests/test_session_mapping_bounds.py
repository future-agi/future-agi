"""Unit tests for per-request trace and span caps on session eval mappings."""

from __future__ import annotations

from contextlib import contextmanager
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

from model_hub.views.separate_evals import EvalPlayGroundAPIView
from tracer.utils import eval as eval_utils
from tracer.utils.eval import (
    SESSION_MAPPING_MAX_SPANS,
    SESSION_MAPPING_MAX_TRACES,
    SessionMappingLimitExceeded,
    _ordered_trace_spans,
    _session_mapping_limits,
    _session_traces_ch,
    session_mapping_limits,
)


def test_session_mapping_caps_are_positive_reusable_constants() -> None:
    assert SESSION_MAPPING_MAX_TRACES > 0
    assert SESSION_MAPPING_MAX_SPANS > 0


def test_session_traces_ch_enforces_trace_cap_inside_session_mapping_limits() -> None:
    session = SimpleNamespace(id="sess-1", project_id="proj-1")
    at_limit_ids = ["t1", "t2", "t3"]
    over_limit_ids = ["t1", "t2", "t3", "t4"]

    reader = MagicMock()
    reader.session_trace_ids.return_value = at_limit_ids
    reader.per_trace_root_span_start_times.return_value = {
        tid: datetime(2026, 12, 19, 0, i, tzinfo=UTC)
        for i, tid in enumerate(at_limit_ids)
    }

    @contextmanager
    def _fake_reader():
        yield reader

    def _fake_get_trace(tid: str, **_kwargs):
        return SimpleNamespace(id=tid, created_at=datetime(2026, 12, 19, tzinfo=UTC))

    with (
        patch("tracer.services.clickhouse.v2.get_reader", _fake_reader),
        patch("tracer.services.clickhouse.v2.eval_loader.get_trace", _fake_get_trace),
        session_mapping_limits(max_traces=3, max_spans=100),
    ):
        traces = _session_traces_ch(session)
        assert [t.id for t in traces] == at_limit_ids

        reader.session_trace_ids.return_value = over_limit_ids
        reader.per_trace_root_span_start_times.reset_mock()

        with pytest.raises(SessionMappingLimitExceeded) as exc_info:
            _session_traces_ch(session)

    assert exc_info.value.resource == "traces"
    assert exc_info.value.limit == 3
    assert exc_info.value.observed == 4
    assert "3" in str(exc_info.value)
    assert "4" in str(exc_info.value)
    assert "An evaluation task can still run on this session." in str(exc_info.value)
    # Refused before per-trace hydration / root-span start-time lookup.
    reader.per_trace_root_span_start_times.assert_not_called()


def test_default_limits_let_a_long_session_be_tested() -> None:
    ids = [f"t{i}" for i in range(250)]
    start = datetime(2026, 12, 19, tzinfo=UTC)
    reader = MagicMock()
    reader.session_trace_ids.return_value = ids
    reader.per_trace_root_span_start_times.return_value = {}
    spans = [SimpleNamespace(id=f"s{i}", start_time=start) for i in range(2500)]

    @contextmanager
    def _fake_reader():
        yield reader

    with (
        patch("tracer.services.clickhouse.v2.get_reader", _fake_reader),
        patch(
            "tracer.services.clickhouse.v2.eval_loader.get_trace",
            lambda tid, **_kwargs: SimpleNamespace(id=tid, created_at=start),
        ),
        patch(
            "tracer.services.clickhouse.v2.eval_loader._read_source",
            return_value="clickhouse",
        ),
        patch(
            "tracer.services.clickhouse.v2.eval_loader.filter_observation_spans_by_trace",
            return_value=spans,
        ),
        patch.object(eval_utils, "_prime_span_attributes_gate"),
        session_mapping_limits(),
    ):
        session = SimpleNamespace(id="sess-1", project_id="proj-1")
        assert len(_session_traces_ch(session)) == 250
        trace: Any = SimpleNamespace(id="t1", project_id="proj-1")
        assert len(_ordered_trace_spans(trace)) == 2500


def test_session_traces_ch_allows_background_eval_over_cap_without_limits() -> None:
    session = SimpleNamespace(id="sess-bg", project_id="proj-1")
    over_cap_ids = [f"t{i}" for i in range(SESSION_MAPPING_MAX_TRACES + 2)]

    reader = MagicMock()
    reader.session_trace_ids.return_value = over_cap_ids
    reader.per_trace_root_span_start_times.return_value = {
        tid: datetime(2026, 12, 19, tzinfo=UTC) for tid in over_cap_ids
    }

    @contextmanager
    def _fake_reader():
        yield reader

    def _fake_get_trace(tid: str, **_kwargs):
        return SimpleNamespace(id=tid, created_at=datetime(2026, 12, 19, tzinfo=UTC))

    with (
        patch("tracer.services.clickhouse.v2.get_reader", _fake_reader),
        patch("tracer.services.clickhouse.v2.eval_loader.get_trace", _fake_get_trace),
    ):
        traces = _session_traces_ch(session)

    assert len(traces) == SESSION_MAPPING_MAX_TRACES + 2


def test_ordered_trace_spans_enforces_cumulative_span_budget_only_when_bounded() -> (
    None
):
    def _make_spans(prefix: str, count: int) -> list[SimpleNamespace]:
        return [
            SimpleNamespace(
                id=f"{prefix}-{i}",
                start_time=datetime(2026, 12, 19, 0, i, tzinfo=UTC),
            )
            for i in range(count)
        ]

    t1: Any = SimpleNamespace(id="t1", project_id="proj-1")
    t2: Any = SimpleNamespace(id="t2", project_id="proj-1")
    t3: Any = SimpleNamespace(id="t3", project_id="proj-1")

    spans_by_trace = {
        "t1": _make_spans("s1", 2),
        "t2": _make_spans("s2", 2),
        "t3": _make_spans("s3", 1),
    }

    with (
        patch(
            "tracer.services.clickhouse.v2.eval_loader._read_source",
            return_value="clickhouse",
        ),
        patch(
            "tracer.services.clickhouse.v2.eval_loader.filter_observation_spans_by_trace",
            side_effect=lambda tid, **kwargs: spans_by_trace[tid],
        ),
        patch.object(eval_utils, "_prime_span_attributes_gate"),
    ):
        with session_mapping_limits(max_traces=10, max_spans=4):
            # 2 + 2 == 4 spans (at limit): succeeds.
            assert len(_ordered_trace_spans(t1)) == 2
            assert len(_ordered_trace_spans(t2)) == 2

            # +1 == 5 spans (over limit): raises SessionMappingLimitExceeded.
            with pytest.raises(SessionMappingLimitExceeded) as exc_info:
                _ordered_trace_spans(t3)

        assert exc_info.value.resource == "spans"
        assert exc_info.value.limit == 4
        assert exc_info.value.observed == 5
        assert "4" in str(exc_info.value)

        # Outside session_mapping_limits (background task), all 3 traces succeed.
        assert len(_ordered_trace_spans(t1)) == 2
        assert len(_ordered_trace_spans(t2)) == 2
        assert len(_ordered_trace_spans(t3)) == 1


def test_eval_playground_view_returns_400_with_limit_message_on_session_cap() -> None:
    project_id = "00000000-0000-0000-0000-000000000001"
    session_id = "00000000-0000-0000-0000-000000000002"
    org = SimpleNamespace(id="org-1")
    request = SimpleNamespace(
        organization=org,
        user=SimpleNamespace(organization=org),
        validated_data={
            "session_id": session_id,
            "session_context": {},
            "mapping_paths": {"input": "traces.0.input"},
            "template_id": "tpl-1",
        },
    )

    observed_limits: list[tuple[int, int] | None] = []

    def _raise_limit(*_args, **_kwargs):
        observed_limits.append(_session_mapping_limits.get())
        raise SessionMappingLimitExceeded("traces", limit=200, observed=201)

    @contextmanager
    def _noop_withheld(_org):
        yield

    project_qs = MagicMock()
    project_qs.values_list.return_value = [project_id]

    view = EvalPlayGroundAPIView()
    post_fn = getattr(
        EvalPlayGroundAPIView.post, "__wrapped__", EvalPlayGroundAPIView.post
    )

    with (
        patch("tfc.ee_gates.ee_model_gate_for_template", return_value=None),
        patch(
            "model_hub.views.separate_evals._get_accessible_eval_template",
            return_value=SimpleNamespace(id="tpl-1", config={}),
        ),
        patch("tracer.models.project.Project.objects.filter", return_value=project_qs),
        patch(
            "tracer.services.clickhouse.v2.trace_session_dict_reader.resolve_session_fields",
            return_value={
                session_id: {
                    "project_id": project_id,
                    "display_name": "Wide Session",
                    "external_session_id": "ext-wide",
                    "bookmarked": False,
                }
            },
        ),
        patch(
            "model_hub.views.separate_evals.span_recordings_withheld",
            _noop_withheld,
        ),
        patch("tracer.utils.eval._process_session_mapping", side_effect=_raise_limit),
    ):
        response = post_fn(view, request)

    assert observed_limits == [(SESSION_MAPPING_MAX_TRACES, SESSION_MAPPING_MAX_SPANS)]
    assert response.status_code == 400
    assert "200" in str(response.data)
    assert "201" in str(response.data)
