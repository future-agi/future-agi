"""Start time column in the run-results CSV export."""

import csv
import io
from datetime import UTC, datetime

from simulate.views.run_results_v3 import _csv_rows


def _export(**overrides):
    row = {
        "id": "call-1",
        "scenario": "Invoice",
        "scenario_details": "Explain the invoice",
        "goal": "Resolve the question",
        "ideal_outcome": "Customer understands the invoice",
        "conversation_branch": "Billing",
        "sub_goal_results": [],
        "persona": "Customer",
        "outcome": "failed",
        "execution_status": "completed",
        "provider": "phone",
        "modality": "voice",
        "duration_seconds": 30,
        "latency_ms": 250,
        "turn_count": 4,
        "tokens": 100,
        "cost_cents": 1,
        "csat": None,
        "ended_reason": "completed",
        "error_message": "",
        "evaluations": [],
        **overrides,
    }
    return list(csv.DictReader(io.StringIO("".join(_csv_rows([row], [])))))


def test_csv_exports_started_at_as_iso_text():
    exported = _export(started_at=datetime(2026, 12, 3, 16, 43, 5, tzinfo=UTC))

    assert exported[0]["started_at"] == "2026-12-03T16:43:05+00:00"


def test_csv_exports_empty_cell_when_call_has_not_started():
    assert _export(started_at=None)[0]["started_at"] == ""


def test_csv_exports_empty_cell_when_started_at_is_absent():
    assert _export()[0]["started_at"] == ""
