"""Grader config selection skips recording configs on no-recording environments."""

from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from django.conf import settings
from django.db.models import Count, IntegerField, OuterRef, Subquery
from django.db.models.functions import Coalesce

from model_hub.models.evals_metric import EvalTemplate
from simulate.models import (
    AgentDefinition,
    AgentFixRun,
    CallExecution,
    RunTest,
    Scenarios,
    SimulateEvalConfig,
    SimulatorAgent,
    TestExecution,
)
from simulate.models.agent_version import AgentVersion
from simulate.selectors.agent_fix import with_spend
from simulate.services.harness_evals import (
    _recordings_kept_for_run_test,
    filter_configs_for_recordings,
    runnable_eval_config_ids,
    runnable_eval_configs,
)
from simulate.services.harness_usage import native_pending_eval_hold_usd
from simulate.temporal.activities.xl import (
    _check_eval_completion,
    _run_evaluations_standalone,
)

RECORDING_MAPPING = {"input_audio": "voice_recording"}
TEXT_MAPPING = {"input": "transcript"}


def _stub_cfg(cfg_id: str, mapping: dict) -> SimpleNamespace:
    return SimpleNamespace(id=cfg_id, mapping=mapping)


def _make_run_test(organization, workspace, *, name: str):
    agent = AgentDefinition.objects.create(
        agent_name=f"{name} Agent",
        agent_type=AgentDefinition.AgentTypeChoices.VOICE,
        contact_number="+15551230000",
        inbound=True,
        description="No-recording grader test agent",
        organization=organization,
        workspace=workspace,
        languages=["en"],
    )
    version = AgentVersion.objects.create(
        agent_definition=agent,
        organization=organization,
        workspace=workspace,
        version_number=1,
        version_name="v1",
        configuration_snapshot={"description": "Test agent"},
    )
    simulator = SimulatorAgent.objects.create(
        name=f"{name} Simulator",
        prompt="You are a test simulator agent.",
        voice_provider="elevenlabs",
        voice_name="marissa",
        model="gpt-4",
        organization=organization,
        workspace=workspace,
    )
    scenario = Scenarios.objects.create(
        name=f"{name} Scenario",
        description=f"{name} Scenario",
        source="test",
        scenario_type=Scenarios.ScenarioTypes.GRAPH,
        organization=organization,
        workspace=workspace,
        agent_definition=agent,
    )
    run_test = RunTest.objects.create(
        name=name,
        description=name,
        agent_definition=agent,
        simulator_agent=simulator,
        organization=organization,
        workspace=workspace,
    )
    return run_test, agent, version, simulator, scenario


def _make_template(organization, *, name: str) -> EvalTemplate:
    return EvalTemplate.objects.create(
        name=name,
        config={"prompt": "Score the call"},
        organization=organization,
    )


def _make_eval_config(
    run_test: RunTest,
    template: EvalTemplate,
    *,
    name: str,
    mapping: dict[str, str],
) -> SimulateEvalConfig:
    return SimulateEvalConfig.objects.create(
        run_test=run_test,
        eval_template=template,
        name=name,
        mapping=mapping,
        config={},
    )


def test_filter_configs_for_recordings_drops_recording_configs_when_no_recordings() -> (
    None
):
    rec = _stub_cfg("rec-1", RECORDING_MAPPING)
    txt = _stub_cfg("txt-1", TEXT_MAPPING)
    with patch(
        "simulate.utils.recording_visibility.run_test_recordings_kept",
        return_value=False,
    ):
        kept = filter_configs_for_recordings([rec, txt], "rt-1")
    assert kept == [txt]


def test_filter_configs_for_recordings_keeps_all_when_recordings_kept() -> None:
    rec = _stub_cfg("rec-1", RECORDING_MAPPING)
    txt = _stub_cfg("txt-1", TEXT_MAPPING)
    with patch(
        "simulate.utils.recording_visibility.run_test_recordings_kept",
        return_value=True,
    ):
        kept = filter_configs_for_recordings([rec, txt], "rt-1")
    assert kept == [rec, txt]


@pytest.mark.django_db
def test_runnable_eval_configs_excludes_recording_configs_when_no_recordings(
    organization, workspace
) -> None:
    run_test, _, _, _, _ = _make_run_test(
        organization, workspace, name="No-recording env"
    )
    tpl_rec = _make_template(organization, name="audio-check")
    tpl_txt = _make_template(organization, name="text-check")
    cfg_rec = _make_eval_config(
        run_test, tpl_rec, name="audio-check", mapping=RECORDING_MAPPING
    )
    cfg_txt = _make_eval_config(
        run_test, tpl_txt, name="text-check", mapping=TEXT_MAPPING
    )

    with patch(
        "simulate.utils.recording_visibility.run_test_recordings_kept",
        return_value=False,
    ):
        assert list(runnable_eval_configs(run_test.id)) == [cfg_txt]
        assert runnable_eval_config_ids(run_test.id) == [str(cfg_txt.id)]

    with patch(
        "simulate.utils.recording_visibility.run_test_recordings_kept",
        return_value=True,
    ):
        ids = set(runnable_eval_config_ids(run_test.id))
        assert ids == {str(cfg_rec.id), str(cfg_txt.id)}


