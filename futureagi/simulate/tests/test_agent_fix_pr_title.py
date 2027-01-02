"""Unit tests for structured PR titles in agent fix pull requests."""

from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import MagicMock, patch
from uuid import uuid4

import pytest

from simulate.pydantic_schemas.agent_fix import (
    CandidateOutcome,
    CandidateUpdate,
    EngineReport,
)
from simulate.serializers.agent_fix import AgentFixEngineReportSerializer
from simulate.services import agent_fix_engine, agent_fix_github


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
@pytest.mark.parametrize(
    "bad_title", [None, "", "   \n\t  ", "Epoch:", "Epoch (recheck):", 123]
)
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


@pytest.mark.unit
def test_apply_report_keeps_verdict_none_when_unchecked_with_pr_title() -> None:
    cid = uuid4()
    fix_run_id = uuid4()
    locked = SimpleNamespace(
        id=fix_run_id,
        stage="proposing",
        step=None,
        plan=None,
        diagnosis=None,
        heartbeat_at=None,
        report=None,
        engine_notes={},
        save=MagicMock(),
    )
    candidate_qs = MagicMock()
    candidate_qs.exclude.return_value = candidate_qs
    candidate_qs.values.return_value = []

    fake_candidate_model = MagicMock()
    fake_candidate_model.no_workspace_objects.filter.return_value = candidate_qs

    report = EngineReport(
        stage="proposing",
        candidates=[
            CandidateUpdate(
                candidate_id=cid,
                outcome=CandidateOutcome.PENDING,
                verdict=None,
                pr_title="fix refund eligibility guard",
            )
        ],
    )

    with (
        patch.object(
            agent_fix_engine.transaction,
            "atomic",
            return_value=nullcontext(),
        ),
        patch.object(agent_fix_engine, "_locked_running", return_value=locked),
        patch.object(agent_fix_engine, "AgentFixCandidate", fake_candidate_model),
        patch.object(agent_fix_engine, "schedule_epoch_update"),
    ):
        agent_fix_engine.apply_report(SimpleNamespace(id=fix_run_id), report)

    candidate_qs.update.assert_called_once()
    assert candidate_qs.update.call_args.kwargs["verdict"] is None


@pytest.mark.unit
def test_title_strips_leading_epoch_prefix_with_marks() -> None:
    candidate = _candidate(
        verdict={"pr_title": "Epoch (unverified): fix refund eligibility guard"}
    )
    assert (
        agent_fix_github._title(candidate, [("agent.py", 1, 0)], "recheck")
        == "Epoch (recheck): fix refund eligibility guard"
    )
    assert (
        agent_fix_github._title(candidate, [("agent.py", 1, 0)], "")
        == "Epoch: fix refund eligibility guard"
    )


@pytest.mark.unit
@pytest.mark.parametrize(
    "blank_verdict_title", ["   \n\t ", "Epoch:", "Epoch (recheck):  "]
)
def test_title_falls_back_to_report_when_verdict_pr_title_is_blank_or_prefix_only(
    blank_verdict_title,
) -> None:
    candidate = _candidate(
        verdict={"pr_title": blank_verdict_title},
        report={"pr_title": "fix refund eligibility guard"},
    )
    made = agent_fix_github._title(candidate, [("agent.py", 1, 0)], "")
    assert made == "Epoch: fix refund eligibility guard"


@pytest.mark.unit
def test_engine_report_serializer_preserves_and_validates_pr_title() -> None:
    cid = uuid4()
    serializer = AgentFixEngineReportSerializer(
        data={
            "stage": "done",
            "ending": "ready",
            "summary": "Refund eligibility guard fixed",
            "pr_title": "fix refund eligibility guard",
            "candidates": [
                {
                    "candidate_id": str(cid),
                    "outcome": "winner",
                    "pr_title": "fix refund guard in refund_policy.py",
                    "verdict": {
                        "accepted": True,
                        "reason": "target: 1 of 1 passed",
                        "must_pass_regressions": [],
                    },
                }
            ],
        }
    )
    assert serializer.is_valid(), serializer.errors
    assert serializer.validated_data["pr_title"] == "fix refund eligibility guard"
    assert (
        serializer.validated_data["candidates"][0]["pr_title"]
        == "fix refund guard in refund_policy.py"
    )
    report = EngineReport.model_validate(serializer.validated_data)
    assert report.pr_title == "fix refund eligibility guard"
    assert report.candidates[0].pr_title == "fix refund guard in refund_policy.py"

    omitted = AgentFixEngineReportSerializer(
        data={
            "stage": "done",
            "candidates": [{"candidate_id": str(cid), "outcome": "pending"}],
        }
    )
    assert omitted.is_valid(), omitted.errors
    assert omitted.validated_data["pr_title"] is None
    assert omitted.validated_data["candidates"][0]["pr_title"] is None

    too_long_report = AgentFixEngineReportSerializer(
        data={"stage": "done", "pr_title": "x" * 201}
    )
    assert not too_long_report.is_valid()
    assert "pr_title" in too_long_report.errors

    too_long_candidate = AgentFixEngineReportSerializer(
        data={
            "stage": "done",
            "candidates": [
                {
                    "candidate_id": str(cid),
                    "outcome": "pending",
                    "pr_title": "x" * 201,
                }
            ],
        }
    )
    assert not too_long_candidate.is_valid()
    assert "candidates" in too_long_candidate.errors
