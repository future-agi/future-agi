"""Sandbox-free change verification (Verify a change): code and hosted agents,
deterministic held-back splits, Temporal workflow, chain collapsing, and X6 costs."""

from __future__ import annotations

import asyncio
import uuid
from decimal import Decimal
from unittest.mock import MagicMock, patch

import pytest
from django.utils import timezone
from temporalio import activity
from temporalio.testing import WorkflowEnvironment
from temporalio.worker import UnsandboxedWorkflowRunner, Worker

from simulate.models import (
    AgentFixCandidate,
    AgentFixRun,
    AgentVersion,
    HarnessAgentVersionRuntime,
    HostedHarnessJob,
)
from simulate.pydantic_schemas.agent_fix import (
    OUTSIDE_ATTEMPTS_MAX,
    CandidateOutcome,
    FixStep,
)
from simulate.selectors.agent_fix import fix_runs_for_read
from simulate.selectors.agent_fix_outside import used_attempts
from simulate.selectors.agent_fix_verify import (
    collapse_verify_chains,
    is_verify_change,
    is_verify_mode,
    verify_chain,
)
from simulate.serializers.agent_fix import AgentFixRunSerializer
from simulate.services.agent_fix_github import open_pull_request
from simulate.services.agent_fix_runs import close_fix_run, request_stop
from simulate.services.agent_fix_verify import (
    VERIFY_CHECK_LABEL,
    VERIFY_TRIALS,
    _estimated_verify_budget_usd,
    advance_verify_change,
    prepare_recheck_candidate,
    start_verify_change,
)
from simulate.services.hosted_harness import HostedHarnessError
from simulate.temporal.constants import QUEUE_RUNNER
from simulate.temporal.types.agent_fix import (
    AgentFixCloseInput,
    AgentFixVerifyInput,
    AgentFixVerifyLook,
)
from simulate.temporal.workflows.agent_fix_verify_workflow import AgentFixVerifyWorkflow
from simulate.tests.test_agent_fix_api import BASE
from simulate.tests.test_agent_fix_api import browser_client as browser_client
from simulate.tests.test_agent_fix_api import entitled as entitled
from simulate.tests.test_agent_fix_services import (
    KEYS,
    _executions,
    _fix_run,
    _locked_version,
    _receipt,
    _receipts,
    _run,
)
from simulate.tests.test_agent_fix_services import (
    any_suite_may_launch as any_suite_may_launch,
)
from simulate.tests.test_agent_fix_services import (  # noqa: F401 - fixtures
    environment as environment,
)
from simulate.tests.test_agent_fix_services import source_run as source_run
from simulate.tests.test_agent_fix_services import temporal as temporal
from simulate.tests.test_agent_fix_services import versioning_on as versioning_on
from simulate.tests.test_harness_amend_archive import NAMES, _key
from simulate.tests.test_harness_versioning_backfill import (  # noqa: F401 - fixture
    _agent_version,
)
from simulate.tests.test_harness_versioning_backfill import (
    storage as storage,
)
from simulate.tests.test_harness_versioning_picks import _ready
from simulate.tests.test_harness_versioning_runs import _versioned

pytestmark = [pytest.mark.django_db, pytest.mark.usefixtures("dollar_credit_client")]


@pytest.fixture(autouse=True)
def verify_boundaries(settings):
    """Stub verify workflow dispatch, gateway workflow dispatch, and usage checks."""
    settings.HARNESS_BUNDLE_CERTIFY_ENABLED = False
    service = "simulate.services.agent_fix_verify"
    with (
        patch(f"{service}.start_agent_fix_verify_workflow") as start_wf,
        patch(f"{service}.start_hosted_harness_gateway_workflow") as start_gw,
        patch(f"{service}.require_harness_call_usage") as usage,
    ):
        yield MagicMock(start_wf=start_wf, start_gw=start_gw, usage=usage)


def _add_candidate_version(
    environment: HostedHarnessJob,
    *,
    source_kind: str | None = None,
    source: dict | None = None,
    description: str = "candidate change",
) -> AgentVersion:
    base = AgentVersion.no_workspace_objects.get(id=environment.agent_version_id)
    version = _agent_version(base.agent_definition, description=description)
    base_runtime = HarnessAgentVersionRuntime.no_workspace_objects.filter(
        agent_version_id=base.id
    ).first()
    if base_runtime is not None:
        base_runtime.pk = None
        base_runtime.id = uuid.uuid4()
        base_runtime.agent_version = version
        base_runtime.hash = f"sha256:{uuid.uuid4().hex}{uuid.uuid4().hex}"
        base_runtime.prompt_hash = f"sha256:{uuid.uuid4().hex}{uuid.uuid4().hex}"
        base_runtime.preflight_status = (
            HarnessAgentVersionRuntime.PreflightStatus.PASSED
        )
        base_runtime.parent = None
        if source_kind is not None:
            base_runtime.source_kind = source_kind
        if source is not None:
            base_runtime.source = source
        base_runtime.save()
    return version


def _hosted_vapi_environment(user, workspace, storage) -> HostedHarnessJob:
    """A ready environment backed by a hosted Vapi provider agent (not editable by Epoch)."""
    from simulate.tests.test_harness_affected_scenarios import _proved_on

    built = _versioned(user, workspace, "verify-vapi-env", storage)
    HarnessAgentVersionRuntime.no_workspace_objects.filter(
        agent_version_id=built.agent_version_id
    ).update(
        source_kind=HarnessAgentVersionRuntime.SourceKind.PROVIDER,
        source={"provider": "vapi", "assistant_id": "asst_vapi_123"},
    )
    _proved_on(built, built.environment_version)
    return built


