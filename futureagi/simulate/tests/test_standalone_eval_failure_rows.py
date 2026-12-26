"""Tests for Failed evaluator rows on standalone grading errors in xl.py."""

from __future__ import annotations

import uuid
from datetime import timedelta
from unittest.mock import patch

import pytest
from django.db import OperationalError
from django.utils import timezone
from structlog.testing import capture_logs

from agentic_eval.core_evals.fi_utils.exceptions import EvalConfigError
from model_hub.models.choices import StatusType
from model_hub.models.evals_metric import EvalTemplate
from model_hub.views.utils import evals as evals_mod
from model_hub.views.utils.evals import EVALUATION_FAILED_REASON
from simulate.models import (
    AgentDefinition,
    AgentVersion,
    CallExecution,
    RunTest,
    Scenarios,
    SimulateEvalConfig,
    SimulatorAgent,
    TestExecution,
)
from simulate.services import scoring_status
from simulate.services.call_rerun import EVAL_ONLY_STAGED_AT_KEY
from simulate.services.harness_run_evals import stamp_eval_queued
from simulate.services.scoring_status import (
    needs_write,
    normalize_eval_entry,
    scoring_due,
    scoring_input_from_call,
)
from simulate.temporal.activities import xl
from simulate.utils.eval_summary import derive_kpi_output_type
from simulate.utils.verdicts import pending_placeholder

_EXPECTED_GRADING_FAILED_REASON = (
    "Not scored: grading failed before this evaluator ran."
)
_EXPECTED_RESULT_NOT_SAVED_REASON = (
    "Not scored: this evaluator failed before its result could be saved."
)
REASON_EVAL_GRADING_FAILED = getattr(
    scoring_status, "REASON_EVAL_GRADING_FAILED", _EXPECTED_GRADING_FAILED_REASON
)
REASON_EVAL_RESULT_NOT_SAVED = getattr(
    scoring_status, "REASON_EVAL_RESULT_NOT_SAVED", _EXPECTED_RESULT_NOT_SAVED_REASON
)

pytestmark = pytest.mark.django_db(transaction=True)

SAMPLE_TRANSCRIPT_DATA = {
    "transcript": "Hello. Yes, order 123 shipped.",
    "voice_recording": "s3://bucket/rec.mp3",
    "assistant_recording": "s3://bucket/asst.mp3",
    "customer_recording": "s3://bucket/cust.mp3",
    "stereo_recording": "s3://bucket/stereo.mp3",
    "user_chat_transcript": "",
    "assistant_chat_transcript": "",
}


@pytest.fixture(autouse=True)
def mock_close_old_connections():
    with patch("simulate.temporal.activities.xl.close_old_connections") as mock_close:
        yield mock_close


def _reload_prefetched(call_id):
    return CallExecution.objects.select_related(
        "test_execution",
        "test_execution__run_test",
        "test_execution__run_test__organization",
        "test_execution__run_test__workspace",
        "test_execution__agent_definition",
        "test_execution__agent_version",
        "agent_version",
        "scenario",
    ).get(id=call_id)


def _make_call_fixture(
    organization,
    workspace,
    *,
    run_status: str = TestExecution.ExecutionStatus.EVALUATING,
    call_status: str = CallExecution.CallStatus.COMPLETED,
    eval_count: int = 2,
    call_metadata: dict | None = None,
    eval_outputs: dict | None = None,
):
    suffix = uuid.uuid4().hex[:6]
    agent = AgentDefinition.objects.create(
        organization=organization,
        workspace=workspace,
        agent_name=f"Standalone Agent {suffix}",
        agent_type=AgentDefinition.AgentTypeChoices.VOICE,
        contact_number="+15551230000",
        inbound=True,
        description="Agent for standalone grading failure tests",
        languages=["en"],
    )
    agent_version = AgentVersion.objects.create(
        agent_definition=agent,
        organization=organization,
        workspace=workspace,
        version_number=1,
        version_name="v1",
        configuration_snapshot={
            "description": "You are a helpful agent.",
            "assistant_id": f"asst-{suffix}",
        },
    )
    simulator_agent = SimulatorAgent.objects.create(
        name=f"Standalone Sim {suffix}",
        prompt="You are a customer.",
        voice_provider="livekit",
        voice_name="sim",
        model="gpt-4o",
        organization=organization,
        workspace=workspace,
    )
    scenario = Scenarios.objects.create(
        organization=organization,
        workspace=workspace,
        name=f"Scenario {suffix}",
        source="suite",
        scenario_type=Scenarios.ScenarioTypes.SCRIPT,
    )
    run_test = RunTest.objects.create(
        organization=organization,
        workspace=workspace,
        name=f"Run {suffix}",
        agent_definition=agent,
        simulator_agent=simulator_agent,
    )
    run_test.scenarios.add(scenario)
    test_execution = TestExecution.objects.create(
        run_test=run_test,
        status=run_status,
        total_scenarios=1,
        total_calls=1,
        agent_definition=agent,
        agent_version=agent_version,
        simulator_agent=simulator_agent,
        scenario_ids=[str(scenario.id)],
    )
    template = EvalTemplate.objects.create(
        name=f"Template {suffix}",
        organization=organization,
        workspace=workspace,
        config={"output": "Pass/Fail"},
    )
    configs = [
        SimulateEvalConfig.objects.create(
            name=f"Eval {idx + 1} {suffix}",
            eval_template=template,
            run_test=run_test,
            mapping={"x": "call.transcript"},
        )
        for idx in range(eval_count)
    ]
    call = CallExecution.objects.create(
        test_execution=test_execution,
        scenario=scenario,
        agent_version=agent_version,
        status=call_status,
        eval_outputs={} if eval_outputs is None else eval_outputs,
        call_metadata=(
            {"eval_completed": False} if call_metadata is None else call_metadata
        ),
    )
    return _reload_prefetched(call.id), test_execution, run_test, configs, template


