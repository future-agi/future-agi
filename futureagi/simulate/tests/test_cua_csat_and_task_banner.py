"""Unit and DB tests for CUA per-scenario task banner and CUA-aware CSAT scoring."""

from __future__ import annotations

import ast
import uuid
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from django.utils import timezone

from simulate.constants.csat_score_prompt import (
    CSAT_SCORE_PROMPT,
    CUA_CSAT_SCORE_PROMPT,
)
from simulate.management.commands.ingest_alk_local_run import (
    _normalize_local_scenario_doc,
)
from simulate.models import (
    AgentDefinition,
    CallExecution,
    HostedHarnessExecution,
    HostedHarnessJob,
    HostedHarnessScenario,
    RunTest,
    Scenarios,
    TestExecution,
)
from simulate.services.browser_surface import build_visual_evidence
from simulate.services.scoring_status import REASON_CSAT_NO_EVIDENCE
from simulate.tasks import alk_sim


def _shared_legacy_scenario() -> SimpleNamespace:
    return SimpleNamespace(
        name="Taskly Browser CUA",
        description="Browser CUA task manager agent (shared environment one-liner)",
        prompt=None,
    )


# ---------------------------------------------------------------------------
# 1. Per-scenario "Scenario task" banner & persona fallback
# ---------------------------------------------------------------------------


def test_build_visual_evidence_uses_distinct_source_scenario_task_not_shared_one_liner() -> (
    None
):
    shared_scenario = _shared_legacy_scenario()

    call_a = SimpleNamespace(
        scenario=shared_scenario,
        hosted_harness_execution=SimpleNamespace(
            source_scenario=SimpleNamespace(
                scenario_key="create_invoice_refund",
                name="Create Invoice Refund",
                instruction="Open invoice #4021 in Acme Admin and issue a partial $45 refund.",
                tests="Invoice #4021 status is partially_refunded in DB.",
                persona={"name": "Priya", "role": "Billing Specialist"},
                surface_task=None,
            )
        ),
        call_metadata={
            "alk_visual_artifacts": {
                "surface": "browser",
                "timeline": {
                    "steps": [{"step": 1, "action": "click", "x": 100, "y": 200}]
                },
            }
        },
    )
    call_b = SimpleNamespace(
        scenario=shared_scenario,
        hosted_harness_execution=SimpleNamespace(
            source_scenario=SimpleNamespace(
                scenario_key="archive_stale_tickets",
                name="Archive Stale Tickets",
                instruction="Filter support queue by >30 days idle and archive all resolved tickets.",
                tests="Resolved tickets older than 30 days are archived.",
                persona={"name": "Devon", "occupation": "Support Ops"},
                surface_task=None,
            )
        ),
        call_metadata={
            "alk_visual_artifacts": {
                "surface": "browser",
                "timeline": {
                    "steps": [{"step": 1, "action": "click", "x": 300, "y": 400}]
                },
            }
        },
    )

    ev_a = build_visual_evidence(call_a)
    ev_b = build_visual_evidence(call_b)
    assert ev_a is not None and ev_b is not None
    assert (
        ev_a["task"]
        == "Open invoice #4021 in Acme Admin and issue a partial $45 refund."
    )
    assert (
        ev_b["task"]
        == "Filter support queue by >30 days idle and archive all resolved tickets."
    )
    assert ev_a["task"] != ev_b["task"]
    assert ev_a["task"] != shared_scenario.description
    assert ev_a["persona"] == {"name": "Priya", "role": "Billing Specialist"}
    assert ev_b["persona"] == {"name": "Devon", "role": "Support Ops"}