def _trial_receipts(run, by_key):
    """Give each trial of ``run`` its own receipt: ``by_key`` holds one
    ``{sub_goal: held}`` per trial of each scenario, in trial order."""
    by_scenario: dict[str, list] = {}
    for execution in sorted(_executions(run), key=lambda one: one.trial_index):
        by_scenario.setdefault(execution.source_scenario.scenario_key, []).append(
            execution
        )
    for key, executions in by_scenario.items():
        assert len(executions) == len(by_key[key])
        for execution, held in zip(executions, by_key[key], strict=True):
            _receipt(execution.call_execution, key, held)


def _finish(run):
    HostedHarnessJob.no_workspace_objects.filter(id=run.id).update(
        state=HostedHarnessJob.State.COMPLETED,
        terminal_at=timezone.now(),
    )


class TestStartVerifyChange:
    def test_starts_for_both_code_and_hosted_vapi_agents(
        self, environment, source_run, user, workspace, storage, verify_boundaries
    ):
        # 1. Code agent (GitHub)
        code_v2 = _add_candidate_version(
            environment,
            source_kind=HarnessAgentVersionRuntime.SourceKind.GITHUB,
            source={
                "repository": "acme/bot",
                "ref": "refs/heads/fix-refund",
                "commit_sha": "a" * 40,
            },
        )
        code_fix = start_verify_change(
            source_run,
            agent_version_id=code_v2.id,
            summary="Fix double refund calculation",
            user=user,
        )
        assert is_verify_change(code_fix) is True
        assert is_verify_mode(code_fix) is True
        assert code_fix.state == AgentFixRun.State.RUNNING
        assert code_fix.step == FixStep.VERIFY.value
        assert code_fix.request["verify_change"]["candidate_agent_version_id"] == str(
            code_v2.id
        )
        assert code_fix.candidates.count() == 1
        assert code_fix.candidates.first().agent_version_id == code_v2.id
        verify_boundaries.usage.assert_called()

        # 2. Hosted Vapi provider agent (no sandbox / no agent_kind restriction!)
        vapi_env = _hosted_vapi_environment(user, workspace, storage)
        vapi_run = _run(vapi_env, key="vapi-baseline")
        _receipts(
            vapi_run,
            {KEYS[0]: {"refunded": False}, KEYS[1]: {"refunded": True}},
        )
        vapi_v2 = _add_candidate_version(
            vapi_env,
            source_kind=HarnessAgentVersionRuntime.SourceKind.PROVIDER,
            source={"provider": "vapi", "assistant_id": "asst_vapi_123"},
            description="Updated Vapi prompt",
        )
        vapi_fix = start_verify_change(
            vapi_run,
            agent_version_id=vapi_v2.id,
            summary="Updated hosted Vapi prompt",
            user=user,
        )
        assert is_verify_change(vapi_fix) is True
        assert vapi_fix.state == AgentFixRun.State.RUNNING
        assert vapi_fix.candidates.first().agent_version_id == vapi_v2.id

    def test_held_back_holds_only_cases_the_baseline_passed_in_most_trials(
        self, environment, user, browser_client
    ):
        # Locked split: KEYS[1] in test split, KEYS[0] in train split. KEYS[1] passed
        # in most baseline trials, so it has something to hold and stays held back.
        locked_run = _run(environment, key="locked-baseline", trials=3)
        _trial_receipts(
            locked_run,
            {
                KEYS[0]: [{"refunded": False}] * 3,
                KEYS[1]: [
                    {"refunded": True},
                    {"refunded": False},
                    {"refunded": True},
                ],
            },
        )
        _locked_version(locked_run, train=[KEYS[0]], test=[KEYS[1]])
        v2 = _add_candidate_version(environment)

        response = browser_client.post(
            f"{BASE}/verify-change/",
            {
                "source_run_id": str(locked_run.test_execution_id),
                "agent_version_id": str(v2.id),
                "summary": "Check locked split",
                "notify_me": True,
            },
            format="json",
        )
        assert response.status_code == 201, response.content
        body = response.json()
        assert body["request"]["held_back_scenario_keys"] == [KEYS[1]]
        assert body["plan"]["held_back"] == 1
        assert body["notify_me"] is True
        close_fix_run(body["id"], AgentFixRun.State.STOPPED)

        # Unlocked split with 3+ scenarios: deterministic pick_held_back holds ~1/3 back.
        from simulate.services.harness_versioning.versions import record_authoring
        from simulate.tests.test_harness_affected_scenarios import _proved_on
        from simulate.tests.test_harness_versioning_record import _authoring

        three_names = NAMES[:3]
        three_keys = [_key(name) for name in three_names]
        record_authoring(
            environment,
            _authoring(names=three_names),
            origin="extend",
        )
        environment.refresh_from_db()
        _proved_on(environment, environment.environment_version)
        unlocked_run = _run(environment, keys=three_keys, key="unlocked-3")
        _receipts(
            unlocked_run,
            {k: {"refunded": False} for k in three_keys},
        )
        v3 = _add_candidate_version(environment)

        response2 = browser_client.post(
            f"{BASE}/verify-change/",
            {
                "source_run_id": str(unlocked_run.test_execution_id),
                "agent_version_id": str(v3.id),
                "summary": "Check unlocked 3-case split",
            },
            format="json",
        )
        assert response2.status_code == 201, response2.content
        body2 = response2.json()
        # Every case failed every baseline trial: none has anything to hold, so all
        # three are plain targets.
        assert body2["request"]["held_back_scenario_keys"] == []
        assert sorted(body2["request"]["target_scenario_keys"]) == sorted(three_keys)
        assert body2["plan"]["held_back"] == len(
            body2["request"]["held_back_scenario_keys"]
        )

    def test_refuses_same_version_duplicate_checked_and_attempt_cap(
        self, environment, source_run, user
    ):
        # Same version as baseline -> fix_verify_same_version
        with pytest.raises(HostedHarnessError) as exc_same:
            start_verify_change(
                source_run,
                agent_version_id=source_run.agent_version_id,
                user=user,
            )
        assert exc_same.value.code == "fix_verify_same_version"

        # Checked version with verdict -> fix_verify_version_checked
        v2 = _add_candidate_version(environment)
        first = start_verify_change(source_run, agent_version_id=v2.id, user=user)
        AgentFixCandidate.no_workspace_objects.filter(fix_run=first).update(
            outcome=CandidateOutcome.REJECTED.value,
            verdict={
                "accepted": False,
                "reason": "no improvement",
                "must_pass_regressions": [],
                "tiers": [],
            },
        )
        AgentFixRun.no_workspace_objects.filter(id=first.id).update(
            state=AgentFixRun.State.NO_IMPROVEMENT,
            finished_at=timezone.now(),
        )
        with pytest.raises(HostedHarnessError) as exc_dup:
            start_verify_change(source_run, agent_version_id=v2.id, user=user)
        assert exc_dup.value.code == "fix_verify_version_checked"

        # Fill up to OUTSIDE_ATTEMPTS_MAX (4) counted runs
        for _ in range(OUTSIDE_ATTEMPTS_MAX - 1):
            vn = _add_candidate_version(environment)
            run = start_verify_change(source_run, agent_version_id=vn.id, user=user)
            AgentFixCandidate.no_workspace_objects.filter(fix_run=run).update(
                outcome=CandidateOutcome.REJECTED.value,
                verdict={
                    "accepted": False,
                    "reason": "no improvement",
                    "must_pass_regressions": [],
                    "tiers": [],
                },
            )
            AgentFixRun.no_workspace_objects.filter(id=run.id).update(
                state=AgentFixRun.State.NO_IMPROVEMENT,
                finished_at=timezone.now(),
            )

        v5 = _add_candidate_version(environment)
        with pytest.raises(HostedHarnessError) as exc_cap:
            start_verify_change(source_run, agent_version_id=v5.id, user=user)
        assert exc_cap.value.code == "fix_attempts_used"
        # Symmetric cap: outside-attempt counter sees verify-change runs too
        assert len(used_attempts(source_run)) == OUTSIDE_ATTEMPTS_MAX

    def test_refuses_discarded_version_and_non_finished_options(
        self, environment, source_run, user, browser_client, auth_client
    ):
        discarded = _add_candidate_version(environment)
        HarnessAgentVersionRuntime.no_workspace_objects.filter(
            agent_version_id=discarded.id
        ).update(preflight_status=HarnessAgentVersionRuntime.PreflightStatus.DISCARDED)
        with pytest.raises(HostedHarnessError) as exc_disc:
            start_verify_change(source_run, agent_version_id=discarded.id, user=user)
        assert exc_disc.value.code == "fix_verify_version_not_found"

        running_run = _run(
            environment, key="still-running", state=HostedHarnessJob.State.RUNNING
        )
        res_running = browser_client.get(
            f"{BASE}/verify-options/",
            {"source_run_id": str(running_run.test_execution_id)},
        )
        assert res_running.status_code == 409
        assert res_running.json()["error"] == "fix_source_running"

        # Non-browser caller never learns held-back cardinality via verify-options
        non_browser = auth_client.get(
            f"{BASE}/verify-options/",
            {"environment_id": str(environment.id)},
        )
        assert non_browser.status_code == 200, non_browser.content
        assert non_browser.json()["counts"] is None