def _one_shot_raise(exc: Exception, *, before_raise=None):
    fired = False

    def _side_effect(*_args, **_kwargs):
        nonlocal fired
        if not fired:
            fired = True
            if before_raise is not None:
                before_raise()
            raise exc
        return dict(SAMPLE_TRANSCRIPT_DATA)

    return _side_effect


def test_standalone_whole_grading_error_writes_failed_rows_and_prevents_timeout(
    organization, workspace
):
    call, _te, _rt, (cfg1, cfg2), template = _make_call_fixture(
        organization,
        workspace,
        run_status=TestExecution.ExecutionStatus.EVALUATING,
        call_status=CallExecution.CallStatus.COMPLETED,
        eval_count=2,
    )
    stamped_at = timezone.now() - timedelta(minutes=5)
    metadata = {"eval_completed": False}
    stamp_eval_queued(metadata, [str(cfg1.id), str(cfg2.id)], now=stamped_at)
    CallExecution.objects.filter(id=call.id).update(
        call_metadata=metadata,
        updated_at=stamped_at,
    )
    call = _reload_prefetched(call.id)

    with patch.object(
        xl,
        "_build_transcript_data",
        side_effect=_one_shot_raise(OperationalError("429 insufficient db connection")),
    ):
        xl._run_evaluations_standalone(call)

    reloaded = CallExecution.objects.get(id=call.id)
    expected_output_type = derive_kpi_output_type(template)
    for cfg in (cfg1, cfg2):
        row = reloaded.eval_outputs[str(cfg.id)]
        assert row["status"] == StatusType.FAILED.value
        assert row["error"] == "error"
        assert row["reason"] == REASON_EVAL_GRADING_FAILED
        assert row["output"] is None
        assert row["output_type"] == expected_output_type
        assert row["name"] == cfg.name
        assert isinstance(row["timestamp"], str) and row["timestamp"]
        assert normalize_eval_entry(row) == "failed"

    assert (
        getattr(scoring_status, "REASON_EVAL_GRADING_FAILED", None)
        == _EXPECTED_GRADING_FAILED_REASON
    )

    assert reloaded.call_metadata["eval_completed"] is True
    assert reloaded.updated_at > stamped_at

    scoring_input = scoring_input_from_call(reloaded)
    due = scoring_due(
        scoring_input,
        runnable_ids=[str(cfg1.id), str(cfg2.id)],
        cancelled=False,
        now=timezone.now() + timedelta(hours=1),
    )
    assert due.pending == frozenset()
    assert due.evals == {}
    assert needs_write(scoring_input, due) is False


def test_standalone_pre_fetch_error_closes_connections_and_writes_failed_rows(
    organization, workspace, mock_close_old_connections
):
    call, _te, _rt, (cfg1, cfg2), _template = _make_call_fixture(
        organization,
        workspace,
        run_status=TestExecution.ExecutionStatus.EVALUATING,
        call_status=CallExecution.CallStatus.ANALYZING,
        eval_count=2,
    )
    real_refresh = CallExecution.refresh_from_db
    refresh_calls = 0
    close_count_at_fault = None

    def fail_first_refresh(self, *args, **kwargs):
        nonlocal refresh_calls, close_count_at_fault
        refresh_calls += 1
        if refresh_calls == 1:
            close_count_at_fault = mock_close_old_connections.call_count
            raise OperationalError("db connection lost")
        return real_refresh(self, *args, **kwargs)

    with patch.object(CallExecution, "refresh_from_db", fail_first_refresh):
        xl._run_evaluations_standalone(call)

    assert refresh_calls == 1
    assert close_count_at_fault == 1
    assert mock_close_old_connections.call_count == close_count_at_fault + 1

    reloaded = CallExecution.objects.get(id=call.id)
    for cfg in (cfg1, cfg2):
        row = reloaded.eval_outputs[str(cfg.id)]
        assert row["status"] == StatusType.FAILED.value
        assert row["reason"] == REASON_EVAL_GRADING_FAILED
    assert reloaded.call_metadata["eval_completed"] is True


