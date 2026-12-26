"""Attempt-scoped evaluation writes for hosted calls across call reruns."""

from unittest.mock import patch

import pytest

from accounts.models import Organization, User
from accounts.models.workspace import Workspace
from model_hub.models.choices import StatusType
from model_hub.models.evals_metric import EvalTemplate
from simulate.models import (
    CallExecution,
    CallExecutionSnapshot,
    RunTest,
    Scenarios,
    SimulateEvalConfig,
    TestExecution,
)
from simulate.services.alk_simulate_ingestion import _dispatch_evaluations_once
from simulate.services.scoring_status import locked_store_eval_row
from simulate.services.test_executor import (
    TestExecutor,
    _run_simulate_evaluations_task,
)

pytestmark = pytest.mark.django_db(transaction=True)


def _make_hosted_call(
    *, suffix: str, hosted: bool = True, num_configs: int = 1
) -> tuple[CallExecution, list[SimulateEvalConfig]]:
    org = Organization.objects.create(name=f"Eval Reset Org {suffix}")
    user = User.objects.create_user(
        email=f"eval-reset-{suffix}@example.com",
        password="test-password-123!",
        organization=org,
    )
    ws = Workspace.objects.create(
        name=f"Eval Reset WS {suffix}",
        organization=org,
        is_default=True,
        created_by=user,
    )
    run_test = RunTest.no_workspace_objects.create(
        name=f"Eval Reset Run {suffix}",
        organization=org,
        workspace=ws,
        enable_tool_evaluation=False,
    )
    test_exec = TestExecution.objects.create(
        run_test=run_test,
        status=TestExecution.ExecutionStatus.RUNNING,
        execution_metadata={"harness_job_id": f"job-{suffix}"} if hosted else {},
    )
    scenario = Scenarios.no_workspace_objects.create(
        name=f"Eval Reset Scenario {suffix}",
        source="test",
        scenario_type=Scenarios.ScenarioTypes.SCRIPT,
        organization=org,
        workspace=ws,
    )
    call = CallExecution.objects.create(
        test_execution=test_exec,
        scenario=scenario,
        status=CallExecution.CallStatus.ANALYZING,
        duration_seconds=30,
        call_metadata={},
        eval_outputs={},
    )
    configs: list[SimulateEvalConfig] = []
    for idx in range(num_configs):
        tpl = EvalTemplate.no_workspace_objects.create(
            name=f"reset_tpl_{suffix}_{idx}",
            organization=org,
            workspace=ws,
        )
        cfg = SimulateEvalConfig.no_workspace_objects.create(
            run_test=run_test,
            name=f"Eval {idx}",
            eval_template=tpl,
            mapping={"output": "transcript"},
        )
        configs.append(cfg)
    return call, configs


def _simulate_call_rerun_reset(call: CallExecution) -> CallExecutionSnapshot:
    snap = CallExecutionSnapshot.objects.create(
        call_execution=call,
        rerun_type=CallExecutionSnapshot.RerunType.CALL_AND_EVAL,
    )
    CallExecution.objects.filter(id=call.id).update(
        call_metadata={},
        eval_outputs={},
        tool_outputs={},
        status=CallExecution.CallStatus.ANALYZING,
    )
    call.refresh_from_db()
    return snap


def test_reset_after_claim_before_delivery_leaves_replacement_untouched():
    call, [cfg] = _make_hosted_call(suffix="claim-reset", hosted=True)
    captured: dict = {}

    def _capture_apply_async(args=(), kwargs=None):
        captured["args"] = args
        captured["kwargs"] = kwargs or {}

    with patch(
        "simulate.services.alk_simulate_ingestion._run_simulate_evaluations_task.apply_async",
        side_effect=_capture_apply_async,
    ):
        dispatched = _dispatch_evaluations_once(call, [str(cfg.id)])

    assert dispatched is True
    assert captured["kwargs"]["expected_reset"] == ""

    # A call rerun resets the call before the queued evaluation task is delivered.
    _simulate_call_rerun_reset(call)

    with (
        patch.object(
            TestExecutor,
            "_get_call_transcript_data",
            return_value={"transcript": "User: hi\nAgent: hello"},
        ),
        patch.object(
            TestExecutor,
            "_get_conversation_presence_signals",
            return_value=(2, True, True),
        ),
        patch.object(
            TestExecutor,
            "_run_single_simulate_evaluation",
        ) as run_single,
    ):
        _run_simulate_evaluations_task(
            *captured["args"],
            **captured["kwargs"],
        )

    run_single.assert_not_called()
    call.refresh_from_db()
    assert call.call_metadata == {}
    assert call.eval_outputs == {}
    assert call.status == CallExecution.CallStatus.ANALYZING