def test_build_visual_evidence_task_precedence_chain() -> None:
    shared_scenario = SimpleNamespace(
        prompt="Legacy prompt fallback",
        description="Shared environment one-liner",
    )
    src = SimpleNamespace(
        scenario_key="close-quarter_ledger",
        name="Close Quarter Ledger",
        situation="",
        instruction="Reconcile Q3 ledger entries.",
        surface_task=None,
        persona={"name": "Maya", "role": "Controller"},
    )

    # 1. visual_map["task"] takes top precedence
    call_1 = SimpleNamespace(
        scenario=shared_scenario,
        source_scenario=src,
        call_metadata={
            "alk_visual_artifacts": {
                "surface": "browser",
                "task": "Explicit visual task",
                "timeline": {"task": "Timeline task", "steps": []},
                "persona": {"name": "Visual Persona", "role": "Admin"},
            }
        },
    )
    ev_1 = build_visual_evidence(call_1)
    assert ev_1 is not None
    assert ev_1["task"] == "Explicit visual task"
    assert ev_1["persona"] == {"name": "Visual Persona", "role": "Admin"}

    # 2. timeline["task"] wins when visual_map["task"] is blank
    call_2 = SimpleNamespace(
        scenario=shared_scenario,
        source_scenario=src,
        call_metadata={
            "alk_visual_artifacts": {
                "surface": "browser",
                "task": "   ",
                "timeline": {"task": "Timeline task", "steps": []},
            }
        },
    )
    ev_2 = build_visual_evidence(call_2)
    assert ev_2 is not None
    assert ev_2["task"] == "Timeline task"
    assert ev_2["persona"] == {"name": "Maya", "role": "Controller"}

    # 3. source_scenario wins when visual_map and timeline lack task (including humanized scenario_key fallback)
    key_only_src = SimpleNamespace(
        scenario_key="close-quarter_ledger",
        name="",
        instruction="",
        tests="",
        surface_task=None,
        persona=None,
    )
    call_3 = SimpleNamespace(
        scenario=shared_scenario,
        hosted_registration=key_only_src,
        call_metadata={
            "alk_visual_artifacts": {
                "surface": "desktop",
                "timeline": {"steps": [{"step": 1, "action": "key", "keys": "Return"}]},
            }
        },
    )
    ev_3 = build_visual_evidence(call_3)
    assert ev_3 is not None
    assert ev_3["task"] == "close quarter ledger"

    # 4 & 5. scenario.prompt then scenario.description when no source_scenario exists
    call_4 = SimpleNamespace(
        scenario=shared_scenario,
        call_metadata={"alk_visual_artifacts": {"surface": "browser"}},
    )
    assert build_visual_evidence(call_4)["task"] == "Legacy prompt fallback"

    call_5 = SimpleNamespace(
        scenario=SimpleNamespace(
            prompt=None, description="Shared environment one-liner"
        ),
        call_metadata={"alk_visual_artifacts": {"surface": "browser"}},
    )
    assert build_visual_evidence(call_5)["task"] == "Shared environment one-liner"


def test_run_results_v3_detail_view_selects_related_source_scenario() -> None:
    view_path = Path(__file__).resolve().parents[1] / "views" / "run_results_v3.py"
    source = view_path.read_text(encoding="utf-8")
    tree = ast.parse(source)
    selected_args: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.ClassDef) and node.name == "CallExecutionV3DetailView":
            for sub in ast.walk(node):
                if (
                    isinstance(sub, ast.Call)
                    and isinstance(sub.func, ast.Attribute)
                    and sub.func.attr == "select_related"
                ):
                    for arg in sub.args:
                        if isinstance(arg, ast.Constant) and isinstance(arg.value, str):
                            selected_args.append(arg.value)
    assert "hosted_harness_execution__source_scenario" in selected_args
    assert "hosted_registration" in selected_args


def test_normalize_local_scenario_doc_maps_situation_and_preserves_instruction() -> (
    None
):
    from_situation = _normalize_local_scenario_doc(
        {
            "situation": "Export Q4 payroll CSV from desktop app.",
            "expected_outcome": "CSV exists in ~/Exports/q4-payroll.csv.",
        },
        "export-q4",
    )
    assert from_situation["scenario_key"] == "export-q4"
    assert from_situation["instruction"] == "Export Q4 payroll CSV from desktop app."
    assert from_situation["tests"] == "CSV exists in ~/Exports/q4-payroll.csv."

    explicit = _normalize_local_scenario_doc(
        {
            "scenario_key": "explicit-key",
            "instruction": "Primary instruction text.",
            "situation": "Should not overwrite instruction.",
            "tests": "Primary tests text.",
            "expected_outcome": "Should not overwrite tests.",
        },
        "fallback-key",
    )
    assert explicit["scenario_key"] == "explicit-key"
    assert explicit["instruction"] == "Primary instruction text."
    assert explicit["tests"] == "Primary tests text."