class TestAdvanceVerifyChange:
    def test_creates_check_run_polls_and_accepts_improvement(
        self, environment, source_run, user, verify_boundaries
    ):
        v2 = _add_candidate_version(environment)
        _ready(
            environment,
            v2.id,
            environment.environment_version,
            environment.suite_version,
        )
        fix_run = start_verify_change(source_run, agent_version_id=v2.id, user=user)

        # Tick 1: creates check run and dispatches it
        assert advance_verify_change(str(fix_run.id)) is False
        check_run = HostedHarnessJob.no_workspace_objects.get(
            fix_run=fix_run, fix_label=VERIFY_CHECK_LABEL
        )
        assert check_run.agent_version_id == v2.id
        verify_boundaries.start_gw.assert_called_once()

        # Tick 2: still running -> returns False
        HostedHarnessJob.no_workspace_objects.filter(id=check_run.id).update(
            state=HostedHarnessJob.State.RUNNING
        )
        assert advance_verify_change(str(fix_run.id)) is False

        # Tick 3: check run completes with KEYS[0] fixed and KEYS[1] still passing
        _receipts(
            check_run,
            {
                KEYS[0]: {"refunded": True, "greeted": True},
                KEYS[1]: {"refunded": True},
            },
        )
        HostedHarnessJob.no_workspace_objects.filter(id=check_run.id).update(
            state=HostedHarnessJob.State.COMPLETED,
            terminal_at=timezone.now(),
        )
        assert advance_verify_change(str(fix_run.id)) is True

        fix_run.refresh_from_db()
        candidate = fix_run.candidates.get()
        assert fix_run.state == AgentFixRun.State.READY
        assert fix_run.step == FixStep.DONE.value
        assert fix_run.report["ending"] == "ready"
        assert fix_run.report["winner_candidate_id"] == str(candidate.id)
        assert candidate.outcome == CandidateOutcome.WINNER.value
        assert candidate.verdict["accepted"] is True
        assert candidate.verdict["target_pass_rate"] == [0.0, 1.0]
        assert candidate.verdict["must_pass_regressions"] == []

    def test_rejects_when_must_pass_regresses(self, environment, source_run, user):
        v2 = _add_candidate_version(environment)
        _ready(
            environment,
            v2.id,
            environment.environment_version,
            environment.suite_version,
        )
        fix_run = start_verify_change(source_run, agent_version_id=v2.id, user=user)
        assert advance_verify_change(str(fix_run.id)) is False
        check_run = HostedHarnessJob.no_workspace_objects.get(
            fix_run=fix_run, fix_label=VERIFY_CHECK_LABEL
        )
        # Target KEYS[0] improved, but must-pass KEYS[1] regressed!
        _receipts(
            check_run,
            {
                KEYS[0]: {"refunded": True, "greeted": True},
                KEYS[1]: {"refunded": False},
            },
        )
        HostedHarnessJob.no_workspace_objects.filter(id=check_run.id).update(
            state=HostedHarnessJob.State.COMPLETED,
            terminal_at=timezone.now(),
        )
        assert advance_verify_change(str(fix_run.id)) is True

        fix_run.refresh_from_db()
        candidate = fix_run.candidates.get()
        assert fix_run.state == AgentFixRun.State.NO_IMPROVEMENT
        assert candidate.outcome == CandidateOutcome.REJECTED.value
        assert candidate.verdict["accepted"] is False
        assert candidate.verdict["must_pass_regressions"] == [f"{KEYS[1]}: refunded"]

    def test_stop_signal_closes_run_without_discarding_user_agent_version(
        self, environment, source_run, user
    ):
        v2 = _add_candidate_version(environment)
        fix_run = start_verify_change(source_run, agent_version_id=v2.id, user=user)
        request_stop(fix_run)
        assert advance_verify_change(str(fix_run.id)) is True

        fix_run.refresh_from_db()
        assert fix_run.state == AgentFixRun.State.STOPPED
        runtime = HarnessAgentVersionRuntime.no_workspace_objects.get(
            agent_version_id=v2.id
        )
        assert (
            runtime.preflight_status
            != HarnessAgentVersionRuntime.PreflightStatus.DISCARDED
        )

    def test_fails_closed_on_unjudged_held_back(self, environment, user):
        locked_run = _run(environment, key="locked-fail-closed", trials=3)
        _trial_receipts(
            locked_run,
            {
                KEYS[0]: [{"refunded": False}] * 3,
                KEYS[1]: [
                    {"refunded": True},
                    {"refunded": False},
                    {"refunded": True},
                ],
            },
        )
        _locked_version(locked_run, train=[KEYS[0]], test=[KEYS[1]])
        v2 = _add_candidate_version(environment)
        _ready(
            environment,
            v2.id,
            environment.environment_version,
            environment.suite_version,
        )
        fix_run = start_verify_change(locked_run, agent_version_id=v2.id, user=user)
        assert advance_verify_change(str(fix_run.id)) is False
        check_run = HostedHarnessJob.no_workspace_objects.get(
            fix_run=fix_run, fix_label=VERIFY_CHECK_LABEL
        )
        # Target KEYS[0] passes, but held-back KEYS[1] has no receipt (unjudged)
        for ex0 in check_run.scenario_executions.select_related(
            "source_scenario", "call_execution"
        ).filter(source_scenario__scenario_key=KEYS[0]):
            _receipt(ex0.call_execution, KEYS[0], {"refunded": True})
        HostedHarnessJob.no_workspace_objects.filter(id=check_run.id).update(
            state=HostedHarnessJob.State.COMPLETED,
            terminal_at=timezone.now(),
        )
        assert advance_verify_change(str(fix_run.id)) is True
        fix_run.refresh_from_db()
        cand = fix_run.candidates.get()
        assert fix_run.state == AgentFixRun.State.FAILED
        assert fix_run.failure is not None
        assert fix_run.failure["code"] == "fix_verify_unjudged"
        assert "held-back 0/1 judged" in fix_run.failure["message"]
        assert cand.verdict is None
        assert cand.outcome == CandidateOutcome.PENDING.value

    def test_fails_closed_on_unjudged_must_pass(self, environment, source_run, user):
        # Unlocked source_run: KEYS[0] failed (target), KEYS[1] passed (must-pass)
        v3 = _add_candidate_version(environment)
        _ready(
            environment,
            v3.id,
            environment.environment_version,
            environment.suite_version,
        )
        fix2 = start_verify_change(source_run, agent_version_id=v3.id, user=user)
        assert advance_verify_change(str(fix2.id)) is False
        check2 = HostedHarnessJob.no_workspace_objects.get(
            fix_run=fix2, fix_label=VERIFY_CHECK_LABEL
        )
        # Only target KEYS[0] judged; passing must-pass KEYS[1] missing
        for ex2_0 in check2.scenario_executions.select_related(
            "source_scenario", "call_execution"
        ).filter(source_scenario__scenario_key=KEYS[0]):
            _receipt(ex2_0.call_execution, KEYS[0], {"refunded": True})
        HostedHarnessJob.no_workspace_objects.filter(id=check2.id).update(
            state=HostedHarnessJob.State.COMPLETED,
            terminal_at=timezone.now(),
        )
        assert advance_verify_change(str(fix2.id)) is True
        fix2.refresh_from_db()
        cand2 = fix2.candidates.get()
        assert fix2.state == AgentFixRun.State.NO_IMPROVEMENT
        assert f"{KEYS[1]}: unjudged" in cand2.verdict["must_pass_regressions"]

    def test_recovers_queued_check_run_missing_label(
        self, environment, source_run, user, verify_boundaries
    ):
        v2 = _add_candidate_version(environment)
        _ready(
            environment,
            v2.id,
            environment.environment_version,
            environment.suite_version,
        )
        fix_run = start_verify_change(source_run, agent_version_id=v2.id, user=user)
        assert advance_verify_change(str(fix_run.id)) is False
        check_run = HostedHarnessJob.no_workspace_objects.get(
            fix_run=fix_run, agent_version_id=v2.id
        )
        # Simulate crash before fix_label update / dispatch completion
        HostedHarnessJob.no_workspace_objects.filter(id=check_run.id).update(
            fix_label="", state=HostedHarnessJob.State.QUEUED
        )
        verify_boundaries.start_gw.reset_mock()
        assert advance_verify_change(str(fix_run.id)) is False
        check_run.refresh_from_db()
        assert check_run.fix_label == VERIFY_CHECK_LABEL
        verify_boundaries.start_gw.assert_called_once()


