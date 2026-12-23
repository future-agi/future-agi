"""``ch25_doctor --fix`` calls ClickHouse complete only when the counts match."""

from io import StringIO
from unittest.mock import Mock

import pytest
from django.core.management import call_command

from tracer.management.commands import ch25_doctor

COMPLETE = "CH is complete"


def _counts_report(*diffs):
    status = "fail" if diffs else "pass"
    counts = {
        "status": status,
        "buckets_checked": 3,
        "buckets_matched": 3 - len(diffs),
        "buckets_diff": len(diffs),
        "diff_examples": list(diffs),
    }
    return {"overall_status": status, "layers": {"counts": counts}}


def _fix(monkeypatch, report):
    """Run ``--fix`` over one count report; return its output and exit code."""
    rebackfill = Mock()
    monkeypatch.setattr(
        ch25_doctor.Command, "_validate", lambda self, opts, *, deep: report
    )
    monkeypatch.setattr(ch25_doctor.Command, "_rebackfill_bucket", rebackfill)
    out = StringIO()
    code = 0
    try:
        call_command("ch25_doctor", "--fix", "--skip-prereqs", stdout=out)
    except SystemExit as exc:
        code = exc.code
    rebackfill.assert_not_called()
    return out.getvalue(), code


@pytest.mark.unit
def test_matching_counts_are_complete(monkeypatch):
    output, code = _fix(monkeypatch, _counts_report())

    assert COMPLETE in output
    assert code == 0


@pytest.mark.unit
def test_extra_rows_are_not_complete_and_cannot_be_fixed(monkeypatch):
    extra = {
        "project_id": "11111111-1111-1111-1111-111111111111",
        "day": "2026-03-01T00:00:00+00:00",
        "pg": 10,
        "ch": 12,
        "delta": 2,
    }

    output, code = _fix(monkeypatch, _counts_report(extra))

    assert COMPLETE not in output
    assert "counts do not match (buckets_diff=1)" in output
    assert "cannot retire an extra row" in output
    assert "--fix copies missing spans only" in output
    assert code == 2


@pytest.mark.unit
def test_an_unreadable_report_is_not_complete(monkeypatch):
    output, code = _fix(monkeypatch, {"overall_status": "fail", "layers": {}})

    assert COMPLETE not in output
    assert "counts do not match (buckets_diff=?)" in output
    assert code == 2