# ---------------------------------------------------------------------------
# 2. CUA-aware CSAT prompt, evidence builder, and task orchestration
# ---------------------------------------------------------------------------


def test_csat_prompts_preserve_legacy_and_define_cua_prompt() -> None:
    assert CSAT_SCORE_PROMPT["name"] == "csat_score"
    assert CSAT_SCORE_PROMPT["choices"] == [str(i) for i in range(1, 11)]
    assert CSAT_SCORE_PROMPT["multi_choice"] is False

    assert CUA_CSAT_SCORE_PROMPT["name"] == "cua_csat_score"
    assert CUA_CSAT_SCORE_PROMPT["choices"] == [str(i) for i in range(1, 11)]
    assert CUA_CSAT_SCORE_PROMPT["multi_choice"] is False
    assert "browser or desktop" in CUA_CSAT_SCORE_PROMPT["criteria"].lower()
    assert "recorded evidence" in CUA_CSAT_SCORE_PROMPT["criteria"].lower()


def test_is_cua_call_detection() -> None:
    assert alk_sim._is_cua_call(
        SimpleNamespace(call_metadata={"alk_visual_artifacts": {"surface": "browser"}})
    )
    assert alk_sim._is_cua_call(
        SimpleNamespace(
            call_metadata={
                "alk_visual_artifacts": {"timeline": {"steps": [{"action": "click"}]}}
            }
        )
    )
    assert alk_sim._is_cua_call(SimpleNamespace(call_metadata={"surface": "desktop"}))
    assert alk_sim._is_cua_call(SimpleNamespace(call_metadata={"surface": "hybrid"}))

    assert not alk_sim._is_cua_call(SimpleNamespace(call_metadata={}))
    assert not alk_sim._is_cua_call(
        SimpleNamespace(call_metadata={"alk_visual_artifacts": {}})
    )
    assert not alk_sim._is_cua_call(
        SimpleNamespace(
            call_metadata={"csat_status": "pending", "harness_scenario_key": "voice-1"}
        )
    )


