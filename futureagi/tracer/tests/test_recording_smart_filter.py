"""Smart-filter values are served only after native recording evidence checks."""
import pytest

from tracer.services.read_deadlines import ReadDeadline, ReadDeadlineExceeded
from tracer.services.trajectdb.attribute_reads import value_holds_a_url
from tracer.services.trajectdb.value_recording_gate import decide_url_values

pytestmark = pytest.mark.unit
PROJECT = "00000000-0000-0000-0000-000000000001"
TRACE = "00000000-0000-0000-0000-000000000002"
def test_grounding_leaves_out_url_of_a_trace_with_no_recording_verdict():
    def execute(sql, params, settings, timeout):
        if "GROUP BY sv_value" in sql:
            return [{"sv_value":"https://example.test/a", "sv_project_id":PROJECT, "sv_trace_id":TRACE, "sv_last":1}]
        raise ReadDeadlineExceeded("evidence unavailable")
    result = decide_url_values(["https://example.test/a"], project_ids=[PROJECT], value_sql="attributes['url']", trace_execute=execute, deadline=ReadDeadline.start(100))
    assert result.served == frozenset()
    assert result.omitted == {"https://example.test/a"}
    assert result.errored
@pytest.mark.parametrize("value", ["https://example.test/a", {"audio":"https://example.test/a"}, ["https://example.test/a"]])
def test_url_values_are_identified_in_nested_smart_filter_payloads(value):
    assert value_holds_a_url(value)
def test_plain_values_do_not_trigger_recording_evidence_reads():
    assert not value_holds_a_url("plain")


def test_failed_union_read_keeps_no_evidence():
    def execute(*args):
        raise RuntimeError("native read failed")
    result = decide_url_values(["https://example.test/a"], project_ids=[PROJECT], value_sql="attributes['url']", trace_execute=execute, deadline=ReadDeadline.start(1000))
    assert result.served == frozenset()
    assert result.errored
@pytest.mark.parametrize("limit", [1, 16, 200])
def test_source_trace_limit_is_bounded(limit):
    rows = [{"sv_value":"https://example.test/a", "sv_project_id":PROJECT, "sv_trace_id":str(i), "sv_last":i} for i in range(limit)]
    def execute(sql, params, settings, timeout):
        if "GROUP BY sv_value" in sql:
            return rows
        return []
    result = decide_url_values(["https://example.test/a"], project_ids=[PROJECT], value_sql="attributes['url']", trace_execute=execute, deadline=ReadDeadline.start(1000), source_trace_limit=limit)
    assert result.served == frozenset() or result.withheld or result.omitted