def test_reset_while_grading_between_two_writes_blocks_later_writes():
    call, [cfg1, cfg2] = _make_hosted_call(
        suffix="mid-grade", hosted=True, num_configs=2
    )
    graded_configs: list[str] = []

    def _fake_single(self_exec, eval_config, call_execution, _transcript, **_kw):
        graded_configs.append(str(eval_config.id))
        locked_store_eval_row(
            call_execution,
            str(eval_config.id),
            {
                "output": "pass",
                "reason": "ok",
                "name": eval_config.name,
                "status": StatusType.COMPLETED.value,
            },
            expected_reset=getattr(self_exec, "_eval_expected_reset", None),
        )
        if len(graded_configs) == 1:
            # Rerun resets the call between the first and second evaluator writes.
            _simulate_call_rerun_reset(call_execution)

    with (
        patch.object(
            TestExecutor,
            "_get_call_transcript_data",
            return_value={"transcript": "User: hi\nAgent: hello"},
        ),
        patch.object(
            TestExecutor,
            "_get_conversation_presence_signals",
            return_value=(2, True, True),
        ),
        patch.object(
            TestExecutor,
            "_run_single_simulate_evaluation",
            autospec=True,
            side_effect=_fake_single,
        ),
    ):
        _run_simulate_evaluations_task(
            str(call.id),
            [str(cfg1.id), str(cfg2.id)],
            expected_reset="",
        )

    # Second config must never run, and nothing lands on the replacement call.
    assert len(graded_configs) == 1
    call.refresh_from_db()
    assert call.eval_outputs == {}
    assert call.call_metadata.get("eval_completed") is not True
    assert call.status == CallExecution.CallStatus.ANALYZING


def test_without_reset_hosted_evaluation_completes_normally():
    call, [cfg] = _make_hosted_call(suffix="normal", hosted=True)

    def _fake_single(self_exec, eval_config, call_execution, _transcript, **_kw):
        locked_store_eval_row(
            call_execution,
            str(eval_config.id),
            {
                "output": "pass",
                "reason": "ok",
                "name": eval_config.name,
                "status": StatusType.COMPLETED.value,
            },
            expected_reset=getattr(self_exec, "_eval_expected_reset", None),
        )

    with (
        patch.object(
            TestExecutor,
            "_get_call_transcript_data",
            return_value={"transcript": "User: hi\nAgent: hello"},
        ),
        patch.object(
            TestExecutor,
            "_get_conversation_presence_signals",
            return_value=(2, True, True),
        ),
        patch.object(
            TestExecutor,
            "_run_single_simulate_evaluation",
            autospec=True,
            side_effect=_fake_single,
        ),
    ):
        _run_simulate_evaluations_task(
            str(call.id),
            [str(cfg.id)],
            expected_reset="",
        )

    call.refresh_from_db()
    assert str(cfg.id) in (call.eval_outputs or {})
    assert call.eval_outputs[str(cfg.id)]["status"] == StatusType.COMPLETED.value
    assert call.call_metadata.get("eval_completed") is True


def test_sdk_call_without_token_evaluates_and_tokenless_hosted_counts_as_first_attempt():
    # 1. Non-hosted SDK call with no token still evaluates even after a snapshot.
    sdk_call, [sdk_cfg] = _make_hosted_call(suffix="sdk-ctrl", hosted=False)
    _simulate_call_rerun_reset(sdk_call)

    def _fake_single(self_exec, eval_config, call_execution, _transcript, **_kw):
        locked_store_eval_row(
            call_execution,
            str(eval_config.id),
            {
                "output": "pass",
                "reason": "ok",
                "name": eval_config.name,
                "status": StatusType.COMPLETED.value,
            },
            expected_reset=getattr(self_exec, "_eval_expected_reset", None),
        )

    with (
        patch.object(
            TestExecutor,
            "_get_call_transcript_data",
            return_value={"transcript": "User: hi\nAgent: hello"},
        ),
        patch.object(
            TestExecutor,
            "_get_conversation_presence_signals",
            return_value=(2, True, True),
        ),
        patch.object(
            TestExecutor,
            "_run_single_simulate_evaluation",
            autospec=True,
            side_effect=_fake_single,
        ),
    ):
        _run_simulate_evaluations_task(str(sdk_call.id), [str(sdk_cfg.id)])

    sdk_call.refresh_from_db()
    assert str(sdk_cfg.id) in (sdk_call.eval_outputs or {})
    assert sdk_call.call_metadata.get("eval_completed") is True

    # 2. Tokenless hosted message counts as first attempt ("") and is refused after a rerun reset.
    hosted_call, [hosted_cfg] = _make_hosted_call(suffix="hosted-notoken", hosted=True)
    _simulate_call_rerun_reset(hosted_call)

    with (
        patch.object(
            TestExecutor,
            "_get_call_transcript_data",
            return_value={"transcript": "User: hi\nAgent: hello"},
        ),
        patch.object(
            TestExecutor,
            "_get_conversation_presence_signals",
            return_value=(2, True, True),
        ),
        patch.object(
            TestExecutor,
            "_run_single_simulate_evaluation",
            autospec=True,
            side_effect=_fake_single,
        ),
    ):
        _run_simulate_evaluations_task(str(hosted_call.id), [str(hosted_cfg.id)])

    hosted_call.refresh_from_db()
    assert hosted_call.eval_outputs == {}
    assert hosted_call.call_metadata == {}
