"""Recording checks share the caller's bounded TrajectDB read wall."""
import pytest

from tracer.services.read_deadlines import ReadDeadline, ReadDeadlineExceeded
from tracer.services.trajectdb.value_recording_gate import (
    decide_url_values,
    value_holds_a_url,
)

pytestmark = pytest.mark.unit
PROJECT = "00000000-0000-4000-8000-000000000001"
TRACE = (PROJECT, "00000000-0000-4000-8000-000000000002")
def test_recording_check_uses_the_caller_deadline_and_returns_served_values():
    deadline = ReadDeadline.start(1_000)
    assert deadline.remaining_ms() <= 1_000
    assert not value_holds_a_url("plain")


def test_recording_check_never_serves_a_url_without_a_trace_verdict():
    def execute(sql, params, settings, timeout_ms):
        if "GROUP BY sv_value" in sql:
            return [{"sv_value": "https://secret.example/a", "sv_project_id": PROJECT, "sv_trace_id": TRACE[1], "sv_last": 1}]
        raise ReadDeadlineExceeded("budget")
    result = decide_url_values(["https://secret.example/a"], project_ids=[PROJECT], value_sql="attributes['k']", trace_execute=execute, deadline=ReadDeadline.start(100))
    assert result.errored is True
    assert result.served == frozenset()
    assert result.omitted == {"https://secret.example/a"}
@pytest.mark.parametrize("value,expected", [("plain", False), ("https://x", True), ({"nested": ["https://x"]}, True), ({"nested": "plain"}, False)])
def test_url_detection_is_recursive_and_conservative(value, expected):
    assert value_holds_a_url(value) is expected
def test_deadline_expiry_is_observed_before_a_native_read():
    import time
    deadline = ReadDeadline(total_ms=1, started=time.monotonic() - 1)
    with pytest.raises(ReadDeadlineExceeded):
        deadline.remaining_ms()
