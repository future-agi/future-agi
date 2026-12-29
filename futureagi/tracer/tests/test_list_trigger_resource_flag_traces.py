"""The trace lists and the voice list start the trace evidence read from a
resource-mark flag read with the page rows.

In an organization with no simulation run and no call, a span whose only
simulation mark sits in its resource attributes names nothing in its own
attributes or metadata. Each list content read therefore also returns one
boolean column per row (``has_resource_mark``), and the page's evidence read
starts when any row has it set.

The views that serve those lists hand the flag from the content read to the
page gate; the last tests drive each of them far enough to see that.
"""

from types import SimpleNamespace

import pytest
from django.test import override_settings

import tracer.tests.test_bounded_trace_filter_reads as list_views
from tracer.services import simulation_recordings
from tracer.services.clickhouse.query_service import QueryResult
from tracer.services.clickhouse.v2.query_builders.trace_list import (
    TraceListQueryBuilderV2,
)
from tracer.services.clickhouse.v2.query_builders.voice_call_list import (
    VoiceCallListQueryBuilderV2,
)
from tracer.services.clickhouse.v2.span_selectors import merge_content_rows
from tracer.services.simulation_recordings import (
    _KEY_FILTER,
    recording_resource_path_sql,
    resource_mark_statement,
)
from tracer.views import trace as trace_view

PROJECT_ID = "00000000-0000-4000-8000-000000000001"
ROOT_IDENTITY = (
    PROJECT_ID,
    "trace-1",
    "root-1",
    1_785_369_600_123_456,
    "conversation",
    "svc",
    1_785_369_600_000_000,
    2,
)
TRACE_KEY = (PROJECT_ID, "trace-1")


def _select_list(query: str) -> str:
    """The outermost select list of a content query."""
    return query.split("FROM (", 1)[0]


@pytest.mark.unit
@pytest.mark.parametrize(
    "builder_cls,content_ids",
    [
        # The trace list names the traces of the page; the voice list names the
        # root spans of the page, which its builder checks against the identities.
        (TraceListQueryBuilderV2, ["trace-1"]),
        (VoiceCallListQueryBuilderV2, ["root-1"]),
    ],
)
def test_content_read_returns_the_resource_mark_flag_last(builder_cls, content_ids):
    query, _ = builder_cls(project_id=PROJECT_ID).build_content_query(
        content_ids, root_identities=[ROOT_IDENTITY]
    )

    # One flag column, from the shared resource-path test, over every stored
    # version of the root, taken at the end of the select list.
    assert f"max({recording_resource_path_sql()}) AS _root_resource_mark" in query
    assert (
        _select_list(query)
        .rstrip()
        .endswith("_root_resource_mark AS has_resource_mark")
    )
    # The resource attributes themselves are never selected.
    assert "toJSONString(resource_attrs)" not in query
    assert "AS resource_attrs" not in query


@pytest.mark.unit
def test_resource_mark_probe_reads_one_flag_over_the_listed_keys_only():
    statement = resource_mark_statement()

    # One flag per trace, from the shared resource-path test, over every stored
    # version of it.
    assert f"max({recording_resource_path_sql()}) AS ev_resource_mark" in statement
    # The statement ends with the key filter of the other probes: the listed
    # project and trace ids, then the exact pairs, grouped by trace.
    assert statement.endswith(_KEY_FILTER)
    # The resource attributes themselves are never selected.
    assert "toJSONString(resource_attrs)" not in statement
    assert "AS resource_attrs" not in statement


@pytest.mark.unit
def test_merge_content_rows_defaults_the_flag_to_unset():
    rows = [{"project_id": PROJECT_ID, "trace_id": "a"}]
    merge_content_rows(
        rows,
        [{"project_id": PROJECT_ID, "trace_id": "b", "has_resource_mark": 1}],
        id_key=("project_id", "trace_id"),
        keys=("input", "has_resource_mark"),
    )
    assert rows[0]["has_resource_mark"] == 0

    rows = [{"project_id": PROJECT_ID, "trace_id": "b"}]
    merge_content_rows(
        rows,
        [{"project_id": PROJECT_ID, "trace_id": "b", "has_resource_mark": 1}],
        id_key=("project_id", "trace_id"),
        keys=("input", "has_resource_mark"),
    )
    assert rows[0]["has_resource_mark"] == 1


