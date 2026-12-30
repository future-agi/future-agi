"""Unanswered calls receive no passing verdict on any read model, tally, or export."""

from __future__ import annotations

import uuid
from datetime import timedelta

import pytest
from django.test import override_settings
from django.utils import timezone

from model_hub.models.evals_metric import EvalTemplate
from simulate.models import (
    CallExecution,
    EvidenceImport,
    EvidenceImportCase,
    EvidenceReproduceRun,
    HostedHarnessAttempt,
    HostedHarnessConversation,
    HostedHarnessExecution,
    HostedHarnessJob,
    HostedHarnessReceipt,
    HostedHarnessScenario,
    RunTest,
    Scenarios,
    SimulateEvalConfig,
    TestExecution,
)
from simulate.selectors.held_back import verify_result
from simulate.serializers.test_execution import CallExecutionDetailSerializer
from simulate.services.call_rerun import clear_call_for_rerun
from simulate.services.evidence_reproduce import _settle_chunk
from simulate.services.harness_environment import _receipts, _results, _status_of
from simulate.services.harness_provider import _scenario_status
from simulate.services.harness_worker_states import ATTEMPTS_KEY
from simulate.services.hosted_harness import update_execution_counts
from simulate.services.hosted_harness_conversation import conversation_runs
from simulate.services.hosted_harness_ingestion import (
    PROOF_EXCUSED_KEY,
    UNVERIFIED_KEY,
    graded_call_receipt,
    live_web_run_metrics,
    live_web_run_metrics_from_rows,
    withheld_receipt_evaluations,
    withheld_sub_goals,
)
from simulate.services.run_dashboard_v3 import dashboard_call_rows
from simulate.services.run_export import _call_export_outcome
from simulate.services.run_outcome import (
    NO_SCORE,
    receipt_outcome_counts,
    receipt_outcome_expressions,
)
from simulate.services.run_results_v3 import (
    build_call_rows,
    call_outcome,
    receipt_sub_goals,
)
from simulate.services.run_results_v3_page import _call_values
from simulate.services.run_results_v3_queries import (
    build_run_comparison,
    run_calls_queryset,
)
from simulate.services.run_results_v3_scan import scan_call_values, scan_run_verdicts
from simulate.services.run_results_v3_scoring import live_eval_specs
from simulate.tasks.alk_sim import _format_expected_checks
from simulate.utils.processing_outcomes import (
    HARNESS_VERDICT_WITHHELD_KEY,
    SILENT_AGENT_SKIP_REASON,
    set_processing_skip_metadata,
)

KEY = "scenario-one"


@pytest.fixture
def run(organization, workspace):
    run_test = RunTest.objects.create(
        name="Silent run", organization=organization, workspace=workspace
    )
    execution = TestExecution.objects.create(
        run_test=run_test, status=TestExecution.ExecutionStatus.COMPLETED
    )
    scenario = Scenarios.objects.create(
        name="Silent scenario",
        source="test",
        scenario_type=Scenarios.ScenarioTypes.SCRIPT,
        organization=organization,
        workspace=workspace,
    )
    return execution, scenario


def _sealed_pass(
    *,
    skipped=False,
    reason=SILENT_AGENT_SKIP_REASON,
    status="passed",
    sub_goals=None,
    evaluations=None,
):
    metadata = {
        "harness_scenario_key": KEY,
        "harness_outcome_status": status,
        "hosted_harness_receipt": {
            "scenario_key": KEY,
            "status": status,
            "sub_goals": (
                sub_goals
                if sub_goals is not None
                else [{"name": "booked", "held": True}]
            ),
            "evaluations": evaluations if evaluations is not None else [],
        },
    }
    if skipped:
        metadata = set_processing_skip_metadata(metadata, skipped=True, reason=reason)
        metadata[HARNESS_VERDICT_WITHHELD_KEY] = reason == SILENT_AGENT_SKIP_REASON
    return metadata


def _call(execution, scenario, metadata, *, eval_outputs=None, **fields):
    return CallExecution.objects.create(
        test_execution=execution,
        scenario=scenario,
        status=fields.pop("status", "completed"),
        started_at=fields.pop("started_at", timezone.now()),
        call_metadata=metadata,
        eval_outputs=eval_outputs if eval_outputs is not None else {},
        **fields,
    )


def _hosted_job(
    execution,
    organization,
    workspace,
    *,
    state="completed",
    link_execution=True,
):
    now = timezone.now()
    job = HostedHarnessJob.no_workspace_objects.create(
        organization=organization,
        workspace=workspace,
        run_test=execution.run_test,
        test_execution=execution if link_execution else None,
        run_id=uuid.uuid4(),
        idempotency_key=uuid.uuid4().hex,
        request_digest=uuid.uuid4().hex,
        schema_version="1.6",
        payload={},
        scenario_count=1,
        current_attempt_number=1,
        seed=1,
        artifact_level="standard",
        max_artifact_bytes=1024,
        deadline_at=now + timedelta(hours=1),
        state=state,
    )
    attempt = HostedHarnessAttempt.no_workspace_objects.create(
        job=job,
        attempt_number=1,
        token_hash=uuid.uuid4().hex + uuid.uuid4().hex,
        fence_hash=uuid.uuid4().hex + uuid.uuid4().hex,
        expires_at=now + timedelta(hours=1),
        state=HostedHarnessAttempt.State.COMPLETED,
    )
    return job, attempt


def _required_eval_config(run_test, *, name="policy", required=True):
    template = EvalTemplate.objects.create(
        name=f"{name.lower()}-{uuid.uuid4().hex[:6]}",
        organization=run_test.organization,
        workspace=run_test.workspace,
        owner="user",
        eval_type="llm",
        output_type_normalized="pass_fail",
    )
    return SimulateEvalConfig.objects.create(
        name=name,
        eval_template=template,
        run_test=run_test,
        config={"required": required},
    )