def test_build_cua_csat_evidence_formats_all_sections_and_bounds_large_timelines() -> (
    None
):
    call = SimpleNamespace(
        id="cua-call-1",
        simulation_call_type=CallExecution.SimulationCallType.TEXT,
        source_scenario=SimpleNamespace(
            scenario_key="refund_order",
            name="Refund Order",
            instruction="Issue a full refund for order #9912 on admin.acme.test.",
            surface_task=None,
        ),
        call_metadata={
            "alk_visual_artifacts": {
                "surface": "browser",
                "timeline": {
                    "steps": [
                        {
                            "step": 1,
                            "action": "navigate",
                            "url": "https://admin.acme.test/orders/9912",
                        },
                        {
                            "step": 2,
                            "action": "click",
                            "url": "https://admin.acme.test/orders/9912",
                            "target": "button#refund-full",
                            "detail": "Clicked full refund button",
                        },
                    ]
                },
                "site_changes": [
                    {"table": "orders", "action": "update", "result": "refunded"}
                ],
                "cua_guards": {
                    "all_passed": True,
                    "cdp_blocked": 0,
                    "egress_blocked": 0,
                    "dom_spoof_detected": False,
                    "fake_completion": False,
                    "stuck_loop": False,
                },
                "expected_checks": [
                    {
                        "name": "order_refunded_in_db",
                        "held": True,
                        "judged": True,
                        "reason": "status=refunded",
                    }
                ],
            }
        },
    )

    with patch.object(
        alk_sim,
        "_build_transcript_text",
        return_value="Customer: Please refund order #9912.\nAgent: Done, order #9912 has been refunded.",
    ):
        evidence = alk_sim._build_cua_csat_evidence(call)

    assert evidence is not None
    assert "## User Query / Task" in evidence
    assert "Issue a full refund for order #9912 on admin.acme.test." in evidence
    assert "## Surface & Browser/Desktop Execution" in evidence
    assert "Surface: browser" in evidence
    assert "https://admin.acme.test/orders/9912" in evidence
    assert "Step 2: click" in evidence
    assert "button#refund-full" in evidence
    assert "## State Changes & Guard Signals" in evidence
    assert "table=orders, action=update, result=refunded" in evidence
    assert "cdp_blocked: 0" in evidence
    assert "dom_spoof_detected: False" in evidence
    assert "fake_completion: False" in evidence
    assert "stuck_loop: False" in evidence
    assert "## Expected Checks / Sub-goal Outcomes" in evidence
    assert "order_refunded_in_db: passed (status=refunded)" in evidence
    assert "## Agent Conversation / Final Response" in evidence
    assert "order #9912 has been refunded" in evidence

    # Oversized timeline (>60 steps + massive payload) must stay cleanly bounded <= 14,000 chars.
    huge_steps = [
        {
            "step": idx,
            "action": "type",
            "url": f"https://admin.acme.test/step/{idx}",
            "target": f"input#field-{idx}",
            "text": "x" * 300,
            "detail": "y" * 300,
        }
        for idx in range(1, 120)
    ]
    huge_call = SimpleNamespace(
        id="cua-call-huge",
        simulation_call_type=CallExecution.SimulationCallType.TEXT,
        source_scenario=SimpleNamespace(instruction="Big task " + ("z" * 4000)),
        call_metadata={
            "alk_visual_artifacts": {
                "surface": "desktop",
                "timeline": {"steps": huge_steps},
                "cua_guards": {"all_passed": False, "stuck_loop": True},
                "expected_checks": [{"name": "file_saved", "held": False}],
            }
        },
    )
    with patch.object(
        alk_sim, "_build_transcript_text", return_value="Agent: " + ("w" * 20000)
    ):
        bounded = alk_sim._build_cua_csat_evidence(huge_call)

    assert bounded is not None
    assert len(bounded) <= alk_sim._MAX_CUA_EVIDENCE_CHARS
    assert "59 additional steps omitted" in bounded
    assert "Step 60:" in bounded
    assert "Step 61:" not in bounded
    assert "stuck_loop: True" in bounded
    assert "file_saved: failed" in bounded
    assert "## Agent Conversation / Final Response" in bounded

    # Empty CUA shell with no evidence at all returns None.
    empty_cua = SimpleNamespace(
        id="cua-call-empty",
        simulation_call_type=CallExecution.SimulationCallType.TEXT,
        call_metadata={"alk_visual_artifacts": {"surface": "browser"}},
    )
    with patch.object(alk_sim, "_build_transcript_text", return_value=None):
        assert alk_sim._build_cua_csat_evidence(empty_cua) is None


def _csat_test_execution() -> SimpleNamespace:
    return SimpleNamespace(
        run_test_id=uuid.uuid4(),
        run_test=SimpleNamespace(
            organization_id=uuid.uuid4(), workspace_id=uuid.uuid4()
        ),
    )