class TestVerifyRepeatedTrials:
    """A scenario counts as passed only in most of its trials, on both versions."""

    def _check_run(self, environment, source_run, user):
        v2 = _add_candidate_version(environment)
        _ready(
            environment,
            v2.id,
            environment.environment_version,
            environment.suite_version,
        )
        fix_run = start_verify_change(source_run, agent_version_id=v2.id, user=user)
        assert advance_verify_change(str(fix_run.id)) is False
        check_run = HostedHarnessJob.no_workspace_objects.get(
            fix_run=fix_run, fix_label=VERIFY_CHECK_LABEL
        )
        return fix_run, check_run

    def test_check_run_repeats_each_scenario_on_the_baseline_seed(
        self, environment, user
    ):
        # A baseline the user ran on its own seed: a check run without one would take
        # the environment's instead.
        seeded = _run(environment, key="seeded-baseline", seed=424242)
        _receipts(seeded, {KEYS[0]: {"refunded": False}, KEYS[1]: {"refunded": True}})
        assert seeded.seed == 424242 != environment.seed
        fix_run, check_run = self._check_run(environment, seeded, user)

        assert VERIFY_TRIALS == 3
        assert fix_run.plan["repeats"] == VERIFY_TRIALS
        assert check_run.scenario_executions.count() == len(KEYS) * VERIFY_TRIALS
        assert check_run.seed == 424242
        # The credit estimate holds every trial, not one.
        assert Decimal(str(fix_run.request["budget_usd"])) == (
            _estimated_verify_budget_usd(environment, len(KEYS), runs=VERIFY_TRIALS)
        )
        assert _estimated_verify_budget_usd(
            environment, len(KEYS), runs=VERIFY_TRIALS
        ) > _estimated_verify_budget_usd(environment, len(KEYS))

    def test_one_lucky_pass_in_three_trials_is_not_a_fix(
        self, environment, source_run, user
    ):
        fix_run, check_run = self._check_run(environment, source_run, user)
        _trial_receipts(
            check_run,
            {
                KEYS[0]: [
                    {"refunded": True},
                    {"refunded": False},
                    {"refunded": False},
                ],
                KEYS[1]: [{"refunded": True}] * 3,
            },
        )
        _finish(check_run)
        assert advance_verify_change(str(fix_run.id)) is True

        fix_run.refresh_from_db()
        candidate = fix_run.candidates.get()
        assert fix_run.state == AgentFixRun.State.NO_IMPROVEMENT
        assert candidate.outcome == CandidateOutcome.REJECTED.value
        assert candidate.verdict["accepted"] is False
        assert candidate.verdict["target_pass_rate"] == [0.0, 0.0]

    def test_a_pass_in_most_trials_is_a_fix_and_one_failed_trial_no_regression(
        self, environment, source_run, user
    ):
        fix_run, check_run = self._check_run(environment, source_run, user)
        _trial_receipts(
            check_run,
            {
                KEYS[0]: [
                    {"refunded": True},
                    {"refunded": False},
                    {"refunded": True},
                ],
                # The must-pass case fails one trial in three: not a regression.
                KEYS[1]: [
                    {"refunded": True},
                    {"refunded": True},
                    {"refunded": False},
                ],
            },
        )
        _finish(check_run)
        assert advance_verify_change(str(fix_run.id)) is True

        fix_run.refresh_from_db()
        candidate = fix_run.candidates.get()
        assert fix_run.state == AgentFixRun.State.READY
        assert candidate.outcome == CandidateOutcome.WINNER.value
        assert candidate.verdict["target_pass_rate"] == [0.0, 1.0]
        assert candidate.verdict["must_pass_regressions"] == []

    def test_a_must_pass_case_failing_most_trials_is_a_regression(
        self, environment, source_run, user
    ):
        fix_run, check_run = self._check_run(environment, source_run, user)
        _trial_receipts(
            check_run,
            {
                KEYS[0]: [{"refunded": True}] * 3,
                KEYS[1]: [
                    {"refunded": False},
                    {"refunded": True},
                    {"refunded": False},
                ],
            },
        )
        _finish(check_run)
        assert advance_verify_change(str(fix_run.id)) is True

        fix_run.refresh_from_db()
        assert fix_run.state == AgentFixRun.State.NO_IMPROVEMENT
        assert fix_run.candidates.get().verdict["must_pass_regressions"] == [
            f"{KEYS[1]}: refunded"
        ]

    def test_a_flaky_only_baseline_is_refused_before_it_starts(self, environment, user):
        """Ticket regression: a 3-trial baseline whose one failure is a single trial has
        nothing a change can fix, so a lucky candidate pass can never be a winner."""
        flaky_run = _run(environment, key="flaky-baseline", trials=3)
        _trial_receipts(
            flaky_run,
            {
                KEYS[0]: [
                    {"refunded": True},
                    {"refunded": False},
                    {"refunded": True},
                ],
                KEYS[1]: [{"refunded": True}] * 3,
            },
        )
        v2 = _add_candidate_version(environment)

        with pytest.raises(HostedHarnessError) as refused:
            start_verify_change(flaky_run, agent_version_id=v2.id, user=user)
        assert refused.value.code == "fix_verify_nothing_to_fix"
        assert not AgentFixRun.no_workspace_objects.filter(
            source_run=flaky_run
        ).exists()

    def _locked_verify(self, environment, user, run):
        _locked_version(run, train=[KEYS[0]], test=[KEYS[1]])
        v2 = _add_candidate_version(environment)
        _ready(
            environment,
            v2.id,
            environment.environment_version,
            environment.suite_version,
        )
        fix_run = start_verify_change(run, agent_version_id=v2.id, user=user)
        assert advance_verify_change(str(fix_run.id)) is False
        check_run = HostedHarnessJob.no_workspace_objects.get(
            fix_run=fix_run, fix_label=VERIFY_CHECK_LABEL
        )
        return fix_run, check_run

    def test_held_back_cases_the_baseline_failed_never_read_passed(
        self, environment, user
    ):
        """Ticket regression: every held-back case failed in the baseline and the
        candidate fails them all. They are plain targets, so no held-back check passes."""
        run = _run(environment, key="all-held-back-failed")
        _receipts(run, {KEYS[0]: {"refunded": False}, KEYS[1]: {"refunded": False}})
        fix_run, check_run = self._locked_verify(environment, user, run)
        assert fix_run.request["held_back_scenario_keys"] == []
        assert sorted(fix_run.request["target_scenario_keys"]) == sorted(KEYS)

        _receipts(
            check_run, {KEYS[0]: {"refunded": False}, KEYS[1]: {"refunded": False}}
        )
        _finish(check_run)
        assert advance_verify_change(str(fix_run.id)) is True

        fix_run.refresh_from_db()
        verdict = fix_run.candidates.get().verdict
        assert fix_run.state == AgentFixRun.State.NO_IMPROVEMENT
        assert verdict["held_back_pass_rate"] is None
        assert [tier["name"] for tier in verdict["tiers"]] == [
            "target",
            "must-pass",
            "repeats",
            "ceilings",
            "model-lock",
        ]
        assert verdict["tiers"][0]["status"] == "failed"

    def test_a_held_back_case_the_candidate_breaks_fails_the_held_back_check(
        self, environment, user
    ):
        run = _run(environment, key="held-back-can-fail", trials=3)
        _trial_receipts(
            run,
            {
                KEYS[0]: [{"refunded": False}] * 3,
                KEYS[1]: [
                    {"refunded": True},
                    {"refunded": False},
                    {"refunded": True},
                ],
            },
        )
        fix_run, check_run = self._locked_verify(environment, user, run)
        assert fix_run.request["held_back_scenario_keys"] == [KEYS[1]]

        _receipts(
            check_run, {KEYS[0]: {"refunded": True}, KEYS[1]: {"refunded": False}}
        )
        _finish(check_run)
        assert advance_verify_change(str(fix_run.id)) is True

        fix_run.refresh_from_db()
        verdict = fix_run.candidates.get().verdict
        assert fix_run.state == AgentFixRun.State.NO_IMPROVEMENT
        assert verdict["held_back_pass_rate"] == [1.0, 0.0]
        held = next(tier for tier in verdict["tiers"] if tier["name"] == "held-back")
        assert held["status"] == "failed"