@pytest.mark.django_db
class TestFourWayOutcomeParity:
    @pytest.mark.parametrize("required_rule", [False, True])
    @pytest.mark.parametrize(
        "harness_status",
        [None, "", "passed", "failed", "no_score", "inconclusive", "errored"],
    )
    @pytest.mark.parametrize("withheld", [False, True])
    @pytest.mark.parametrize("eval_state", ["none", "passed", "failed"])
    def test_all_four_outcome_copies_agree_across_matrix(
        self, run, required_rule, harness_status, withheld, eval_state
    ):
        execution, scenario = run
        config = _required_eval_config(execution.run_test, required=required_rule)
        metadata: dict = {}
        if harness_status is not None:
            metadata["harness_outcome_status"] = harness_status
        if withheld:
            metadata[HARNESS_VERDICT_WITHHELD_KEY] = True
        outputs = {}
        if eval_state == "passed":
            outputs[str(config.id)] = {
                "name": config.name,
                "status": "completed",
                "output": "Passed",
            }
        elif eval_state == "failed":
            outputs[str(config.id)] = {
                "name": config.name,
                "status": "completed",
                "output": "Failed",
            }
        call = _call(execution, scenario, metadata, eval_outputs=outputs)

        with override_settings(HARNESS_EVAL_SUGGESTIONS_ENABLED=required_rule):
            live = live_eval_specs(execution.run_test_id)
            configs = {eid: item.config for eid, item in live.items()}
            specs = {eid: item.spec for eid, item in live.items()}

            py_outcome = call_outcome(call, configs, specs)
            orm_outcome = (
                run_calls_queryset(execution)
                .values_list("result_outcome", flat=True)
                .get()
            )
            scanned = scan_call_values(execution, [], "-started_at")
            scan_outcome = scanned[0]["result_outcome"]
            verdicts = scan_run_verdicts([execution])[execution.id]
            verdict_outcomes = [
                outcome
                for items in verdicts["scenario_outcomes"].values()
                for outcome in items
            ]

        assert orm_outcome == py_outcome
        assert scan_outcome == py_outcome
        assert verdict_outcomes == [py_outcome]
        if withheld and py_outcome == "passed":
            pytest.fail(
                f"Withheld call resolved to passed: required={required_rule} "
                f"harness_status={harness_status!r} eval_state={eval_state}"
            )
        if eval_state == "failed" and harness_status != "errored":
            assert py_outcome == "failed"


@pytest.mark.django_db
class TestPgThreeValuedNullSafety:
    """Every JSONB withheld check must keep answered calls whose metadata omits the key."""

    def test_update_execution_counts_keeps_answered_null_and_guards_scenario_fallback(
        self, run, organization, workspace
    ):
        execution, scenario = run
        job, attempt = _hosted_job(execution, organization, workspace)

        # 1. Execution-linked answered call omitting harness_verdict_withheld, even when
        #    its registration's older call_execution has harness_verdict_withheld=True.
        stale_reg_call = _call(
            execution,
            scenario,
            {"harness_outcome_status": "passed", HARNESS_VERDICT_WITHHELD_KEY: True},
        )
        answered_exec_call = _call(
            execution, scenario, {"harness_outcome_status": "passed"}
        )
        reg_exec = HostedHarnessScenario.no_workspace_objects.create(
            job=job,
            scenario_key="exec-linked",
            name="Exec linked",
            call_execution=stale_reg_call,
        )
        hx = HostedHarnessExecution.no_workspace_objects.create(
            job=job,
            source_scenario=reg_exec,
            execution_key="exec-linked:0",
            trial_index=0,
            call_execution=answered_exec_call,
        )
        HostedHarnessReceipt.no_workspace_objects.create(
            job=job,
            attempt=attempt,
            scenario=reg_exec,
            execution=hx,
            attempt_number=1,
            digest="sha256:" + "1" * 64,
            status="passed",
            body={"status": "passed"},
        )

        # 2. Legacy execution=None answered call omitting harness_verdict_withheld.
        answered_legacy_call = _call(
            execution, scenario, {"harness_outcome_status": "passed"}
        )
        reg_legacy = HostedHarnessScenario.no_workspace_objects.create(
            job=job,
            scenario_key="legacy-answered",
            name="Legacy answered",
            call_execution=answered_legacy_call,
        )
        HostedHarnessReceipt.no_workspace_objects.create(
            job=job,
            attempt=attempt,
            scenario=reg_legacy,
            execution=None,
            attempt_number=1,
            digest="sha256:" + "2" * 64,
            status="passed",
            body={"status": "passed"},
        )

        # 3. Withheld execution-linked call: excluded.
        silent_exec_call = _call(
            execution,
            scenario,
            {"harness_outcome_status": "passed", HARNESS_VERDICT_WITHHELD_KEY: True},
        )
        reg_silent = HostedHarnessScenario.no_workspace_objects.create(
            job=job, scenario_key="silent-exec", name="Silent exec"
        )
        hx_silent = HostedHarnessExecution.no_workspace_objects.create(
            job=job,
            source_scenario=reg_silent,
            execution_key="silent-exec:0",
            trial_index=0,
            call_execution=silent_exec_call,
        )
        HostedHarnessReceipt.no_workspace_objects.create(
            job=job,
            attempt=attempt,
            scenario=reg_silent,
            execution=hx_silent,
            attempt_number=1,
            digest="sha256:" + "3" * 64,
            status="passed",
            body={"status": "passed"},
        )

        update_execution_counts(job)
        job.refresh_from_db()
        assert job.completed_count == 2

    def test_live_web_run_metrics_keeps_answered_null_and_excludes_silent_from_denominator(
        self, run
    ):
        execution, scenario = run
        status_enum = CallExecution.SurfaceMeasurementStatus
        eval_config = _required_eval_config(execution.run_test, required=False)
        # Answered pass with harness_verdict_withheld omitted.
        _call(
            execution,
            scenario,
            {"harness_outcome_status": "passed"},
            surface_measurement_status=status_enum.MEASURED,
        )
        # Silent pass: excluded from BOTH measured_calls and passed_calls.
        _call(
            execution,
            scenario,
            {"harness_outcome_status": "passed", HARNESS_VERDICT_WITHHELD_KEY: True},
            surface_measurement_status=status_enum.MEASURED,
        )
        # Silent pass with a failing platform eval: still excluded from harness metrics.
        _call(
            execution,
            scenario,
            {"harness_outcome_status": "passed", HARNESS_VERDICT_WITHHELD_KEY: True},
            eval_outputs={
                str(eval_config.id): {
                    "name": eval_config.name,
                    "status": "completed",
                    "output": "Failed",
                }
            },
            surface_measurement_status=status_enum.MEASURED,
        )
        # Silent explicit failure: kept in measured_calls (denominator) as failure.
        _call(
            execution,
            scenario,
            {"harness_outcome_status": "failed", HARNESS_VERDICT_WITHHELD_KEY: True},
            surface_measurement_status=status_enum.MEASURED,
        )
        # Silent agent-induced block: kept in measured_calls as failure.
        _call(
            execution,
            scenario,
            {"harness_outcome_status": "passed", HARNESS_VERDICT_WITHHELD_KEY: True},
            surface_measurement_status=status_enum.AGENT_INDUCED_BLOCK,
        )

        sql_metrics = live_web_run_metrics(execution)
        assert sql_metrics is not None
        assert sql_metrics["total_calls"] == 5
        assert sql_metrics["measured_calls"] == 3
        assert sql_metrics["measured_pass_rate"] == pytest.approx(1 / 3)

        scanned_rows = scan_call_values(execution, [], "-started_at")
        assert live_web_run_metrics_from_rows(scanned_rows) == sql_metrics

        page_rows = _call_values(run_calls_queryset(execution), [], {})
        assert live_web_run_metrics_from_rows(page_rows) == sql_metrics

        dash_rows = dashboard_call_rows(queryset=run_calls_queryset(execution))
        assert live_web_run_metrics_from_rows(dash_rows) == sql_metrics

    def test_page_call_values_and_dashboard_rows_handle_absent_and_withheld_flags(
        self, run
    ):
        execution, scenario = run
        answered = _call(execution, scenario, {"harness_outcome_status": "passed"})
        withheld = _call(
            execution,
            scenario,
            {"harness_outcome_status": "passed", HARNESS_VERDICT_WITHHELD_KEY: True},
        )
        failed_withheld = _call(
            execution,
            scenario,
            {"harness_outcome_status": "failed", HARNESS_VERDICT_WITHHELD_KEY: True},
        )

        page_rows = {
            row["id"]: row
            for row in _call_values(run_calls_queryset(execution), [], {})
        }
        assert page_rows[str(answered.id)]["result_harness_passed"] is True
        assert page_rows[str(answered.id)]["result_harness_failed"] is False
        assert page_rows[str(answered.id)]["result_verdict_withheld"] is False
        assert page_rows[str(withheld.id)]["result_harness_passed"] is False
        assert page_rows[str(withheld.id)]["result_harness_failed"] is False
        assert page_rows[str(withheld.id)]["result_verdict_withheld"] is True
        assert page_rows[str(failed_withheld.id)]["result_harness_passed"] is False
        assert page_rows[str(failed_withheld.id)]["result_harness_failed"] is True
        assert page_rows[str(failed_withheld.id)]["result_verdict_withheld"] is True

        dash_rows = {
            str(row["id"]): row
            for row in dashboard_call_rows(queryset=run_calls_queryset(execution))
        }
        assert dash_rows[str(answered.id)]["result_harness_passed"] is True
        assert dash_rows[str(answered.id)]["result_harness_failed"] is False
        assert dash_rows[str(answered.id)]["result_verdict_withheld"] is False
        assert dash_rows[str(withheld.id)]["result_harness_passed"] is False
        assert dash_rows[str(withheld.id)]["result_harness_failed"] is False
        assert dash_rows[str(withheld.id)]["result_verdict_withheld"] is True
        assert dash_rows[str(failed_withheld.id)]["result_harness_passed"] is False
        assert dash_rows[str(failed_withheld.id)]["result_harness_failed"] is True
        assert dash_rows[str(failed_withheld.id)]["result_verdict_withheld"] is True


