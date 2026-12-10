"""The CSV sub-goal cell reads like the results page: worker and verdict."""

import csv
import io

from simulate.services.run_results_v3 import sub_goal_entries
from simulate.views.run_results_v3 import _csv_rows


def _sub_goals_cell(entries):
    row = {
        "id": "call-1",
        "scenario": "Refunds",
        "scenario_details": "",
        "goal": "",
        "ideal_outcome": "",
        "conversation_branch": "",
        "sub_goal_results": entries,
        "persona": "Customer",
        "outcome": "passed",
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
    }
    rows = csv.DictReader(io.StringIO("".join(_csv_rows([row], []))))
    return next(rows)["sub_goals"]


def test_csv_names_the_worker_and_labels_not_applicable():
    entries = sub_goal_entries(
        [
            {"name": "Refund issued", "verdict": "pass"},
            {
                "name": "Refund issued",
                "verdict": "fail",
                "subject": "worker:billing",
            },
            {"name": "Escalate", "verdict": "not_applicable"},
            {"name": "Greet", "verdict": "unmeasured"},
            {"name": "Confirm", "verdict": "inconclusive"},
        ],
        {"billing": "Billing"},
    )

    assert _sub_goals_cell(entries) == (
        "Refund issued (Passed), Refund issued (Billing) (Failed), "
        "Escalate (Not applicable), Greet (Not measured), "
        "Confirm (Inconclusive)"
    )
