"""Unit tests for server-side held-back check-run gating and winner confirmation."""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from simulate.models import HostedHarnessJob
from simulate.pydantic_schemas.agent_fix import (
    CandidateOutcome,
    CandidateUpdate,
    CandidateVerdict,
    CheckRecord,
    CheckRunRequest,
    CheckRunStatus,
    Ending,
    EngineReport,
    FixRequest,
    Surface,
)
from simulate.services import agent_fix_engine as engine
from simulate.services.hosted_harness import HostedHarnessError


def _fix_run_stub(
    *,
    held_back: list[str] | None = None,
    protected: list[str] | None = None,
    base_version_id: uuid.UUID | None = None,
) -> SimpleNamespace:
    req = FixRequest(
        target_scenario_keys=["s-target", *(held_back or [])],
        held_back_scenario_keys=list(held_back or []),
        protected_scenario_keys=list(protected or []),
        failing_sub_goals=["resolved"],
        surfaces=[Surface.PROMPT],
        budget_usd=5.0,
        max_minutes=30,
    )
    return SimpleNamespace(
        id=uuid.uuid4(),
        base_agent_version_id=base_version_id or uuid.uuid4(),
        request=req.model_dump(mode="json"),
    )


def _status_for(records: list[CheckRecord]) -> CheckRunStatus:
    return CheckRunStatus(
        run_id=str(uuid.uuid4()),
        state=HostedHarnessJob.State.COMPLETED,
        finished=True,
        total=len(records),
        records=records,
    )


def _record(
    key: str, *, passed: bool, trial: int = 1, status: str = "ok"
) -> CheckRecord:
    return CheckRecord(
        scenario_key=key,
        trial=trial,
        status=status,
        error="" if status == "ok" else "sandbox_timeout",
        sub_goals={"resolved": passed} if status == "ok" else {},
        reasons={},
        transcript="",
    )


@pytest.mark.unit
class TestHeldBackCheckRunGate:
    def test_refuses_held_back_keys_on_search_label_for_candidate(self) -> None:
        base_id = uuid.uuid4()
        cand_version_id = uuid.uuid4()
        fix_run = _fix_run_stub(held_back=["held-1"], base_version_id=base_id)
        request = CheckRunRequest(
            label="c1-screen-r1",
            agent_version_id=cand_version_id,
            scenario_keys=["s-target", "held-1"],
            trials=1,
        )

        with pytest.raises(HostedHarnessError) as exc_info:
            engine._enforce_held_back_check_run_gate(fix_run, request)

        assert exc_info.value.code == "fix_held_back_search_refused"
        assert exc_info.value.status_code == 422

    @pytest.mark.parametrize(
        "label",
        [
            "c1-held-back-r1",
            "c2-held-back-r1-again",
            "c1-finalist-r1",
            "c1-finalist-r1x2",
            "c1-confirm-r1",
            "verify-r1",
        ],
    )
    def test_allows_held_back_keys_under_held_back_screen_finalist_or_verify_label(
        self, label: str
    ) -> None:
        fix_run = _fix_run_stub(held_back=["held-1"])
        request = CheckRunRequest(
            label=label,
            agent_version_id=uuid.uuid4(),
            scenario_keys=["s-target", "held-1"],
            trials=1,
        )

        engine._enforce_held_back_check_run_gate(fix_run, request)

    def test_allows_held_back_keys_on_base_version_baseline(self) -> None:
        base_id = uuid.uuid4()
        fix_run = _fix_run_stub(held_back=["held-1"], base_version_id=base_id)
        request = CheckRunRequest(
            label="baseline-r1",
            agent_version_id=base_id,
            scenario_keys=["s-target", "held-1"],
            trials=1,
        )

        engine._enforce_held_back_check_run_gate(fix_run, request)