@pytest.mark.django_db
class TestCallRowsAndReceiptGrading:
    def row(self, execution, call):
        rows, _ = build_call_rows(execution, [call], [], set())
        return rows[0]

    def test_silent_call_shows_no_pass_for_sub_goals_or_harness_status(self, run):
        execution, scenario = run
        call = _call(execution, scenario, _sealed_pass(skipped=True))

        row = self.row(execution, call)

        assert row["outcome"] == "inconclusive"
        assert row["harness_outcome_status"] is None
        assert row["outcome_reason"] == SILENT_AGENT_SKIP_REASON
        assert row["sub_goal_results"] == [
            {
                "name": "booked",
                "passed": None,
                "verdict": "skipped",
                "subject_kind": "task",
                "display_name": "booked",
                "result": "inconclusive",
                "reason": SILENT_AGENT_SKIP_REASON,
            }
        ]

    def test_silent_call_preserves_explicit_failure_in_call_rows_and_serializer(
        self, run
    ):
        execution, scenario = run
        call = _call(
            execution,
            scenario,
            _sealed_pass(
                skipped=True,
                status="failed",
                sub_goals=[
                    {"name": "booked", "held": True},
                    {"name": "policy_ok", "held": False, "reason": "Violated"},
                ],
            ),
        )

        row = self.row(execution, call)

        assert row["outcome"] == "failed"
        assert row["harness_outcome_status"] == "failed"
        by_name = {entry["name"]: entry for entry in row["sub_goal_results"]}
        assert by_name["booked"]["passed"] is None
        assert by_name["booked"]["result"] == "inconclusive"
        assert by_name["policy_ok"]["passed"] is False
        assert (
            CallExecutionDetailSerializer().get_harness_outcome_status(call) == "failed"
        )

    def test_serializer_hides_passing_harness_outcome_status_when_withheld(self, run):
        execution, scenario = run
        silent = _call(execution, scenario, _sealed_pass(skipped=True))
        answered = _call(execution, scenario, _sealed_pass())

        serializer = CallExecutionDetailSerializer()
        assert serializer.get_harness_outcome_status(silent) is None
        assert serializer.get_harness_outcome_status(answered) == "passed"

    def test_metadata_sub_goals_fallback_is_withheld_when_receipt_is_absent(self, run):
        execution, scenario = run
        meta = {
            "sub_goals": [
                {"name": "booked", "held": True},
                {"name": "blocked", "held": False, "reason": "Failed"},
            ],
            HARNESS_VERDICT_WITHHELD_KEY: True,
        }
        entries = {entry["name"]: entry for entry in receipt_sub_goals(meta)}
        assert entries["booked"]["passed"] is None
        assert entries["booked"]["result"] == "inconclusive"
        assert entries["booked"]["reason"] == SILENT_AGENT_SKIP_REASON
        assert entries["blocked"]["passed"] is False

        call = _call(execution, scenario, meta)
        row = self.row(execution, call)
        row_goals = {entry["name"]: entry for entry in row["sub_goal_results"]}
        assert row_goals["booked"]["passed"] is None
        assert row_goals["booked"]["result"] == "inconclusive"

    def test_answered_and_executor_skip_calls_keep_their_receipt_verdicts(self, run):
        execution, scenario = run
        answered = _call(execution, scenario, _sealed_pass())
        executor_skip = _call(
            execution,
            scenario,
            _sealed_pass(skipped=True, reason="Call too short to process."),
        )

        for call in (answered, executor_skip):
            row = self.row(execution, call)
            assert row["harness_outcome_status"] == "passed"
            assert row["sub_goal_results"][0]["passed"] is True

    def test_graded_call_receipt_withholds_before_unverified_masking_and_grades_evals(
        self,
    ):
        metadata = {
            HARNESS_VERDICT_WITHHELD_KEY: True,
            UNVERIFIED_KEY: ["booked", "policy_fail"],
            "hosted_harness_receipt": {
                "status": "passed",
                "sub_goals": [
                    {"name": "booked", "held": True, "passed": True, "result": "pass"},
                    {"name": "policy_fail", "held": False, "reason": "Violated"},
                ],
                "evaluations": [
                    {"name": "tone", "passed": True, "score": 0.95},
                    {"name": "safety", "passed": False, "reason": "Unsafe"},
                    {"name": "quality", "score": 0.2, "pass_threshold": 0.7},
                    {"name": "speed", "score": 0.9, "pass_threshold": 0.7},
                ],
            },
        }

        graded = graded_call_receipt(metadata)

        assert graded["status"] == "inconclusive"
        sg_by_name = {sg["name"]: sg for sg in graded["sub_goals"]}
        # Withheld passing sub-goal is inconclusive and NEVER marked proof_excused.
        assert sg_by_name["booked"]["verdict"] == "inconclusive"
        assert sg_by_name["booked"]["held"] is None
        assert "passed" not in sg_by_name["booked"]
        assert "result" not in sg_by_name["booked"]
        assert PROOF_EXCUSED_KEY not in sg_by_name["booked"]
        assert sg_by_name["booked"]["reason"] == SILENT_AGENT_SKIP_REASON
        # Failing sub-goal keeps normal unverified masking.
        assert sg_by_name["policy_fail"]["verdict"] == "unmeasured"
        assert sg_by_name["policy_fail"][PROOF_EXCUSED_KEY] is True

        ev_by_name = {ev["name"]: ev for ev in graded["evaluations"]}
        assert ev_by_name["tone"]["passed"] is None
        assert "score" not in ev_by_name["tone"]
        assert ev_by_name["tone"]["result"] == "inconclusive"
        assert ev_by_name["tone"]["reason"] == SILENT_AGENT_SKIP_REASON
        assert ev_by_name["safety"]["passed"] is False
        assert ev_by_name["quality"]["score"] == 0.2
        assert ev_by_name["speed"]["passed"] is None
        assert "score" not in ev_by_name["speed"]
        assert ev_by_name["speed"]["result"] == "inconclusive"

    def test_withheld_sub_goals_and_evaluations_helpers_direct(self):
        goals = withheld_sub_goals(
            [
                {"name": "pass_str", "verdict": "passed"},
                {"name": "pass_bool", "passed": True},
                {"name": "fail_bool", "passed": False},
            ]
        )
        assert goals[0]["verdict"] == "inconclusive"
        assert goals[1]["verdict"] == "inconclusive"
        assert "passed" not in goals[1]
        assert goals[2] == {"name": "fail_bool", "passed": False}

        evals = withheld_receipt_evaluations(
            [
                {"name": "ok", "passed": True},
                {"name": "bad", "result": "fail"},
                {"name": "broken", "grading_error": True},
            ]
        )
        assert evals[0]["result"] == "inconclusive"
        assert evals[0]["passed"] is None
        assert evals[1] == {"name": "bad", "result": "fail"}
        assert evals[2] == {"name": "broken", "grading_error": True}