class _FakeGate:
    """Stands in for the page gate; records the evidence it was handed."""

    instances: list = []

    def __init__(self, organization, span_attributes, trace_keys, **kwargs):
        self.evidence = kwargs.get("evidence")
        type(self).instances.append(self)

    def withholds_trace(self, trace_key):
        return False


@pytest.fixture
def gate_env(monkeypatch):
    """An organization with no simulation run and no call, and a recorder for
    the evidence read."""
    from simulate.utils import recording_visibility

    reads: list = []
    _FakeGate.instances = []
    sentinel = object()

    def fake_read(keys, **kwargs):
        reads.append(list(keys))
        return sentinel

    monkeypatch.setattr(simulation_recordings, "read_trace_evidence", fake_read)
    monkeypatch.setattr(
        simulation_recordings, "request_organization", lambda request: object()
    )
    monkeypatch.setattr(simulation_recordings, "request_recording_memo", lambda r: {})
    monkeypatch.setattr(
        recording_visibility,
        "organization_has_calls",
        lambda organization, memo=None: False,
    )
    monkeypatch.setattr(trace_view, "TracePageRecordingGate", _FakeGate)
    return SimpleNamespace(reads=reads, sentinel=sentinel)


def _gate(resource_marks, **kwargs):
    return trace_view._trace_row_gate(
        object(),
        [{"plain": "value"}],
        [{}],
        [TRACE_KEY],
        read_deadline=object(),
        resource_marks=resource_marks,
        **kwargs,
    )


@pytest.mark.unit
def test_set_flag_starts_the_evidence_read_with_no_run_and_no_call(gate_env):
    _gate([1])

    assert gate_env.reads == [[TRACE_KEY]]
    assert _FakeGate.instances[-1].evidence is gate_env.sentinel


@pytest.mark.unit
@pytest.mark.parametrize("flag", [0, None, False, "", "0"])
def test_unset_flag_does_not_start_the_evidence_read(gate_env, flag):
    gate = _gate([flag])

    assert gate_env.reads == []
    assert _FakeGate.instances[-1].evidence is None
    assert gate.withholds_trace(TRACE_KEY) is False


@pytest.mark.unit
def test_no_flags_given_does_not_start_the_evidence_read(gate_env):
    _gate(None)

    assert gate_env.reads == []


@pytest.mark.unit
def test_any_row_with_the_flag_starts_the_read_for_the_page(gate_env):
    trace_view._trace_row_gate(
        object(),
        [{"a": 1}, {"b": 2}],
        [{}, {}],
        [TRACE_KEY, (PROJECT_ID, "trace-2")],
        read_deadline=object(),
        resource_marks=[0, 1],
    )

    assert gate_env.reads == [[TRACE_KEY, (PROJECT_ID, "trace-2")]]


# --- the views hand the flag of a row to the page gate ---


@pytest.fixture
def evidence_refused(gate_env, monkeypatch):
    """``gate_env`` with an evidence read that is recorded and then fails.

    A list view then ends at its recording gate with the page unavailable, so
    these tests need no more of the page than the content read that carries
    the flag. Without the read the view goes on past the gate, and the
    recorded reads stay empty.
    """

    def refuse(keys, **kwargs):
        gate_env.reads.append(list(keys))
        raise simulation_recordings.TraceEvidenceUnavailable("stand-in")

    monkeypatch.setattr(simulation_recordings, "read_trace_evidence", refuse)
    return gate_env


@pytest.mark.unit
@override_settings(CLICKHOUSE_V2={"QUERY_TYPES_V2_ONLY": "TRACE_LIST"})
@pytest.mark.parametrize("surface", ["traces_of_session", "project_version"])
def test_trace_list_view_hands_the_flag_of_a_row_to_the_evidence_read(
    evidence_refused, monkeypatch, surface
):
    """A trace whose only mark is its resource flag, in an organization with no
    call, starts the page's evidence read on both trace list views: the flag is
    merged from the content read onto the page row, and handed to the gate."""
    content = list_views._trace_list_content

    def flagged_content(query, params=None, **kwargs):
        result = content(query, params, **kwargs)
        for row in result.data:
            row["has_resource_mark"] = 1
            # A row strict mode leaves as it is needs no verdict and starts
            # no read: this one holds a URL, so its trace is decided.
            row["output"] = "heard https://recordings.example.test/a.wav"
        return result

    monkeypatch.setattr(list_views, "_trace_list_content", flagged_content)

    response = list_views._trace_list_page(surface)

    assert evidence_refused.reads == [[(PROJECT_ID, "trace-gated")]]
    # The read found no verdict, so no row is served.
    assert response[0] == "error"
    assert response[1][0] == 503


