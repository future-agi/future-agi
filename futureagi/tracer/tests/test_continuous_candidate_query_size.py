"""Regression coverage for continuous candidate SQL exceeding the parser cap."""

from __future__ import annotations

import uuid
from types import SimpleNamespace

import pytest

from tracer.selectors.eval_tasks import continuous_candidates as candidates
from tracer.services.trajectdb.errors import TrajectDbQueryError

pytestmark = pytest.mark.unit


def _too_large():
    return TrajectDbQueryError(
        "Code: 456. DB::Exception: SQL query exceeds 16777216 byte limit",
        status=400,
        code=456,
    )


def _identities(count: int):
    return tuple(
        (str(uuid.UUID(int=index + 1)), f"{index:016x}", 1_789_110_000_000_000 + index)
        for index in range(count)
    )


def _budget():
    return candidates._ReadBudget(candidates.time.monotonic() + 30)


class _SizeLimitedAnalytics:
    """Encode SQL with the production driver and enforce a parser byte limit."""


    def execute_ch_query(self, query, params, *, timeout_ms, settings):
        sql = self.client.substitute_params(
            query, params, self.client.connection.context
        )
        self.calls.append((len(sql.encode("utf-8")), params))
        assert timeout_ms > 0
        assert "max_query_size" not in settings
        if self.calls[-1][0] > self.max_query_bytes:
            raise _too_large()
        self.accepted.extend(params["changed_span_identities"])
        return SimpleNamespace(
            data=[
                {"trace_id": trace_id, "id": span_id, "session_id": candidates.NIL_UUID}
                for trace_id, span_id, _ in params["changed_span_identities"]
            ]
        )


def _expand(analytics, identities, budget=None):
    return candidates._expand_changed_span_identities(
        analytics,
        project_id="00000000-0000-0000-0000-000000000001",
        identities=identities,
        budget=budget or _budget(),
    )


@pytest.mark.parametrize("code", [62, 456])
def test_unrelated_refusal_is_not_split(monkeypatch, code):
    analytics = _SizeLimitedAnalytics()

    def refuse(*args, **kwargs):
        raise TrajectDbQueryError("unknown query parameter", status=400, code=code)

    monkeypatch.setattr(analytics, "execute_ch_query", refuse)
    with pytest.raises(TrajectDbQueryError, match=f"code={code}"):
        _expand(analytics, _identities(2))


_STAGES = ("relations", "sessions", "voice_roots", "end_users", "sampling")


class _StageAnalytics(_SizeLimitedAnalytics):
    def execute_ch_query(self, query, params, *, timeout_ms, settings):
        sql = self.client.substitute_params(
            query, params, self.client.connection.context
        )
        self.calls.append((len(sql.encode("utf-8")), params))
        assert timeout_ms > 0
        assert "max_query_size" not in settings
        if self.calls[-1][0] > self.max_query_bytes:
            raise _too_large()
        if "relation_session_ids" in params:
            ids = params["relation_session_ids"]
            rows = self._relations(ids)
        elif "candidate_end_user_ids" in params:
            ids = params["candidate_end_user_ids"]
            rows = self._relations(ids)
        elif "candidate_trace_ids" in params:
            ids = params["candidate_trace_ids"]
            rows = [{"id": value} for value in ids]
        else:
            prefix, key = (
                ("sample_id_", "row_id")
                if "sampling_salt" in params
                else ("session_id_", "session_id")
            )
            ids = tuple(
                value for name, value in params.items() if name.startswith(prefix)
            )
            rows = [{key: value} for value in ids]
        self.accepted.extend(ids)
        return SimpleNamespace(data=rows)

    @staticmethod
    def _relations(ids):
        return [
            {"trace_id": value, "id": value, "session_id": candidates.NIL_UUID}
            for value in ids
        ]


def _run_stage(stage, analytics, ids, budget=None):
    kwargs = {"budget": budget or _budget()}
    project = "00000000-0000-0000-0000-000000000001"
    if stage == "relations":
        return candidates._expand_relation_ref_page(
            analytics,
            project_id=project,
            refs=[("", "", value) for value in ids],
            **kwargs,
        )
    if stage == "sessions":
        return candidates._resolve_session_ids(analytics, ids, **kwargs)
    if stage == "voice_roots":
        return candidates._read_root_ids_for_traces(
            analytics, project_id=project, trace_ids=ids, **kwargs
        )
    if stage == "end_users":
        return candidates._expand_end_user_ids(
            analytics, project_id=project, end_user_ids=ids, **kwargs
        )
    return candidates._sample_ids(
        analytics, ids, salt="task-id", sampling_rate=50, **kwargs
    )


def _stage_expected(stage, ids):
    if stage in {"relations", "end_users"}:
        return {(value, value, candidates.NIL_UUID) for value in ids}
    return set(ids)


def test_end_user_filter_detection_ignores_unrelated_columns():
    filters = [
        {
            "column_id": "model",
            "filter_config": {"col_type": "SYSTEM_METRIC"},
        }
    ]
    assert candidates._has_end_user_filter(filters) is False