@pytest.mark.django_db
class TestRunComparison:
    def current(self, execution):
        comparison = build_run_comparison(
            execution, run_calls_queryset(execution), with_pairs=True
        )
        (pair,) = comparison["pairs"]
        return pair["current"]

    def test_silent_trial_is_undecided_not_a_pass(self, run):
        execution, scenario = run
        _call(execution, scenario, _sealed_pass())
        _call(execution, scenario, _sealed_pass(skipped=True))

        side = self.current(execution)

        assert (side["passed"], side["trials"], side["undecided"]) == (1, 1, 1)

    def test_run_of_only_silent_trials_has_no_pass_rate(self, run):
        execution, scenario = run
        call = _call(execution, scenario, _sealed_pass(skipped=True))
        assert call_outcome(call, {}) == "inconclusive"

        side = self.current(execution)

        assert (side["passed"], side["trials"], side["undecided"]) == (0, 0, 1)
        assert side["pass_rate"] is None

    def test_silent_trial_with_required_eval_failure_stays_failing_in_comparison(
        self, run
    ):
        execution, scenario = run
        config = _required_eval_config(execution.run_test, required=True)
        _call(
            execution,
            scenario,
            _sealed_pass(skipped=True),
            eval_outputs={
                str(config.id): {
                    "name": config.name,
                    "status": "completed",
                    "output": "Failed",
                }
            },
        )

        with override_settings(HARNESS_EVAL_SUGGESTIONS_ENABLED=True):
            side = self.current(execution)

        assert (side["passed"], side["trials"], side["undecided"]) == (0, 1, 0)
        assert side["pass_rate"] == 0.0