@pytest.mark.django_db
def test_standalone_grader_and_completion_skip_recording_configs_when_no_recordings(
    organization, workspace
) -> None:
    run_test, agent, version, simulator, scenario = _make_run_test(
        organization, workspace, name="No-recording rerun env"
    )
    te = TestExecution.objects.create(
        run_test=run_test,
        status=TestExecution.ExecutionStatus.COMPLETED,
        total_scenarios=1,
        total_calls=1,
        simulator_agent=simulator,
        agent_definition=agent,
        agent_version=version,
    )
    call = CallExecution.objects.create(
        test_execution=te,
        scenario=scenario,
        status=CallExecution.CallStatus.COMPLETED,
        agent_version=version,
        call_metadata={},
    )
    tpl_rec = _make_template(organization, name="audio-rerun-check")
    cfg_rec = _make_eval_config(
        run_test, tpl_rec, name="audio-rerun-check", mapping=RECORDING_MAPPING
    )

    # Path 1 (eval-only rerun: eval_config_ids=None) and Path 2/3 (explicit IDs)
    # both skip the recording config and mark eval_completed=True without grading.
    with (
        patch(
            "simulate.utils.recording_visibility.run_test_recordings_kept",
            return_value=False,
        ),
        patch("simulate.temporal.activities.xl.close_old_connections"),
        patch("simulate.temporal.activities.xl._run_single_evaluation") as run_single,
    ):
        _run_evaluations_standalone(call, eval_config_ids=None)
        call.refresh_from_db()
        assert call.call_metadata.get("eval_completed") is True
        run_single.assert_not_called()

        call.call_metadata = {}
        call.save(update_fields=["call_metadata"])
        _run_evaluations_standalone(call, eval_config_ids=[str(cfg_rec.id)])
        call.refresh_from_db()
        assert call.call_metadata.get("eval_completed") is True
        run_single.assert_not_called()

        call.call_metadata = {}
        call.save(update_fields=["call_metadata"])
        _check_eval_completion(call, eval_config_ids=None, run_test=run_test)
        call.refresh_from_db()
        assert call.call_metadata.get("eval_completed") is True


@pytest.mark.django_db
def test_runnable_eval_configs_accepts_outer_ref_in_subquery(
    organization, workspace
) -> None:
    run_test, _, _, _, _ = _make_run_test(
        organization, workspace, name="OuterRef no-recording env"
    )
    tpl_rec = _make_template(organization, name="outerref-audio-check")
    tpl_txt = _make_template(organization, name="outerref-text-check")
    _make_eval_config(
        run_test, tpl_rec, name="outerref-audio-check", mapping=RECORDING_MAPPING
    )
    _make_eval_config(
        run_test, tpl_txt, name="outerref-text-check", mapping=TEXT_MAPPING
    )

    with patch(
        "simulate.utils.recording_visibility.run_test_recordings_kept",
        return_value=False,
    ):
        row = (
            RunTest.objects.filter(id=run_test.id)
            .annotate(
                eval_count=Coalesce(
                    Subquery(
                        runnable_eval_configs(OuterRef("id"))
                        .values("run_test_id")
                        .annotate(total=Count("id"))
                        .values("total")
                    ),
                    0,
                    output_field=IntegerField(),
                )
            )
            .get()
        )
        assert row.eval_count == 2
        assert list(with_spend(AgentFixRun.no_workspace_objects.none())) == []


@pytest.mark.django_db
def test_native_pending_eval_hold_matches_runnable_configs_when_no_recordings(
    organization, workspace
) -> None:
    run_test, agent, version, simulator, scenario = _make_run_test(
        organization, workspace, name="No-recording billing env"
    )
    te = TestExecution.objects.create(
        run_test=run_test,
        status=TestExecution.ExecutionStatus.COMPLETED,
        total_scenarios=1,
        total_calls=1,
        simulator_agent=simulator,
        agent_definition=agent,
        agent_version=version,
    )
    CallExecution.objects.create(
        test_execution=te,
        scenario=scenario,
        status=CallExecution.CallStatus.COMPLETED,
        agent_version=version,
        duration_seconds=30,
        call_metadata={"eval_completed": False},
    )
    tpl_rec = _make_template(organization, name="billing-audio-check")
    tpl_txt = _make_template(organization, name="billing-text-check")
    _make_eval_config(
        run_test, tpl_rec, name="billing-audio-check", mapping=RECORDING_MAPPING
    )
    _make_eval_config(
        run_test, tpl_txt, name="billing-text-check", mapping=TEXT_MAPPING
    )

    per_eval_usd = Decimal(
        str(getattr(settings, "AGENT_FIX_WORST_CASE_USD_PER_EVAL", "0.02"))
    )

    with patch(
        "simulate.utils.recording_visibility.run_test_recordings_kept",
        return_value=False,
    ):
        assert len(runnable_eval_config_ids(run_test.id)) == 1
        hold_no_rec = native_pending_eval_hold_usd(te, include_asking_call=False)
        assert hold_no_rec == per_eval_usd.quantize(Decimal("0.0001"))

    with patch(
        "simulate.utils.recording_visibility.run_test_recordings_kept",
        return_value=True,
    ):
        assert len(runnable_eval_config_ids(run_test.id)) == 2
        hold_with_rec = native_pending_eval_hold_usd(te, include_asking_call=False)
        assert hold_with_rec == (Decimal(2) * per_eval_usd).quantize(Decimal("0.0001"))


def test_filter_configs_for_recordings_keeps_recording_configs_when_lookup_raises() -> (
    None
):
    rec = _stub_cfg("rec-1", RECORDING_MAPPING)
    txt = _stub_cfg("txt-1", TEXT_MAPPING)

    with patch(
        "simulate.utils.recording_visibility.run_test_recordings_kept",
        side_effect=RuntimeError("level lookup unavailable"),
    ):
        assert _recordings_kept_for_run_test("rt-1") is True
        assert filter_configs_for_recordings([rec, txt], "rt-1") == [rec, txt]
