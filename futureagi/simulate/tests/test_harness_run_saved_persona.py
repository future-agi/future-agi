"""Unit tests for attaching saved personas to hosted environment runs."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock, patch
from uuid import uuid4

import pytest

from simulate.models import CallExecution
from simulate.models.agent_definition import AgentTypeChoices
from simulate.models.persona import Persona
from simulate.serializers.harness_environment import (
    HarnessEnvironmentListQuerySerializer,
)
from simulate.serializers.harness_job import HarnessRunCreateSerializer
from simulate.services import alk_simulate_ingestion, hosted_harness, hosted_runner


def test_harness_run_create_serializer_accepts_optional_persona_id():
    pid = uuid4()
    s_with = HarnessRunCreateSerializer(data={"trials": 1, "persona_id": str(pid)})
    assert s_with.is_valid(), s_with.errors
    assert s_with.validated_data["persona_id"] == pid

    s_without = HarnessRunCreateSerializer(data={"trials": 1})
    assert s_without.is_valid(), s_without.errors
    assert "persona_id" not in s_without.validated_data

    s_bad = HarnessRunCreateSerializer(data={"trials": 1, "persona_id": "not-a-uuid"})
    assert not s_bad.is_valid()
    assert "persona_id" in s_bad.errors


def _valencia_persona(pid):
    """A real (unsaved) Persona model instance, so model field names are checked."""
    return Persona(
        id=pid,
        name="V08 Valencia",
        description="Spanish-speaking retail banking customer",
        simulation_type=AgentTypeChoices.TEXT,
        gender=["female"],
        age_group=["25-32"],
        location=["Spain", "Portugal"],
        occupation=["Engineer"],
        personality=["Direct and concise"],
        communication_style=["Formal and polite"],
        languages=["Spanish"],
        accent=["", "Castilian"],
        tone="polite",
        verbosity="concise",
        multilingual=False,
    )


def test_serialize_run_persona_reads_real_persona_model_fields():
    pid = uuid4()
    data = hosted_harness.serialize_run_persona(_valencia_persona(pid))
    assert data == {
        "id": str(pid),
        "name": "V08 Valencia",
        "simulation_type": AgentTypeChoices.TEXT,
        "description": "Spanish-speaking retail banking customer",
        "gender": "female",
        "age_group": "25-32",
        "location": "Spain",
        "occupation": "Engineer",
        "profession": "Engineer",
        "personality": "Direct and concise",
        "communication_style": "Formal and polite",
        "accent": "Castilian",
        "languages": ["Spanish"],
        "tone": "polite",
        "verbosity": "concise",
        "multilingual": False,
    }

    # Empty list fields are left out rather than stored as "[]".
    sparse = Persona(
        id=pid,
        name="Sparse",
        simulation_type=AgentTypeChoices.TEXT,
        gender=[],
        age_group=None,
        location=["", "Canada"],
        occupation=[],
        personality=[],
        communication_style=[""],
        accent=None,
    )
    sparse_data = hosted_harness.serialize_run_persona(sparse)
    assert "gender" not in sparse_data
    assert "age_group" not in sparse_data
    assert "occupation" not in sparse_data
    assert "profession" not in sparse_data
    assert "personality" not in sparse_data
    assert "communication_style" not in sparse_data
    assert "accent" not in sparse_data
    assert sparse_data["location"] == "Canada"


def test_resolve_run_persona_checks_scope_and_channel_compatibility():
    org_id = uuid4()
    ws_id = uuid4()
    pid = uuid4()
    env = SimpleNamespace(organization_id=org_id, workspace_id=ws_id)

    spanish_chat_persona = _valencia_persona(pid)

    qs = MagicMock()
    qs.filter.return_value.filter.return_value.first.return_value = spanish_chat_persona

    with (
        patch("simulate.models.persona.Persona.no_workspace_objects", qs),
        patch("simulate.services.harness_environment.agent_type", return_value="text"),
    ):
        resolved = hosted_harness.resolve_run_persona(env, pid)
    assert resolved["id"] == str(pid)
    assert resolved["name"] == "V08 Valencia"
    assert resolved["languages"] == ["Spanish"]
    assert resolved["simulation_type"] == AgentTypeChoices.TEXT
    assert resolved["location"] == "Spain"
    assert resolved["occupation"] == "Engineer"

    # Channel mismatch: chat persona on voice environment -> 400
    with (
        patch("simulate.models.persona.Persona.no_workspace_objects", qs),
        patch("simulate.services.harness_environment.agent_type", return_value="voice"),
        pytest.raises(hosted_harness.HostedHarnessError) as mismatch,
    ):
        hosted_harness.resolve_run_persona(env, pid)
    assert mismatch.value.status_code == 400
    assert mismatch.value.code == "persona_channel_mismatch"

    # Unknown / out-of-scope persona -> 404
    qs_empty = MagicMock()
    qs_empty.filter.return_value.filter.return_value.first.return_value = None
    with (
        patch("simulate.models.persona.Persona.no_workspace_objects", qs_empty),
        pytest.raises(hosted_harness.HostedHarnessError) as missing,
    ):
        hosted_harness.resolve_run_persona(env, uuid4())
    assert missing.value.status_code == 404
    assert missing.value.code == "persona_not_found"


def test_apply_run_persona_to_scenario_edits_overlays_every_key():
    run_persona = {
        "id": str(uuid4()),
        "name": "V08 Valencia",
        "simulation_type": "text",
        "languages": ["Spanish"],
        "personality": "Friendly and cooperative",
    }
    base_edits = {
        "refund": {"max_turns": 12, "persona": {"name": "Default", "location": "US"}},
    }
    merged = hosted_harness.apply_run_persona_to_scenario_edits(
        base_edits, ["refund", "balance"], run_persona
    )
    assert merged["refund"]["max_turns"] == 12
    assert merged["refund"]["persona"]["name"] == "V08 Valencia"
    assert merged["refund"]["persona"]["languages"] == ["Spanish"]
    assert merged["balance"]["persona"]["name"] == "V08 Valencia"
    assert merged["balance"]["persona"]["languages"] == ["Spanish"]


# The persona fields the hosted guest lays over its sealed scenario document
# (call_runner._EDITABLE_PERSONA_FIELDS). Its Scenario model types languages as
# list[str] and the rest as str, and refuses the call's scenario otherwise.
_GUEST_OVERLAID_PERSONA_FIELDS = (
    "personality",
    "communication_style",
    "accent",
    "languages",
    "occupation",
    "location",
)


def test_saved_persona_overlay_matches_guest_scenario_persona_types():
    run_persona = hosted_harness.serialize_run_persona(_valencia_persona(uuid4()))
    merged = hosted_harness.apply_run_persona_to_scenario_edits(
        {"refund": {"persona": {"name": "Default"}}}, ["refund"], run_persona
    )
    persona = merged["refund"]["persona"]
    overlaid = {k: persona[k] for k in _GUEST_OVERLAID_PERSONA_FIELDS if k in persona}
    assert set(overlaid) == set(_GUEST_OVERLAID_PERSONA_FIELDS)
    for field, value in overlaid.items():
        if field == "languages":
            assert isinstance(value, list)
            assert all(isinstance(one, str) for one in value)
        else:
            assert isinstance(value, str), field


def test_replayed_run_is_returned_before_its_saved_persona_is_resolved():
    environment = SimpleNamespace(
        id=uuid4(),
        organization_id=uuid4(),
        workspace_id=uuid4(),
        environment_id=None,
        state=hosted_harness.HostedHarnessJob.State.COMPLETED,
        run_test=None,
        run_test_id=uuid4(),
        payload={"metadata": {"authoring_object_key": "envs/snapshot.tgz"}},
    )
    existing_run = object()
    jobs = MagicMock()
    jobs.filter.return_value.first.return_value = existing_run
    with (
        patch.object(hosted_harness.HostedHarnessJob, "no_workspace_objects", jobs),
        patch.object(hosted_harness, "_replayed_run", return_value=True),
        patch.object(
            hosted_harness,
            "resolve_run_persona",
            side_effect=hosted_harness.HostedHarnessError(
                "persona_not_found", "gone", status_code=404
            ),
        ) as resolve,
    ):
        run, created = hosted_harness.create_selected_harness_run(
            environment,
            scenario_keys=["refund"],
            trials=1,
            idempotency_key="replay-key",
            persona_id=uuid4(),
        )
    assert run is existing_run
    assert created is False
    resolve.assert_not_called()


def test_manifest_call_executions_stamp_saved_persona_metadata():
    sid = uuid4()
    pid = str(uuid4())
    run_persona = {
        "id": pid,
        "name": "V08 Valencia",
        "simulation_type": "text",
        "languages": ["Spanish"],
    }
    scenario = SimpleNamespace(id=sid, name="Refund flow")
    sim_agent = SimpleNamespace(
        prompt="Base prompt",
        initial_message="Hola",
        voice_name=None,
        conversation_speed=None,
        interrupt_sensitivity=None,
        finished_speaking_sensitivity=None,
        max_call_duration_in_minutes=None,
        initial_message_delay=None,
    )
    agent_def = SimpleNamespace(
        agent_type=CallExecution.SimulationCallType.TEXT,
        latest_version=None,
        description="Banking agent",
    )
    test_exec = SimpleNamespace(
        run_test=SimpleNamespace(agent_definition=agent_def, simulator_agent=sim_agent),
        agent_version=None,
        execution_metadata={"persona": run_persona},
    )
    manifest = [
        {
            "execution_key": "refund::0",
            "scenario_id": str(sid),
            "scenario_key": "refund",
            "trial_index": 0,
        }
    ]
    fake_call = SimpleNamespace(call_metadata={})
    scen_qs = MagicMock()
    scen_qs.select_related.return_value.filter.return_value = [scenario]

    with (
        patch.object(alk_simulate_ingestion.Scenarios, "objects", scen_qs),
        patch.object(alk_simulate_ingestion, "_pinned_agent_prompt", return_value=None),
        patch.object(
            alk_simulate_ingestion, "_resolve_simulator_agent", return_value=sim_agent
        ),
        patch.object(alk_simulate_ingestion, "TestExecutor"),
        patch.object(
            alk_simulate_ingestion, "_build_call_execution", return_value=fake_call
        ),
    ):
        calls = alk_simulate_ingestion._build_manifest_call_executions(
            test_exec, manifest
        )

    assert len(calls) == 1
    assert calls[0].call_metadata["persona"] == run_persona
    assert calls[0].call_metadata["persona_id"] == pid
    assert calls[0].call_metadata["persona_name"] == "V08 Valencia"
    assert calls[0].call_metadata["language"] == "Spanish"


def test_hosted_runner_personas_for_scenarios_applies_saved_persona():
    scenario = SimpleNamespace(
        id=uuid4(),
        name="Check balance",
        description="Ask for checking account balance",
        source="",
        dataset_id=None,
    )
    run_persona = {
        "id": str(uuid4()),
        "name": "V08 Valencia",
        "simulation_type": "text",
        "languages": ["Spanish"],
    }
    with (
        patch.object(hosted_runner.Row, "objects") as mock_rows,
        patch.object(hosted_runner.Cell, "objects") as mock_cells,
    ):
        mock_rows.filter.return_value.order_by.return_value = []
        mock_cells.filter.return_value.select_related.return_value = []
        cases = hosted_runner._personas_for_scenarios(
            [scenario], run_persona=run_persona
        )
    assert len(cases) == 1
    assert cases[0]["persona"]["name"] == "V08 Valencia"
    assert cases[0]["persona"]["languages"] == ["Spanish"]


def test_hosted_runner_reads_saved_persona_from_execution_metadata():
    run_persona = {"id": str(uuid4()), "name": "V08 Valencia", "location": "Spain"}
    execution = SimpleNamespace(
        execution_metadata={"persona": run_persona, "persona_id": run_persona["id"]}
    )
    assert hosted_runner._saved_run_persona(execution) == run_persona
    assert (
        hosted_runner._saved_run_persona(SimpleNamespace(execution_metadata={})) is None
    )
    assert (
        hosted_runner._saved_run_persona(SimpleNamespace(execution_metadata=None))
        is None
    )


def test_environment_list_query_accepts_use_persona_dialog_params():
    # The Personas page "Use in environment" dialog lists completed chat/voice environments.
    for agent_type in ("chat", "voice"):
        query = HarnessEnvironmentListQuerySerializer(
            data={"agent_type": agent_type, "status": "completed", "limit": 50}
        )
        assert query.is_valid(), query.errors
    bad = HarnessEnvironmentListQuerySerializer(
        data={"agent_type": "text", "status": "ready"}
    )
    assert not bad.is_valid()