def test_standalone_whole_grading_error_preserves_rows_and_fixes_non_dict(
    organization, workspace
):
    call, _te, _rt, configs, _template = _make_call_fixture(
        organization,
        workspace,
        run_status=TestExecution.ExecutionStatus.EVALUATING,
        call_status=CallExecution.CallStatus.ANALYZING,
        eval_count=8,
    )
    cfg_a, cfg_b, cfg_c, cfg_d, cfg_e, cfg_f, cfg_g, cfg_h = configs

    sealed_verdict = {
        "output": "Passed",
        "reason": "Looks good",
        "output_type": "Pass/Fail",
        "name": cfg_a.name,
    }
    prior_failed = {
        "status": StatusType.FAILED.value,
        "error": "error",
        "reason": "specific prior reason",
        "output": None,
        "output_type": "Pass/Fail",
        "name": cfg_b.name,
        "timestamp": "2026-01-01T00:00:00+00:00",
    }
    harness_row = {
        "name": cfg_c.name,
        "output": "Passed",
        "output_type": "Pass/Fail",
        "status": "completed",
        "source": "harness",
        "kind": "judge",
    }
    pending_with_held = pending_placeholder(harness_row)
    pending_bare = {"status": "pending"}

    def seed_slots_with_pending():
        CallExecution.objects.filter(id=call.id).update(
            eval_outputs={
                str(cfg_a.id): sealed_verdict,
                str(cfg_b.id): prior_failed,
                str(cfg_c.id): harness_row,
                str(cfg_d.id): pending_with_held,
                str(cfg_e.id): pending_bare,
                str(cfg_g.id): {},
                str(cfg_h.id): "corrupt",
            }
        )

    with patch.object(
        xl,
        "_build_transcript_data",
        side_effect=_one_shot_raise(
            OperationalError("transient db error"),
            before_raise=seed_slots_with_pending,
        ),
    ):
        xl._run_evaluations_standalone(call)

    reloaded = CallExecution.objects.get(id=call.id)
    assert reloaded.eval_outputs[str(cfg_a.id)] == sealed_verdict
    assert reloaded.eval_outputs[str(cfg_b.id)] == prior_failed
    assert reloaded.eval_outputs[str(cfg_c.id)] == harness_row
    assert reloaded.eval_outputs[str(cfg_d.id)] == pending_with_held
    assert reloaded.eval_outputs[str(cfg_e.id)] == pending_bare
    for cfg in (cfg_f, cfg_g, cfg_h):
        row = reloaded.eval_outputs[str(cfg.id)]
        assert row["status"] == StatusType.FAILED.value
        assert row["reason"] == REASON_EVAL_GRADING_FAILED
    assert reloaded.call_metadata.get("eval_completed") is False

    call2, _te2, _rt2, configs2, _template2 = _make_call_fixture(
        organization,
        workspace,
        run_status=TestExecution.ExecutionStatus.EVALUATING,
        call_status=CallExecution.CallStatus.ANALYZING,
        eval_count=6,
    )
    c_a, c_b, c_c, c_f, c_g, c_h = configs2

    def seed_slots_without_pending():
        CallExecution.objects.filter(id=call2.id).update(
            eval_outputs={
                str(c_a.id): sealed_verdict,
                str(c_b.id): prior_failed,
                str(c_c.id): harness_row,
                str(c_g.id): {},
                str(c_h.id): "corrupt",
            }
        )

    with patch.object(
        xl,
        "_build_transcript_data",
        side_effect=_one_shot_raise(
            OperationalError("transient db error"),
            before_raise=seed_slots_without_pending,
        ),
    ):
        xl._run_evaluations_standalone(call2)

    reloaded2 = CallExecution.objects.get(id=call2.id)
    assert reloaded2.eval_outputs[str(c_a.id)] == sealed_verdict
    assert reloaded2.eval_outputs[str(c_b.id)] == prior_failed
    assert reloaded2.eval_outputs[str(c_c.id)] == harness_row
    for cfg in (c_f, c_g, c_h):
        row = reloaded2.eval_outputs[str(cfg.id)]
        assert row["status"] == StatusType.FAILED.value
        assert row["reason"] == REASON_EVAL_GRADING_FAILED
    assert reloaded2.call_metadata["eval_completed"] is True


