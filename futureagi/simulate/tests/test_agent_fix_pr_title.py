"""Unit tests for structured PR titles in agent fix pull requests."""

from types import SimpleNamespace
from uuid import uuid4

import pytest

from simulate.pydantic_schemas.agent_fix import (
    CandidateOutcome,
    CandidateUpdate,
    EngineReport,
)
from simulate.services import agent_fix_github


def _candidate(*, verdict=None, report=None, causes=None):
    return SimpleNamespace(
        verdict=verdict,
        fix_run=SimpleNamespace(
            diagnosis={"causes": causes or ["Cause 1."]},
            report=report,
        ),
    )


@pytest.mark.unit
def test_title_uses_structured_pr_title_from_candidate_verdict() -> None:
    candidate = _candidate(verdict={"pr_title": "fix refund eligibility guard"})
    made = agent_fix_github._title(candidate, [("agent.py", 4, 1)], "")
    assert made == "Epoch: fix refund eligibility guard"
    assert len(made) <= agent_fix_github._TITLE_CHARS


@pytest.mark.unit
def test_title_falls_back_to_report_pr_title_and_strips_duplicate_prefix() -> None:
    candidate = _candidate(
        verdict={},
        report={"pr_title": "Epoch:   handle empty tool response\n cleanly"},
    )
    made = agent_fix_github._title(candidate, [("agent.py", 2, 0)], "recheck")
    assert made == "Epoch (recheck): handle empty tool response cleanly"
    assert len(made) <= agent_fix_github._TITLE_CHARS


@pytest.mark.unit
def test_title_trims_overlong_pr_title_within_char_budget() -> None:
    long_title = (
        "fix multi-step order lookup and refund eligibility validation "
        "across international currencies and edge cases"
    )
    candidate = _candidate(verdict={"pr_title": long_title})
    made = agent_fix_github._title(candidate, [("agent.py", 10, 2)], "")
    assert made.startswith("Epoch: ")
    assert made.endswith("…")
    assert len(made) <= agent_fix_github._TITLE_CHARS


@pytest.mark.unit
@pytest.mark.parametrize("bad_title", [None, "", "   \n\t  ", "Epoch:", 123])
def test_title_falls_back_to_count_wording_when_pr_title_absent_or_blank(
    bad_title,
) -> None:
    candidate = _candidate(verdict={"pr_title": bad_title}, causes=["Cause 1."])
    made = agent_fix_github._title(candidate, [("agent.py", 1, 0)], "")
    assert made == "Epoch: fix 1 diagnosed cause in agent.py"


@pytest.mark.unit
def test_engine_report_and_candidate_update_accept_optional_pr_title() -> None:
    cid = uuid4()
    update = CandidateUpdate(
        candidate_id=cid,
        outcome=CandidateOutcome.WINNER,
        pr_title="fix retry guard",
    )
    report = EngineReport(
        stage="done",
        candidates=[update],
        pr_title="fix retry guard",
    )
    assert update.pr_title == "fix retry guard"
    assert report.pr_title == "fix retry guard"