@pytest.mark.parametrize("publish_fails", [False, True])
def test_calculate_csat_scores_cua_browser_call_without_audio_or_transcript(
    publish_fails: bool,
) -> None:
    call_id = str(uuid.uuid4())
    call = SimpleNamespace(
        id=call_id,
        test_execution_id=uuid.uuid4(),
        test_execution=_csat_test_execution(),
        status=CallExecution.CallStatus.COMPLETED,
        simulation_call_type=CallExecution.SimulationCallType.TEXT,
        recording_url=None,
        overall_score=None,
        conversation_metrics_data={},
        source_scenario=SimpleNamespace(
            instruction="Book flight SFO->NYC on travel.acme.test.",
            surface_task=None,
        ),
        call_metadata={
            "alk_visual_artifacts": {
                "surface": "browser",
                "timeline": {
                    "steps": [
                        {
                            "step": 1,
                            "action": "click",
                            "url": "https://travel.acme.test/book",
                            "target": "button.confirm",
                        }
                    ]
                },
                "expected_checks": [{"name": "booking_created", "held": True}],
            }
        },
        save=MagicMock(),
    )

    qs = MagicMock()
    qs.get.return_value = call
    mock_eval_cls = MagicMock()
    mock_eval_cls.return_value.run.return_value = SimpleNamespace(
        eval_results=[{"data": {"result": "9"}}]
    )

    with (
        patch("simulate.tasks.alk_sim.close_old_connections"),
        patch.object(alk_sim, "_is_hosted_call", return_value=False),
        patch(
            "simulate.utils.websocket_notifications.schedule_environment_update",
            side_effect=RuntimeError("offline") if publish_fails else None,
        ) as publish,
        patch.object(CallExecution.objects, "select_related", return_value=qs),
        patch.object(alk_sim, "call_errored", return_value=False),
        patch.object(alk_sim, "_build_transcript_text", return_value=None),
        patch.object(alk_sim, "_set_csat_state") as set_state,
        patch.object(alk_sim, "settle_run") as settle_run,
        patch(
            "ee.evals.llm.agent_evaluator.evaluator.AgentEvaluator",
            mock_eval_cls,
        ),
    ):
        alk_sim.calculate_alk_voice_csat_score._original_func(call_id)

    publish.assert_called_once()
    mock_eval_cls.assert_called_once()
    assert (
        mock_eval_cls.call_args.kwargs["rule_prompt"] == alk_sim._CUA_CSAT_RULE_PROMPT
    )
    assert call.conversation_metrics_data["csat_score"] == 9.0
    assert call.overall_score == 9.0
    call.save.assert_called_once_with(
        update_fields=["conversation_metrics_data", "overall_score"]
    )
    set_state.assert_any_call(call, "running")
    set_state.assert_any_call(call, "completed")
    settle_run.assert_called_once_with(call.test_execution_id)


