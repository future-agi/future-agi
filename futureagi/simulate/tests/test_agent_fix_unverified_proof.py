"""Epoch handling of suite-proof-excused (unverified) checks across grading, reuse, launch, and retry."""

from unittest.mock import patch

import pytest
from django.utils import timezone

from simulate.models import (
    AgentFixRun,
    HarnessSuiteMember,
    HarnessSuiteValidation,
    HarnessSuiteVersion,
    HostedHarnessExecution,
    HostedHarnessJob,
    HostedHarnessScenario,
)
from simulate.pydantic_schemas.agent_fix import CheckRunRequest, FixRequest, Surface
from simulate.selectors.agent_fix import (
    REPEATED_WRITE,
    VARIATIONS_LABEL,
    _record,
    _record_error,
    check_run_status,
    inventory,
    judged_sub_goals,
    launch_options,
    reusable_check_run_ids,
    scenario_results,
    source_failures,
    unverified_only_scenario_keys,
)
from simulate.services import agent_fix_engine as engine
from simulate.services.agent_fix_runs import launch_fix_run, retry_fix_run
from simulate.services.hosted_harness import HostedHarnessError
from simulate.services.hosted_harness_ingestion import (
    PROOF_EXCUSED_KEY,
    UNVERIFIED_KEY,
    UNVERIFIED_REASON,
    _apply_receipt_to_call,
    graded_call_receipt,
    graded_receipt,
    unverified_checks,
    unverified_checks_for_run,
)
from simulate.tests.test_agent_fix_api import BASE, _armed, _engine
from simulate.tests.test_agent_fix_api import entitled as entitled  # noqa: F401
from simulate.tests.test_agent_fix_services import (
    KEYS,
    _candidate,
    _executions,
    _fix_run,
    _run,
)
from simulate.tests.test_agent_fix_services import (  # noqa: F401 - fixtures
    any_suite_may_launch as any_suite_may_launch,
)
from simulate.tests.test_agent_fix_services import (
    environment as environment,
)
from simulate.tests.test_agent_fix_services import (
    storage as storage,
)
from simulate.tests.test_agent_fix_services import (
    temporal as temporal,
)
from simulate.tests.test_agent_fix_services import (
    versioning_on as versioning_on,
)


@pytest.fixture(autouse=True)
def _answered_stub_calls(monkeypatch):
    # Proof-excusal tests apply minimal receipts without transcript artifacts.
    monkeypatch.setattr(
        "simulate.services.test_executor.conversation_presence_signals",
        lambda _call: (2, True, True),
    )


def _no_negative_control_proof(excused: list[str]) -> dict[str, object]:
    return {
        "format": 2,
        "proved": False,
        "blocked_reason": "no_negative_control",
        "kept_as_written": True,
        "excused": excused,
    }


def _set_suite_proofs(run: HostedHarnessJob, proofs: dict[str, object]) -> None:
    HarnessSuiteValidation.no_workspace_objects.update_or_create(
        suite_version_id=run.suite_version_id,
        environment_version_id=run.environment_version_id,
        defaults={
            "status": HarnessSuiteValidation.Status.PARTIAL,
            "proofs": proofs,
            "proved_at": timezone.now(),
        },
    )


def _raw_receipt(
    scenario_key: str, sub_goals: list[dict[str, object]], *, status: str | None = None
) -> dict[str, object]:
    derived = (
        status
        if status is not None
        else (
            "failed"
            if any(goal.get("held") is False for goal in sub_goals)
            else "passed"
        )
    )
    return {
        "scenario_key": scenario_key,
        "status": derived,
        "sub_goals": sub_goals,
        "evaluations": [],
    }


def _store_raw_receipt(
    call, receipt: dict[str, object], *, stored_unverified: list[str] | None = None
) -> None:
    """Persist a stored receipt with optional stored UNVERIFIED_KEY, matching a run
    ingested before a later HarnessSuiteValidation updated excused checks."""
    metadata = {
        **(call.call_metadata or {}),
        "hosted_harness_receipt": receipt,
        "harness_outcome_status": receipt["status"],
    }
    if stored_unverified:
        metadata[UNVERIFIED_KEY] = stored_unverified
    else:
        metadata.pop(UNVERIFIED_KEY, None)
    call.status = "completed"
    call.call_metadata = metadata
    call.save(update_fields=["status", "call_metadata"])


