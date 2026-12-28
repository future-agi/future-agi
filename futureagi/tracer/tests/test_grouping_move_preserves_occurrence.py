"""Moving or merging grouping members preserves captured occurrence times."""

from datetime import UTC, datetime
from types import SimpleNamespace

from tracer.services.grouping.publish import _occurrence_for_move


def test_occurrence_for_move_keeps_captured_time():
    captured = datetime(2026, 12, 20, 9, 0, tzinfo=UTC)
    fallback = datetime(2026, 12, 22, 12, 0, tzinfo=UTC)
    finding = SimpleNamespace(
        report=SimpleNamespace(job=SimpleNamespace(root_end_time=fallback))
    )
    occ_at, occ_src = _occurrence_for_move(finding, (captured, "trace_end"))
    assert occ_at == captured
    assert occ_src == "trace_end"


def test_occurrence_for_move_falls_back_to_job_root_end_time():
    fallback = datetime(2026, 12, 22, 12, 0, tzinfo=UTC)
    finding = SimpleNamespace(
        report=SimpleNamespace(job=SimpleNamespace(root_end_time=fallback))
    )
    occ_at, occ_src = _occurrence_for_move(finding, None)
    assert occ_at == fallback
    assert occ_src == "omega_root_end"


def test_occurrence_for_move_handles_missing_job_and_preserved():
    finding = SimpleNamespace(report=SimpleNamespace(job=None))
    assert _occurrence_for_move(finding, None) == (None, "")