@pytest.mark.unit
def test_voice_list_view_hands_the_flag_of_a_row_to_the_evidence_read(
    evidence_refused,
):
    """A call whose only mark is its resource flag, in an organization with no
    call, starts the page's evidence read on the voice list view: the flag is
    kept from the content read with the call's attributes, and handed to the
    gate."""
    page_rows = list_views._voice_hydration_rows(1)
    by_span_id = {row["span_id"]: row for row in page_rows}

    def hydrate(_query, params, **_kwargs):
        rows = [
            list_views._voice_root_row(
                {
                    "project_id": PROJECT_ID,
                    "trace_id": by_span_id[identity[2]]["trace_id"],
                    "span_id": identity[2],
                    "start_time": by_span_id[identity[2]]["start_time"],
                    "span_attributes": "{}",
                    "attrs_string": {},
                    "attrs_number": {},
                    "attrs_bool": {},
                    "provider": "vapi",
                    "has_resource_mark": 1,
                }
            )
            for identity in params["content_root_identities"]
        ]
        return QueryResult(
            data=rows,
            row_count=len(rows),
            backend_used="clickhouse",
            query_time_ms=1.0,
        )

    response, _analytics, _process_raw_logs = list_views._run_voice_hydration_case(
        page_rows, hydrate
    )

    assert evidence_refused.reads == [[(PROJECT_ID, page_rows[0]["trace_id"])]]
    assert response[0] == "error"
    assert response[1][0] == 503


# --- a failed recording lookup leaves the voice page unavailable ---


@pytest.fixture
def lookup_refused(gate_env, monkeypatch):
    """``gate_env`` with the organization's call lookup failing.

    That lookup is a Postgres read, asked when no span of the page names a
    call or a simulation mark. A database error from it is raised as
    ``RecordingLookupUnavailable`` (``recording_lookups``), so no recording
    verdict is reached.
    """
    from django.db import OperationalError

    from simulate.utils import recording_visibility

    asked: list = []

    def refuse(organization, memo=None):
        asked.append(organization)
        raise OperationalError("stand-in")

    monkeypatch.setattr(recording_visibility, "organization_has_calls", refuse)
    return SimpleNamespace(asked=asked, reads=gate_env.reads)


@pytest.mark.unit
def test_voice_list_view_answers_unavailable_when_a_recording_lookup_fails(
    lookup_refused,
):
    """A call with no link and no resource flag asks whether the organization
    has any call; when that lookup fails, the voice list serves no row and
    answers that the data is temporarily unavailable, as when the evidence
    read fails."""
    page_rows = list_views._voice_hydration_rows(1)
    by_span_id = {row["span_id"]: row for row in page_rows}

    def hydrate(_query, params, **_kwargs):
        rows = [
            list_views._voice_root_row(
                {
                    "project_id": PROJECT_ID,
                    "trace_id": by_span_id[identity[2]]["trace_id"],
                    "span_id": identity[2],
                    "start_time": by_span_id[identity[2]]["start_time"],
                    "span_attributes": "{}",
                    "attrs_string": {},
                    "attrs_number": {},
                    "attrs_bool": {},
                    "provider": "vapi",
                    "has_resource_mark": 0,
                }
            )
            for identity in params["content_root_identities"]
        ]
        return QueryResult(
            data=rows,
            row_count=len(rows),
            backend_used="clickhouse",
            query_time_ms=1.0,
        )

    response, _analytics, _process_raw_logs = list_views._run_voice_hydration_case(
        page_rows, hydrate
    )

    # The lookup was asked, and failed before any evidence read started.
    assert len(lookup_refused.asked) == 1
    assert lookup_refused.reads == []
    assert response[0] == "error"
    assert response[1] == (
        503,
        "Voice call data is temporarily unavailable. Please retry.",
    )
    assert response[2] == {"code": "service_unavailable"}