@pytest.mark.parametrize(
    ("target", "new_status"),
    [
        ("test_execution", TestExecution.ExecutionStatus.CANCELLING),
        ("test_execution", TestExecution.ExecutionStatus.CANCELLED),
        ("call_execution", CallExecution.CallStatus.PENDING),
        ("call_execution", CallExecution.CallStatus.REGISTERED),
        ("call_execution", CallExecution.CallStatus.ONGOING),
    ],
    ids=[
        "run_cancelling",
        "run_cancelled",
        "call_pending",
        "call_registered",
        "call_ongoing",
    ],
)
def test_standalone_whole_grading_error_respects_cancel_and_call_phase_gates(
    organization, workspace, target, new_status
):
    call, te, _rt, _configs, _template = _make_call_fixture(
        organization,
        workspace,
        run_status=TestExecution.ExecutionStatus.EVALUATING,
        call_status=CallExecution.CallStatus.ANALYZING,
        eval_count=2,
    )
    expected_metadata: dict = {}

    def mutate_before_raise():
        if target == "test_execution":
            TestExecution.objects.filter(id=te.id).update(status=new_status)
        else:
            CallExecution.objects.filter(id=call.id).update(status=new_status)
        expected_metadata.update(CallExecution.objects.get(id=call.id).call_metadata)

    with patch.object(
        xl,
        "_build_transcript_data",
        side_effect=_one_shot_raise(
            OperationalError("whole grading error"),
            before_raise=mutate_before_raise,
        ),
    ):
        xl._run_evaluations_standalone(call)

    reloaded = CallExecution.objects.get(id=call.id)
    assert reloaded.eval_outputs == {}
    assert reloaded.call_metadata == expected_metadata
    assert reloaded.call_metadata.get("eval_completed") is False


@pytest.mark.parametrize(
    ("target", "new_status"),
    [
        ("test_execution", TestExecution.ExecutionStatus.CANCELLING),
        ("call_execution", CallExecution.CallStatus.PENDING),
    ],
    ids=["run_cancelling", "call_pending"],
)
def test_standalone_post_loop_fallback_respects_cancel_and_call_phase_gates(
    organization, workspace, target, new_status
):
    call, te, _rt, _configs, _template = _make_call_fixture(
        organization,
        workspace,
        run_status=TestExecution.ExecutionStatus.EVALUATING,
        call_status=CallExecution.CallStatus.ANALYZING,
        eval_count=1,
    )

    def fail_and_mutate(*_args, **_kwargs):
        if target == "test_execution":
            TestExecution.objects.filter(id=te.id).update(status=new_status)
        else:
            CallExecution.objects.filter(id=call.id).update(status=new_status)
        raise RuntimeError("failed before writing row")

    with (
        patch.object(
            xl, "_build_transcript_data", return_value=dict(SAMPLE_TRANSCRIPT_DATA)
        ),
        patch.object(xl, "_run_single_evaluation", side_effect=fail_and_mutate),
    ):
        xl._run_evaluations_standalone(call)

    reloaded = CallExecution.objects.get(id=call.id)
    assert reloaded.eval_outputs == {}
    assert reloaded.call_metadata.get("eval_completed") is False


