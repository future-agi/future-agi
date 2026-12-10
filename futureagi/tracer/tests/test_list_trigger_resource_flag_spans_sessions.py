"""The span list and the session lists start the trace evidence read from a
resource-mark flag read with the page rows.

In an organization with no simulation run and no call, a span whose only
simulation mark sits in its resource attributes names nothing in its own
attributes or metadata. The span content read and the session page hydration
therefore also return one flag per row (``has_resource_mark``), taken from the
resource paths only, and the page's evidence read starts when any row has it
set. The flag is never served.
"""

import inspect
import re
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from tracer.services import simulation_recordings
from tracer.services.clickhouse.query_builders.session_list import (
    SessionListQueryBuilder,
)
from tracer.services.clickhouse.read_budget import ReadDeadline
from tracer.services.clickhouse.v2.query_builders.session_list import (
    SessionListQueryBuilderV2,
)
from tracer.services.clickhouse.v2.query_builders.span_list import (
    SpanListQueryBuilderV2,
)
from tracer.services.simulation_recordings import recording_resource_path_sql
from tracer.views import observation_span as observation_span_view
from tracer.views import trace_session as trace_session_view

PROJECT_ID = "00000000-0000-4000-8000-000000000001"
SESSION_ID = "00000000-0000-4000-8000-0000000000aa"
START = datetime(2026, 8, 1, 12, 30, tzinfo=UTC)


def _session_builder(cls):
    return cls(
        project_id=PROJECT_ID,
        filters=[
            {
                "column_id": "created_at",
                "filter_config": {
                    "col_type": "SYSTEM_METRIC",
                    "filter_type": "datetime",
                    "filter_op": "between",
                    "filter_value": [
                        START.isoformat(),
                        (START + timedelta(days=7)).isoformat(),
                    ],
                },
            }
        ],
        page_number=0,
        page_size=25,
    )


# --- span list content read ---


def _select_list(query: str) -> str:
    """The outermost select list of a content query."""
    return query.split("FROM (", 1)[0]


@pytest.mark.unit
def test_span_content_read_returns_the_resource_mark_flag():
    query, _ = SpanListQueryBuilderV2(
        project_id=PROJECT_ID,
        page_number=0,
        page_size=50,
        filters=[],
        sort_params=[],
        eval_config_ids=[],
        annotation_label_ids=[],
    ).build_content_query(["span-1"])

    select_list = _select_list(query)
    # One flag per span, from the shared resource-path test, computed in the
    # outermost select over the latest-version winner's resource column.
    assert f"{recording_resource_path_sql()} AS has_resource_mark" in select_list
    # The resource attributes themselves are never selected or served: with the
    # flag test taken out, the outermost select list names no resource column.
    # The latest-version subquery below it does alias the column, so the flag
    # can read it, but that alias is not part of what the read returns.
    without_flag = select_list.replace(recording_resource_path_sql(), "")
    assert "resource_attrs" not in without_flag
    assert "toJSONString(resource_attrs)" not in query
    assert "AS resource_attrs" not in select_list


@pytest.mark.unit
def test_span_list_trigger_starts_the_read_on_a_flagged_content_row():
    source = inspect.getsource(observation_span_view)
    trigger = source.split("def _fetch_trace_evidence", 1)[1].split(
        "# Statements sent and rows they returned", 1
    )[0]

    # The flag of any content row is consulted before the per-row link test.
    assert re.search(
        r'row\.get\("has_resource_mark"\) for row in content or \(\)'
        r".*spans_name_a_link",
        trigger,
        re.DOTALL,
    )


# --- session page hydration ---


@pytest.mark.unit
@pytest.mark.parametrize("cls", [SessionListQueryBuilder, SessionListQueryBuilderV2])
def test_session_hydration_carries_the_flag_per_root(cls):
    sql, _ = _session_builder(cls).build_page_hydration_query([SESSION_ID])

    assert "AS root_resource_mark" in sql
    assert "root_resource_mark AS session_resource_mark" in sql
    assert "AS session_resource_mark_list" in sql
    assert ("session_resource_mark_list", "has_resource_mark") in (
        cls.PAGE_ATTRIBUTE_ARRAY_COLUMNS
    )
    # Resource values are never selected: only the path (or token) test.
    assert "toJSONString(resource_attrs)" not in sql
    assert "AS resource_attributes" not in sql