def test_calculate_csat_keeps_voice_and_chat_paths_on_legacy_prompt() -> None:
    # 1. Pure voice call with recording_url uses legacy _CSAT_RULE_PROMPT
    voice_call = SimpleNamespace(
        id=str(uuid.uuid4()),
        test_execution_id=uuid.uuid4(),
        test_execution=_csat_test_execution(),
        status=CallExecution.CallStatus.COMPLETED,
        simulation_call_type=CallExecution.SimulationCallType.VOICE,
        recording_url="https://cdn.example.com/audio.wav",
        overall_score=None,
        conversation_metrics_data={},
        call_metadata={"harness_scenario_key": "voice-1"},
        save=MagicMock(),
    )
    qs_voice = MagicMock()
    qs_voice.get.return_value = voice_call
    mock_eval_voice = MagicMock()
    mock_eval_voice.return_value.run.return_value = SimpleNamespace(
        eval_results=[{"data": {"result": "8"}}]
    )
    with (
        patch("simulate.tasks.alk_sim.close_old_connections"),
        patch.object(alk_sim, "_is_hosted_call", return_value=False),
        patch("simulate.utils.websocket_notifications.schedule_environment_update"),
        patch.object(CallExecution.objects, "select_related", return_value=qs_voice),
        patch.object(alk_sim, "call_errored", return_value=False),
        # No database here: the call's run is taken as one that keeps recordings.
        patch.object(alk_sim, "call_recordings_kept", return_value=True),
        patch.object(
            alk_sim, "server_reachable_url", return_value="http://minio:9000/audio.wav"
        ),
        patch.object(alk_sim, "_set_csat_state"),
        patch.object(alk_sim, "settle_run"),
        patch("ee.evals.llm.agent_evaluator.evaluator.AgentEvaluator", mock_eval_voice),
    ):
        alk_sim.calculate_alk_voice_csat_score._original_func(voice_call.id)

    mock_eval_voice.assert_called_once()
    assert mock_eval_voice.call_args.kwargs["rule_prompt"] == alk_sim._CSAT_RULE_PROMPT
    mock_eval_voice.return_value.run.assert_called_once_with(
        output="http://minio:9000/audio.wav", required_keys=["output"]
    )
    assert voice_call.conversation_metrics_data["csat_score"] == 8.0

    # 2. Pure chat call with transcript uses legacy _CSAT_RULE_PROMPT
    chat_call = SimpleNamespace(
        id=str(uuid.uuid4()),
        test_execution_id=uuid.uuid4(),
        test_execution=_csat_test_execution(),
        status=CallExecution.CallStatus.COMPLETED,
        simulation_call_type=CallExecution.SimulationCallType.TEXT,
        recording_url=None,
        overall_score=None,
        conversation_metrics_data={},
        call_metadata={"harness_scenario_key": "chat-1"},
        save=MagicMock(),
    )
    qs_chat = MagicMock()
    qs_chat.get.return_value = chat_call
    mock_eval_chat = MagicMock()
    mock_eval_chat.return_value.run.return_value = SimpleNamespace(
        eval_results=[{"data": {"result": "7"}}]
    )
    with (
        patch("simulate.tasks.alk_sim.close_old_connections"),
        patch.object(alk_sim, "_is_hosted_call", return_value=False),
        patch("simulate.utils.websocket_notifications.schedule_environment_update"),
        patch.object(CallExecution.objects, "select_related", return_value=qs_chat),
        patch.object(alk_sim, "call_errored", return_value=False),
        patch.object(
            alk_sim,
            "_build_transcript_text",
            return_value="Customer: Thanks for helping!\nAgent: Glad to help!",
        ),
        patch.object(alk_sim, "_set_csat_state"),
        patch.object(alk_sim, "settle_run"),
        patch("ee.evals.llm.agent_evaluator.evaluator.AgentEvaluator", mock_eval_chat),
    ):
        alk_sim.calculate_alk_voice_csat_score._original_func(chat_call.id)

    mock_eval_chat.assert_called_once()
    assert mock_eval_chat.call_args.kwargs["rule_prompt"] == alk_sim._CSAT_RULE_PROMPT
    mock_eval_chat.return_value.run.assert_called_once_with(
        output="Customer: Thanks for helping!\nAgent: Glad to help!",
        required_keys=["output"],
    )
    assert chat_call.conversation_metrics_data["csat_score"] == 7.0


def test_calculate_csat_skips_cua_call_with_zero_evidence() -> None:
    call_id = str(uuid.uuid4())
    call = SimpleNamespace(
        id=call_id,
        test_execution_id=uuid.uuid4(),
        status=CallExecution.CallStatus.COMPLETED,
        simulation_call_type=CallExecution.SimulationCallType.TEXT,
        recording_url=None,
        overall_score=None,
        conversation_metrics_data={},
        call_metadata={"alk_visual_artifacts": {"surface": "browser"}},
        save=MagicMock(),
    )
    qs = MagicMock()
    qs.get.return_value = call
    with (
        patch("simulate.tasks.alk_sim.close_old_connections"),
        patch.object(alk_sim, "_is_hosted_call", return_value=False),
        patch.object(CallExecution.objects, "select_related", return_value=qs),
        patch.object(alk_sim, "call_errored", return_value=False),
        patch.object(alk_sim, "_build_transcript_text", return_value=None),
        patch.object(alk_sim, "_set_csat_state") as set_state,
        patch.object(alk_sim, "settle_run") as settle_run,
        patch.object(alk_sim, "_run_agent_csat") as scorer,
    ):
        alk_sim.calculate_alk_voice_csat_score._original_func(call_id)

    scorer.assert_not_called()
    set_state.assert_called_once_with(call, "skipped", REASON_CSAT_NO_EVIDENCE)
    settle_run.assert_called_once_with(call.test_execution_id)