def test_standalone_loop_pre_single_eval_error_batches_fallback_and_isolates_configs(
    organization, workspace, mock_close_old_connections
):
    call, _te, _rt, (cfg1, cfg2, cfg3), _template = _make_call_fixture(
        organization,
        workspace,
        run_status=TestExecution.ExecutionStatus.EVALUATING,
        call_status=CallExecution.CallStatus.ANALYZING,
        eval_count=3,
    )
    cfg2_verdict = {
        "output": "Passed",
        "reason": "Config 2 passed",
        "output_type": "Pass/Fail",
        "name": cfg2.name,
    }

    def single_eval_side_effect(
        eval_config, call_exec, _transcript, usage_run=None, **_kwargs
    ):
        if eval_config.id in (cfg1.id, cfg3.id):
            raise RuntimeError("failed before writing row")
        outputs = dict(call_exec.eval_outputs or {})
        outputs[str(eval_config.id)] = cfg2_verdict
        call_exec.eval_outputs = outputs
        call_exec.save(update_fields=["eval_outputs"])

    mock_close_old_connections.reset_mock()
    with (
        patch.object(
            xl, "_build_transcript_data", return_value=dict(SAMPLE_TRANSCRIPT_DATA)
        ),
        patch.object(xl, "_run_single_evaluation", side_effect=single_eval_side_effect),
    ):
        xl._run_evaluations_standalone(call)

    assert mock_close_old_connections.call_count == 2
    reloaded = CallExecution.objects.get(id=call.id)
    assert reloaded.eval_outputs[str(cfg2.id)] == cfg2_verdict
    for cfg in (cfg1, cfg3):
        row = reloaded.eval_outputs[str(cfg.id)]
        assert row["status"] == StatusType.FAILED.value
        assert row["reason"] == REASON_EVAL_RESULT_NOT_SAVED
    assert (
        getattr(scoring_status, "REASON_EVAL_RESULT_NOT_SAVED", None)
        == _EXPECTED_RESULT_NOT_SAVED_REASON
    )
    assert (
        reloaded.eval_outputs[str(cfg1.id)]["timestamp"]
        == reloaded.eval_outputs[str(cfg3.id)]["timestamp"]
    )
    assert reloaded.call_metadata["eval_completed"] is True

    call2, _te2, _rt2, (iso_cfg1, iso_cfg2), _template2 = _make_call_fixture(
        organization,
        workspace,
        run_status=TestExecution.ExecutionStatus.EVALUATING,
        call_status=CallExecution.CallStatus.ANALYZING,
        eval_count=2,
    )
    iso_cfg2_verdict = {
        "output": "Passed",
        "reason": "Config 2 kept intact",
        "output_type": "Pass/Fail",
        "name": iso_cfg2.name,
    }

    def iso_single_eval(eval_config, call_exec, _transcript, usage_run=None, **_kwargs):
        if eval_config.id == iso_cfg1.id:
            raise RuntimeError("pre-save error")
        outputs = dict(call_exec.eval_outputs or {})
        outputs[str(eval_config.id)] = iso_cfg2_verdict
        call_exec.eval_outputs = outputs
        call_exec.save(update_fields=["eval_outputs"])

    close_calls = 0

    def fail_fallback_close():
        nonlocal close_calls
        close_calls += 1
        if close_calls == 2:
            raise OperationalError("secret-fallback-token-xyz")

    mock_close_old_connections.side_effect = fail_fallback_close
    with (
        capture_logs() as logs,
        patch.object(
            xl, "_build_transcript_data", return_value=dict(SAMPLE_TRANSCRIPT_DATA)
        ),
        patch.object(xl, "_run_single_evaluation", side_effect=iso_single_eval),
        patch.object(
            xl, "_check_eval_completion", wraps=xl._check_eval_completion
        ) as spy_check,
    ):
        xl._run_evaluations_standalone(call2)

    reloaded2 = CallExecution.objects.get(id=call2.id)
    assert reloaded2.eval_outputs[str(iso_cfg2.id)] == iso_cfg2_verdict
    assert spy_check.call_count == 1
    [warn] = [
        e
        for e in logs
        if e.get("event") == "standalone_per_eval_failure_row_write_failed"
    ]
    assert warn["error_type"] == "OperationalError"
    assert warn["exception_traceback"][0]["error_type"] == "OperationalError"
    assert "secret-fallback-token-xyz" not in repr(logs)
    assert "exc_info" not in warn
    assert "exception" not in warn


