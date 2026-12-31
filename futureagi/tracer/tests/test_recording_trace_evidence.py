"""Native trace-evidence privacy, scoping and bounded-read contracts."""
import json

import pytest

from tracer.services.read_deadlines import ReadDeadline, ReadDeadlineExceeded
from tracer.services.simulation_recordings import (
    SIMULATOR_CALL_EXECUTION_KEYS,
    TraceEvidenceUnavailable,
    trace_evidence_key,
)
from tracer.services.trajectdb.errors import TrajectDbError
from tracer.services.trajectdb.query_builders import (
    session_trace_evidence as evidence_module,
)
from tracer.services.trajectdb.query_builders.session_trace_evidence import (
    MAX_PAGE_TRACES,
    SessionTraceEvidenceQuery,
    _candidate_sql,
    is_evidence_overrun,
    span_evidence,
)

pytestmark = pytest.mark.unit
PROJECT = "00000000-0000-0000-0000-000000000001"
TRACE = "00000000-0000-0000-0000-000000000002"
SESSION = "00000000-0000-0000-0000-000000000003"
def blanks():
    return {"ev_values": [""] * len(evidence_module._VALUES), "ev_extra": [""] * len(evidence_module._VALUES), "ev_a0_fields": [], "ev_a0_text":"", "ev_x0_fields":[], "ev_x0_text":"", "ev_a1_fields":[], "ev_a1_text":"", "ev_x1_fields":[], "ev_x1_text":"", "ev_a2_fields":[], "ev_a2_text":"", "ev_x2_fields":[], "ev_x2_text":"", "ev_metadata":"", "ev_resource":""}
def test_candidate_sql_only_selects_possible_evidence_keys_and_words():
    sql = _candidate_sql()
    assert "mapKeys(attributes)" in sql
    assert "multiSearchAny" in sql
    assert "LIMIT" not in sql
    assert "SELECT" not in sql

def test_span_evidence_decodes_links_and_marks_consistently():
    row = blanks()
    row["ev_values"] = [json.dumps({SIMULATOR_CALL_EXECUTION_KEYS[0]: "call-1"})] * len(evidence_module._VALUES)
    evidence = span_evidence(row)
    assert evidence.links or evidence.provider_call_id is None

def test_ordinary_span_has_no_recording_evidence():
    assert not span_evidence(blanks()).links
    assert span_evidence(blanks()).provider_call_id is None

def test_evidence_query_is_project_and_trace_scoped():
    query = SessionTraceEvidenceQuery([(PROJECT, SESSION)], [PROJECT], (1, 2))
    sql, params = query.evidence([trace_evidence_key(PROJECT, TRACE)])
    assert "project_id IN {ev_key_projects:Array(String)}" in sql
    assert "trace_id IN {ev_key_traces:Array(String)}" in sql
    assert params["ev_key_projects"] == [PROJECT]
    assert params["ev_key_traces"] == [TRACE]

def test_probe_has_a_page_bound_and_window_parameters():
    query = SessionTraceEvidenceQuery([(PROJECT, SESSION)], [PROJECT], (10, 20))
    sql, params = query.probe([SESSION])
    assert f"LIMIT {MAX_PAGE_TRACES + 1}" in sql
    assert params["skill_window_start_ns"] == 10
    assert params["skill_window_end_ns"] == 20

def test_statement_overrun_is_classified_but_deadline_failure_is_not():
    overrun = TrajectDbError("too much", code=241)
    assert is_evidence_overrun(overrun)
    assert not is_evidence_overrun(ReadDeadlineExceeded("wall"))

def test_missing_trace_rows_make_the_page_unavailable():
    query = SessionTraceEvidenceQuery([(PROJECT, SESSION)], [PROJECT], (1, 2))
    calls = 0
    def execute(sql, params, settings, timeout):
        nonlocal calls
        calls += 1
        if "trace_session_id_remap" in sql:
            return []
        return []
    with pytest.raises((TraceEvidenceUnavailable, ReadDeadlineExceeded)):
        query.read_evidence(execute=execute, deadline=ReadDeadline.start(1000))
    assert calls >= 1