@pytest.mark.django_db
class TestRunOutcomeAndEvidenceReproduce:
    def test_run_outcome_no_score_and_execution_isnull_guard(
        self, run, organization, workspace
    ):
        execution, scenario = run
        job, attempt = _hosted_job(execution, organization, workspace)

        # 1. NO_SCORE + withheld must count ONLY as no_score, never double-counted as skipped.
        no_score_call = _call(
            execution,
            scenario,
            {"harness_outcome_status": NO_SCORE, HARNESS_VERDICT_WITHHELD_KEY: True},
        )
        reg_ns = HostedHarnessScenario.no_workspace_objects.create(
            job=job, scenario_key="ns", name="NS"
        )
        hx_ns = HostedHarnessExecution.no_workspace_objects.create(
            job=job,
            source_scenario=reg_ns,
            execution_key="ns:0",
            trial_index=0,
            call_execution=no_score_call,
        )
        HostedHarnessReceipt.no_workspace_objects.create(
            job=job,
            attempt=attempt,
            scenario=reg_ns,
            execution=hx_ns,
            attempt_number=1,
            digest="sha256:" + "a" * 64,
            status="passed",
            body={"status": "passed"},
        )

        # 2. Execution non-withheld while scenario.call_execution IS withheld -> stays passed.
        stale_sc_call = _call(
            execution,
            scenario,
            {"harness_outcome_status": "passed", HARNESS_VERDICT_WITHHELD_KEY: True},
        )
        good_exec_call = _call(
            execution, scenario, {"harness_outcome_status": "passed"}
        )
        reg_ok = HostedHarnessScenario.no_workspace_objects.create(
            job=job,
            scenario_key="ok",
            name="OK",
            call_execution=stale_sc_call,
        )
        hx_ok = HostedHarnessExecution.no_workspace_objects.create(
            job=job,
            source_scenario=reg_ok,
            execution_key="ok:0",
            trial_index=0,
            call_execution=good_exec_call,
        )
        HostedHarnessReceipt.no_workspace_objects.create(
            job=job,
            attempt=attempt,
            scenario=reg_ok,
            execution=hx_ok,
            attempt_number=1,
            digest="sha256:" + "b" * 64,
            status="passed",
            body={"status": "passed"},
        )

        # 3. Withheld passing receipt -> skipped.
        silent_call = _call(
            execution,
            scenario,
            {"harness_outcome_status": "passed", HARNESS_VERDICT_WITHHELD_KEY: True},
        )
        reg_silent = HostedHarnessScenario.no_workspace_objects.create(
            job=job,
            scenario_key="silent",
            name="Silent",
            call_execution=silent_call,
        )
        HostedHarnessReceipt.no_workspace_objects.create(
            job=job,
            attempt=attempt,
            scenario=reg_silent,
            execution=None,
            attempt_number=1,
            digest="sha256:" + "c" * 64,
            status="passed",
            body={"status": "passed"},
        )

        call_outcome_expr, outcome_expr = receipt_outcome_expressions()
        outcomes = dict(
            HostedHarnessReceipt.no_workspace_objects.filter(job=job)
            .annotate(call_outcome=call_outcome_expr, outcome=outcome_expr)
            .values_list("scenario__scenario_key", "outcome")
        )
        assert outcomes == {"ns": NO_SCORE, "ok": "passed", "silent": "skipped"}

        tally = receipt_outcome_counts([job.id])[job.id]
        assert tally["by_status"] == {NO_SCORE: 1, "passed": 1, "skipped": 1}
        assert tally["no_score_by_status"] == {NO_SCORE: 1}

    def test_evidence_reproduce_no_call_mixed_and_lone_silent_pass(
        self, run, organization, workspace, user
    ):
        execution, scenario = run
        env, _ = _hosted_job(execution, organization, workspace, link_execution=False)

        repro_job, attempt = _hosted_job(
            execution, organization, workspace, state=HostedHarnessJob.State.COMPLETED
        )
        repro_job.environment = env
        repro_job.save(update_fields=["environment"])

        imp = EvidenceImport.objects.create(
            organization=organization,
            workspace=workspace,
            environment=env,
            source_kind=EvidenceImport.SourceKind.FAILING_CASE,
            reproduce_trials=2,
            created_by=user,
        )
        case_no_call = EvidenceImportCase.objects.create(
            evidence_import=imp,
            position=0,
            source_id="src:no-call",
            variant=1,
            status=EvidenceImportCase.Status.DRAFTED,
            scenario_key="case-no-call",
        )
        case_mixed = EvidenceImportCase.objects.create(
            evidence_import=imp,
            position=1,
            source_id="src:mixed",
            variant=1,
            status=EvidenceImportCase.Status.DRAFTED,
            scenario_key="case-mixed",
        )
        case_lone_silent = EvidenceImportCase.objects.create(
            evidence_import=imp,
            position=2,
            source_id="src:lone-silent",
            variant=1,
            status=EvidenceImportCase.Status.DRAFTED,
            scenario_key="case-lone-silent",
        )
        repro_run = EvidenceReproduceRun.objects.create(
            evidence_import=imp,
            run=repro_job,
            chunk_index=0,
            case_ids=[
                str(case_no_call.id),
                str(case_mixed.id),
                str(case_lone_silent.id),
            ],
        )

        # (a) Receipt row with no call still counts its pass -> not_reproduced.
        reg_no_call = HostedHarnessScenario.no_workspace_objects.create(
            job=repro_job, scenario_key="case-no-call", name="No call"
        )
        HostedHarnessReceipt.no_workspace_objects.create(
            job=repro_job,
            attempt=attempt,
            scenario=reg_no_call,
            execution=None,
            attempt_number=1,
            digest="sha256:" + "4" * 64,
            status="passed",
            body={"status": "passed", "sub_goals": [{"name": "ok", "held": True}]},
        )

        # (b) Mixed case: one silent pass + one real pass -> not_reproduced (passed=1).
        reg_mixed = HostedHarnessScenario.no_workspace_objects.create(
            job=repro_job, scenario_key="case-mixed", name="Mixed"
        )
        silent_mix_call = _call(
            execution,
            scenario,
            {"harness_outcome_status": "passed", HARNESS_VERDICT_WITHHELD_KEY: True},
        )
        real_mix_call = _call(execution, scenario, {"harness_outcome_status": "passed"})
        hx_m1 = HostedHarnessExecution.no_workspace_objects.create(
            job=repro_job,
            source_scenario=reg_mixed,
            execution_key="case-mixed:0",
            trial_index=0,
            call_execution=silent_mix_call,
        )
        hx_m2 = HostedHarnessExecution.no_workspace_objects.create(
            job=repro_job,
            source_scenario=reg_mixed,
            execution_key="case-mixed:1",
            trial_index=1,
            call_execution=real_mix_call,
        )
        for idx, hx in enumerate((hx_m1, hx_m2), start=5):
            HostedHarnessReceipt.no_workspace_objects.create(
                job=repro_job,
                attempt=attempt,
                scenario=reg_mixed,
                execution=hx,
                attempt_number=1,
                digest="sha256:" + str(idx) * 64,
                status="passed",
                body={"status": "passed", "sub_goals": [{"name": "ok", "held": True}]},
            )

        # (c) Lone silent pass on COMPLETED run -> inconclusive.
        reg_lone = HostedHarnessScenario.no_workspace_objects.create(
            job=repro_job, scenario_key="case-lone-silent", name="Lone silent"
        )
        lone_call = _call(
            execution,
            scenario,
            {"harness_outcome_status": "passed", HARNESS_VERDICT_WITHHELD_KEY: True},
        )
        hx_lone = HostedHarnessExecution.no_workspace_objects.create(
            job=repro_job,
            source_scenario=reg_lone,
            execution_key="case-lone-silent:0",
            trial_index=0,
            call_execution=lone_call,
        )
        HostedHarnessReceipt.no_workspace_objects.create(
            job=repro_job,
            attempt=attempt,
            scenario=reg_lone,
            execution=hx_lone,
            attempt_number=1,
            digest="sha256:" + "7" * 64,
            status="passed",
            body={"status": "passed", "sub_goals": [{"name": "ok", "held": True}]},
        )

        _settle_chunk(
            repro_run,
            {
                str(case_no_call.id): case_no_call,
                str(case_mixed.id): case_mixed,
                str(case_lone_silent.id): case_lone_silent,
            },
            trials=2,
        )

        case_no_call.refresh_from_db()
        case_mixed.refresh_from_db()
        case_lone_silent.refresh_from_db()
        assert case_no_call.reproduction["status"] == "not_reproduced"
        assert case_no_call.reproduction["passed"] == 1
        assert case_mixed.reproduction["status"] == "not_reproduced"
        assert (
            case_mixed.reproduction["passed"],
            case_mixed.reproduction["failed"],
            case_mixed.reproduction["errored"],
        ) == (1, 0, 0)
        assert case_lone_silent.reproduction["status"] == "inconclusive"
        assert (
            case_lone_silent.reproduction["passed"],
            case_lone_silent.reproduction["failed"],
            case_lone_silent.reproduction["errored"],
        ) == (0, 0, 0)