@pytest.mark.unit
class TestWinnerVerdictConfirmation:
    def test_refuses_winner_without_completed_finalist_check_run(self) -> None:
        fix_run = _fix_run_stub(held_back=["held-1"])
        winner_id = uuid.uuid4()
        winner = SimpleNamespace(
            id=winner_id, agent_version_id=uuid.uuid4(), verdict=None
        )
        report = EngineReport(
            stage="done",
            ending=Ending.READY,
            winner_candidate_id=winner_id,
            candidates=[
                CandidateUpdate(
                    candidate_id=winner_id,
                    outcome=CandidateOutcome.WINNER,
                    verdict=CandidateVerdict(
                        accepted=True,
                        reason="passed",
                        held_back_pass_rate=(0.0, 1.0),
                    ),
                )
            ],
        )

        with (
            patch.object(engine.AgentFixCandidate, "no_workspace_objects") as qs,
            patch.object(engine, "graded_check_runs", return_value=([], [])),
            pytest.raises(HostedHarnessError) as exc_info,
        ):
            qs.filter.return_value.first.return_value = winner
            engine._confirm_winner_verdict(fix_run, winner_id, report)

        assert exc_info.value.code == "fix_winner_unconfirmed"
        assert exc_info.value.status_code == 422

    def test_accepts_winner_when_trial_level_and_per_scenario_rates_differ(
        self,
    ) -> None:
        # 4 held-back cases x 3 trials: 7/12 trials pass (0.583) while only 2/4 cases
        # pass a strict majority of trials (0.50). The platform coverage check must not
        # reject this winner for metric divergence.
        held_keys = ["held-1", "held-2", "held-3", "held-4"]
        fix_run = _fix_run_stub(held_back=held_keys)
        winner_id = uuid.uuid4()
        winner = SimpleNamespace(
            id=winner_id, agent_version_id=uuid.uuid4(), verdict=None
        )
        final_run = SimpleNamespace(
            id=uuid.uuid4(), state=HostedHarnessJob.State.COMPLETED
        )
        report = EngineReport(
            stage="done",
            ending=Ending.READY,
            winner_candidate_id=winner_id,
            candidates=[
                CandidateUpdate(
                    candidate_id=winner_id,
                    outcome=CandidateOutcome.WINNER,
                    verdict=CandidateVerdict(
                        accepted=True,
                        reason="passed",
                        held_back_pass_rate=(0.0, 7 / 12),
                    ),
                )
            ],
        )
        outcomes = {
            "held-1": (True, True, True),
            "held-2": (True, True, False),
            "held-3": (True, False, False),
            "held-4": (True, False, False),
        }
        actual = _status_for(
            [
                _record(key, passed=passed, trial=trial)
                for key, trials in outcomes.items()
                for trial, passed in enumerate(trials, start=1)
            ]
        )

        with (
            patch.object(engine.AgentFixCandidate, "no_workspace_objects") as qs,
            patch.object(engine, "graded_check_runs", return_value=([], [final_run])),
            patch.object(engine, "check_run_status", return_value=actual),
        ):
            qs.filter.return_value.first.return_value = winner
            engine._confirm_winner_verdict(fix_run, winner_id, report)

    def test_accepts_winner_when_infra_errors_leave_valid_share_at_floor(self) -> None:
        held_keys = ["held-1", "held-2", "held-3", "held-4"]
        fix_run = _fix_run_stub(held_back=held_keys)
        winner_id = uuid.uuid4()
        winner = SimpleNamespace(
            id=winner_id, agent_version_id=uuid.uuid4(), verdict=None
        )
        final_run = SimpleNamespace(
            id=uuid.uuid4(), state=HostedHarnessJob.State.COMPLETED
        )
        report = EngineReport(
            stage="done",
            ending=Ending.READY,
            winner_candidate_id=winner_id,
        )
        # 3 of 4 held-back cases judged (75% == MIN_VALID_SHARE); 1 errored out.
        actual = _status_for(
            [
                _record("held-1", passed=True),
                _record("held-2", passed=True),
                _record("held-3", passed=True),
                _record("held-4", passed=False, status="error"),
            ]
        )

        with (
            patch.object(engine.AgentFixCandidate, "no_workspace_objects") as qs,
            patch.object(engine, "graded_check_runs", return_value=([], [final_run])),
            patch.object(engine, "check_run_status", return_value=actual),
        ):
            qs.filter.return_value.first.return_value = winner
            engine._confirm_winner_verdict(fix_run, winner_id, report)

    def test_refuses_winner_when_infra_errors_drop_valid_share_below_floor(
        self,
    ) -> None:
        held_keys = ["held-1", "held-2", "held-3", "held-4"]
        fix_run = _fix_run_stub(held_back=held_keys)
        winner_id = uuid.uuid4()
        winner = SimpleNamespace(
            id=winner_id, agent_version_id=uuid.uuid4(), verdict=None
        )
        final_run = SimpleNamespace(
            id=uuid.uuid4(), state=HostedHarnessJob.State.COMPLETED
        )
        report = EngineReport(
            stage="done",
            ending=Ending.READY,
            winner_candidate_id=winner_id,
        )
        # Only 2 of 4 held-back cases judged (50% < MIN_VALID_SHARE).
        actual = _status_for(
            [
                _record("held-1", passed=True),
                _record("held-2", passed=True),
                _record("held-3", passed=False, status="error"),
                _record("held-4", passed=False, status="error"),
            ]
        )

        with (
            patch.object(engine.AgentFixCandidate, "no_workspace_objects") as qs,
            patch.object(engine, "graded_check_runs", return_value=([], [final_run])),
            patch.object(engine, "check_run_status", return_value=actual),
            pytest.raises(HostedHarnessError) as exc_info,
        ):
            qs.filter.return_value.first.return_value = winner
            engine._confirm_winner_verdict(fix_run, winner_id, report)

        assert exc_info.value.code == "fix_winner_unconfirmed"
        assert exc_info.value.status_code == 422

    def test_skips_winner_confirmation_on_non_ready_progress_report(self) -> None:
        fix_run = _fix_run_stub(held_back=["held-1"])
        winner_id = uuid.uuid4()
        report = EngineReport(
            stage="Select",
            ending=None,
            winner_candidate_id=winner_id,
        )

        with patch.object(engine, "graded_check_runs") as graded:
            engine._confirm_winner_verdict(fix_run, winner_id, report)

        graded.assert_not_called()

    def test_accepts_winner_when_platform_check_runs_confirm_verdict(self) -> None:
        fix_run = _fix_run_stub(held_back=["held-1"], protected=["prot-1"])
        winner_id = uuid.uuid4()
        winner = SimpleNamespace(
            id=winner_id, agent_version_id=uuid.uuid4(), verdict=None
        )
        base_run = SimpleNamespace(
            id=uuid.uuid4(), state=HostedHarnessJob.State.COMPLETED
        )
        final_run = SimpleNamespace(
            id=uuid.uuid4(), state=HostedHarnessJob.State.COMPLETED
        )
        report = EngineReport(
            stage="done",
            ending=Ending.READY,
            winner_candidate_id=winner_id,
            candidates=[
                CandidateUpdate(
                    candidate_id=winner_id,
                    outcome=CandidateOutcome.WINNER,
                    verdict=CandidateVerdict(
                        accepted=True,
                        reason="passed",
                        held_back_pass_rate=(0.0, 1.0),
                        must_pass_regressions=[],
                    ),
                )
            ],
        )

        def fake_status(run, *, reader):
            if run is base_run:
                return _status_for(
                    [
                        _record("held-1", passed=False),
                        _record("prot-1", passed=True),
                    ]
                )
            return _status_for(
                [
                    _record("held-1", passed=True),
                    _record("prot-1", passed=True),
                ]
            )

        with (
            patch.object(engine.AgentFixCandidate, "no_workspace_objects") as qs,
            patch.object(
                engine, "graded_check_runs", return_value=([base_run], [final_run])
            ),
            patch.object(engine, "check_run_status", side_effect=fake_status),
        ):
            qs.filter.return_value.first.return_value = winner
            engine._confirm_winner_verdict(fix_run, winner_id, report)

    def test_start_check_run_invokes_held_back_gate_before_dispatch(self) -> None:
        base_id = uuid.uuid4()
        cand_version_id = uuid.uuid4()
        fix_run = _fix_run_stub(held_back=["held-1"], base_version_id=base_id)
        fix_run.candidates = MagicMock()
        fix_run.candidates.values_list.return_value = [cand_version_id]
        request = CheckRunRequest(
            label="c1-screen-r1",
            agent_version_id=cand_version_id,
            scenario_keys=["held-1"],
            trials=1,
        )

        with pytest.raises(HostedHarnessError) as exc_info:
            engine.start_check_run(fix_run, request)

        assert exc_info.value.code == "fix_held_back_search_refused"