class TestAgentFixVerifyWorkflow:
    @pytest.mark.asyncio
    async def test_workflow_polls_until_done(self, temporal_test_server_options):
        calls = 0

        @activity.defn(name="advance_agent_fix_verify")
        async def fake_advance(_input: AgentFixVerifyInput) -> AgentFixVerifyLook:
            nonlocal calls
            calls += 1
            return AgentFixVerifyLook(done=calls >= 2)

        @activity.defn(name="close_agent_fix_run")
        async def fake_close(_input: AgentFixCloseInput) -> None:
            raise AssertionError("should not close when advance finishes")

        async with await WorkflowEnvironment.start_time_skipping(
            **temporal_test_server_options
        ) as env:
            async with Worker(
                env.client,
                task_queue=QUEUE_RUNNER,
                workflows=[AgentFixVerifyWorkflow],
                activities=[fake_advance, fake_close],
                workflow_runner=UnsandboxedWorkflowRunner(),
            ):
                await env.client.execute_workflow(
                    AgentFixVerifyWorkflow.run,
                    AgentFixVerifyInput(fix_run_id="verify-1"),
                    id=f"agent-fix-verify-done-{uuid.uuid4()}",
                    task_queue=QUEUE_RUNNER,
                )
        assert calls == 2

    @pytest.mark.asyncio
    async def test_workflow_cancel_signal_closes_as_stopped(
        self, temporal_test_server_options
    ):
        seen = 0
        closed: list[AgentFixCloseInput] = []

        @activity.defn(name="advance_agent_fix_verify")
        async def fake_advance(_input: AgentFixVerifyInput) -> AgentFixVerifyLook:
            nonlocal seen
            seen += 1
            await asyncio.sleep(0.01)
            return AgentFixVerifyLook(done=False)

        @activity.defn(name="close_agent_fix_run")
        async def fake_close(input: AgentFixCloseInput) -> None:
            closed.append(input)

        async with await WorkflowEnvironment.start_time_skipping(
            **temporal_test_server_options
        ) as env:
            async with Worker(
                env.client,
                task_queue=QUEUE_RUNNER,
                workflows=[AgentFixVerifyWorkflow],
                activities=[fake_advance, fake_close],
                workflow_runner=UnsandboxedWorkflowRunner(),
            ):
                handle = await env.client.start_workflow(
                    AgentFixVerifyWorkflow.run,
                    AgentFixVerifyInput(fix_run_id="verify-cancel"),
                    id=f"agent-fix-verify-cancel-{uuid.uuid4()}",
                    task_queue=QUEUE_RUNNER,
                )
                while not seen:
                    await asyncio.sleep(0.01)
                await handle.signal(AgentFixVerifyWorkflow.cancel)
                await handle.result()

        assert closed == [
            AgentFixCloseInput(fix_run_id="verify-cancel", state="stopped")
        ]

    @pytest.mark.asyncio
    async def test_workflow_fails_after_outage_cap(self, temporal_test_server_options):
        closed: list[AgentFixCloseInput] = []

        @activity.defn(name="advance_agent_fix_verify")
        async def failing_advance(_input: AgentFixVerifyInput) -> AgentFixVerifyLook:
            raise RuntimeError("transient outage")

        @activity.defn(name="close_agent_fix_run")
        async def fake_close(input: AgentFixCloseInput) -> None:
            closed.append(input)

        async with await WorkflowEnvironment.start_time_skipping(
            **temporal_test_server_options
        ) as env:
            async with Worker(
                env.client,
                task_queue=QUEUE_RUNNER,
                workflows=[AgentFixVerifyWorkflow],
                activities=[failing_advance, fake_close],
                workflow_runner=UnsandboxedWorkflowRunner(),
            ):
                await env.client.execute_workflow(
                    AgentFixVerifyWorkflow.run,
                    AgentFixVerifyInput(fix_run_id="verify-outage"),
                    id=f"agent-fix-verify-outage-{uuid.uuid4()}",
                    task_queue=QUEUE_RUNNER,
                )

        assert len(closed) == 1
        assert closed[0].fix_run_id == "verify-outage"
        assert closed[0].state == "failed"
        assert closed[0].code == "fix_verify_unavailable"