def test_standalone_empty_and_subset_eval_config_ids_on_outer_error(
    organization, workspace
):
    call_active, _te_active, _rt_active, _configs_active, _tpl = _make_call_fixture(
        organization,
        workspace,
        run_status=TestExecution.ExecutionStatus.EVALUATING,
        call_status=CallExecution.CallStatus.ANALYZING,
        eval_count=2,
    )
    real_refresh = CallExecution.refresh_from_db
    fired_active = False

    def fail_refresh_active(self, *args, **kwargs):
        nonlocal fired_active
        if not fired_active:
            fired_active = True
            raise OperationalError("outer fault with empty ids")
        return real_refresh(self, *args, **kwargs)

    with patch.object(CallExecution, "refresh_from_db", fail_refresh_active):
        xl._run_evaluations_standalone(call_active, eval_config_ids=[])

    reloaded_active = CallExecution.objects.get(id=call_active.id)
    assert reloaded_active.eval_outputs == {}
    assert reloaded_active.call_metadata["eval_completed"] is True

    call_cancelling, te_cancelling, _rt_c, _configs_c, _tpl_c = _make_call_fixture(
        organization,
        workspace,
        run_status=TestExecution.ExecutionStatus.EVALUATING,
        call_status=CallExecution.CallStatus.ANALYZING,
        eval_count=2,
    )
    fired_cancelling = False

    def fail_refresh_cancelling(self, *args, **kwargs):
        nonlocal fired_cancelling
        if not fired_cancelling:
            fired_cancelling = True
            TestExecution.objects.filter(id=te_cancelling.id).update(
                status=TestExecution.ExecutionStatus.CANCELLING
            )
            raise OperationalError("outer fault while cancelling")
        return real_refresh(self, *args, **kwargs)

    with patch.object(CallExecution, "refresh_from_db", fail_refresh_cancelling):
        xl._run_evaluations_standalone(call_cancelling, eval_config_ids=[])

    reloaded_cancelling = CallExecution.objects.get(id=call_cancelling.id)
    assert reloaded_cancelling.eval_outputs == {}
    assert reloaded_cancelling.call_metadata.get("eval_completed") is False

    call_subset, _te_sub, _rt_sub, (sub_cfg1, sub_cfg2), _tpl_s = _make_call_fixture(
        organization,
        workspace,
        run_status=TestExecution.ExecutionStatus.EVALUATING,
        call_status=CallExecution.CallStatus.ANALYZING,
        eval_count=2,
    )
    with patch.object(
        xl,
        "_build_transcript_data",
        side_effect=_one_shot_raise(OperationalError("subset outer fault")),
    ):
        xl._run_evaluations_standalone(call_subset, eval_config_ids=[sub_cfg1.id])

    reloaded_subset = CallExecution.objects.get(id=call_subset.id)
    assert set(reloaded_subset.eval_outputs.keys()) == {str(sub_cfg1.id)}
    sub_row = reloaded_subset.eval_outputs[str(sub_cfg1.id)]
    assert sub_row["status"] == StatusType.FAILED.value
    assert sub_row["reason"] == REASON_EVAL_GRADING_FAILED
    assert str(sub_cfg2.id) not in reloaded_subset.eval_outputs
    assert reloaded_subset.call_metadata["eval_completed"] is True


def test_single_eval_error_uses_failed_evaluation_reason_without_fallback_tx(
    organization, workspace, mock_close_old_connections
):
    call_val, _te1, _rt1, (cfg_val,), _tpl1 = _make_call_fixture(
        organization,
        workspace,
        run_status=TestExecution.ExecutionStatus.EVALUATING,
        call_status=CallExecution.CallStatus.ANALYZING,
        eval_count=1,
    )
    mock_close_old_connections.reset_mock()
    with (
        patch.object(
            xl, "_build_transcript_data", return_value=dict(SAMPLE_TRANSCRIPT_DATA)
        ),
        patch.object(
            evals_mod,
            "run_eval_func",
            side_effect=ValueError("custom model error"),
        ),
    ):
        xl._run_evaluations_standalone(call_val, eval_config_ids=[cfg_val.id])

    reloaded_val = CallExecution.objects.get(id=call_val.id)
    val_row = reloaded_val.eval_outputs[str(cfg_val.id)]
    assert val_row["status"] == StatusType.FAILED.value
    assert val_row["reason"] == EVALUATION_FAILED_REASON
    assert val_row["reason"] != REASON_EVAL_GRADING_FAILED
    assert val_row["reason"] != REASON_EVAL_RESULT_NOT_SAVED
    assert mock_close_old_connections.call_count == 2

    call_cfg, _te2, _rt2, (cfg_setup,), _tpl2 = _make_call_fixture(
        organization,
        workspace,
        run_status=TestExecution.ExecutionStatus.EVALUATING,
        call_status=CallExecution.CallStatus.ANALYZING,
        eval_count=1,
    )
    mock_close_old_connections.reset_mock()
    with (
        patch.object(
            xl, "_build_transcript_data", return_value=dict(SAMPLE_TRANSCRIPT_DATA)
        ),
        patch.object(
            evals_mod,
            "run_eval_func",
            side_effect=EvalConfigError("custom setup error"),
        ),
    ):
        xl._run_evaluations_standalone(call_cfg, eval_config_ids=[cfg_setup.id])

    reloaded_cfg = CallExecution.objects.get(id=call_cfg.id)
    cfg_row = reloaded_cfg.eval_outputs[str(cfg_setup.id)]
    assert cfg_row["status"] == StatusType.FAILED.value
    assert cfg_row["reason"] == "custom setup error"
    assert cfg_row["reason"] != REASON_EVAL_GRADING_FAILED
    assert cfg_row["reason"] != REASON_EVAL_RESULT_NOT_SAVED
    assert mock_close_old_connections.call_count == 2