class TestRecordProofExcusedChecks:
    @pytest.mark.parametrize(
        ("judge_held", "judge_verdict", "raw_status"),
        [
            (False, "fail", "failed"),
            (True, "pass", "passed"),
        ],
        ids=["verified-judge-failed", "verified-judge-passed"],
    )
    def test_partially_excused_receipt_grades_on_verified_judge_sub_goal(
        self, judge_held: bool, judge_verdict: str, raw_status: str
    ) -> None:
        raw = _raw_receipt(
            "policy-case",
            [
                {
                    "name": "ckpt_lookup",
                    "held": True,
                    "verdict": "pass",
                    "judged": False,
                    "reason": "looked up record",
                },
                {
                    "name": "ckpt_update",
                    "held": False,
                    "verdict": "fail",
                    "judged": False,
                    "reason": "missing write",
                },
                {
                    "name": "judge_policy",
                    "held": judge_held,
                    "verdict": judge_verdict,
                    "judged": True,
                    "reason": "judge evaluated policy",
                },
            ],
            status=raw_status,
        )
        graded = graded_receipt(raw, ["ckpt_lookup", "ckpt_update"])

        # Existing judged_sub_goals contract stays intact: unmeasured stays None.
        assert judged_sub_goals(graded) == {
            "ckpt_lookup": None,
            "ckpt_update": None,
            "judge_policy": judge_held,
        }
        assert graded["sub_goals"][0][PROOF_EXCUSED_KEY] is True
        assert PROOF_EXCUSED_KEY not in graded["sub_goals"][2]

        record = _record("policy-case", 1, graded, "agent reply")

        assert record.status == "ok"
        assert record.error == ""
        assert record.failure is None
        assert record.sub_goals == {"judge_policy": judge_held}

    def test_all_excused_receipt_returns_suite_proof_error_not_judge_error(
        self,
    ) -> None:
        raw = _raw_receipt(
            "checkpoint-only-case",
            [
                {
                    "name": "ckpt_lookup",
                    "held": True,
                    "verdict": "pass",
                    "judged": False,
                    "reason": "looked up",
                },
                {
                    "name": "ckpt_update",
                    "held": False,
                    "verdict": "fail",
                    "judged": False,
                    "reason": "not updated",
                },
            ],
        )
        graded = graded_receipt(raw, ["ckpt_lookup", "ckpt_update"])

        assert judged_sub_goals(graded) == {
            "ckpt_lookup": None,
            "ckpt_update": None,
        }

        record = _record("checkpoint-only-case", 1, graded, "")

        assert record.status == "error"
        assert record.sub_goals == {}
        assert "the judge decided nothing" not in record.error
        assert (
            record.error
            == "all checks on this scenario are unverified by the suite proof: "
            "ckpt_lookup, ckpt_update"
        )

    def test_raw_unmeasured_matching_prose_without_proof_marker_still_fails_closed(
        self,
    ) -> None:
        """Proof excusal relies on the structured marker from graded_sub_goals, never prose."""
        raw = {
            "status": "passed",
            "sub_goals": [
                {
                    "name": "unmeasured_from_harness",
                    "held": None,
                    "verdict": "unmeasured",
                    "reason": UNVERIFIED_REASON,
                    "judged": False,
                },
                {
                    "name": "judge_ok",
                    "held": True,
                    "verdict": "pass",
                    "reason": "ok",
                    "judged": True,
                },
            ],
        }
        record = _record("case", 1, raw, "")

        assert record.status == "error"
        assert record.error == "the judge decided nothing on unmeasured_from_harness"

    def test_graded_sub_goals_strips_spoofed_proof_excused_flag_on_unlisted_check(
        self,
    ) -> None:
        raw = {
            "status": "passed",
            "sub_goals": [
                {
                    "name": "ckpt_excused",
                    "held": True,
                    "verdict": "pass",
                    "judged": False,
                    "reason": "ok",
                },
                {
                    "name": "spoofed_check",
                    "held": None,
                    "verdict": "unmeasured",
                    "reason": "World evidence missing",
                    "judged": False,
                    PROOF_EXCUSED_KEY: True,
                },
                {
                    "name": "judge_ok",
                    "held": True,
                    "verdict": "pass",
                    "judged": True,
                    "reason": "ok",
                },
            ],
        }
        graded = graded_receipt(raw, ["ckpt_excused"])
        record = _record("case", 1, graded, "")

        assert record.status == "error"
        assert record.error == "the judge decided nothing on spoofed_check"

    def test_broken_judge_beside_proof_excused_check_still_fails_closed(self) -> None:
        raw = {
            "status": "passed",
            "sub_goals": [
                {
                    "name": "ckpt_excused",
                    "held": True,
                    "verdict": "pass",
                    "reason": "ok",
                    "judged": False,
                },
                {
                    "name": "judge_broken",
                    "held": None,
                    "reason": "judge timed out",
                    "judged": True,
                },
                {
                    "name": "judge_ok",
                    "held": True,
                    "verdict": "pass",
                    "reason": "ok",
                    "judged": True,
                },
            ],
        }
        graded = graded_receipt(raw, ["ckpt_excused"])
        record = _record("case", 1, graded, "")

        assert record.status == "error"
        assert record.error == "the judge decided nothing on judge_broken"

    @pytest.mark.parametrize(
        ("receipt", "expected_error"),
        [
            (
                {
                    "status": "no_score",
                    "sub_goals": [
                        {
                            "name": "world_state_check",
                            "held": None,
                            "verdict": "unmeasured",
                            "reason": "World evidence was not captured for this trial.",
                            "judged": False,
                        },
                        {
                            "name": "judge_ok",
                            "held": True,
                            "verdict": "pass",
                            "reason": "ok",
                            "judged": True,
                        },
                    ],
                },
                "the judge decided nothing on world_state_check",
            ),
            (
                {
                    "status": "errored",
                    "failure": {
                        "domain": "world",
                        "stage": "grading",
                        "code": "evidence_unmeasured",
                        "message": "the trial's evidence could not be read",
                    },
                    "sub_goals": [
                        {
                            "name": "world_state_check",
                            "held": None,
                            "verdict": "unmeasured",
                            "reason": "World evidence missing",
                            "judged": False,
                        },
                    ],
                },
                "the trial ended errored",
            ),
        ],
        ids=[
            "missing-world-evidence-unmeasured",
            "evidence-unmeasured-errored-failure",
        ],
    )
    def test_evidence_unmeasured_still_fails_closed(
        self, receipt: dict[str, object], expected_error: str
    ) -> None:
        record = _record("case", 1, receipt, "")

        assert record.status == "error"
        assert record.error == expected_error

    def test_agent_errored_trial_with_excused_failure_and_passing_judge_never_passes(
        self,
    ) -> None:
        """An agent that hangs up while unfinished work sits on excused checks must fail
        closed, never grade as a clean pass (while keeping judged_sub_goals unchanged)."""
        raw = {
            "scenario_key": "policy-case",
            "status": "errored",
            "failure": {"domain": "agent", "code": "agent_hung_up"},
            "sub_goals": [
                {
                    "name": "ckpt_update",
                    "held": False,
                    "verdict": "fail",
                    "judged": False,
                    "reason": "not updated",
                },
                {
                    "name": "judge_policy",
                    "held": True,
                    "verdict": "pass",
                    "judged": True,
                    "reason": "polite reply",
                },
            ],
            "evaluations": [],
        }
        graded = graded_receipt(raw, ["ckpt_update"])

        assert judged_sub_goals(graded) == {
            "ckpt_update": None,
            "judge_policy": True,
        }
        record = _record("policy-case", 1, graded, "")
        assert record.status == "error"
        assert (
            record.error
            == "the trial ended on an agent failure with unverified checks: ckpt_update"
        )

    @pytest.mark.parametrize(
        ("failure", "expected_error"),
        [
            (
                {"domain": "agent", "code": "agent_hung_up"},
                "the trial ended on an agent failure with unverified checks: ckpt_update",
            ),
            (
                {"domain": "world", "code": "evidence_unmeasured"},
                "the trial ended no_score",
            ),
            (
                {"code": "missing_domain_failure"},
                "the trial ended no_score",
            ),
        ],
        ids=[
            "agent-failure-non-errored-status",
            "non-agent-failure-non-errored-status",
            "missing-domain-failure-non-errored-status",
        ],
    )
    def test_non_errored_receipt_with_failure_and_excused_checks_fails_closed(
        self, failure: dict[str, str], expected_error: str
    ) -> None:
        raw = {
            "status": "no_score",
            "failure": failure,
            "sub_goals": [
                {
                    "name": "ckpt_update",
                    "held": False,
                    "verdict": "fail",
                    "judged": False,
                    "reason": "not updated",
                },
                {
                    "name": "judge_policy",
                    "held": True,
                    "verdict": "pass",
                    "judged": True,
                    "reason": "ok",
                },
            ],
        }
        graded = graded_receipt(raw, ["ckpt_update"])
        record = _record("policy-case", 1, graded, "")

        assert record.status == "error"
        assert record.error == expected_error

    def test_graded_receipt_stray_marker_on_unlisted_goal_preserves_passed_status(
        self,
    ) -> None:
        raw = {
            "status": "passed",
            "sub_goals": [
                {
                    "name": "judge_ok",
                    "held": True,
                    "verdict": "pass",
                    "judged": True,
                    "reason": "ok",
                    PROOF_EXCUSED_KEY: True,
                }
            ],
        }
        graded = graded_receipt(raw, ["unrelated_check"])

        assert graded["status"] == "passed"
        assert PROOF_EXCUSED_KEY not in graded["sub_goals"][0]

    def test_all_excused_with_duplicate_commit_errors_as_unverified_while_partial_keeps_repeated_write(
        self,
    ) -> None:
        all_excused_raw = {
            **_raw_receipt(
                "double-write-case",
                [
                    {
                        "name": "ckpt_lookup",
                        "held": True,
                        "verdict": "pass",
                        "judged": False,
                        "reason": "ok",
                    }
                ],
                status="passed",
            ),
            "call": {"duplicate_commits": 1},
        }
        all_excused_graded = graded_receipt(all_excused_raw, ["ckpt_lookup"])

        # Synthetic REPEATED_WRITE stays in judged_sub_goals by contract, but cannot
        # turn an all-excused scenario into a gradable Epoch trial.
        assert judged_sub_goals(all_excused_graded) == {
            "ckpt_lookup": None,
            REPEATED_WRITE: False,
        }
        all_excused_record = _record("double-write-case", 1, all_excused_graded, "")
        assert all_excused_record.status == "error"
        assert (
            all_excused_record.error
            == "all checks on this scenario are unverified by the suite proof: ckpt_lookup"
        )

        # With a verified authored check beside the excused one, duplicate_commits still
        # records REPEATED_WRITE=False so the trial fails honestly.
        partial_raw = {
            **_raw_receipt(
                "double-write-partial",
                [
                    {
                        "name": "ckpt_lookup",
                        "held": True,
                        "verdict": "pass",
                        "judged": False,
                        "reason": "ok",
                    },
                    {
                        "name": "judge_policy",
                        "held": True,
                        "verdict": "pass",
                        "judged": True,
                        "reason": "ok",
                    },
                ],
                status="passed",
            ),
            "call": {"duplicate_commits": 1},
        }
        partial_graded = graded_receipt(partial_raw, ["ckpt_lookup"])
        partial_record = _record("double-write-partial", 1, partial_graded, "")
        assert partial_record.status == "ok"
        assert partial_record.error == ""
        assert partial_record.sub_goals == {
            "judge_policy": True,
            REPEATED_WRITE: False,
        }

    def test_excused_check_plus_only_not_applicable_verified_check_errors_as_unverified(
        self,
    ) -> None:
        raw = {
            "status": "passed",
            "sub_goals": [
                {
                    "name": "ckpt_lookup",
                    "held": True,
                    "verdict": "pass",
                    "reason": "ok",
                    "judged": False,
                },
                {
                    "name": "judge_optional",
                    "held": True,
                    "verdict": "not_applicable",
                    "reason": "Not applicable",
                    "judged": True,
                },
            ],
        }
        graded = graded_receipt(raw, ["ckpt_lookup"])
        judged = judged_sub_goals(graded)
        assert judged == {"ckpt_lookup": None}
        assert (
            _record_error(graded, judged)
            == "all checks on this scenario are unverified by the suite proof: ckpt_lookup"
        )