@pytest.mark.django_db
def test_cua_csat_and_visual_evidence_with_real_hosted_harness_models(
    workspace,
) -> None:
    """Real ORM check: select_related + hosted_harness_execution__source_scenario works end-to-end."""
    org = workspace.organization
    agent_def = AgentDefinition.objects.create(
        organization=org,
        workspace=workspace,
        agent_name="CUA Browser Agent",
        agent_type="text",
        inbound=False,
    )
    shared_scenario = Scenarios.objects.create(
        organization=org,
        workspace=workspace,
        name="Shared Env Scenario",
        description="Shared environment one-liner for all trials",
        source="hosted-harness",
    )
    run_test = RunTest.objects.create(
        organization=org,
        workspace=workspace,
        name="CUA Browser Suite",
        agent_definition=agent_def,
    )
    test_exec = TestExecution.objects.create(
        run_test=run_test,
        agent_definition=agent_def,
        status=TestExecution.ExecutionStatus.EVALUATING,
        total_scenarios=1,
        total_calls=1,
    )
    env_job = HostedHarnessJob.no_workspace_objects.create(
        organization=org,
        workspace=workspace,
        run_id=uuid.uuid4(),
        idempotency_key=f"cua-env-{uuid.uuid4().hex[:8]}",
        request_digest="a" * 64,
        schema_version="futureagi.harness-job.v1",
        payload={"metadata": {"surface": "browser"}},
        seed=1,
        scenario_count=1,
        artifact_level="full",
        max_artifact_bytes=1024 * 1024,
        deadline_at=timezone.now() + timedelta(hours=1),
        run_test=run_test,
    )
    hh_scenario = HostedHarnessScenario.no_workspace_objects.create(
        job=env_job,
        scenario_key="cancel-subscription",
        scenario=shared_scenario,
        name="Cancel Subscription",
        instruction="Cancel the Pro plan subscription for acme-user@example.com.",
        tests="Subscription status is canceled.",
        persona={"name": "Jordan", "role": "Account Owner"},
    )
    call = CallExecution.objects.create(
        test_execution=test_exec,
        scenario=shared_scenario,
        simulation_call_type=CallExecution.SimulationCallType.TEXT,
        status=CallExecution.CallStatus.COMPLETED,
        recording_url=None,
        call_metadata={
            "eval_started": True,
            "eval_completed": True,
            "alk_visual_artifacts": {
                "surface": "browser",
                "timeline": {
                    "steps": [
                        {
                            "step": 1,
                            "action": "click",
                            "url": "https://billing.acme.test/plan",
                            "target": "button#cancel-plan",
                        }
                    ]
                },
                "site_changes": [
                    {"table": "subscriptions", "action": "update", "result": "canceled"}
                ],
                "cua_guards": {"all_passed": True, "egress_blocked": 0},
            },
        },
    )
    HostedHarnessExecution.no_workspace_objects.create(
        job=env_job,
        source_scenario=hh_scenario,
        execution_key="cancel-subscription#1",
        trial_index=1,
        call_execution=call,
    )

    loaded_call = CallExecution.objects.select_related(
        "scenario",
        "hosted_harness_execution__source_scenario",
        "hosted_registration",
    ).get(id=call.id)
    ev = build_visual_evidence(loaded_call)
    assert ev is not None
    assert ev["task"] == "Cancel the Pro plan subscription for acme-user@example.com."
    assert ev["persona"] == {"name": "Jordan", "role": "Account Owner"}

    with (
        patch("simulate.tasks.alk_sim.close_old_connections"),
        patch.object(alk_sim, "_run_agent_csat", return_value=10.0) as scorer,
    ):
        alk_sim.calculate_alk_voice_csat_score._original_func(str(call.id))

    scorer.assert_called_once()
    evidence_arg = scorer.call_args.args[0]
    assert "Cancel the Pro plan subscription for acme-user@example.com." in evidence_arg
    assert "button#cancel-plan" in evidence_arg
    assert scorer.call_args.kwargs["rule_prompt"] == alk_sim._CUA_CSAT_RULE_PROMPT

    call.refresh_from_db()
    assert call.conversation_metrics_data["csat_score"] == 10.0
    assert call.overall_score == 10.0
    assert call.call_metadata["csat_status"] == "completed"