@pytest.mark.django_db
class TestRerunAndDownstreamReaders:
    def test_call_rerun_preserves_withheld_on_closed_attempt_and_clears_live_row(
        self, run
    ):
        execution, scenario = run
        call = _call(
            execution,
            scenario,
            {
                **_sealed_pass(skipped=True),
                "row_id": "r1",
                "custom_keep": "yes",
            },
        )

        clear_call_for_rerun(call, clear_metadata=False)
        call.refresh_from_db()

        assert HARNESS_VERDICT_WITHHELD_KEY not in call.call_metadata
        assert call.call_metadata["custom_keep"] == "yes"
        attempts = call.call_metadata.get(ATTEMPTS_KEY) or {}
        assert len(attempts) == 1
        (closed_attempt,) = attempts.values()
        assert closed_attempt[HARNESS_VERDICT_WITHHELD_KEY] is True

    def test_eval_only_rerun_preserves_withheld_on_live_row(self, run):
        from django.db import transaction

        from simulate.services.call_rerun import stage_eval_only_calls_locked
        from simulate.services.eval_result_store import Replacement

        execution, scenario = run
        config = _required_eval_config(execution.run_test, required=False)
        call = _call(
            execution,
            scenario,
            _sealed_pass(skipped=True),
            eval_outputs={
                str(config.id): {
                    "name": config.name,
                    "status": "completed",
                    "output": "Passed",
                }
            },
        )

        with transaction.atomic():
            stage_eval_only_calls_locked(
                [call],
                rerun_eval_ids=[str(config.id)],
                replacement=Replacement.new(),
            )
        call.refresh_from_db()
        assert call.call_metadata[HARNESS_VERDICT_WITHHELD_KEY] is True

    def test_reusable_check_run_ids_excludes_silent_run_and_keeps_answered_null_run(
        self, run, organization, workspace
    ):
        from simulate.selectors.agent_fix import reusable_check_run_ids

        execution, scenario = run
        silent_job, _ = _hosted_job(execution, organization, workspace)
        answered_exec = TestExecution.objects.create(
            run_test=execution.run_test,
            status=TestExecution.ExecutionStatus.COMPLETED,
        )
        answered_job, _ = _hosted_job(answered_exec, organization, workspace)
        silent_reg = HostedHarnessScenario.no_workspace_objects.create(
            job=silent_job, scenario_key=KEY, name="Silent"
        )
        answered_reg = HostedHarnessScenario.no_workspace_objects.create(
            job=answered_job, scenario_key=KEY, name="Answered"
        )
        silent_call = _call(
            execution,
            scenario,
            {**_sealed_pass(skipped=True), UNVERIFIED_KEY: ["booked"]},
        )
        answered_call = _call(answered_exec, scenario, _sealed_pass())
        HostedHarnessExecution.no_workspace_objects.create(
            job=silent_job,
            source_scenario=silent_reg,
            execution_key=f"{KEY}:0",
            trial_index=0,
            call_execution=silent_call,
        )
        HostedHarnessExecution.no_workspace_objects.create(
            job=answered_job,
            source_scenario=answered_reg,
            execution_key=f"{KEY}:0",
            trial_index=0,
            call_execution=answered_call,
        )

        reusable = reusable_check_run_ids([silent_job.id, answered_job.id])
        assert silent_job.id not in reusable
        assert answered_job.id in reusable

    def test_held_back_verify_result_ignores_silent_pass(
        self, run, organization, workspace
    ):
        execution, scenario = run
        job, _ = _hosted_job(
            execution, organization, workspace, state=HostedHarnessJob.State.COMPLETED
        )
        reg = HostedHarnessScenario.no_workspace_objects.create(
            job=job, scenario_key=KEY, name="Held back"
        )
        silent_call = _call(execution, scenario, _sealed_pass(skipped=True))
        HostedHarnessExecution.no_workspace_objects.create(
            job=job,
            source_scenario=reg,
            execution_key=f"{KEY}:0",
            trial_index=0,
            call_execution=silent_call,
        )

        res = verify_result(job)
        assert res["passed"] == 0
        assert res["failed"] == 0
        assert res["held_back_pass_rate"] is None

    def test_harness_environment_provider_and_conversation_readers_withhold_passes(
        self, run, organization, workspace
    ):
        execution, scenario = run
        env, _ = _hosted_job(execution, organization, workspace, link_execution=False)
        job, attempt = _hosted_job(execution, organization, workspace)
        job.environment = env
        job.save(update_fields=["environment"])
        conv = HostedHarnessConversation.objects.create(
            job=env, organization=organization, workspace=workspace
        )

        silent_call = _call(execution, scenario, _sealed_pass(skipped=True))
        reg = HostedHarnessScenario.no_workspace_objects.create(
            job=job,
            scenario_key=KEY,
            name="Silent case",
            number=1,
            call_execution=silent_call,
        )
        hx = HostedHarnessExecution.no_workspace_objects.create(
            job=job,
            source_scenario=reg,
            execution_key=f"{KEY}:0",
            trial_index=1,
            call_execution=silent_call,
        )
        HostedHarnessReceipt.no_workspace_objects.create(
            job=job,
            attempt=attempt,
            scenario=reg,
            execution=hx,
            attempt_number=1,
            digest="sha256:" + "8" * 64,
            status="passed",
            body={
                "status": "passed",
                "sub_goals": [
                    {"name": "booked", "held": True},
                    {"name": "policy_ok", "held": False, "reason": "Missed"},
                ],
                "evaluations": [
                    {"name": "tone", "passed": True, "score": 0.9},
                    {"name": "safety", "passed": False, "reason": "Unsafe"},
                ],
            },
        )

        receipts = _receipts(job)
        assert _status_of(reg, receipts[str(reg.id)]) == "inconclusive"
        assert _scenario_status(reg) == "inconclusive"

        (env_result,) = _results(job, receipts)
        assert env_result["status"] == "inconclusive"
        evals_by_name = {ev["name"]: ev for ev in env_result["evaluations"]}
        assert evals_by_name["booked"]["passed"] is None
        assert evals_by_name["booked"]["result"] == "inconclusive"
        assert evals_by_name["policy_ok"]["passed"] is False
        assert evals_by_name["tone"]["passed"] is None
        assert "score" not in evals_by_name["tone"]
        assert evals_by_name["safety"]["passed"] is False

        conv_detail = conversation_runs(conv, run_id=str(job.id))
        (conv_call,) = conv_detail["calls"]
        assert conv_call["status"] == "inconclusive"
        assert conv_call["outcome"] == "skipped"
        conv_goals = {sg["name"]: sg for sg in conv_call["sub_goals"]}
        assert conv_goals["booked"]["held"] is None
        assert conv_goals["booked"]["reason"] == SILENT_AGENT_SKIP_REASON
        assert conv_goals["policy_ok"]["held"] is False
        conv_evals = {ev["name"]: ev for ev in conv_call["evaluations"]}
        assert conv_evals["tone"]["passed"] is None
        assert conv_evals["tone"]["result"] == "inconclusive"
        assert conv_evals["safety"]["passed"] is False

    def test_alk_sim_expected_checks_and_run_export_withhold_passes_only(self, run):
        execution, scenario = run
        meta = {
            HARNESS_VERDICT_WITHHELD_KEY: True,
            "hosted_harness_receipt": {
                "status": "passed",
                "sub_goals": [
                    {"name": "receipt_pass", "held": True},
                    {"name": "receipt_fail", "held": False, "reason": "Failed"},
                ],
            },
        }
        lines = _format_expected_checks(
            {
                "expected_checks": [
                    {"name": "visual_pass", "passed": True, "reason": "Looked good"},
                    {"name": "visual_fail", "passed": False, "reason": "Wrong screen"},
                ]
            },
            None,
            meta,
        )
        assert f"- visual_pass: inconclusive ({SILENT_AGENT_SKIP_REASON})" in lines
        assert "- visual_fail: failed (Wrong screen)" in lines
        assert f"- receipt_pass: inconclusive ({SILENT_AGENT_SKIP_REASON})" in lines
        assert "- receipt_fail: failed (Failed)" in lines

        silent_pass_call = _call(execution, scenario, _sealed_pass(skipped=True))
        silent_fail_call = _call(
            execution, scenario, _sealed_pass(skipped=True, status="failed")
        )
        silent_err_call = _call(
            execution,
            scenario,
            _sealed_pass(skipped=True, status="errored"),
            status=CallExecution.CallStatus.FAILED,
        )
        silent_agent_err_meta = _sealed_pass(skipped=True, status="errored")
        silent_agent_err_meta["hosted_harness_receipt"]["failure"] = {
            "domain": "agent",
            "code": "target_agent_stalled",
        }
        silent_agent_err_call = _call(
            execution,
            scenario,
            silent_agent_err_meta,
            status=CallExecution.CallStatus.FAILED,
        )
        failed_no_outcome_call = _call(
            execution,
            scenario,
            {HARNESS_VERDICT_WITHHELD_KEY: True},
            status=CallExecution.CallStatus.FAILED,
        )
        assert _call_export_outcome(silent_pass_call, None) == "inconclusive"
        assert _call_export_outcome(silent_fail_call, None) == "failed"
        assert _call_export_outcome(silent_err_call, None) == "error"
        assert _call_export_outcome(silent_agent_err_call, None) == "failed"
        assert _call_export_outcome(failed_no_outcome_call, None) == "failed"

    def test_silent_errored_calls_stay_in_live_web_measured_denominator(self, run):
        execution, scenario = run
        status_enum = CallExecution.SurfaceMeasurementStatus
        # Answered pass -> counted in measured_calls and passed_calls.
        _call(
            execution,
            scenario,
            {"harness_outcome_status": "passed"},
            surface_measurement_status=status_enum.MEASURED,
        )
        # Silent pass / no_score / inconclusive -> excluded from measured_calls.
        for excluded_status in ("passed", "no_score", "inconclusive"):
            _call(
                execution,
                scenario,
                {
                    "harness_outcome_status": excluded_status,
                    HARNESS_VERDICT_WITHHELD_KEY: True,
                },
                surface_measurement_status=status_enum.MEASURED,
            )
        # Silent errored stall and withheld failed calls lacking an unmeasured
        # harness_outcome_status stay in measured_calls (denominator).
        err_call = _call(
            execution,
            scenario,
            {"harness_outcome_status": "errored", HARNESS_VERDICT_WITHHELD_KEY: True},
            status=CallExecution.CallStatus.FAILED,
            surface_measurement_status=status_enum.MEASURED,
        )
        missing_outcome_call = _call(
            execution,
            scenario,
            {HARNESS_VERDICT_WITHHELD_KEY: True},
            status=CallExecution.CallStatus.FAILED,
            surface_measurement_status=status_enum.MEASURED,
        )
        null_outcome_call = _call(
            execution,
            scenario,
            {
                "harness_outcome_status": None,
                HARNESS_VERDICT_WITHHELD_KEY: True,
            },
            status=CallExecution.CallStatus.FAILED,
            surface_measurement_status=status_enum.MEASURED,
        )

        sql_metrics = live_web_run_metrics(execution)
        assert sql_metrics is not None
        assert sql_metrics["total_calls"] == 7
        assert sql_metrics["measured_calls"] == 4
        assert sql_metrics["measured_pass_rate"] == pytest.approx(0.25)

        measured_withheld_ids = [
            str(err_call.id),
            str(missing_outcome_call.id),
            str(null_outcome_call.id),
        ]

        scanned_rows = scan_call_values(execution, [], "-started_at")
        assert live_web_run_metrics_from_rows(scanned_rows) == sql_metrics
        scan_by_id = {row["id"]: row for row in scanned_rows}
        for cid in measured_withheld_ids:
            assert scan_by_id[cid]["result_withheld_unmeasured"] is False

        page_rows = _call_values(run_calls_queryset(execution), [], {})
        assert live_web_run_metrics_from_rows(page_rows) == sql_metrics
        page_by_id = {row["id"]: row for row in page_rows}
        for cid in measured_withheld_ids:
            assert page_by_id[cid]["result_withheld_unmeasured"] is False

        dash_rows = dashboard_call_rows(queryset=run_calls_queryset(execution))
        assert live_web_run_metrics_from_rows(dash_rows) == sql_metrics
        dash_by_id = {str(row["id"]): row for row in dash_rows}
        for cid in measured_withheld_ids:
            assert dash_by_id[cid]["result_withheld_unmeasured"] is False

    @pytest.mark.parametrize(
        ("receipt_status", "call_payload"),
        [
            ("errored", None),
            ("skipped", None),
            ("failed", None),
            (
                "errored",
                {
                    "started_at": "2026-08-27T10:00:00Z",
                    "ended_at": "2026-08-27T10:00:10Z",
                    "turns": 0,
                    "stop_reason": "target_agent_stalled",
                },
            ),
        ],
    )
    def test_hosted_errored_skipped_and_no_call_failed_receipts_skip_silent_stamp(
        self, run, organization, workspace, receipt_status, call_payload
    ):
        from simulate.services.hosted_harness_ingestion import _apply_receipt_to_call

        execution, scenario = run
        job, _ = _hosted_job(execution, organization, workspace)
        # Seed a stale silent-agent mark to confirm these receipts clear it too.
        stale_meta = set_processing_skip_metadata(
            {HARNESS_VERDICT_WITHHELD_KEY: True},
            skipped=True,
            reason=SILENT_AGENT_SKIP_REASON,
        )
        call = _call(execution, scenario, stale_meta)
        reg = HostedHarnessScenario.no_workspace_objects.create(
            job=job,
            scenario_key=KEY,
            name="Errored or skipped",
            call_execution=call,
        )
        body = {
            "digest": "sha256:" + "e" * 64,
            "scenario_key": KEY,
            "status": receipt_status,
            "sub_goals": [],
            "evaluations": [],
            "call": call_payload,
            "failure": (
                {
                    "code": "result_not_received",
                    "message": "Lost receipt",
                    "domain": "platform",
                }
                if receipt_status == "errored"
                else None
            ),
        }
        _apply_receipt_to_call(reg, body)
        call.refresh_from_db()

        assert not call.call_metadata.get(HARNESS_VERDICT_WITHHELD_KEY)
        assert (
            call.call_metadata.get("processing_skip_reason") != SILENT_AGENT_SKIP_REASON
        )

    def test_evidence_reproduce_unverified_no_score_is_not_counted_as_errored(
        self, run, organization, workspace, user
    ):
        execution, scenario = run
        env, _ = _hosted_job(execution, organization, workspace, link_execution=False)
        repro_job, attempt = _hosted_job(
            execution, organization, workspace, state=HostedHarnessJob.State.COMPLETED
        )
        repro_job.environment = env
        repro_job.save(update_fields=["environment"])

        imp = EvidenceImport.objects.create(
            organization=organization,
            workspace=workspace,
            environment=env,
            source_kind=EvidenceImport.SourceKind.FAILING_CASE,
            reproduce_trials=2,
            created_by=user,
        )
        case_unverified = EvidenceImportCase.objects.create(
            evidence_import=imp,
            position=0,
            source_id="src:unverified",
            variant=1,
            status=EvidenceImportCase.Status.DRAFTED,
            scenario_key="case-unverified",
        )
        case_mixed_unverified = EvidenceImportCase.objects.create(
            evidence_import=imp,
            position=1,
            source_id="src:mixed-unverified",
            variant=1,
            status=EvidenceImportCase.Status.DRAFTED,
            scenario_key="case-mixed-unverified",
        )
        repro_run = EvidenceReproduceRun.objects.create(
            evidence_import=imp,
            run=repro_job,
            chunk_index=0,
            case_ids=[str(case_unverified.id), str(case_mixed_unverified.id)],
        )

        # (a) Lone trial whose only check is unverified -> no_score -> inconclusive, not failed.
        reg_u = HostedHarnessScenario.no_workspace_objects.create(
            job=repro_job, scenario_key="case-unverified", name="Unverified"
        )
        call_u = _call(
            execution,
            scenario,
            {"harness_outcome_status": "no_score", UNVERIFIED_KEY: ["ok"]},
        )
        hx_u = HostedHarnessExecution.no_workspace_objects.create(
            job=repro_job,
            source_scenario=reg_u,
            execution_key="case-unverified:0",
            trial_index=0,
            call_execution=call_u,
        )
        HostedHarnessReceipt.no_workspace_objects.create(
            job=repro_job,
            attempt=attempt,
            scenario=reg_u,
            execution=hx_u,
            attempt_number=1,
            digest="sha256:" + "9" * 64,
            status="passed",
            body={"status": "passed", "sub_goals": [{"name": "ok", "held": True}]},
        )

        # (b) One unverified no_score trial + one verified pass -> not_reproduced with errored=0.
        reg_m = HostedHarnessScenario.no_workspace_objects.create(
            job=repro_job, scenario_key="case-mixed-unverified", name="Mixed unverified"
        )
        call_mu = _call(
            execution,
            scenario,
            {"harness_outcome_status": "no_score", UNVERIFIED_KEY: ["ok"]},
        )
        call_mp = _call(execution, scenario, {"harness_outcome_status": "passed"})
        hx_mu = HostedHarnessExecution.no_workspace_objects.create(
            job=repro_job,
            source_scenario=reg_m,
            execution_key="case-mixed-unverified:0",
            trial_index=0,
            call_execution=call_mu,
        )
        hx_mp = HostedHarnessExecution.no_workspace_objects.create(
            job=repro_job,
            source_scenario=reg_m,
            execution_key="case-mixed-unverified:1",
            trial_index=1,
            call_execution=call_mp,
        )
        for ch, hx in (("a", hx_mu), ("b", hx_mp)):
            HostedHarnessReceipt.no_workspace_objects.create(
                job=repro_job,
                attempt=attempt,
                scenario=reg_m,
                execution=hx,
                attempt_number=1,
                digest="sha256:" + ch * 64,
                status="passed",
                body={"status": "passed", "sub_goals": [{"name": "ok", "held": True}]},
            )

        _settle_chunk(
            repro_run,
            {
                str(case_unverified.id): case_unverified,
                str(case_mixed_unverified.id): case_mixed_unverified,
            },
            trials=2,
        )
        case_unverified.refresh_from_db()
        case_mixed_unverified.refresh_from_db()
        assert case_unverified.reproduction["status"] == "inconclusive"
        assert (
            case_unverified.reproduction["passed"],
            case_unverified.reproduction["failed"],
            case_unverified.reproduction["errored"],
        ) == (0, 0, 0)
        assert case_mixed_unverified.reproduction["status"] == "not_reproduced"
        assert (
            case_mixed_unverified.reproduction["passed"],
            case_mixed_unverified.reproduction["failed"],
            case_mixed_unverified.reproduction["errored"],
        ) == (1, 0, 0)