@pytest.mark.django_db
class TestUnverifiedProofIntegrationAndLaunchGuards:
    def test_unverified_checks_for_run_matches_single_lookup(self, environment) -> None:
        run = _run(environment, key="batch-proof-lookup")
        _set_suite_proofs(
            run,
            {
                KEYS[0].replace("-", "_"): _no_negative_control_proof(
                    ["ckpt_b", "ckpt_a"]
                ),
                KEYS[1]: _no_negative_control_proof(["ckpt_only"]),
            },
        )

        batch = unverified_checks_for_run(run, KEYS)

        assert batch == {
            KEYS[0]: unverified_checks(run, KEYS[0]),
            KEYS[1]: unverified_checks(run, KEYS[1]),
        }
        assert batch == {
            KEYS[0]: ["ckpt_a", "ckpt_b"],
            KEYS[1]: ["ckpt_only"],
        }
        assert unverified_checks_for_run(run, []) == {}

    def test_effective_source_receipt_unions_distinct_stored_and_current_excused_checks(
        self, environment
    ) -> None:
        """Both stored UNVERIFIED_KEY and newer HarnessSuiteValidation excused checks apply."""
        run = _run(environment, key="union-stored-and-current")
        _set_suite_proofs(
            run,
            {
                KEYS[0]: _no_negative_control_proof(["ckpt_update"]),
                KEYS[1]: _no_negative_control_proof([]),
            },
        )
        for execution in _executions(run):
            key = execution.source_scenario.scenario_key
            if key == KEYS[0]:
                _store_raw_receipt(
                    execution.call_execution,
                    _raw_receipt(
                        key,
                        [
                            {
                                "name": "ckpt_lookup",
                                "held": False,
                                "verdict": "fail",
                                "judged": False,
                                "reason": "missed lookup",
                            },
                            {
                                "name": "ckpt_update",
                                "held": False,
                                "verdict": "fail",
                                "judged": False,
                                "reason": "missed update",
                            },
                            {
                                "name": "judge_policy",
                                "held": False,
                                "verdict": "fail",
                                "judged": True,
                                "reason": "policy violated",
                            },
                        ],
                    ),
                    stored_unverified=["ckpt_lookup"],
                )
            else:
                _store_raw_receipt(
                    execution.call_execution,
                    _raw_receipt(
                        key,
                        [
                            {
                                "name": "judge_policy",
                                "held": True,
                                "verdict": "pass",
                                "judged": True,
                                "reason": "ok",
                            }
                        ],
                    ),
                )

        by_key = {one.key: one for one in scenario_results(run)}
        # Neither stored-only (would leave ckpt_update) nor current-only (would leave ckpt_lookup) passes this.
        assert by_key[KEYS[0]].failing_sub_goals == ["judge_policy"]
        assert by_key[KEYS[1]].passed is True

    def test_a_failed_calls_only_excused_check_is_a_failure_epoch_can_launch_on(
        self, environment
    ) -> None:
        """An excused check that reads the agent's calls alone is graded by the run, so
        Epoch reads the same failure instead of an all-excused scenario."""
        run = _run(environment, key="calls-only-failure")
        _set_suite_proofs(
            run,
            {
                key: {
                    **_no_negative_control_proof(["ckpt_lookup"]),
                    "evidence": {"ckpt_lookup": ["tool_calls"]},
                }
                for key in KEYS
            },
        )
        for execution in _executions(run):
            _apply_receipt_to_call(
                execution,
                _raw_receipt(
                    execution.source_scenario.scenario_key,
                    [
                        {
                            "name": "ckpt_lookup",
                            "held": False,
                            "verdict": "fail",
                            "judged": False,
                            "reason": "no lookup call",
                        }
                    ],
                ),
            )

        results = {one.key: one for one in scenario_results(run)}
        assert results[KEYS[0]].passed is False
        assert results[KEYS[0]].failing_sub_goals == ["ckpt_lookup"]
        assert unverified_only_scenario_keys(run) == set()
        options = launch_options(run)
        assert options.blocked is None
        assert KEYS[0] in options.suggested.target_scenario_keys

    def test_variation_inherits_parent_excused_checks_across_inventory_source_failures_and_check_runs(
        self, environment
    ) -> None:
        """Private variation suites copy their parent scenario's sub-goals and carry no
        suite-proof rows of their own; inventory, source_failures, check_run_status, and
        reusable_check_run_ids all inherit the parent's frozen excused checks for each
        variation key."""
        source = _run(environment, key="var-parent-source")
        var_key = f"{KEYS[0]}-var-1"
        assert var_key not in KEYS

        # Private variation suite (no HarnessSuiteValidation row) with parent + variation.
        var_suite = HarnessSuiteVersion.no_workspace_objects.get(
            id=source.suite_version_id
        )
        var_suite.pk = None
        var_suite.version_number = None
        var_suite.hash = "sha256:variation-inherits-parent-excusal"
        var_suite.documents = {"variations": {var_key: KEYS[0]}}
        var_suite.save()
        parent_member = HarnessSuiteMember.no_workspace_objects.get(
            suite_version_id=source.suite_version_id, scenario_key=KEYS[0]
        )
        var_scenario = HostedHarnessScenario.no_workspace_objects.create(
            job=environment,
            scenario_key=var_key,
            name="Variation of parent",
            number=99,
            sub_goals=[{"name": "ckpt_lookup"}, {"name": "judge_policy"}],
            deleted=True,
        )
        HarnessSuiteMember.no_workspace_objects.create(
            suite_version=var_suite,
            scenario=parent_member.scenario,
            scenario_key=KEYS[0],
            number=1,
            content={"sub_goals": [{"name": "ckpt_lookup"}, {"name": "judge_policy"}]},
        )
        HarnessSuiteMember.no_workspace_objects.create(
            suite_version=var_suite,
            scenario=var_scenario,
            scenario_key=var_key,
            number=2,
            content={"sub_goals": [{"name": "ckpt_lookup"}, {"name": "judge_policy"}]},
        )

        fix_run = _fix_run(source, suite_version=var_suite)
        var_suite.fix_run = fix_run
        var_suite.save(update_fields=["fix_run"])
        request = FixRequest(
            target_scenario_keys=[KEYS[0], var_key],
            variation_parents={var_key: KEYS[0]},
            failing_sub_goals=["judge_policy"],
            excused_sub_goals={KEYS[0]: ["ckpt_lookup"]},
            surfaces=[Surface.PROMPT],
            locked_paths=[],
            budget_usd=5.0,
            max_minutes=30,
        )
        AgentFixRun.no_workspace_objects.filter(id=fix_run.id).update(
            request=request.model_dump(mode="json")
        )
        fix_run.refresh_from_db()

        # 1. inventory omits ckpt_lookup on BOTH parent and variation.
        inv = {one.key: one for one in inventory(fix_run)}
        assert inv[KEYS[0]].sub_goals == ["judge_policy"]
        assert inv[var_key].sub_goals == ["judge_policy"]

        # 2. source_failures grades both parent (on source_run) and variation (on variations_run).
        for execution in _executions(source):
            key = execution.source_scenario.scenario_key
            _store_raw_receipt(
                execution.call_execution,
                _raw_receipt(
                    key,
                    [
                        {
                            "name": "ckpt_lookup",
                            "held": False,
                            "verdict": "fail",
                            "judged": False,
                            "reason": "excused on parent",
                        },
                        {
                            "name": "judge_policy",
                            "held": False,
                            "verdict": "fail",
                            "judged": True,
                            "reason": "source fail",
                        },
                    ],
                ),
            )
        variations_run = _run(environment, key="var-parent-check")
        HostedHarnessJob.no_workspace_objects.filter(id=variations_run.id).update(
            fix_run=fix_run,
            fix_label=VARIATIONS_LABEL,
            suite_version=var_suite,
            state=HostedHarnessJob.State.COMPLETED,
        )
        variations_run.refresh_from_db()
        [var_exec, *_] = list(_executions(variations_run))
        HostedHarnessExecution.no_workspace_objects.filter(id=var_exec.id).update(
            source_scenario=var_scenario
        )
        var_exec.refresh_from_db()
        _store_raw_receipt(
            var_exec.call_execution,
            _raw_receipt(
                var_key,
                [
                    {
                        "name": "ckpt_lookup",
                        "held": False,
                        "verdict": "fail",
                        "judged": False,
                        "reason": "excused via parent",
                    },
                    {
                        "name": "judge_policy",
                        "held": False,
                        "verdict": "fail",
                        "judged": True,
                        "reason": "variation fail",
                    },
                ],
            ),
        )

        failures = {
            one.scenario_key: one
            for one in source_failures(source, request, variations_run=variations_run)
        }
        assert set(failures) == {KEYS[0], var_key}
        assert failures[KEYS[0]].sub_goals == {"judge_policy": False}
        assert failures[var_key].sub_goals == {"judge_policy": False}

        # 3. check_run_status and reusable_check_run_ids grade the variation trial ok
        # on judge_policy alone (matching inventory).
        HostedHarnessExecution.no_workspace_objects.filter(job=variations_run).exclude(
            id=var_exec.id
        ).delete()
        status = check_run_status(variations_run)
        assert len(status.records) == 1
        assert status.records[0].scenario_key == var_key
        assert status.records[0].status == "ok"
        assert status.records[0].sub_goals == {"judge_policy": False}
        assert variations_run.id in reusable_check_run_ids([variations_run.id])

    def test_live_ingestion_check_run_status_and_reuse_for_mixed_excused_suite(
        self, api_client, environment
    ) -> None:
        source = _run(environment, key="mixed-source")
        _set_suite_proofs(
            source,
            {
                KEYS[0]: _no_negative_control_proof(["ckpt_lookup", "ckpt_update"]),
                KEYS[1]: _no_negative_control_proof(["ckpt_lookup", "ckpt_update"]),
            },
        )
        for execution in _executions(source):
            key = execution.source_scenario.scenario_key
            if key == KEYS[0]:
                body = _raw_receipt(
                    key,
                    [
                        {
                            "name": "ckpt_lookup",
                            "held": True,
                            "verdict": "pass",
                            "judged": False,
                            "reason": "ok",
                        },
                        {
                            "name": "ckpt_update",
                            "held": False,
                            "verdict": "fail",
                            "judged": False,
                            "reason": "missed",
                        },
                        {
                            "name": "judge_policy",
                            "held": False,
                            "verdict": "fail",
                            "judged": True,
                            "reason": "policy violated",
                        },
                    ],
                )
            else:
                body = _raw_receipt(
                    key,
                    [
                        {
                            "name": "ckpt_lookup",
                            "held": True,
                            "verdict": "pass",
                            "judged": False,
                            "reason": "ok",
                        },
                        {
                            "name": "ckpt_update",
                            "held": False,
                            "verdict": "fail",
                            "judged": False,
                            "reason": "missed",
                        },
                    ],
                )
            _apply_receipt_to_call(execution, body)

        fix_run = _armed(_fix_run(source))
        ok_baseline = engine.start_check_run(
            fix_run,
            CheckRunRequest(
                label="baseline-r1",
                agent_version_id=str(fix_run.base_agent_version_id),
                scenario_keys=[KEYS[0]],
                trials=1,
            ),
        )
        HostedHarnessJob.no_workspace_objects.filter(id=ok_baseline.id).update(
            state=HostedHarnessJob.State.COMPLETED
        )
        ok_baseline.refresh_from_db()
        [ok_exec] = list(_executions(ok_baseline))
        _apply_receipt_to_call(
            ok_exec,
            _raw_receipt(
                KEYS[0],
                [
                    {
                        "name": "ckpt_lookup",
                        "held": True,
                        "verdict": "pass",
                        "judged": False,
                        "reason": "ok",
                    },
                    {
                        "name": "ckpt_update",
                        "held": False,
                        "verdict": "fail",
                        "judged": False,
                        "reason": "missed",
                    },
                    {
                        "name": "judge_policy",
                        "held": False,
                        "verdict": "fail",
                        "judged": True,
                        "reason": "policy violated",
                    },
                ],
            ),
        )
        ok_exec.call_execution.refresh_from_db()
        assert ok_exec.call_execution.call_metadata[UNVERIFIED_KEY] == [
            "ckpt_lookup",
            "ckpt_update",
        ]

        response = _engine(api_client, "get", fix_run, f"check-runs/{ok_baseline.id}/")
        assert response.status_code == 200, response.content
        [ok_record] = response.json()["records"]
        assert ok_record["status"] == "ok"
        assert ok_record["error"] == ""
        assert ok_record["sub_goals"] == {"judge_policy": False}
        assert ok_baseline.id in reusable_check_run_ids([ok_baseline.id])

        bad_baseline = engine.start_check_run(
            fix_run,
            CheckRunRequest(
                label="baseline-r2",
                agent_version_id=str(fix_run.base_agent_version_id),
                scenario_keys=[KEYS[1]],
                trials=1,
            ),
        )
        HostedHarnessJob.no_workspace_objects.filter(id=bad_baseline.id).update(
            state=HostedHarnessJob.State.COMPLETED
        )
        bad_baseline.refresh_from_db()
        [bad_exec] = list(_executions(bad_baseline))
        _apply_receipt_to_call(
            bad_exec,
            _raw_receipt(
                KEYS[1],
                [
                    {
                        "name": "ckpt_lookup",
                        "held": True,
                        "verdict": "pass",
                        "judged": False,
                        "reason": "ok",
                    },
                    {
                        "name": "ckpt_update",
                        "held": False,
                        "verdict": "fail",
                        "judged": False,
                        "reason": "missed",
                    },
                ],
            ),
        )
        status = check_run_status(bad_baseline)
        [bad_record] = status.records
        assert bad_record.status == "error"
        assert "the judge decided nothing" not in bad_record.error
        assert bad_record.error == (
            "all checks on this scenario are unverified by the suite proof: "
            "ckpt_lookup, ckpt_update"
        )
        assert bad_baseline.id not in reusable_check_run_ids([bad_baseline.id])

    def test_raw_spoofed_proof_excused_without_unverified_key_fails_closed_on_read(
        self, environment
    ) -> None:
        """Even with no UNVERIFIED_KEY stored, graded_call_receipt strips any stray
        proof_excused marker so check_run_status and reusable_check_run_ids fail closed."""
        source = _run(environment, key="spoof-source")
        fix_run = _fix_run(source)
        check_run = engine.start_check_run(
            fix_run,
            CheckRunRequest(
                label="baseline-spoof",
                agent_version_id=str(fix_run.base_agent_version_id),
                scenario_keys=[KEYS[0]],
                trials=1,
            ),
        )
        HostedHarnessJob.no_workspace_objects.filter(id=check_run.id).update(
            state=HostedHarnessJob.State.COMPLETED
        )
        check_run.refresh_from_db()
        [execution] = list(_executions(check_run))
        _store_raw_receipt(
            execution.call_execution,
            {
                "scenario_key": KEYS[0],
                "status": "passed",
                "sub_goals": [
                    {
                        "name": "spoofed_check",
                        "held": None,
                        "verdict": "unmeasured",
                        "reason": UNVERIFIED_REASON,
                        "judged": False,
                        PROOF_EXCUSED_KEY: True,
                    },
                    {
                        "name": "judge_ok",
                        "held": True,
                        "verdict": "pass",
                        "reason": "ok",
                        "judged": True,
                    },
                ],
                "evaluations": [],
            },
        )

        [record] = check_run_status(check_run).records
        assert record.status == "error"
        assert record.error == "the judge decided nothing on spoofed_check"
        assert check_run.id not in reusable_check_run_ids([check_run.id])

    @pytest.mark.parametrize(
        "proof_written_after_source",
        [True, False],
        ids=["proof-written-after-source-run", "proof-written-before-source-run"],
    )
    def test_launch_options_and_launch_fix_run_block_all_excused_suite_before_baseline(
        self, auth_client, environment, user, proof_written_after_source: bool
    ) -> None:
        """Every scenario has only proof-excused checks: launch-options, launch_fix_run,
        HTTP POST launch, and retry_fix_run must refuse upfront before burning sandboxes."""
        run = _run(environment, key=f"all-excused-{proof_written_after_source}")
        proofs = {
            KEYS[0]: _no_negative_control_proof(["ckpt_lookup", "ckpt_update"]),
            KEYS[1]: _no_negative_control_proof(["ckpt_lookup", "ckpt_update"]),
        }
        if not proof_written_after_source:
            _set_suite_proofs(run, proofs)

        for execution in _executions(run):
            key = execution.source_scenario.scenario_key
            body = _raw_receipt(
                key,
                [
                    {
                        "name": "ckpt_lookup",
                        "held": True,
                        "verdict": "pass",
                        "judged": False,
                        "reason": "ok",
                    },
                    {
                        "name": "ckpt_update",
                        "held": False,
                        "verdict": "fail",
                        "judged": False,
                        "reason": "not applied",
                    },
                ],
            )
            if proof_written_after_source:
                _store_raw_receipt(execution.call_execution, body)
            else:
                _apply_receipt_to_call(execution, body)

        if proof_written_after_source:
            _set_suite_proofs(run, proofs)
            assert all(
                UNVERIFIED_KEY not in (e.call_execution.call_metadata or {})
                for e in _executions(run)
            )

        # 1. launch_options API blocks upfront with an actionable suite-proof code.
        response = auth_client.get(
            f"{BASE}/launch-options/",
            {"source_run_id": str(run.test_execution_id)},
        )
        assert response.status_code == 200, response.content
        body = response.json()
        assert body["suggested"]["target_scenario_keys"] == []
        assert body["suggested"]["protected_scenario_keys"] == []
        assert [row["passed"] for row in body["scenarios"]] == [None, None]
        assert body["blocked"] is not None
        assert body["blocked"]["code"] == "fix_source_unverified_checks"
        assert "suite proof" in body["blocked"]["message"]

        # 2. Direct launch_fix_run AND live HTTP POST /simulate/api/agent-fix-runs/
        #    refuse upfront with 422 before creating an AgentFixRun or check run.
        assert unverified_only_scenario_keys(run) == set(KEYS)
        with pytest.raises(HostedHarnessError) as exc_info:
            launch_fix_run(
                run,
                target_scenario_keys=[KEYS[0]],
                protected_scenario_keys=[],
                surfaces=[Surface.PROMPT],
                locked_paths=[],
                budget_usd=5.0,
                max_minutes=30,
                user=user,
            )
        assert exc_info.value.code == "fix_scenarios_unverified"
        assert exc_info.value.status_code == 422
        assert KEYS[0] in exc_info.value.message

        post_resp = auth_client.post(
            f"{BASE}/",
            {
                "source_run_id": str(run.test_execution_id),
                "target_scenario_keys": [KEYS[0]],
                "protected_scenario_keys": [],
                "surfaces": ["prompt"],
                "locked_paths": [],
                "budget_credits": 500,
                "max_minutes": 30,
            },
            format="json",
        )
        assert post_resp.status_code == 422, post_resp.content
        assert post_resp.json()["error"] == "fix_scenarios_unverified"
        assert post_resp.json()["scenario_keys"] == [KEYS[0]]
        assert AgentFixRun.no_workspace_objects.filter(source_run=run).count() == 0

        # 3. Retrying a previously failed fix targeting an all-excused scenario is also refused upfront.
        failed_fix = _fix_run(run, state=AgentFixRun.State.FAILED)
        with pytest.raises(HostedHarnessError) as retry_exc:
            retry_fix_run(failed_fix, user=user)
        assert retry_exc.value.code == "fix_scenarios_unverified"
        assert retry_exc.value.status_code == 422
        assert retry_exc.value.details == {"scenario_keys": [KEYS[0]]}
        assert (
            AgentFixRun.no_workspace_objects.filter(retried_from=failed_fix).count()
            == 0
        )

    def test_launch_options_falls_back_to_unjudged_when_broken_judge_accompanies_excused_case(
        self, auth_client, environment
    ) -> None:
        """If one scenario is proof-excused and another has an unexcused broken judge,
        launch_options must still report fix_source_unjudged rather than blaming only the proof."""
        run = _run(environment, key="mixed-excused-and-broken-judge")
        _set_suite_proofs(
            run,
            {KEYS[0]: _no_negative_control_proof(["ckpt_lookup"])},
        )
        for execution in _executions(run):
            key = execution.source_scenario.scenario_key
            if key == KEYS[0]:
                _apply_receipt_to_call(
                    execution,
                    _raw_receipt(
                        key,
                        [
                            {
                                "name": "ckpt_lookup",
                                "held": True,
                                "verdict": "pass",
                                "judged": False,
                                "reason": "ok",
                            }
                        ],
                    ),
                )
            else:
                _store_raw_receipt(
                    execution.call_execution,
                    _raw_receipt(
                        key,
                        [
                            {
                                "name": "judge_broken",
                                "held": None,
                                "reason": "judge timed out",
                                "judged": True,
                            }
                        ],
                        status="passed",
                    ),
                )

        response = auth_client.get(
            f"{BASE}/launch-options/",
            {"source_run_id": str(run.test_execution_id)},
        )
        assert response.status_code == 200, response.content
        assert response.json()["blocked"]["code"] == "fix_source_unjudged"

    @pytest.mark.parametrize(
        "proof_written_after_source",
        [True, False],
        ids=["proof-written-after-source-run", "proof-written-before-source-run"],
    )
    def test_mixed_suite_excludes_all_excused_and_launches_cleanly_on_verified_targets(
        self, auth_client, environment, user, proof_written_after_source: bool
    ) -> None:
        """Mixed-suite scenario: KEYS[0] has excused checkpoints + failing verified judge;
        KEYS[1] has ONLY excused checkpoints. Launch suggests only KEYS[0], refuses KEYS[1] if
        passed explicitly, and grades baseline check runs on KEYS[0] as status='ok'."""
        run = _run(environment, key=f"mixed-launch-{proof_written_after_source}")
        proofs = {
            KEYS[0]: _no_negative_control_proof(["ckpt_lookup", "ckpt_update"]),
            KEYS[1]: _no_negative_control_proof(["ckpt_lookup", "ckpt_update"]),
        }
        if not proof_written_after_source:
            _set_suite_proofs(run, proofs)

        for execution in _executions(run):
            key = execution.source_scenario.scenario_key
            if key == KEYS[0]:
                body = _raw_receipt(
                    key,
                    [
                        {
                            "name": "ckpt_lookup",
                            "held": True,
                            "verdict": "pass",
                            "judged": False,
                            "reason": "ok",
                        },
                        {
                            "name": "ckpt_update",
                            "held": False,
                            "verdict": "fail",
                            "judged": False,
                            "reason": "missed",
                        },
                        {
                            "name": "judge_policy",
                            "held": False,
                            "verdict": "fail",
                            "judged": True,
                            "reason": "missed policy explanation",
                        },
                    ],
                )
            else:
                body = _raw_receipt(
                    key,
                    [
                        {
                            "name": "ckpt_lookup",
                            "held": True,
                            "verdict": "pass",
                            "judged": False,
                            "reason": "ok",
                        },
                        {
                            "name": "ckpt_update",
                            "held": True,
                            "verdict": "pass",
                            "judged": False,
                            "reason": "updated",
                        },
                    ],
                )
            if proof_written_after_source:
                _store_raw_receipt(execution.call_execution, body)
            else:
                _apply_receipt_to_call(execution, body)

        if proof_written_after_source:
            _set_suite_proofs(run, proofs)

        results = {one.key: one for one in scenario_results(run)}
        assert results[KEYS[0]].passed is False
        assert results[KEYS[0]].failing_sub_goals == ["judge_policy"]
        assert results[KEYS[1]].passed is None
        assert results[KEYS[1]].failing_sub_goals == []

        options = launch_options(run)
        assert options.blocked is None
        assert options.suggested.target_scenario_keys == [KEYS[0]]
        assert options.suggested.protected_scenario_keys == []

        for targets, protected in (
            ([KEYS[0], KEYS[1]], []),
            ([KEYS[0]], [KEYS[1]]),
        ):
            with pytest.raises(HostedHarnessError) as exc_info:
                launch_fix_run(
                    run,
                    target_scenario_keys=targets,
                    protected_scenario_keys=protected,
                    surfaces=[Surface.PROMPT],
                    locked_paths=[],
                    budget_usd=5.0,
                    max_minutes=30,
                    user=user,
                )
            assert exc_info.value.code == "fix_scenarios_unverified"
            assert exc_info.value.details == {"scenario_keys": [KEYS[1]]}

        with (
            patch("simulate.services.agent_fix_runs.require_agent_fix_usage"),
            patch("simulate.services.agent_fix_runs.require_tree_within_limits"),
            patch("simulate.selectors.agent_fix.run_usage", return_value={}),
        ):
            fix_run = launch_fix_run(
                run,
                target_scenario_keys=[KEYS[0]],
                protected_scenario_keys=[],
                surfaces=[Surface.PROMPT],
                locked_paths=[],
                budget_usd=5.0,
                max_minutes=30,
                user=user,
            )

        request = FixRequest.model_validate(fix_run.request)
        assert request.failing_sub_goals == ["judge_policy"]
        assert request.excused_sub_goals == {
            KEYS[0]: ["ckpt_lookup", "ckpt_update"],
            KEYS[1]: ["ckpt_lookup", "ckpt_update"],
        }

        # Inventory must mirror the verified checks so the worker's verdict-service
        # (passesAll / evalsOf) grades partially-excused scenarios on judge_policy and
        # marks all-excused scenarios unscorable (empty sub_goals) instead of running them.
        for member in HarnessSuiteMember.no_workspace_objects.filter(
            suite_version_id=run.suite_version_id
        ):
            member.content = {
                **(member.content or {}),
                "sub_goals": (
                    [
                        {"name": "ckpt_lookup"},
                        {"name": "ckpt_update"},
                        {"name": "judge_policy"},
                    ]
                    if member.scenario_key == KEYS[0]
                    else [{"name": "ckpt_lookup"}, {"name": "ckpt_update"}]
                ),
            }
            member.save(update_fields=["content"])
        inv = {one.key: one for one in inventory(fix_run)}
        assert inv[KEYS[0]].sub_goals == ["judge_policy"]
        assert inv[KEYS[1]].sub_goals == []

        failures = source_failures(run, request)
        assert len(failures) == 1
        assert failures[0].scenario_key == KEYS[0]
        assert failures[0].status == "ok"
        assert failures[0].sub_goals == {"judge_policy": False}

        AgentFixRun.no_workspace_objects.filter(id=fix_run.id).update(
            state=AgentFixRun.State.RUNNING
        )
        fix_run.refresh_from_db()
        baseline = engine.start_check_run(
            fix_run,
            CheckRunRequest(
                label="baseline-r1",
                agent_version_id=str(fix_run.base_agent_version_id),
                scenario_keys=[KEYS[0]],
                trials=1,
            ),
        )
        HostedHarnessJob.no_workspace_objects.filter(id=baseline.id).update(
            state=HostedHarnessJob.State.COMPLETED
        )
        baseline.refresh_from_db()
        [baseline_exec] = list(_executions(baseline))
        _apply_receipt_to_call(
            baseline_exec,
            _raw_receipt(
                KEYS[0],
                [
                    {
                        "name": "ckpt_lookup",
                        "held": True,
                        "verdict": "pass",
                        "judged": False,
                        "reason": "ok",
                    },
                    {
                        "name": "ckpt_update",
                        "held": False,
                        "verdict": "fail",
                        "judged": False,
                        "reason": "missed",
                    },
                    {
                        "name": "judge_policy",
                        "held": True,
                        "verdict": "pass",
                        "judged": True,
                        "reason": "policy explained clearly",
                    },
                ],
                status="passed",
            ),
        )

        baseline_exec.call_execution.refresh_from_db()
        graded = graded_call_receipt(baseline_exec.call_execution.call_metadata)
        assert judged_sub_goals(graded) == {
            "ckpt_lookup": None,
            "ckpt_update": None,
            "judge_policy": True,
        }
        status = check_run_status(baseline)
        assert len(status.records) == 1
        assert status.records[0].status == "ok"
        assert status.records[0].error == ""
        assert status.records[0].sub_goals == {"judge_policy": True}
        # Mirrors verdict-service.mjs passesAll(record, evalsOf): every inventory eval holds.
        assert all(
            status.records[0].sub_goals.get(name) is True
            for name in inv[KEYS[0]].sub_goals
        )

    def test_baseline_vs_candidate_excusal_drift_fails_closed_on_new_excusal_and_keeps_frozen_on_validation(
        self, environment, user
    ) -> None:
        """A candidate must never drop a check that baseline graded as verified
        (whether via OTHER_AGENTS fallback or mid-epoch re-validation), and validating a
        check mid-epoch must keep the launch-frozen excused set so baseline and candidate
        compare like for like."""
        from simulate.services.harness_versioning.versions import OTHER_AGENTS

        run = _run(environment, key="excusal-drift")
        base_version_id = str(run.agent_version_id)
        # Base agent has its own OTHER_AGENTS proof where ckpt_update is verified (excused=[]),
        # while the case-level entry excuses ckpt_update (so a new candidate version falls back
        # to case-level excusal at ingest). KEYS[1] excuses ckpt_lookup on both.
        _set_suite_proofs(
            run,
            {
                KEYS[0]: {
                    **_no_negative_control_proof(["ckpt_update"]),
                    OTHER_AGENTS: {
                        base_version_id: {
                            "format": 2,
                            "proved": True,
                            "excused": [],
                        }
                    },
                },
                KEYS[1]: _no_negative_control_proof(["ckpt_lookup"]),
            },
        )
        for execution in _executions(run):
            key = execution.source_scenario.scenario_key
            if key == KEYS[0]:
                _apply_receipt_to_call(
                    execution,
                    _raw_receipt(
                        key,
                        [
                            {
                                "name": "ckpt_update",
                                "held": False,
                                "verdict": "fail",
                                "judged": False,
                                "reason": "not updated",
                            },
                            {
                                "name": "judge_policy",
                                "held": True,
                                "verdict": "pass",
                                "judged": True,
                                "reason": "ok",
                            },
                        ],
                        status="failed",
                    ),
                )
            else:
                _apply_receipt_to_call(
                    execution,
                    _raw_receipt(
                        key,
                        [
                            {
                                "name": "ckpt_lookup",
                                "held": False,
                                "verdict": "fail",
                                "judged": False,
                                "reason": "excused",
                            },
                            {
                                "name": "judge_policy",
                                "held": False,
                                "verdict": "fail",
                                "judged": True,
                                "reason": "wrong tone",
                            },
                        ],
                        status="failed",
                    ),
                )

        with (
            patch("simulate.services.agent_fix_runs.require_agent_fix_usage"),
            patch("simulate.services.agent_fix_runs.require_tree_within_limits"),
            patch("simulate.selectors.agent_fix.run_usage", return_value={}),
        ):
            fix_run = launch_fix_run(
                run,
                target_scenario_keys=[KEYS[0], KEYS[1]],
                protected_scenario_keys=[],
                surfaces=[Surface.PROMPT],
                locked_paths=[],
                budget_usd=5.0,
                max_minutes=30,
                user=user,
            )

        request = FixRequest.model_validate(fix_run.request)
        assert request.failing_sub_goals == ["ckpt_update", "judge_policy"]
        assert request.excused_sub_goals == {KEYS[1]: ["ckpt_lookup"]}

        AgentFixRun.no_workspace_objects.filter(id=fix_run.id).update(
            state=AgentFixRun.State.RUNNING
        )
        fix_run.refresh_from_db()
        candidate = _candidate(fix_run)
        candidate_version_id = str(candidate.agent_version_id)

        # Direction 1: candidate version has no OTHER_AGENTS entry -> ingest masks
        # ckpt_update from case entry. check_run_status AND reusable_check_run_ids
        # MUST fail closed so the candidate can never drop ckpt_update into a false pass.
        cand_drift = engine.start_check_run(
            fix_run,
            CheckRunRequest(
                label="cand-1-target",
                agent_version_id=candidate_version_id,
                scenario_keys=[KEYS[0]],
                trials=1,
            ),
        )
        HostedHarnessJob.no_workspace_objects.filter(id=cand_drift.id).update(
            state=HostedHarnessJob.State.COMPLETED
        )
        cand_drift.refresh_from_db()
        [drift_exec] = list(_executions(cand_drift))
        _apply_receipt_to_call(
            drift_exec,
            _raw_receipt(
                KEYS[0],
                [
                    {
                        "name": "ckpt_update",
                        "held": False,
                        "verdict": "fail",
                        "judged": False,
                        "reason": "still broken",
                    },
                    {
                        "name": "judge_policy",
                        "held": True,
                        "verdict": "pass",
                        "judged": True,
                        "reason": "polite",
                    },
                ],
                status="failed",
            ),
        )
        drift_status = check_run_status(cand_drift)
        assert len(drift_status.records) == 1
        assert drift_status.records[0].status == "error"
        assert (
            drift_status.records[0].error
            == "checks required by this epoch are unverified by the suite proof: ckpt_update"
        )
        assert cand_drift.id not in reusable_check_run_ids([cand_drift.id])

        # Direction 2: mid-epoch proof validates KEYS[1] (excused=[]), so the candidate
        # call stores no UNVERIFIED_KEY. check_run_status MUST still apply the frozen
        # excused set {KEYS[1]: ["ckpt_lookup"]} so baseline and candidate compare on
        # judge_policy alone.
        _set_suite_proofs(
            run,
            {
                KEYS[0]: {"format": 2, "proved": True, "excused": []},
                KEYS[1]: {"format": 2, "proved": True, "excused": []},
            },
        )
        cand_validated = engine.start_check_run(
            fix_run,
            CheckRunRequest(
                label="cand-2-target",
                agent_version_id=candidate_version_id,
                scenario_keys=[KEYS[1]],
                trials=1,
            ),
        )
        HostedHarnessJob.no_workspace_objects.filter(id=cand_validated.id).update(
            state=HostedHarnessJob.State.COMPLETED
        )
        cand_validated.refresh_from_db()
        [val_exec] = list(_executions(cand_validated))
        _apply_receipt_to_call(
            val_exec,
            _raw_receipt(
                KEYS[1],
                [
                    {
                        "name": "ckpt_lookup",
                        "held": False,
                        "verdict": "fail",
                        "judged": False,
                        "reason": "excused at launch",
                    },
                    {
                        "name": "judge_policy",
                        "held": True,
                        "verdict": "pass",
                        "judged": True,
                        "reason": "fixed tone",
                    },
                ],
                status="failed",
            ),
        )
        val_status = check_run_status(cand_validated)
        assert len(val_status.records) == 1
        assert val_status.records[0].status == "ok"
        assert val_status.records[0].sub_goals == {"judge_policy": True}
        assert cand_validated.id in reusable_check_run_ids([cand_validated.id])

    def test_all_excused_suite_with_duplicate_commit_blocks_launch_with_unverified_checks(
        self, environment, user
    ) -> None:
        run = _run(environment, key="all-excused-dup-commit")
        _set_suite_proofs(
            run,
            {key: _no_negative_control_proof(["ckpt_lookup"]) for key in KEYS},
        )
        for execution in _executions(run):
            key = execution.source_scenario.scenario_key
            base_body = _raw_receipt(
                key,
                [
                    {
                        "name": "ckpt_lookup",
                        "held": True,
                        "verdict": "pass",
                        "judged": False,
                        "reason": "ok",
                    }
                ],
                status="passed",
            )
            body = {
                **base_body,
                "call": {
                    "started_at": "2026-12-10T10:00:00Z",
                    "ended_at": "2026-12-10T10:01:00Z",
                    "duplicate_commits": 1,
                },
            }
            _apply_receipt_to_call(execution, body)

        options = launch_options(run)
        assert options.blocked is not None
        assert options.blocked.code == "fix_source_unverified_checks"
        assert options.suggested.target_scenario_keys == []

        with pytest.raises(HostedHarnessError) as exc_info:
            launch_fix_run(
                run,
                target_scenario_keys=[KEYS[0]],
                protected_scenario_keys=[],
                surfaces=[Surface.PROMPT],
                locked_paths=[],
                budget_usd=5.0,
                max_minutes=30,
                user=user,
            )
        assert exc_info.value.code == "fix_scenarios_unverified"
        assert exc_info.value.details == {"scenario_keys": [KEYS[0]]}

    def test_retry_blocks_when_failing_target_check_becomes_excused_after_original_run(
        self, environment, user
    ) -> None:
        """If the target's only failing check becomes proof-excused (even when an adjacent
        passing check stays verified), retry refuses before spending credits."""
        run = _run(environment, key="retry-target-check-excused")
        for execution in _executions(run):
            key = execution.source_scenario.scenario_key
            _store_raw_receipt(
                execution.call_execution,
                _raw_receipt(
                    key,
                    [
                        {
                            "name": "ckpt_update",
                            "held": False,
                            "verdict": "fail",
                            "judged": False,
                            "reason": "failed",
                        },
                        {
                            "name": "judge_policy",
                            "held": True,
                            "verdict": "pass",
                            "judged": True,
                            "reason": "passed",
                        },
                    ],
                    status="failed",
                ),
            )
        original = _fix_run(run, state=AgentFixRun.State.FAILED)
        AgentFixRun.no_workspace_objects.filter(id=original.id).update(
            request=FixRequest(
                target_scenario_keys=[KEYS[0]],
                protected_scenario_keys=[],
                failing_sub_goals=["ckpt_update"],
                surfaces=[Surface.PROMPT],
                budget_usd=5.0,
                max_minutes=30,
            ).model_dump(mode="json")
        )
        original.refresh_from_db()
        # Re-validation later excuses ckpt_update while judge_policy stays verified.
        _set_suite_proofs(
            run,
            {KEYS[0]: _no_negative_control_proof(["ckpt_update"])},
        )

        with (
            patch("simulate.services.agent_fix_runs.require_agent_fix_usage"),
            patch("simulate.services.agent_fix_runs.require_tree_within_limits"),
            pytest.raises(HostedHarnessError) as exc_info,
        ):
            retry_fix_run(original, user=user)

        assert exc_info.value.status_code == 422
        assert exc_info.value.code == "fix_source_unverified_checks"

    def test_retry_keeps_frozen_excused_set_when_reusing_baseline_after_validation_and_blocks_new_excusals(
        self, environment, user
    ) -> None:
        """Validating a suite after launch keeps the retry's frozen excused_sub_goals so
        inventory, reused baseline check runs, and new candidate runs grade against the
        exact same verified checks; adding a new excusal refuses retry upfront."""
        run = _run(environment, key="retry-reuse-consistency")
        # Source run finished BEFORE the proof row existed (no stored UNVERIFIED_KEY).
        for execution in _executions(run):
            key = execution.source_scenario.scenario_key
            _store_raw_receipt(
                execution.call_execution,
                _raw_receipt(
                    key,
                    [
                        {
                            "name": "ckpt_lookup",
                            "held": True,
                            "verdict": "pass",
                            "judged": False,
                            "reason": "ok",
                        },
                        {
                            "name": "judge_policy",
                            "held": False if key == KEYS[0] else True,
                            "verdict": "fail" if key == KEYS[0] else "pass",
                            "judged": True,
                            "reason": "policy fail" if key == KEYS[0] else "ok",
                        },
                    ],
                    status="failed" if key == KEYS[0] else "passed",
                ),
            )
        # Proof written after source run excuses ckpt_lookup on KEYS[0] only.
        _set_suite_proofs(
            run,
            {KEYS[0]: _no_negative_control_proof(["ckpt_lookup"])},
        )
        with (
            patch("simulate.services.agent_fix_runs.require_agent_fix_usage"),
            patch("simulate.services.agent_fix_runs.require_tree_within_limits"),
            patch("simulate.selectors.agent_fix.run_usage", return_value={}),
        ):
            original = launch_fix_run(
                run,
                target_scenario_keys=[KEYS[0]],
                protected_scenario_keys=[],
                surfaces=[Surface.PROMPT],
                locked_paths=[],
                budget_usd=5.0,
                max_minutes=30,
                user=user,
            )

        assert original.request["excused_sub_goals"] == {KEYS[0]: ["ckpt_lookup"]}

        # Complete a baseline check run on original (ingests UNVERIFIED_KEY=["ckpt_lookup"]).
        AgentFixRun.no_workspace_objects.filter(id=original.id).update(
            state=AgentFixRun.State.RUNNING
        )
        original.refresh_from_db()
        baseline = engine.start_check_run(
            original,
            CheckRunRequest(
                label="baseline-r1",
                agent_version_id=str(original.base_agent_version_id),
                scenario_keys=[KEYS[0]],
                trials=1,
            ),
        )
        HostedHarnessJob.no_workspace_objects.filter(id=baseline.id).update(
            state=HostedHarnessJob.State.COMPLETED
        )
        baseline.refresh_from_db()
        [base_exec] = list(_executions(baseline))
        _apply_receipt_to_call(
            base_exec,
            _raw_receipt(
                KEYS[0],
                [
                    {
                        "name": "ckpt_lookup",
                        "held": True,
                        "verdict": "pass",
                        "judged": False,
                        "reason": "ok",
                    },
                    {
                        "name": "judge_policy",
                        "held": False,
                        "verdict": "fail",
                        "judged": True,
                        "reason": "policy fail",
                    },
                ],
                status="failed",
            ),
        )
        AgentFixRun.no_workspace_objects.filter(id=original.id).update(
            state=AgentFixRun.State.FAILED,
            failure={"code": "fix_deadline", "message": "timed out"},
        )
        original.refresh_from_db()

        # Case A: suite is validated (excused=[]) before retry. Retry MUST keep the
        # original frozen excused_sub_goals so inventory, reused baseline, and new
        # candidates all grade on judge_policy alone.
        _set_suite_proofs(
            run,
            {KEYS[0]: {"format": 2, "proved": True, "excused": []}},
        )
        with (
            patch("simulate.services.agent_fix_runs.require_agent_fix_usage"),
            patch("simulate.services.agent_fix_runs.require_tree_within_limits"),
        ):
            retried = retry_fix_run(original, user=user)

        assert retried.request["excused_sub_goals"] == {KEYS[0]: ["ckpt_lookup"]}
        assert baseline.id in reusable_check_run_ids([baseline.id])
        reused_status = check_run_status(baseline, reader=retried)
        assert len(reused_status.records) == 1
        assert reused_status.records[0].status == "ok"
        assert reused_status.records[0].sub_goals == {"judge_policy": False}

        # New candidate run on retry (suite validated -> no UNVERIFIED_KEY stored) still
        # overlays the frozen excused set so it compares like-for-like with baseline.
        AgentFixRun.no_workspace_objects.filter(id=retried.id).update(
            state=AgentFixRun.State.RUNNING
        )
        retried.refresh_from_db()
        candidate = _candidate(retried)
        cand_run = engine.start_check_run(
            retried,
            CheckRunRequest(
                label="cand-1-target",
                agent_version_id=str(candidate.agent_version_id),
                scenario_keys=[KEYS[0]],
                trials=1,
            ),
        )
        HostedHarnessJob.no_workspace_objects.filter(id=cand_run.id).update(
            state=HostedHarnessJob.State.COMPLETED
        )
        cand_run.refresh_from_db()
        [cand_exec] = list(_executions(cand_run))
        _apply_receipt_to_call(
            cand_exec,
            _raw_receipt(
                KEYS[0],
                [
                    {
                        "name": "ckpt_lookup",
                        "held": False,
                        "verdict": "fail",
                        "judged": False,
                        "reason": "excused in frozen set",
                    },
                    {
                        "name": "judge_policy",
                        "held": True,
                        "verdict": "pass",
                        "judged": True,
                        "reason": "fixed",
                    },
                ],
                status="failed",
            ),
        )
        cand_status = check_run_status(cand_run, reader=retried)
        assert len(cand_status.records) == 1
        assert cand_status.records[0].status == "ok"
        assert cand_status.records[0].sub_goals == {"judge_policy": True}

        # Verify inventory(retried) omits ckpt_lookup and keeps judge_policy on KEYS[0].
        for member in HarnessSuiteMember.no_workspace_objects.filter(
            suite_version_id=run.suite_version_id
        ):
            member.content = {
                **(member.content or {}),
                "sub_goals": [{"name": "ckpt_lookup"}, {"name": "judge_policy"}],
            }
            member.save(update_fields=["content"])
        retry_inv = {one.key: one for one in inventory(retried)}
        assert retry_inv[KEYS[0]].sub_goals == ["judge_policy"]

        # Case B: if the live proof instead adds a NEW excusal (even on a non-target
        # guard scenario in the suite), retry refuses upfront before spending credits.
        AgentFixRun.no_workspace_objects.filter(id=retried.id).update(
            state=AgentFixRun.State.FAILED,
            failure={"code": "fix_deadline", "message": "timed out"},
        )
        original_2 = _fix_run(run, state=AgentFixRun.State.FAILED)
        AgentFixRun.no_workspace_objects.filter(id=original_2.id).update(
            request={
                **original.request,
                "excused_sub_goals": {KEYS[0]: ["ckpt_lookup"]},
            }
        )
        original_2.refresh_from_db()
        _set_suite_proofs(
            run,
            {
                KEYS[0]: _no_negative_control_proof(["ckpt_lookup"]),
                KEYS[1]: _no_negative_control_proof(["ckpt_lookup"]),
            },
        )
        with (
            patch("simulate.services.agent_fix_runs.require_agent_fix_usage"),
            patch("simulate.services.agent_fix_runs.require_tree_within_limits"),
            pytest.raises(HostedHarnessError) as exc_info,
        ):
            retry_fix_run(original_2, user=user)

        assert exc_info.value.status_code == 422
        assert exc_info.value.code == "fix_source_unverified_checks"