def test_fresh_active_analyzing_run_writes_failed_rows_on_outer_error(
    organization, workspace
):
    call, _te, _rt, (cfg1, cfg2), _template = _make_call_fixture(
        organization,
        workspace,
        run_status=TestExecution.ExecutionStatus.RUNNING,
        call_status=CallExecution.CallStatus.ANALYZING,
        eval_count=2,
        call_metadata={"eval_completed": False},
    )

    with patch.object(
        xl,
        "_build_transcript_data",
        side_effect=_one_shot_raise(OperationalError("db reset")),
    ):
        xl._run_evaluations_standalone(call)

    reloaded = CallExecution.objects.get(id=call.id)
    for cfg in (cfg1, cfg2):
        row = reloaded.eval_outputs[str(cfg.id)]
        assert row["status"] == StatusType.FAILED.value
        assert row["reason"] == REASON_EVAL_GRADING_FAILED
    assert reloaded.call_metadata["eval_completed"] is True


def test_outer_recovery_failure_logs_sanitized_warning_without_leaking_secret(
    organization, workspace, mock_close_old_connections
):
    call, _te, _rt, _configs, _template = _make_call_fixture(
        organization,
        workspace,
        run_status=TestExecution.ExecutionStatus.EVALUATING,
        call_status=CallExecution.CallStatus.ANALYZING,
        eval_count=1,
    )
    close_calls = 0

    def fail_recovery_close():
        nonlocal close_calls
        close_calls += 1
        if close_calls == 2:
            raise OperationalError("recovery-secret-marker-zzz")

    mock_close_old_connections.side_effect = fail_recovery_close
    with (
        capture_logs() as logs,
        patch.object(
            xl,
            "_build_transcript_data",
            side_effect=_one_shot_raise(OperationalError("outer-secret-marker-aaa")),
        ),
    ):
        xl._run_evaluations_standalone(call)

    [outer] = [
        e for e in logs if e.get("event") == "simulate_evaluations_standalone_failed"
    ]
    assert outer["error_type"] == "OperationalError"
    [warn] = [
        e for e in logs if e.get("event") == "standalone_eval_failure_row_write_failed"
    ]
    assert warn["error_type"] == "OperationalError"
    assert warn["exception_traceback"][0]["error_type"] == "OperationalError"
    assert "outer-secret-marker-aaa" not in repr(logs)
    assert "recovery-secret-marker-zzz" not in repr(logs)
    for entry in logs:
        assert "exc_info" not in entry
        assert "exception" not in entry


@pytest.mark.parametrize(
    ("initial_staged_at", "new_staged_at"),
    [
        (None, "2026-12-17T10:00:00+00:00"),
        ("2026-12-17T09:00:00+00:00", "2026-12-17T10:00:00+00:00"),
        ("2026-12-17T09:00:00+00:00", None),
    ],
    ids=[
        "fresh_to_restaged",
        "rerun_to_newer_rerun",
        "rerun_to_restored",
    ],
)
def test_standalone_whole_grading_error_skips_when_restaged_or_restored(
    organization, workspace, initial_staged_at, new_staged_at
):
    initial_metadata: dict = {"eval_completed": False}
    if initial_staged_at is not None:
        initial_metadata[EVAL_ONLY_STAGED_AT_KEY] = initial_staged_at
    call, _te, _rt, _configs, _template = _make_call_fixture(
        organization,
        workspace,
        run_status=TestExecution.ExecutionStatus.EVALUATING,
        call_status=CallExecution.CallStatus.ANALYZING,
        eval_count=2,
        call_metadata=initial_metadata,
    )
    expected_metadata: dict = {}

    def restage_before_raise():
        metadata = dict(CallExecution.objects.get(id=call.id).call_metadata or {})
        if new_staged_at is None:
            metadata.pop(EVAL_ONLY_STAGED_AT_KEY, None)
        else:
            metadata[EVAL_ONLY_STAGED_AT_KEY] = new_staged_at
        metadata["eval_completed"] = False
        CallExecution.objects.filter(id=call.id).update(call_metadata=metadata)
        expected_metadata.update(metadata)

    with patch.object(
        xl,
        "_build_transcript_data",
        side_effect=_one_shot_raise(
            OperationalError("whole grading error"),
            before_raise=restage_before_raise,
        ),
    ):
        xl._run_evaluations_standalone(call)

    reloaded = CallExecution.objects.get(id=call.id)
    assert reloaded.eval_outputs == {}
    assert reloaded.call_metadata == expected_metadata
    assert reloaded.call_metadata.get("eval_completed") is False