class TestVerifyHttpAndChainAggregation:
    def test_verify_routes_work_when_outside_attempts_flag_is_false(
        self, settings, browser_client, environment, source_run
    ):
        settings.AGENT_FIX_OUTSIDE_ATTEMPTS_ENABLED = False
        v2 = _add_candidate_version(environment)

        options_res = browser_client.get(
            f"{BASE}/verify-options/",
            {"environment_id": str(environment.id)},
        )
        assert options_res.status_code == 200, options_res.content
        opts = options_res.json()
        assert opts["blocked"] is None
        assert len(opts["agent_versions"]) == 2
        assert opts["selected_run_id"] == str(source_run.test_execution_id)
        assert opts["counts"]["total"] == 2
        assert opts["counts"]["must_pass"] == 1

        create_res = browser_client.post(
            f"{BASE}/verify-change/",
            {
                "source_run_id": str(source_run.test_execution_id),
                "agent_version_id": str(v2.id),
                "summary": "Verify while outside attempts flag is off",
            },
            format="json",
        )
        assert create_res.status_code == 201, create_res.content
        assert create_res.json()["mode"] == "verify"

    def test_chain_collapses_in_list_and_aggregates_candidates_and_costs_in_detail(
        self, browser_client, environment, source_run, user
    ):
        # Regular epoch on the same source run stays separate
        regular = _fix_run(source_run, state=AgentFixRun.State.READY)

        # Verify attempt 1 (rejected) with check run cost $0.12 + $0.03 eval = 15.0 credits
        v2 = _add_candidate_version(environment, description="attempt 1")
        _ready(
            environment,
            v2.id,
            environment.environment_version,
            environment.suite_version,
        )
        run1 = start_verify_change(
            source_run, agent_version_id=v2.id, summary="Attempt 1", user=user
        )
        assert advance_verify_change(str(run1.id)) is False
        check1 = HostedHarnessJob.no_workspace_objects.get(
            fix_run=run1, fix_label=VERIFY_CHECK_LABEL
        )
        _receipts(check1, {KEYS[0]: {"refunded": False}, KEYS[1]: {"refunded": True}})
        HostedHarnessJob.no_workspace_objects.filter(id=check1.id).update(
            state=HostedHarnessJob.State.COMPLETED,
            terminal_at=timezone.now(),
            fix_cost_usd=Decimal("0.1200"),
            fix_eval_cost_usd=Decimal("0.0300"),
        )
        assert advance_verify_change(str(run1.id)) is True

        # Verify attempt 2 (winner) with check run cost $0.20 = 20.0 credits
        v3 = _add_candidate_version(environment, description="attempt 2")
        _ready(
            environment,
            v3.id,
            environment.environment_version,
            environment.suite_version,
        )
        run2 = start_verify_change(
            source_run, agent_version_id=v3.id, summary="Attempt 2", user=user
        )
        assert run2.attempt_of_id == run1.id
        assert advance_verify_change(str(run2.id)) is False
        check2 = HostedHarnessJob.no_workspace_objects.get(
            fix_run=run2, fix_label=VERIFY_CHECK_LABEL
        )
        _receipts(check2, {KEYS[0]: {"refunded": True}, KEYS[1]: {"refunded": True}})
        HostedHarnessJob.no_workspace_objects.filter(id=check2.id).update(
            state=HostedHarnessJob.State.COMPLETED,
            terminal_at=timezone.now(),
            fix_cost_usd=Decimal("0.2000"),
            fix_eval_cost_usd=Decimal("0.0000"),
        )
        assert advance_verify_change(str(run2.id)) is True

        # Chain helper returns both oldest-first; collapse keeps run2 + regular only
        assert [r.id for r in verify_chain(run2)] == [run1.id, run2.id]
        collapsed_ids = list(
            collapse_verify_chains(
                AgentFixRun.no_workspace_objects.filter(environment=environment)
            ).values_list("id", flat=True)
        )
        assert set(collapsed_ids) == {regular.id, run2.id}

        # GET /agent-fix-runs/ returns 2 rows (regular + collapsed verify chain)
        list_res = browser_client.get(
            f"{BASE}/", {"environment_id": str(environment.id)}
        )
        assert list_res.status_code == 200, list_res.content
        list_body = list_res.json()
        assert list_body["count"] == 2
        assert [row["id"] for row in list_body["results"]] == [
            str(run2.id),
            str(regular.id),
        ]
        verify_row = list_body["results"][0]
        assert verify_row["mode"] == "verify"
        assert verify_row["baseline_run"]["id"] == str(source_run.test_execution_id)
        assert verify_row["checked_version"]["id"] == str(v3.id)
        assert verify_row["spent_credits"] == 0.35
        assert [c["attempt"] for c in verify_row["candidates"]] == [1, 2]
        assert [c["cost_credits"] for c in verify_row["candidates"]] == [0.15, 0.2]

        # GET /agent-fix-runs/<run2.id>/ renders unified Candidate 1..2 with per-check-run costs
        detail_res = browser_client.get(f"{BASE}/{run2.id}/")
        assert detail_res.status_code == 200, detail_res.content
        detail = detail_res.json()
        assert detail["mode"] == "verify"
        assert detail["baseline_run"]["run_id"] == str(source_run.run_test_id)
        assert detail["baseline_run"]["agent_version_id"] == str(
            source_run.agent_version_id
        )
        assert detail["checked_version"]["id"] == str(v3.id)
        assert len(detail["candidates"]) == 2
        assert detail["candidates"][0]["attempt"] == 1
        assert detail["candidates"][0]["cost_credits"] == 0.15
        assert detail["candidates"][0]["check_runs"][0]["cost_credits"] == 0.15
        assert detail["candidates"][1]["attempt"] == 2
        assert detail["candidates"][1]["cost_credits"] == 0.2
        assert detail["candidates"][1]["check_runs"][0]["cost_credits"] == 0.2
        assert detail["retryable"] is False

        # Filter ?state=no_improvement keeps run1 (matching) even though newer run2 is READY
        filtered_res = browser_client.get(
            f"{BASE}/",
            {"environment_id": str(environment.id), "state": "no_improvement"},
        )
        assert filtered_res.status_code == 200
        assert [r["id"] for r in filtered_res.json()["results"]] == [str(run1.id)]

        # Serializer without preload_epoch_context still computes full chain spend
        loaded_run2 = (
            fix_runs_for_read(AgentFixRun.no_workspace_objects.filter(id=run2.id))
            .select_related("environment")
            .get()
        )
        unpreloaded = AgentFixRunSerializer(loaded_run2).data
        assert unpreloaded["spent_credits"] == 0.35

        # Verify-change candidates explicitly refuse pull_request shipping
        winner_cand = run2.candidates.get()
        with pytest.raises(HostedHarnessError) as exc_pr:
            open_pull_request(winner_cand, user=user)
        assert exc_pr.value.code == "fix_verify_no_pull_request"

    def test_prepare_recheck_candidate_retry_marks_verify_stage_once(
        self, environment, source_run, user, django_capture_on_commit_callbacks
    ):
        from unittest.mock import AsyncMock

        v2 = _add_candidate_version(environment, description="rebased")
        _ready(
            environment,
            v2.id,
            environment.environment_version,
            environment.suite_version,
        )
        recheck = _fix_run(source_run, state=AgentFixRun.State.RUNNING, created_by=user)
        recheck.stage = "recheck_prepare"
        recheck.request = {
            **recheck.request,
            "recheck": {
                "source_fix_run_id": str(source_run.id),
                "source_candidate_id": str(uuid.uuid4()),
                "source_base_commit": "a" * 40,
                "target_agent_version_id": str(environment.agent_version_id),
                "target_commit": "b" * 40,
                "rebased_candidate_version_id": str(v2.id),
            },
        }
        recheck.save(update_fields=["stage", "request"])
        AgentFixCandidate.no_workspace_objects.create(
            fix_run=recheck,
            attempt=1,
            agent_version=v2,
            patch_object_key="fix-patches/recheck-1.diff",
            summary="rebased",
            outcome=CandidateOutcome.PENDING.value,
        )
        layer = MagicMock(group_send=AsyncMock())

        with (
            patch(
                "simulate.utils.websocket_notifications.get_channel_layer",
                return_value=layer,
            ),
            patch(
                "simulate.services.agent_fix_agents.VersionedSourceAgent.check",
                return_value="passed",
            ),
            django_capture_on_commit_callbacks(execute=True),
        ):
            assert prepare_recheck_candidate(str(recheck.id)) is False
            recheck.refresh_from_db()
            assert recheck.stage == "recheck_verify"
            assert prepare_recheck_candidate(str(recheck.id)) is False

        # Dual-emit sends one logical stage_changed broadcast to both the
        # environment-scoped group and the legacy org-wide group.
        assert layer.group_send.await_count == 2
        groups = {call.args[0] for call in layer.group_send.call_args_list}
        assert groups == {
            f"epoch_updates_{recheck.organization_id}_env_{recheck.environment_id}",
            f"epoch_updates_{recheck.organization_id}",
        }
        payload = layer.group_send.call_args.args[1]["payload"]
        assert payload["data"]["event"] == "stage_changed"
        assert payload["data"]["stage"] == "recheck_verify"