@pytest.mark.unit
def test_session_flag_reads_every_stored_version_of_the_root():
    sql, _ = _session_builder(SessionListQueryBuilderV2).build_page_hydration_query(
        [SESSION_ID]
    )

    assert f"max({recording_resource_path_sql()}) AS root_resource_mark" in sql


@pytest.mark.unit
@pytest.mark.parametrize("cls", [SessionListQueryBuilder, SessionListQueryBuilderV2])
def test_session_flag_expands_onto_the_root_row_and_is_not_served(cls):
    row = {
        "session_id": SESSION_ID,
        **{array: [] for array, _key in cls.PAGE_ATTRIBUTE_ARRAY_COLUMNS},
    }
    row["session_resource_mark_list"] = [1]

    expanded = cls.expand_page_attribute_rows([row])

    assert expanded == [{"session_id": SESSION_ID, "has_resource_mark": 1}]
    # The attribute merge reads named sources only: the flag is not served.
    assert trace_session_view._merge_session_attribute_sources(expanded[0]) == {}
    aggregated = trace_session_view._aggregate_session_attribute_rows(expanded)
    assert "has_resource_mark" not in aggregated.get(SESSION_ID, {})


# --- session trigger ---


class _FakeGate:
    def __init__(self, organization, span_attributes, trace_keys, **kwargs):
        pass

    def withholds_trace(self, trace_key):
        return False

    def withholds(self, attributes):
        return False


@pytest.fixture
def session_env(monkeypatch):
    """An organization with no simulation run and no call, and a recorder for
    the evidence read."""
    from simulate.utils import recording_visibility

    reads: list = []

    def fake_read(scope, **kwargs):
        reads.append(scope)
        return SimpleNamespace(session_traces={}, strict_sessions=set())

    monkeypatch.setattr(trace_session_view, "read_trace_evidence", fake_read)
    monkeypatch.setattr(
        trace_session_view, "request_organization", lambda request: object()
    )
    monkeypatch.setattr(trace_session_view, "request_recording_memo", lambda r: {})
    monkeypatch.setattr(
        trace_session_view, "session_trace_evidence_query", lambda **kwargs: "scope"
    )
    monkeypatch.setattr(trace_session_view, "TracePageRecordingGate", _FakeGate)
    monkeypatch.setattr(
        recording_visibility,
        "organization_has_calls",
        lambda organization, memo=None: False,
    )
    monkeypatch.setattr(simulation_recordings, "evidence_execute", lambda *a: [])
    return SimpleNamespace(reads=reads)


def _withheld(rows):
    return trace_session_view._withheld_page_sessions(
        object(),
        attribute_rows=rows,
        candidates=[(PROJECT_ID, SESSION_ID)],
        project_id=PROJECT_ID,
        project_ids=None,
        filters=[],
        window=None,
        read_deadline=ReadDeadline.start(60_000),
    )


@pytest.mark.unit
def test_session_with_a_flagged_root_starts_the_read_with_no_run_and_no_call(
    session_env,
):
    withheld = _withheld([{"session_id": SESSION_ID, "has_resource_mark": 1}])

    assert session_env.reads == ["scope"]
    # The read found nothing of the session, so it has no verdict.
    assert withheld


@pytest.mark.unit
@pytest.mark.parametrize("flag", [0, None, False])
def test_session_with_an_unset_flag_does_not_start_the_read(session_env, flag):
    withheld = _withheld(
        [{"session_id": SESSION_ID, "has_resource_mark": flag, "attrs_string": {}}]
    )

    assert session_env.reads == []
    assert withheld == set()


@pytest.mark.unit
def test_session_with_no_flag_key_does_not_start_the_read(session_env):
    assert _withheld([{"session_id": SESSION_ID}]) == set()
    assert session_env.reads == []