def test_standalone_whole_grading_error_writes_rows_when_stage_token_matches(
    organization, workspace
):
    staged_at = "2026-12-17T09:00:00+00:00"
    call, _te, _rt, (cfg1, cfg2), _template = _make_call_fixture(
        organization,
        workspace,
        run_status=TestExecution.ExecutionStatus.EVALUATING,
        call_status=CallExecution.CallStatus.ANALYZING,
        eval_count=2,
        call_metadata={
            "eval_completed": False,
            EVAL_ONLY_STAGED_AT_KEY: staged_at,
        },
    )

    with patch.object(
        xl,
        "_build_transcript_data",
        side_effect=_one_shot_raise(OperationalError("whole grading error")),
    ):
        xl._run_evaluations_standalone(call)

    reloaded = CallExecution.objects.get(id=call.id)
    for cfg in (cfg1, cfg2):
        row = reloaded.eval_outputs[str(cfg.id)]
        assert row["status"] == StatusType.FAILED.value
        assert row["reason"] == REASON_EVAL_GRADING_FAILED
    assert reloaded.call_metadata["eval_completed"] is True
    assert reloaded.call_metadata[EVAL_ONLY_STAGED_AT_KEY] == staged_at


@pytest.mark.parametrize(
    ("initial_staged_at", "new_staged_at"),
    [
        (None, "2026-12-17T10:00:00+00:00"),
        ("2026-12-17T09:00:00+00:00", "2026-12-17T10:00:00+00:00"),
    ],
    ids=["fresh_to_restaged", "rerun_to_newer_rerun"],
)
def test_standalone_post_loop_fallback_skips_when_restaged(
    organization, workspace, initial_staged_at, new_staged_at
):
    initial_metadata: dict = {"eval_completed": False}
    if initial_staged_at is not None:
        initial_metadata[EVAL_ONLY_STAGED_AT_KEY] = initial_staged_at
    call, _te, _rt, _configs, _template = _make_call_fixture(
        organization,
        workspace,
        run_status=TestExecution.ExecutionStatus.EVALUATING,
        call_status=CallExecution.CallStatus.ANALYZING,
        eval_count=1,
        call_metadata=initial_metadata,
    )

    def fail_and_restage(*_args, **_kwargs):
        metadata = dict(CallExecution.objects.get(id=call.id).call_metadata or {})
        metadata[EVAL_ONLY_STAGED_AT_KEY] = new_staged_at
        metadata["eval_completed"] = False
        CallExecution.objects.filter(id=call.id).update(call_metadata=metadata)
        raise RuntimeError("failed before writing row")

    with (
        patch.object(
            xl, "_build_transcript_data", return_value=dict(SAMPLE_TRANSCRIPT_DATA)
        ),
        patch.object(xl, "_run_single_evaluation", side_effect=fail_and_restage),
    ):
        xl._run_evaluations_standalone(call)

    reloaded = CallExecution.objects.get(id=call.id)
    assert reloaded.eval_outputs == {}
    assert reloaded.call_metadata.get("eval_completed") is False


def test_standalone_single_eval_save_db_error_triggers_post_loop_fallback(
    organization, workspace, mock_close_old_connections
):
    call, _te, _rt, (cfg,), _template = _make_call_fixture(
        organization,
        workspace,
        run_status=TestExecution.ExecutionStatus.EVALUATING,
        call_status=CallExecution.CallStatus.ANALYZING,
        eval_count=1,
    )
    real_save = CallExecution.save
    save_failures = 0

    def fail_single_eval_save(self, *args, **kwargs):
        nonlocal save_failures
        if kwargs.get("update_fields") == ["eval_outputs"]:
            save_failures += 1
            assert str(cfg.id) in (self.eval_outputs or {})
            raise OperationalError("db connection lost during save")
        return real_save(self, *args, **kwargs)

    mock_close_old_connections.reset_mock()
    with (
        patch.object(
            xl, "_build_transcript_data", return_value=dict(SAMPLE_TRANSCRIPT_DATA)
        ),
        patch.object(
            evals_mod,
            "run_eval_func",
            return_value={
                "output": "Passed",
                "reason": "Looks good",
                "output_type": "Pass/Fail",
            },
        ),
        patch.object(CallExecution, "save", fail_single_eval_save),
    ):
        xl._run_evaluations_standalone(call, eval_config_ids=[cfg.id])

    assert save_failures == 2
    assert mock_close_old_connections.call_count == 3
    reloaded = CallExecution.objects.get(id=call.id)
    row = reloaded.eval_outputs[str(cfg.id)]
    assert row["status"] == StatusType.FAILED.value
    assert row["reason"] == REASON_EVAL_RESULT_NOT_SAVED
    assert row["output"] is None
    assert reloaded.call_metadata["eval_completed"] is True
