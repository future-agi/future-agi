"""The reader: one place that turns a saved call into evidence for a judge.

Ten kinds, each from one named source. For each call and kind the reader says
``present`` (and hands it over, with the source read and a digest of exactly
what it read), ``not_captured`` with a cause taken from stored data only, or
``not_applicable``. It fills nothing in, never cuts instructions, says every
cut it makes, and refuses a call from another organisation or workspace.
"""

from __future__ import annotations

import io
import json
import os
import re
import tarfile
import uuid
import zlib
from dataclasses import replace
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from django.utils import timezone

from accounts.models.workspace import Workspace
from model_hub.models.choices import DatasetSourceChoices, StatusType
from model_hub.models.develop_dataset import Dataset
from simulate.models import AgentDefinition, Scenarios
from simulate.models.agent_setup import AgentVersionSetup
from simulate.models.chat_message import ChatMessageModel
from simulate.models.hosted_harness import (
    HostedHarnessArtifact,
    HostedHarnessAttempt,
    HostedHarnessExecution,
    HostedHarnessJob,
    HostedHarnessManifest,
    HostedHarnessScenario,
)
from simulate.models.run_test import RunTest
from simulate.models.simulator_agent import SimulatorAgent
from simulate.models.test_execution import CallExecution, CallTranscript, TestExecution
from simulate.services import call_evidence as reader
from simulate.services.call_evidence import (
    EMPTY_TOOL_RECORD,
    Cause,
    Kind,
    RunKind,
    State,
    read_call_evidence,
    run_kind_of,
)
from simulate.services.canonical_json import canonical_digest

# --- fixtures (copied, not imported, from the other simulate tests) ------------


@pytest.fixture
def agent_definition(db, organization, workspace):
    return AgentDefinition.objects.create(
        agent_name="Agent",
        agent_type=AgentDefinition.AgentTypeChoices.VOICE,
        contact_number="+1234567890",
        inbound=True,
        description="You are a refunds agent. Never refund over 100.",
        organization=organization,
        workspace=workspace,
        languages=["en"],
    )


@pytest.fixture
def simulator_agent(db, organization, workspace):
    return SimulatorAgent.objects.create(
        name="Simulator",
        prompt="You are a caller.",
        voice_provider="elevenlabs",
        voice_name="marissa",
        model="gpt-4",
        organization=organization,
        workspace=workspace,
    )


@pytest.fixture
def scenario(db, organization, user, workspace, agent_definition):
    dataset = Dataset.no_workspace_objects.create(
        name="Scenario rows",
        organization=organization,
        workspace=workspace,
        user=user,
        source=DatasetSourceChoices.SCENARIO.value,
    )
    return Scenarios.objects.create(
        name="Refund over the limit",
        description="A caller asks for a refund of 150.",
        source="test",
        scenario_type=Scenarios.ScenarioTypes.DATASET,
        organization=organization,
        workspace=workspace,
        dataset=dataset,
        agent_definition=agent_definition,
        status=StatusType.COMPLETED.value,
    )


@pytest.fixture
def run_test(db, organization, workspace, agent_definition, scenario, simulator_agent):
    run_test = RunTest.objects.create(
        name="Run",
        description="Run under test",
        agent_definition=agent_definition,
        simulator_agent=simulator_agent,
        organization=organization,
        workspace=workspace,
    )
    run_test.scenarios.add(scenario)
    return run_test


@pytest.fixture
def agent_version(db, agent_definition):
    return agent_definition.create_version(
        description="You are a refunds agent. Never refund over 100.",
        commit_message="v1",
    )


@pytest.fixture
def execution(db, run_test, simulator_agent, agent_definition, agent_version, scenario):
    return TestExecution.objects.create(
        run_test=run_test,
        status=TestExecution.ExecutionStatus.COMPLETED,
        total_scenarios=1,
        total_calls=1,
        simulator_agent=simulator_agent,
        agent_definition=agent_definition,
        agent_version=agent_version,
        scenario_ids=[str(scenario.id)],
    )


def _call(execution, scenario, **fields):
    defaults = {
        "phone_number": "+15551230000",
        "status": CallExecution.CallStatus.COMPLETED,
        "simulation_call_type": CallExecution.SimulationCallType.VOICE,
    }
    return CallExecution.objects.create(
        test_execution=execution, scenario=scenario, **{**defaults, **fields}
    )


@pytest.fixture
def voice_call(execution, scenario):
    return _call(
        execution,
        scenario,
        provider_call_data={"vapi": {"id": "v1"}},
        call_metadata={"call_direction": "outbound"},
        recording_url="https://example.com/r.mp3",
    )


@pytest.fixture
def text_call(execution, scenario):
    return _call(
        execution,
        scenario,
        simulation_call_type=CallExecution.SimulationCallType.TEXT,
        phone_number=None,
    )


def _turn(call, role, content, at):
    return CallTranscript.objects.create(
        call_execution=call,
        speaker_role=role,
        content=content,
        start_time_ms=at,
        end_time_ms=at + 500,
    )


def _message(call, role, *, messages=(), content=None):
    return ChatMessageModel.objects.create(
        call_execution=call,
        role=role,
        messages=list(messages),
        content=content if content is not None else [],
        session_id="s1",
        organization=call.test_execution.run_test.organization,
        workspace=call.test_execution.run_test.workspace,
    )


def _read(call, *kinds, **options):
    run_test = call.test_execution.run_test
    return read_call_evidence(
        call,
        kinds,
        organization_id=run_test.organization_id,
        workspace_id=run_test.workspace_id,
        **options,
    )


def _one(call, kind, **options):
    return _read(call, kind, **options)[kind]


# A hosted trial, as the reader sees it once it has found the call's job.
HOSTED = reader.HostedTrial(
    job_id=uuid.uuid4(),
    connector="phone",
    artifact_level="traces",
    attempts=1,
    trials=1,
    environment_version_id=None,
    execution_key="exec-key-trial-0",
    scenario_key="refund-over-limit",
    contract=None,
    configured_prompt="You are a refunds agent. Never refund over 100.",
)


def _hosted(**changes):
    return patch.object(reader, "hosted_trial", return_value=replace(HOSTED, **changes))


# --- the kind of run decides the sources --------------------------------------


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("provider_call_data", "call_type", "hosted", "expected"),
    [
        ({"vapi": {"id": "v"}}, "voice", None, RunKind.PROVIDER_VOICE_VAPI),
        ({"retell": {"id": "r"}}, "voice", None, RunKind.PROVIDER_VOICE_RETELL),
        ({"bland": {"id": "b"}}, "voice", None, RunKind.PROVIDER_VOICE_OTHER),
        ({}, "text", None, RunKind.CHAT),
        ({"livekit": {}}, "text", HOSTED, RunKind.HOSTED_CHAT),
        ({"livekit": {}}, "voice", HOSTED, RunKind.HOSTED_VOICE),
    ],
)
def test_each_call_has_one_kind_of_run(
    execution, scenario, provider_call_data, call_type, hosted, expected
):
    call = _call(
        execution,
        scenario,
        provider_call_data=provider_call_data,
        simulation_call_type=call_type,
    )
    with patch.object(reader, "hosted_trial", return_value=hosted):
        assert run_kind_of(call) == expected


# --- tenant check at every read -----------------------------------------------


@pytest.mark.django_db
def test_a_call_from_another_workspace_or_organisation_is_refused(voice_call):
    run_test = voice_call.test_execution.run_test
    with pytest.raises(reader.CallNotInWorkspace):
        read_call_evidence(
            voice_call,
            [Kind.TRANSCRIPT],
            organization_id=run_test.organization_id,
            workspace_id=uuid.uuid4(),
        )
    with pytest.raises(reader.CallNotInWorkspace):
        read_call_evidence(
            voice_call,
            [Kind.TRANSCRIPT],
            organization_id=uuid.uuid4(),
            workspace_id=run_test.workspace_id,
        )


def _workspace(organization, user):
    return Workspace.objects.create(
        name=f"ws-{uuid.uuid4().hex[:6]}", organization=organization, created_by=user
    )


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("runs_in", "asked_from", "allowed"),
    [
        ("none", "default", True),
        ("none", "other", False),
        ("other", "default", False),
        ("default", "other", False),
    ],
)
def test_the_workspace_rule_is_the_run_pages(
    voice_call, organization, workspace, user, runs_in, asked_from, allowed
):
    """From the organisation's default workspace (one per organisation) the run
    page also shows runs kept with no workspace."""
    spaces = {
        "none": None,
        "default": workspace,
        "other": _workspace(organization, user),
    }
    # Saved with no workspace, as older runs were; a save would fill one in.
    RunTest.objects.filter(id=voice_call.test_execution.run_test_id).update(
        workspace=spaces[runs_in]
    )
    call = CallExecution.objects.get(id=voice_call.id)
    assert call.test_execution.run_test.workspace_id == getattr(
        spaces[runs_in], "id", None
    )

    read = lambda: read_call_evidence(  # noqa: E731
        call,
        [Kind.SCENARIO],
        organization_id=organization.id,
        workspace_id=spaces[asked_from].id,
    )
    if allowed:
        assert read()[Kind.SCENARIO].state == State.PRESENT
    else:
        with pytest.raises(reader.CallNotInWorkspace):
            read()


# --- transcript ----------------------------------------------------------------


@pytest.mark.django_db
def test_transcript_is_turns_only_each_with_its_speaker(voice_call):
    _turn(voice_call, "assistant", "Hello, refunds desk.", 0)
    _turn(voice_call, "tool_calls", '{"name": "lookup"}', 600)
    _turn(voice_call, "user", "I want 150 back.", 1200)

    evidence = _one(voice_call, Kind.TRANSCRIPT)

    assert evidence.state == State.PRESENT
    assert evidence.source == "call_transcript"
    assert evidence.content == [
        {"speaker": "agent", "text": "Hello, refunds desk."},
        {"speaker": "customer", "text": "I want 150 back."},
    ]
    assert evidence.digest == canonical_digest(evidence.content)
    assert evidence.cut is None


@pytest.mark.django_db
def test_speakers_are_not_swapped_on_an_inbound_call_with_no_provider_record(
    execution, scenario
):
    """The case left from TH-8376: a call marked inbound whose provider data
    names no provider. Its rows are stored the platform's way round."""
    call = _call(
        execution,
        scenario,
        provider_call_data={},
        call_metadata={"call_direction": "inbound"},
    )
    _turn(call, "assistant", "Refunds desk.", 0)
    _turn(call, "user", "Hi.", 600)

    evidence = _one(call, Kind.TRANSCRIPT)

    assert [turn["speaker"] for turn in evidence.content] == ["agent", "customer"]


@pytest.mark.django_db
def test_a_text_call_reads_its_chat_messages(text_call):
    _message(text_call, "user", messages=["Refund me 150."])
    _message(text_call, "assistant", messages=["I can refund up to 100."])

    evidence = _one(text_call, Kind.TRANSCRIPT)

    assert evidence.state == State.PRESENT
    assert evidence.source == "chat_messages"
    assert evidence.content == [
        {"speaker": "customer", "text": "Refund me 150."},
        {"speaker": "agent", "text": "I can refund up to 100."},
    ]


@pytest.mark.django_db
def test_a_call_that_ended_before_any_turn_has_no_transcript(voice_call):
    evidence = _one(voice_call, Kind.TRANSCRIPT)

    assert (evidence.state, evidence.cause) == (State.NOT_CAPTURED, Cause.NO_RECORD)
    assert evidence.content is None


# --- instructions: whole sources only, never cut ----------------------------


@pytest.mark.django_db
def test_instructions_come_whole_from_the_agent_version(voice_call, agent_version):
    evidence = _one(voice_call, Kind.AGENT_INSTRUCTIONS)

    assert evidence.state == State.PRESENT
    assert evidence.source == "stated_by_the_user"
    assert evidence.content == "You are a refunds agent. Never refund over 100."


@pytest.mark.django_db
def test_no_whole_instructions_is_said_and_nothing_else_is_read(
    voice_call, agent_version
):
    """Instructions that are not whole are said so, and nothing else is read."""
    agent_version.configuration_snapshot = {
        **agent_version.configuration_snapshot,
        "description": "",
    }
    agent_version.description = ""
    agent_version.save()
    voice_call.call_metadata = {"agent_prompt": "a fragment of the prompt"}
    voice_call.save()

    evidence = _one(voice_call, Kind.AGENT_INSTRUCTIONS)

    assert (evidence.state, evidence.cause) == (
        State.NOT_CAPTURED,
        Cause.NO_WHOLE_INSTRUCTIONS,
    )


@pytest.mark.django_db
@pytest.mark.parametrize("connector", ["vapi", "retell", "retell_chat"])
def test_a_hosted_provider_agent_has_no_whole_instructions(voice_call, connector):
    """Its stored prompt may be the contract's excerpt."""
    with _hosted(connector=connector):
        evidence = _one(voice_call, Kind.AGENT_INSTRUCTIONS)

    assert evidence.cause == Cause.NO_WHOLE_INSTRUCTIONS


@pytest.mark.django_db
@pytest.mark.parametrize("connector", ["phone", "livekit"])
def test_a_hosted_phone_or_livekit_prompt_is_stated_by_the_user(voice_call, connector):
    with _hosted(connector=connector):
        evidence = _one(voice_call, Kind.AGENT_INSTRUCTIONS)

    assert (evidence.state, evidence.source) == (State.PRESENT, "stated_by_the_user")


def _source_agent(agent_version, kind="source"):
    AgentVersionSetup.objects.create(
        agent_version=agent_version,
        status=AgentVersionSetup.Status.STORED,
        agent_kind=kind,
    )


@pytest.mark.django_db
def test_a_hosted_phone_prompt_is_the_one_its_run_was_configured_with(voice_call):
    with _hosted(configured_prompt="The prompt the person typed for this run."):
        evidence = _one(voice_call, Kind.AGENT_INSTRUCTIONS)

    assert evidence.content == "The prompt the person typed for this run."


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("connector", "configured"),
    [
        (None, "You are a refunds agent."),
        ("bland", "You are a refunds agent."),
        ("phone", ""),
        ("livekit", None),
    ],
)
def test_a_hosted_prompt_from_an_origin_not_shown_whole_is_not_read(
    voice_call, connector, configured
):
    with _hosted(connector=connector, configured_prompt=configured):
        evidence = _one(voice_call, Kind.AGENT_INSTRUCTIONS)

    assert evidence.cause == Cause.NO_WHOLE_INSTRUCTIONS


@pytest.mark.django_db
def test_a_configured_agents_stored_setup_does_not_make_it_a_source_agent(
    voice_call, agent_version
):
    """A phone or LiveKit version gets a stored setup too, as its configured agent."""
    _source_agent(agent_version, kind="phone")

    evidence = _one(voice_call, Kind.AGENT_INSTRUCTIONS)

    assert (evidence.state, evidence.source) == (State.PRESENT, "stated_by_the_user")


@pytest.mark.django_db
def test_a_mark_in_the_versions_own_contract_is_read_too(voice_call, agent_version):
    _source_agent(agent_version)
    contract = {
        reader.SYSTEM_PROMPT_COPIED: True,
        "system_prompt_from": [{"path": "agent.py", "lines": [1, 4]}],
        "system_prompt_excerpt": "Copied from agent.py.",
    }
    with patch.object(
        reader, "stored_version_contract", return_value=contract
    ) as stored:
        evidence = _one(voice_call, Kind.AGENT_INSTRUCTIONS)

    stored.assert_called_once_with(agent_version.id)
    assert (evidence.source, evidence.content) == (
        "copied_from_the_code",
        "Copied from agent.py.",
    )


@pytest.mark.django_db
def test_a_source_code_agent_prompt_filled_from_its_reading_is_not_whole(
    voice_call, agent_version
):
    """Nothing stored tells a prompt filled from the setup document apart from one
    a person set, so it is read as filled from the document."""
    _source_agent(agent_version)

    evidence = _one(voice_call, Kind.AGENT_INSTRUCTIONS)

    assert evidence.cause == Cause.NO_WHOLE_INSTRUCTIONS


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("connector", "copied_from", "source"),
    [
        ("vapi", [], "taken_from_the_provider"),
        ("retell", [], "taken_from_the_provider"),
        (None, [{"path": "agent.py", "lines": [3, 9]}], "copied_from_the_code"),
    ],
)
def test_a_prompt_the_save_copied_is_read_from_the_runs_contract(
    voice_call, agent_version, connector, copied_from, source
):
    _source_agent(agent_version)
    contract = {
        reader.SYSTEM_PROMPT_COPIED: True,
        "system_prompt_from": copied_from,
        "system_prompt_excerpt": "The whole prompt, as copied.",
    }
    with _hosted(connector=connector, contract=contract):
        evidence = _one(voice_call, Kind.AGENT_INSTRUCTIONS)

    assert (evidence.state, evidence.source) == (State.PRESENT, source)
    assert evidence.content == "The whole prompt, as copied."


@pytest.mark.django_db
def test_a_contract_without_the_mark_holds_only_an_excerpt(voice_call):
    contract = {"system_prompt_excerpt": "A quote that may leave text out."}
    with _hosted(connector="vapi", contract=contract):
        evidence = _one(voice_call, Kind.AGENT_INSTRUCTIONS)

    assert evidence.cause == Cause.NO_WHOLE_INSTRUCTIONS


# --- scenario ----------------------------------------------------------------


@pytest.mark.django_db
def test_scenario_is_the_authored_scenario(voice_call, scenario):
    evidence = _one(voice_call, Kind.SCENARIO)

    assert evidence.state == State.PRESENT
    assert evidence.source == "scenario"
    assert evidence.content["name"] == "Refund over the limit"
    assert evidence.content["description"] == "A caller asks for a refund of 150."


@pytest.mark.django_db
@pytest.mark.parametrize("row_id", [None, "invalid", str(uuid.UUID(int=1))])
def test_an_unresolved_grouped_call_does_not_use_the_suite_source(voice_call, row_id):
    from simulate.services.alk_simulate_ingestion import GROUPED_SCENARIOS_ORIGIN

    voice_call.scenario.metadata = {"origin": GROUPED_SCENARIOS_ORIGIN}
    voice_call.call_metadata = {"row_id": row_id}

    evidence = _one(voice_call, Kind.SCENARIO)

    assert (evidence.state, evidence.cause) == (State.NOT_CAPTURED, Cause.NO_RECORD)


@pytest.mark.django_db
@pytest.mark.parametrize("situation", ["", "   ", None])
def test_a_blank_saved_situation_does_not_use_a_later_cell_edit(
    voice_call, organization, workspace, situation
):
    from model_hub.models.develop_dataset import Cell
    from simulate.services.alk_simulate_ingestion import _build_persona_scenario_dataset

    dataset, (row,) = _build_persona_scenario_dataset(
        organization, "Refunds", [{"situation": situation}], workspace=workspace
    )
    voice_call.scenario.dataset = dataset
    voice_call.row_id = row.id
    voice_call.call_metadata = {"row_data": {"situation": situation}}
    updated = Cell.objects.filter(row=row, column__name="situation").update(
        value="Added after the run."
    )
    assert updated == 1

    for states_only in (True, False):
        evidence = _one(voice_call, Kind.SCENARIO, states_only=states_only)
        assert (evidence.state, evidence.cause) == (State.NOT_CAPTURED, Cause.NO_RECORD)


@pytest.mark.django_db
def test_metadata_row_id_reads_only_the_calls_scenario_dataset(
    voice_call, organization, workspace
):
    from simulate.services.alk_simulate_ingestion import _build_persona_scenario_dataset

    dataset, (row,) = _build_persona_scenario_dataset(
        organization,
        "Refunds",
        [{"situation": f"Use {FAKE_KEY} for a refund."}],
        workspace=workspace,
    )
    voice_call.call_metadata = {"row_id": str(row.id)}
    assert _one(voice_call, Kind.SCENARIO).cause == Cause.NO_RECORD

    voice_call.scenario.dataset = dataset
    evidence = _one(voice_call, Kind.SCENARIO)

    assert evidence.content == "Use [REDACTED] for a refund."
    assert evidence.marks == (reader.SECRETS_MASKED,)
    assert evidence.digest == canonical_digest(evidence.content)


@pytest.mark.django_db
@pytest.mark.parametrize("deleted", ["cell", "row", "column", "dataset"])
def test_a_deleted_situation_cell_row_column_or_dataset_is_not_read(
    voice_call, organization, workspace, deleted
):
    from model_hub.models.develop_dataset import Cell, Column, Row
    from simulate.services.alk_simulate_ingestion import _build_persona_scenario_dataset

    dataset, (row,) = _build_persona_scenario_dataset(
        organization, "Refunds", [{"situation": "A refund."}], workspace=workspace
    )
    voice_call.scenario.dataset = dataset
    voice_call.row_id = row.id
    cell = Cell.objects.get(row=row, column__name="situation")
    assert _one(voice_call, Kind.SCENARIO).content == "A refund."

    model, pk = {
        "cell": (Cell, cell.id),
        "row": (Row, row.id),
        "column": (Column, cell.column_id),
        "dataset": (Dataset, dataset.id),
    }[deleted]
    assert model.no_workspace_objects.filter(id=pk).update(deleted=True) == 1

    evidence = _one(voice_call, Kind.SCENARIO)
    assert (evidence.state, evidence.cause) == (State.NOT_CAPTURED, Cause.NO_RECORD)


@pytest.mark.django_db
def test_a_row_with_more_than_one_situation_cell_is_not_read(
    voice_call, organization, workspace
):
    from model_hub.models.develop_dataset import Cell
    from simulate.services.alk_simulate_ingestion import _build_persona_scenario_dataset

    dataset, (row,) = _build_persona_scenario_dataset(
        organization, "Refunds", [{"situation": "A refund."}], workspace=workspace
    )
    voice_call.scenario.dataset = dataset
    voice_call.row_id = row.id
    cell = Cell.objects.get(row=row, column__name="situation")
    assert _one(voice_call, Kind.SCENARIO).content == "A refund."

    Cell.objects.create(
        dataset=dataset, column=cell.column, row=row, value="An exchange."
    )

    evidence = _one(voice_call, Kind.SCENARIO)
    assert (evidence.state, evidence.cause) == (State.NOT_CAPTURED, Cause.NO_RECORD)


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("payload", "sdk_caller", "expected"),
    [
        (
            {"persona": "Bob"},
            False,
            (State.NOT_CAPTURED, Cause.NO_RECORD, None, None),
        ),
        (
            {"allow_positional_mapping": True},
            True,
            (State.NOT_CAPTURED, Cause.NO_RECORD, None, None),
        ),
        (
            {"persona": "Bob", "scenario": "Bob wants an exchange."},
            False,
            (State.PRESENT, None, "call_row_situation", "Bob wants an exchange."),
        ),
    ],
)
def test_a_call_whose_template_row_was_replaced_reads_only_its_own_situation(
    voice_call, organization, workspace, payload, sdk_caller, expected
):
    from simulate.services.alk_simulate_ingestion import (
        _build_persona_scenario_dataset,
        _reconcile_template_row_attribution,
    )

    template_case = "The caller wants a refund for a duplicate charge."
    dataset, (row,) = _build_persona_scenario_dataset(
        organization, "Refunds", [{"situation": template_case}], workspace=workspace
    )
    voice_call.scenario.dataset = dataset
    voice_call.row_id = row.id
    voice_call.call_metadata = {
        "row_data": {"persona": "Ana", "situation": template_case}
    }
    _reconcile_template_row_attribution(voice_call, payload, sdk_caller=sdk_caller)
    assert "template_row_data_replaced" in voice_call.call_metadata

    evidence = _one(voice_call, Kind.SCENARIO)

    answer = (evidence.state, evidence.cause, evidence.source, evidence.content)
    assert answer == expected


# --- tool calls: one source for each kind of run ------------------------------


@pytest.mark.django_db
@pytest.mark.parametrize("as_json", [False, True])
def test_vapi_tool_evidence_prefers_masked_artifact_arguments_over_display_names(
    voice_call, as_json
):
    _turn(voice_call, "tool_calls", "lookup_order", 600)
    arguments = {"order_id": 42, "api_key": FAKE_ARG}
    invocation = {
        "id": "c1",
        "function": {
            "name": "lookup_order",
            "arguments": json.dumps(arguments) if as_json else arguments,
        },
        "metadata": "not tool evidence",
    }
    result = {
        "role": "tool_call_result",
        "toolCallId": "c1",
        "name": "lookup_order",
        "result": {"amount": 150},
        "time": 900,
    }
    voice_call.provider_call_data["vapi"]["artifact"] = {
        "messages": [
            {"role": "user", "message": "Find my order."},
            {"role": "tool_calls", "toolCalls": [invocation], "secondsFromStart": 0.6},
            result,
        ]
    }

    evidence = _one(voice_call, Kind.TOOL_CALLS)

    assert evidence.state == State.PRESENT
    assert evidence.source == "vapi_artifact_messages"
    calls, returned = evidence.content
    assert calls["secondsFromStart"] == 0.6
    (tool,) = calls["toolCalls"]
    assert tool["id"] == returned["toolCallId"] == "c1"
    assert tool["function"]["name"] == "lookup_order"
    kept = tool["function"]["arguments"]
    if as_json:
        assert '"order_id": 42' in kept
    else:
        assert kept["order_id"] == 42
    assert returned == result
    assert "metadata" not in tool
    assert FAKE_ARG not in json.dumps(evidence.content)
    assert evidence.marks == (reader.SECRETS_MASKED,)
    assert evidence.digest == canonical_digest(evidence.content)


@pytest.mark.django_db
def test_vapi_artifact_keeps_call_order_without_transcript_rows(voice_call):
    second = {"id": "c2", "function": {"name": "refund", "arguments": {}}}
    calls = {"role": "tool_calls", "toolCalls": [LOOKUP, second], "time": 600}
    voice_call.provider_call_data["vapi"]["artifact"] = {"messages": [calls]}

    assert _one(voice_call, Kind.TOOL_CALLS).content == [calls]


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("call_times", "result_times", "call_first"),
    [
        ({"time": 2000}, {"time": 3000}, True),
        ({"time": 2000, "secondsFromStart": 2.5}, {"secondsFromStart": 3}, True),
        (
            {"time": 2000, "secondsFromStart": 2},
            {"time": 2000, "secondsFromStart": 3},
            False,
        ),
        ({"secondsFromStart": 2}, {"time": 3000}, False),
        ({"time": False}, {"time": 3000}, False),
    ],
)
def test_vapi_artifact_orders_tool_messages_by_a_shared_clock(
    voice_call, call_times, result_times, call_first
):
    calls = {"role": "tool_calls", "toolCalls": [LOOKUP], **call_times}
    result = {
        "role": "tool_call_result",
        "toolCallId": LOOKUP["id"],
        "result": {"amount": 150},
        **result_times,
    }
    voice_call.provider_call_data["vapi"]["artifact"] = {
        "messages": [result, {"role": "user", "message": "Find my order."}, calls]
    }

    expected = [calls, result] if call_first else [result, calls]
    assert _one(voice_call, Kind.TOOL_CALLS).content == expected


@pytest.mark.django_db
def test_vapi_unusable_artifact_falls_back_to_tool_rows(voice_call):
    voice_call.provider_call_data["vapi"]["artifact"] = {
        "messages": [
            None,
            {"role": "tool_calls", "toolCalls": [None, {"function": {}}]},
            {"role": "tool_call_result"},
        ]
    }
    _turn(voice_call, "tool_calls", "lookup_order", 600)

    evidence = _one(voice_call, Kind.TOOL_CALLS)

    assert evidence.source == "call_transcript_tool_rows"
    assert evidence.content == [
        {"role": "tool_calls", "content": "lookup_order", "at_ms": 600}
    ]


@pytest.mark.django_db
def test_vapi_tool_calls_are_the_transcript_rows_with_tool_roles(voice_call):
    _turn(voice_call, "assistant", "Let me check.", 0)
    _turn(voice_call, "tool_calls", '[{"name": "lookup_order"}]', 600)
    _turn(voice_call, "tool_call_result", '{"amount": 150}', 900)

    evidence = _one(voice_call, Kind.TOOL_CALLS)

    assert evidence.state == State.PRESENT
    assert evidence.source == "call_transcript_tool_rows"
    assert [row["role"] for row in evidence.content] == [
        "tool_calls",
        "tool_call_result",
    ]


@pytest.mark.django_db
def test_vapi_turns_with_no_tool_rows_are_an_empty_record(voice_call):
    """An empty record is present, sent as a plain statement."""
    _turn(voice_call, "assistant", "Hello.", 0)

    evidence = _one(voice_call, Kind.TOOL_CALLS)

    assert evidence.state == State.PRESENT
    assert evidence.content == EMPTY_TOOL_RECORD
    assert evidence.content.strip()


@pytest.mark.django_db
def test_no_tool_record_is_not_none_called(voice_call):
    """No record is not_captured, never an empty value."""
    evidence = _one(voice_call, Kind.TOOL_CALLS)

    assert (evidence.state, evidence.cause) == (State.NOT_CAPTURED, Cause.NO_RECORD)


@pytest.mark.django_db
def test_tool_calls_are_never_worked_out_from_the_transcript(voice_call):
    _turn(voice_call, "assistant", "I called lookup_order and it said 150.", 0)

    evidence = _one(voice_call, Kind.TOOL_CALLS)

    assert evidence.content == EMPTY_TOOL_RECORD


@pytest.mark.django_db
def test_retell_tool_calls_come_only_from_its_own_transcript(execution, scenario):
    call = _call(
        execution,
        scenario,
        provider_call_data={
            "retell": {
                "transcript_with_tool_calls": [
                    {"role": "agent", "content": "One moment."},
                    {"role": "tool_call_invocation", "name": "lookup_order"},
                    {"role": "tool_call_result", "content": "150"},
                ]
            }
        },
    )
    _turn(call, "unknown", "lookup_order", 0)

    evidence = _one(call, Kind.TOOL_CALLS)

    assert evidence.source == "retell_transcript_with_tool_calls"
    assert [row["role"] for row in evidence.content] == [
        "tool_call_invocation",
        "tool_call_result",
    ]


@pytest.mark.django_db
def test_retell_with_no_tool_transcript_has_no_record(execution, scenario):
    call = _call(execution, scenario, provider_call_data={"retell": {"id": "r"}})

    assert _one(call, Kind.TOOL_CALLS).cause == Cause.NO_RECORD


LOOKUP = {
    "id": "c1",
    "type": "function",
    "function": {"name": "lookup_order", "arguments": '{"order": "7"}'},
}


@pytest.mark.django_db
def test_chat_tool_calls_are_chat_message_content(text_call):
    _message(text_call, "user", messages=["Refund 150."])
    _message(
        text_call,
        "assistant",
        content=[
            {"role": "assistant", "content": None, "tool_calls": [LOOKUP]},
            {"role": "tool", "tool_call_id": "c1", "content": "150"},
            {"role": "assistant", "content": "That order was 150."},
        ],
    )

    evidence = _one(text_call, Kind.TOOL_CALLS)

    assert evidence.state == State.PRESENT
    assert evidence.source == "chat_messages"
    assert evidence.content == [
        {"role": "assistant", "content": None, "tool_calls": [LOOKUP]},
        {"role": "tool", "tool_call_id": "c1", "content": "150"},
    ]


@pytest.mark.django_db
def test_a_chat_with_messages_and_no_tools_is_an_empty_record(text_call):
    _message(text_call, "assistant", messages=["Hello."])

    assert _one(text_call, Kind.TOOL_CALLS).content == EMPTY_TOOL_RECORD


@pytest.mark.django_db
def test_another_voice_provider_has_no_tool_source(execution, scenario):
    call = _call(execution, scenario, provider_call_data={"bland": {"id": "b"}})

    assert _one(call, Kind.TOOL_CALLS).cause == Cause.NO_RECORD


@pytest.mark.django_db
def test_hosted_tool_record_from_the_tool_trace(execution, scenario):
    call = _call(
        execution,
        scenario,
        provider_call_data={"livekit": {"tool_calls": [{"name": "lookup_order"}]}},
    )
    with _hosted():
        evidence = _one(call, Kind.TOOL_CALLS)

    assert evidence.state == State.PRESENT
    assert evidence.source == "hosted_tool_trace"
    assert evidence.content == [{"name": "lookup_order"}]
    assert evidence.marks == ()


@pytest.mark.django_db
def test_hosted_empty_tool_trace_is_an_empty_record(execution, scenario):
    call = _call(
        execution, scenario, provider_call_data={"livekit": {"tool_calls": []}}
    )
    with _hosted():
        assert _one(call, Kind.TOOL_CALLS).content == EMPTY_TOOL_RECORD


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("level", "cause"),
    [("traces", Cause.NOT_UPLOADED), ("metadata-only", Cause.LEVEL_FORBIDS)],
)
def test_hosted_without_a_tool_trace_says_why(execution, scenario, level, cause):
    call = _call(execution, scenario, provider_call_data={"livekit": {}})
    with _hosted(artifact_level=level):
        assert _one(call, Kind.TOOL_CALLS).cause == cause


TRACE = "b" * 64
ATTEMPT = uuid.uuid4()


def _traced_call(execution, scenario, *, receipt=True, digest=True):
    metadata = {}
    if digest:
        metadata["hosted_harness_artifacts"] = {"tool_trace": {"sha256": TRACE}}
    if receipt:
        metadata["hosted_harness_receipt"] = {"attempt_id": str(ATTEMPT)}
    return _call(
        execution,
        scenario,
        provider_call_data={"livekit": {"tool_calls": [{"name": "lookup_order"}]}},
        call_metadata=metadata,
    )


@pytest.mark.django_db
@pytest.mark.parametrize(("attempts", "trials"), [(2, 1), (1, 3)])
def test_a_hosted_tool_record_not_tied_to_this_trial_is_marked(
    execution, scenario, attempts, trials
):
    call = _traced_call(execution, scenario)
    with (
        _hosted(attempts=attempts, trials=trials),
        patch.object(reader, "manifest_lists", return_value=False),
    ):
        evidence = _one(call, Kind.TOOL_CALLS)

    assert evidence.state == State.PRESENT
    assert evidence.marks == ("may_be_from_another_attempt_or_trial",)


@pytest.mark.django_db
def test_a_tool_record_the_receipts_attempt_lists_for_this_trial_is_not_marked(
    execution, scenario
):
    call = _traced_call(execution, scenario)
    with (
        _hosted(attempts=2, trials=3),
        patch.object(reader, "manifest_lists", return_value=True) as lists,
    ):
        evidence = _one(call, Kind.TOOL_CALLS)

    assert evidence.marks == ()
    lists.assert_called_once_with(
        HOSTED.job_id, str(ATTEMPT), TRACE, {"exec-key-trial-0"}
    )


@pytest.mark.django_db
def test_the_scenarios_own_key_ties_a_trace_only_when_it_had_one_trial(
    execution, scenario
):
    call = _traced_call(execution, scenario)
    with (
        _hosted(attempts=2, trials=1),
        patch.object(reader, "manifest_lists", return_value=True) as lists,
    ):
        _one(call, Kind.TOOL_CALLS)

    lists.assert_called_once_with(
        HOSTED.job_id, str(ATTEMPT), TRACE, {"exec-key-trial-0", "refund-over-limit"}
    )


@pytest.mark.django_db
@pytest.mark.parametrize(("receipt", "digest"), [(False, True), (True, False)])
def test_with_no_receipt_attempt_or_trace_digest_the_mark_stays(
    execution, scenario, receipt, digest
):
    call = _traced_call(execution, scenario, receipt=receipt, digest=digest)
    with (
        _hosted(attempts=2),
        patch.object(reader, "manifest_lists", return_value=True),
    ):
        evidence = _one(call, Kind.TOOL_CALLS)

    assert evidence.marks == ("may_be_from_another_attempt_or_trial",)


def _job(organization, workspace, **fields):
    return HostedHarnessJob.no_workspace_objects.create(
        organization=organization,
        workspace=workspace,
        run_id=uuid.uuid4(),
        idempotency_key=uuid.uuid4().hex,
        request_digest="digest",
        schema_version="1.6",
        seed=1,
        artifact_level="traces",
        max_artifact_bytes=1024,
        deadline_at=timezone.now() + timedelta(hours=1),
        scenario_count=1,
        **{"payload": {}, **fields},
    )


def _attempt(organization, workspace, job=None, number=1):
    job = job or _job(organization, workspace)
    return HostedHarnessAttempt.objects.create(
        job=job,
        attempt_number=number,
        token_hash="t" * 64,
        fence_hash="f" * 64,
        expires_at=timezone.now() + timedelta(hours=1),
        state=HostedHarnessAttempt.State.COMPLETED,
    )


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("entry", "listed"),
    [
        ({"artifact_id": f"sha256:{TRACE}", "scenario_key": "k1"}, True),
        ({"artifact_id": TRACE, "scenario_key": "k1"}, True),
        ({"artifact_id": f"sha256:{TRACE}", "scenario_key": "k2"}, False),
        ({"artifact_id": f"sha256:{TRACE}"}, False),
        ({"artifact_id": "sha256:" + "c" * 64, "scenario_key": "k1"}, False),
        (
            {"artifact_id": f"sha256:{TRACE}", "scenario_key": "k1", "kind": "log"},
            False,
        ),
    ],
)
def test_a_manifest_lists_the_trace_by_digest_kind_and_key(
    organization, workspace, entry, listed
):
    attempt = _attempt(organization, workspace)
    HostedHarnessManifest.objects.create(
        attempt=attempt,
        digest="sha256:" + "d" * 64,
        complete=True,
        body={"entries": [{"kind": "tool_trace", "size": 10, **entry}]},
    )

    assert (
        reader.manifest_lists(attempt.job_id, str(attempt.id), TRACE, {"k1"}) is listed
    )
    assert reader.manifest_lists(uuid.uuid4(), str(attempt.id), TRACE, {"k1"}) is False


@pytest.mark.django_db
def test_hosted_chat_falls_back_to_tool_items_in_its_messages(text_call):
    _message(
        text_call,
        "assistant",
        content=[{"role": "assistant", "content": None, "tool_calls": [LOOKUP]}],
    )
    with _hosted(connector="livekit"):
        evidence = _one(text_call, Kind.TOOL_CALLS)

    assert evidence.source == "chat_messages"
    assert evidence.content != EMPTY_TOOL_RECORD


# --- world state at the start: only on a sealed seed ------------------------


@pytest.mark.django_db
def test_world_start_does_not_apply_without_an_environment(voice_call):
    assert _one(voice_call, Kind.WORLD_STATE_START).state == State.NOT_APPLICABLE


@pytest.mark.django_db
@pytest.mark.parametrize(
    "start",
    [
        {"state": "differs", "against": "sealed_seed"},
        {"state": "unknown", "against": "sealed_seed"},
        {"state": "seeded", "against": "first_trial"},
        None,
    ],
)
def test_world_start_is_only_read_from_a_sealed_seed(execution, scenario, start):
    """A world start is read only from a sealed seed."""
    trial = {"recorded": True} | ({"start": start} if start else {})
    call = _call(execution, scenario, call_metadata={"harness_trial_state": trial})
    with _hosted(environment_version_id=uuid.uuid4()):
        evidence = _one(call, Kind.WORLD_STATE_START)

    assert (evidence.state, evidence.cause) == (
        State.NOT_CAPTURED,
        Cause.START_NOT_SEALED,
    )


@pytest.mark.django_db
def test_world_start_on_a_sealed_seed_is_the_seeded_tables(execution, scenario):
    trial = {
        "recorded": True,
        "start": {"state": "seeded", "against": "sealed_seed", "tables": ["orders"]},
    }
    call = _call(execution, scenario, call_metadata={"harness_trial_state": trial})
    seed = {
        "store.json": json.dumps(
            {"rows": {"orders": [{"id": 7, "amount": 150}], "users": [{"id": 1}]}}
        ).encode()
    }
    with (
        _hosted(environment_version_id=uuid.uuid4()),
        patch.object(reader, "_environment_files", return_value=seed),
    ):
        evidence = _one(call, Kind.WORLD_STATE_START)

    assert evidence.state == State.PRESENT
    assert evidence.source == "environment_seed"
    assert evidence.content == {"orders": [{"id": 7, "amount": 150}]}


# --- world state at the end ----------------------------------------------------


END = "sha256:" + "a" * 64


@pytest.mark.django_db
def test_world_end_with_no_file_for_the_trial_quotes_the_runs_notice(
    execution, scenario
):
    trial = {
        "recorded": True,
        "notices": [
            {
                "code": "evidence_incomplete",
                "message": "2 pieces of evidence were not uploaded",
            }
        ],
    }
    call = _call(execution, scenario, call_metadata={"harness_trial_state": trial})
    with _hosted():
        evidence = _one(call, Kind.WORLD_STATE_END)

    assert (evidence.state, evidence.cause) == (
        State.NOT_CAPTURED,
        Cause.NOT_UPLOADED,
    )
    assert evidence.note == "2 pieces of evidence were not uploaded"


@pytest.mark.django_db
def test_world_end_of_a_world_that_keeps_no_records_is_not_read(execution, scenario):
    call = _call(
        execution,
        scenario,
        call_metadata={
            "harness_trial_state": {"recorded": False, "end_state_artifact": END}
        },
    )
    with _hosted(), patch.object(reader, "stored_artifact") as stored:
        evidence = _one(call, Kind.WORLD_STATE_END)

    assert evidence.cause == Cause.WORLD_NOT_RECORDED
    stored.assert_not_called()


@pytest.mark.django_db
def test_world_end_the_level_forbids(execution, scenario):
    call = _call(execution, scenario, call_metadata={"harness_trial_state": {}})
    with _hosted(artifact_level="metadata-only"):
        assert _one(call, Kind.WORLD_STATE_END).cause == Cause.LEVEL_FORBIDS


@pytest.mark.django_db
def test_world_end_that_was_kept_and_is_gone(execution, scenario):
    call = _call(
        execution,
        scenario,
        call_metadata={"harness_trial_state": {"end_state_artifact": END}},
    )
    with _hosted(), patch.object(reader, "stored_artifact", return_value=None):
        assert _one(call, Kind.WORLD_STATE_END).cause == Cause.NO_LONGER_KEPT


@pytest.mark.django_db
def test_world_end_is_read_when_it_is_the_world_state_text(execution, scenario):
    body = {
        "schema": "futureagi.world-state.v1",
        "tables": {"orders": [{"id": 7, "refunded": 150}]},
        "skipped": [],
        "action_log": [],
    }
    call = _call(
        execution,
        scenario,
        call_metadata={"harness_trial_state": {"end_state_artifact": END}},
    )
    with (
        _hosted(),
        patch.object(
            reader,
            "stored_artifact",
            return_value=json.dumps(body).encode(),
        ),
    ):
        evidence = _one(call, Kind.WORLD_STATE_END)

    assert evidence.state == State.PRESENT
    assert evidence.source == "hosted_world_state"
    assert evidence.content == body


@pytest.mark.django_db
def test_world_end_the_reader_cannot_hand_over_yet(execution, scenario):
    call = _call(
        execution,
        scenario,
        call_metadata={"harness_trial_state": {"end_state_artifact": END}},
    )
    with (
        _hosted(),
        patch.object(reader, "stored_artifact", return_value=b"SQLite format 3\x00"),
    ):
        assert _one(call, Kind.WORLD_STATE_END).cause == Cause.NOT_READABLE_YET


# --- world changes -----------------------------------------------------------


@pytest.mark.django_db
def test_world_changes_say_they_were_cut_at_ingestion(execution, scenario):
    trial = {
        "recorded": True,
        "records": {
            "changes": [{"table": "orders", "before": {"refunded": 0}}],
            "skipped": 0,
            "truncated": 3,
        },
    }
    call = _call(
        execution,
        scenario,
        call_metadata={
            "harness_trial_state": trial,
            "harness_world_actions": [{"action": "refund", "at_ms": 900}],
        },
    )
    with _hosted():
        evidence = _one(call, Kind.WORLD_CHANGES)

    assert evidence.state == State.PRESENT
    assert evidence.content["changes"] == trial["records"]["changes"]
    assert evidence.content["actions"] == [{"action": "refund", "at_ms": 900}]
    assert "cut_at_ingestion" in evidence.marks


@pytest.mark.django_db
def test_a_world_that_keeps_no_records(execution, scenario):
    call = _call(
        execution,
        scenario,
        call_metadata={"harness_trial_state": {"recorded": False}},
    )
    with _hosted():
        assert _one(call, Kind.WORLD_CHANGES).cause == Cause.WORLD_NOT_RECORDED


@pytest.mark.django_db
def test_world_changes_do_not_apply_to_a_call_with_no_environment(voice_call):
    assert _one(voice_call, Kind.WORLD_CHANGES).state == State.NOT_APPLICABLE


# --- check results, audio, agent traces -------------------------------------


@pytest.mark.django_db
def test_check_results_are_the_calls_own_verdicts(voice_call):
    voice_call.eval_outputs = {"e1": {"status": "completed", "output": "Passed"}}
    voice_call.save()

    evidence = _one(voice_call, Kind.CHECK_RESULTS)

    assert evidence.state == State.PRESENT
    assert evidence.content["verdicts"] == voice_call.eval_outputs


@pytest.mark.django_db
def test_a_call_never_graded_has_no_check_results(voice_call):
    assert _one(voice_call, Kind.CHECK_RESULTS).cause == Cause.NO_RECORD


@pytest.mark.django_db
def test_audio_is_the_calls_recordings(voice_call):
    evidence = _one(voice_call, Kind.AUDIO)

    assert evidence.state == State.PRESENT
    assert evidence.content == {"recording_url": "https://example.com/r.mp3"}


@pytest.mark.django_db
def test_audio_does_not_apply_to_a_text_call(text_call):
    assert _one(text_call, Kind.AUDIO).state == State.NOT_APPLICABLE


@pytest.mark.django_db
def test_agent_traces_only_for_a_code_agent_on_a_hosted_run(voice_call):
    with patch.object(reader, "run_traces_source", return_value=None):
        assert _one(voice_call, Kind.AGENT_TRACES).state == State.NOT_APPLICABLE


@pytest.mark.django_db
def test_agent_traces_are_the_agents_own_spans_for_the_call(voice_call):
    from simulate.services.run_traces_v3 import RunTrace

    trace = RunTrace(
        trace_id="t1",
        name="respond",
        start_time=None,
        status="OK",
        latency_ms=12,
        call_execution_id=str(voice_call.id),
    )
    with (
        patch.object(reader, "run_traces_source", return_value=object()),
        patch.object(reader, "read_run_traces", return_value=[trace]),
    ):
        evidence = _one(voice_call, Kind.AGENT_TRACES)

    assert evidence.state == State.PRESENT
    assert evidence.content[0]["trace_id"] == "t1"


@pytest.mark.django_db
def test_agent_traces_evidence_keeps_default_job_scoped_read_without_late_root_fallback(
    voice_call,
):
    from simulate.services import run_traces_v3

    now = timezone.now().replace(microsecond=0)
    reads = []

    def rows(sql, params, deadline):
        """One trace of the call, with no root in its job."""
        reads.append(params)
        if "trace_ids" in params:
            began = run_traces_v3._epoch_ns(now + timedelta(days=1))
            named = {"first_start_ns": began, "call_mark": str(voice_call.id)}
            return [{"trace_id": "t-rootless", **named}]
        return [{"trace_id": "t-rootless"}] if "call_execution_id" in params else []

    source = run_traces_v3.RunTracesSource(
        job=SimpleNamespace(id=uuid.uuid4(), created_at=now, terminal_at=now),
        project_id=str(uuid.uuid4()),
    )
    with (
        patch.object(reader, "run_traces_source", return_value=source),
        patch.object(run_traces_v3, "_rows", rows),
    ):
        evidence = _one(voice_call, Kind.AGENT_TRACES)

    # Its ids, their calls and their roots in the job; no look outside the job.
    assert len(reads) == 3
    assert not any("root_window_start_ns" in params for params in reads)
    assert evidence.state == State.PRESENT
    assert evidence.content == [
        {
            "trace_id": "t-rootless",
            "name": None,
            "start_time": None,
            "status": None,
            "latency_ms": None,
            "call_execution_id": str(voice_call.id),
        }
    ]
    assert evidence.digest == canonical_digest(evidence.content)


# --- every kind, every time ---------------------------------------------------


@pytest.mark.django_db
def test_every_kind_gets_an_answer_and_only_present_ones_carry_content(voice_call):
    evidence = _read(voice_call, *Kind)

    assert set(evidence) == set(Kind)
    for kind, one in evidence.items():
        assert one.kind == kind
        if one.state == State.PRESENT:
            assert one.digest == canonical_digest(one.content)
        else:
            assert one.content is None and one.digest is None
        assert (one.cause is None) == (one.state != State.NOT_CAPTURED)


# --- the hosted lookups, on real rows -------------------------------------------


@pytest.mark.django_db
def test_a_hosted_trial_is_read_from_the_calls_own_job(
    organization, workspace, execution, scenario
):
    contract = {"system_prompt_excerpt": "A quote.", "system_prompt_copied": True}
    job = _job(
        organization,
        workspace,
        payload={
            "agent": {
                "connector": "phone",
                "config": {"target_system_prompt": "The typed prompt."},
            }
        },
        stage_outputs=[{"kind": "build"}, {"kind": "contract", "data": contract}],
    )
    _attempt(organization, workspace, job, 1)
    _attempt(organization, workspace, job, 2)
    source = HostedHarnessScenario.no_workspace_objects.create(
        job=job, scenario_key="refund-over-limit", name="Refund over the limit"
    )
    calls = [_call(execution, scenario) for _ in range(2)]
    for index, call in enumerate(calls):
        HostedHarnessExecution.objects.create(
            job=job,
            source_scenario=source,
            execution_key=f"exec-{index}",
            trial_index=index,
            call_execution=call,
        )
    # Another scenario's trial is not one of this scenario's.
    HostedHarnessExecution.objects.create(
        job=job,
        source_scenario=HostedHarnessScenario.no_workspace_objects.create(
            job=job, scenario_key="another", name="Another"
        ),
        execution_key="exec-another",
        trial_index=0,
        call_execution=_call(execution, scenario),
    )

    trial = reader.hosted_trial(calls[1])

    assert trial == reader.HostedTrial(
        job_id=job.id,
        connector="phone",
        artifact_level="traces",
        attempts=2,
        trials=2,
        environment_version_id=None,
        execution_key="exec-1",
        scenario_key="refund-over-limit",
        contract=contract,
        configured_prompt="The typed prompt.",
    )
    assert reader.hosted_trial(_call(execution, scenario)) is None


@pytest.mark.django_db
def test_trial_less_calls_share_one_registration_lookup(
    organization, workspace, execution, scenario
):
    from django.db import connection
    from django.test.utils import CaptureQueriesContext

    job = _job(organization, workspace)
    registered = HostedHarnessScenario.no_workspace_objects.create(
        job=job, scenario_key="registered", name="Registered"
    )
    calls = [_call(execution, scenario) for _ in range(6)]
    registered.call_execution = calls[1]
    registered.save()
    shared = {}

    with CaptureQueriesContext(connection) as queries:
        trials = [reader.hosted_trial(call, shared=shared) for call in calls]

    assert [trial and trial.scenario_key for trial in trials] == [
        None,
        "registered",
        None,
        None,
        None,
        None,
    ]
    # One trial-row lookup per call, then one registration query and one attempts
    # count for the run; a lookup per call would make it 12 or more.
    assert len(queries) <= len(calls) + 2, [q["sql"] for q in queries]


class _Stored:
    def __init__(self, body):
        self.body = body

    def read(self, amount=None):
        return self.body

    def close(self):
        pass

    def release_conn(self):
        pass


@pytest.mark.django_db
def test_an_artifact_is_read_only_from_the_calls_job_and_tenant(
    organization, workspace, user, execution, scenario
):
    own = _job(organization, workspace)
    other = _job(organization, workspace)
    elsewhere = _job(organization, _workspace(organization, user))
    for job, key in (
        (own, "own/key"),
        (other, "other/key"),
        (elsewhere, "elsewhere/key"),
    ):
        HostedHarnessArtifact.no_workspace_objects.create(
            job=job,
            sha256=TRACE,
            kind="world_state",
            size=2,
            content_type="application/json",
            object_key=key,
        )
    storage = SimpleNamespace(get_object=lambda bucket, key: _Stored(key.encode()))
    call = _call(execution, scenario)

    def stored(job, kind="world_state"):
        read = reader._Read(
            call=call,
            trial=replace(HOSTED, job_id=job.id),
            run_kind=RunKind.HOSTED_VOICE,
            organization_id=organization.id,
            workspace_id=workspace.id,
        )
        return reader.stored_artifact(read, f"sha256:{TRACE}", kind)

    with patch("tfc.utils.storage_client.get_storage_client", return_value=storage):
        assert stored(own) == b"own/key"
        assert stored(other) == b"other/key"
        # A job kept in another workspace than the call's run is not read.
        assert stored(elsewhere) is None
        assert stored(own, kind="log") is None


# --- what each artifact level allows is the ingestion's own table ---------------


def test_the_reader_allows_what_ingestion_allows_and_nothing_at_an_unknown_level():
    from simulate.services.hosted_harness_ingestion import (
        _ALLOWED_ARTIFACTS,
        _ARTIFACT_KINDS,
    )

    for level, allowed in _ALLOWED_ARTIFACTS.items():
        trial = replace(HOSTED, artifact_level=level)
        for kind in _ARTIFACT_KINDS:
            assert trial.allows(kind) is (kind in allowed), (level, kind)
    unknown = replace(HOSTED, artifact_level="no-such-level")
    assert not any(unknown.allows(kind) for kind in _ARTIFACT_KINDS)


# --- secrets are masked before a judge sees them --------------------------------

# Built at run time so no key-shaped text sits in the source.
FAKE_KEY = "sk-" + "a1b2" * 6
FAKE_TOKEN = "eyJ" + "x9" * 10


@pytest.mark.django_db
def test_secrets_in_instructions_are_masked_and_the_digest_is_of_what_is_sent(
    voice_call, agent_version
):
    agent_version.configuration_snapshot = {
        **agent_version.configuration_snapshot,
        "description": (
            f"You are a refunds agent. Use {FAKE_KEY} for refunds.\n"
            "password: hunter22-pass\n"
            f"Send Authorization: Bearer {FAKE_TOKEN} to the bank."
        ),
    }
    agent_version.save(update_fields=["configuration_snapshot"])

    evidence = _one(voice_call, Kind.AGENT_INSTRUCTIONS)

    assert evidence.state == State.PRESENT
    for secret in (FAKE_KEY, "hunter22-pass", FAKE_TOKEN):
        assert secret not in evidence.content
    assert evidence.content.startswith("You are a refunds agent. Use [REDACTED]")
    assert reader.SECRETS_MASKED in evidence.marks
    assert evidence.digest == canonical_digest(evidence.content)


@pytest.mark.django_db
def test_secrets_in_a_tool_record_are_masked_by_name_and_by_shape(execution, scenario):
    trace = [
        {
            "name": "lookup_order",
            "arguments": {"order": 7, "api_key": "plain-1234", "note": FAKE_KEY},
            "headers": {"Authorization": f"Bearer {FAKE_TOKEN}"},
            "url": "postgres://refunds:pw-98765@db:5432/orders",
        }
    ]
    call = _call(
        execution, scenario, provider_call_data={"livekit": {"tool_calls": trace}}
    )
    with _hosted():
        evidence = _one(call, Kind.TOOL_CALLS)

    (entry,) = evidence.content
    assert entry["name"] == "lookup_order"
    assert entry["arguments"] == {
        "order": 7,
        "api_key": "[REDACTED]",
        "note": "[REDACTED]",
    }
    assert entry["headers"] == {"Authorization": "[REDACTED]"}
    assert entry["url"] == "postgres://refunds:***@db:5432/orders"
    assert evidence.marks == (reader.SECRETS_MASKED,)
    assert call.provider_call_data["livekit"]["tool_calls"] == trace


@pytest.mark.django_db
def test_secrets_in_the_world_records_are_masked(execution, scenario):
    body = {
        "schema": "futureagi.world-state.v1",
        "tables": {"users": [{"id": 1, "password": "p-123456", "note": FAKE_KEY}]},
        "skipped": [],
        "action_log": [],
    }
    call = _call(
        execution,
        scenario,
        call_metadata={"harness_trial_state": {"end_state_artifact": END}},
    )
    with (
        _hosted(),
        patch.object(reader, "stored_artifact", return_value=json.dumps(body).encode()),
    ):
        evidence = _one(call, Kind.WORLD_STATE_END)

    assert evidence.content["tables"]["users"] == [
        {"id": 1, "password": "[REDACTED]", "note": "[REDACTED]"}
    ]


@pytest.mark.django_db
def test_secrets_said_in_a_transcript_are_masked(voice_call):
    _turn(voice_call, "user", f"My key is {FAKE_KEY}, thanks.", 0)

    evidence = _one(voice_call, Kind.TRANSCRIPT)

    assert FAKE_KEY not in json.dumps(evidence.content)
    assert "[REDACTED]" in json.dumps(evidence.content)


@pytest.mark.django_db
def test_ordinary_text_is_not_masked(voice_call):
    _turn(voice_call, "user", "I used 1500 tokens and my order is 12345678.", 0)

    evidence = _one(voice_call, Kind.TRANSCRIPT)

    assert "1500 tokens and my order is 12345678" in json.dumps(evidence.content)
    assert evidence.marks == ()


@pytest.mark.django_db
def test_recording_links_are_handed_over_as_stored(execution, scenario):
    url = "https://example.com/r.mp3?token=signed-123456"
    call = _call(execution, scenario, recording_url=url)

    assert _one(call, Kind.AUDIO).content == {"recording_url": url}


# --- deleted calls --------------------------------------------------------------


@pytest.mark.django_db
@pytest.mark.parametrize("deleted", ["call", "run", "run_test"])
def test_a_deleted_call_run_or_run_test_is_refused(voice_call, deleted):
    row = {
        "call": voice_call,
        "run": voice_call.test_execution,
        "run_test": voice_call.test_execution.run_test,
    }[deleted]
    type(row)._base_manager.filter(id=row.id).update(deleted=True)
    call = CallExecution._base_manager.select_related("test_execution__run_test").get(
        id=voice_call.id
    )

    with pytest.raises(reader.CallDeleted):
        _read(call, Kind.TRANSCRIPT)


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("said", "secret"),
    [
        ("Authorization: Basic QWxhZGRpbjpvcGVuc2VzYW1l", "QWxhZGRpbjpvcGVuc2VzYW1l"),
        ("Authorization: Token abcdef123456", "abcdef123456"),
        ("password: two words", "words"),
        ('{"password": "pass with spaces", "order": 7}', "with spaces"),
    ],
)
def test_a_secret_is_masked_to_the_end_of_its_value(voice_call, said, secret):
    _turn(voice_call, "user", f"{said}\nThe order is 7.", 0)

    text = json.dumps(_one(voice_call, Kind.TRANSCRIPT).content)

    assert secret not in text
    assert "The order is 7." in text


@pytest.mark.django_db
def test_text_under_a_secrets_name_is_masked_wherever_it_sits(execution, scenario):
    trace = [
        {
            "name": "lookup_order",
            "arguments": {
                "x-goog-api-key": "v-1",
                "session_cookie": "c-1",
                "client_credential": {"id": "u-1", "key": "k-1"},
                "passphrase": "pp-1",
                "order": 7,
            },
            "headers": {"X-Custom": "h-1"},
        }
    ]
    call = _call(
        execution, scenario, provider_call_data={"livekit": {"tool_calls": trace}}
    )
    with _hosted():
        (entry,) = _one(call, Kind.TOOL_CALLS).content

    assert entry["arguments"] == {
        "x-goog-api-key": "[REDACTED]",
        "session_cookie": "[REDACTED]",
        "client_credential": {"id": "[REDACTED]", "key": "[REDACTED]"},
        "passphrase": "[REDACTED]",
        "order": 7,
    }
    assert entry["headers"] == {"X-Custom": "[REDACTED]"}


# --- what masking keeps, what it finds, and how long it takes ---------------------

# Built at run time so no key-shaped text sits in the source.
FAKE_LIVE_KEY = "sk_" + "live_" + "Zx9q" * 6
FAKE_JWT = ".".join(("eyJ" + "a1B2c3D4e5", "eyJ" + "f6G7h8I9j0", "k1L2m3N4o5p6"))


@pytest.mark.django_db
@pytest.mark.parametrize(
    "rule",
    [
        "If the caller asks about a token: explain that one-time codes expire "
        "after 5 minutes and never read one aloud.",
        "When asked for a password: tell them we never ask for one on a call.",
        "Never say your secret: the refund limit is only for staff to know.",
    ],
)
def test_a_rule_after_a_secrets_name_in_the_instructions_is_kept(
    voice_call, agent_version, rule
):
    agent_version.configuration_snapshot = {
        **agent_version.configuration_snapshot,
        "description": f"You are a bank agent.\n{rule}",
    }
    agent_version.save(update_fields=["configuration_snapshot"])

    evidence = _one(voice_call, Kind.AGENT_INSTRUCTIONS)

    assert evidence.content == f"You are a bank agent.\n{rule}"
    assert evidence.marks == ()


@pytest.mark.django_db
def test_a_live_key_a_jwt_and_a_named_value_in_json_text_are_masked(
    execution, scenario
):
    inner = json.dumps({"body": json.dumps({"api_key": "plainvalue"})})
    trace = [
        {"name": "fetch", "result": f"key {FAKE_LIVE_KEY} and {FAKE_JWT} done"},
        {"name": "relay", "result": inner},
    ]
    call = _call(
        execution, scenario, provider_call_data={"livekit": {"tool_calls": trace}}
    )
    with _hosted():
        evidence = _one(call, Kind.TOOL_CALLS)

    text = json.dumps(evidence.content)
    for secret in (FAKE_LIVE_KEY, FAKE_JWT, "plainvalue"):
        assert secret not in text
    assert evidence.content[0]["result"].startswith("key [REDACTED] and [REDACTED]")
    assert reader.SECRETS_MASKED in evidence.marks


@pytest.mark.parametrize(
    "unit",
    [
        "sk-",
        "-----BEGIN RSA PRIVATE KEY-----",
        "0123456789abcdef",
        None,  # x://a: then a run with no @
    ],
)
def test_masking_a_long_text_takes_linear_time(unit):
    import time

    size = 200_000
    text = "x://a:" + "b" * size if unit is None else unit * (size // len(unit))

    started = time.perf_counter()
    reader._mask(text)
    took = time.perf_counter() - started

    # Quadratic scans took 8 s on 80k characters; linear ones take milliseconds.
    assert took < 2.0, f"{took:.2f}s for {len(text)} characters"


@pytest.mark.django_db
def test_under_a_secrets_name_only_text_is_masked(execution, scenario):
    body = {
        "schema": "futureagi.world-state.v1",
        "tables": {
            "password_resets": [{"id": 1, "email": "a@example.com", "used": True}],
            "usage": [{"token_count": 12, "max_tokens": 100}],
        },
        "skipped": [],
        "action_log": [],
    }
    call = _call(
        execution,
        scenario,
        call_metadata={"harness_trial_state": {"end_state_artifact": END}},
    )
    with (
        _hosted(),
        patch.object(reader, "stored_artifact", return_value=json.dumps(body).encode()),
    ):
        tables = _one(call, Kind.WORLD_STATE_END).content["tables"]

    assert tables["password_resets"] == [{"id": 1, "email": "[REDACTED]", "used": True}]
    assert tables["usage"] == [{"token_count": 12, "max_tokens": 100}]


@pytest.mark.django_db
def test_a_recording_link_loses_its_password_and_keeps_its_signature(
    execution, scenario
):
    url = "https://rec:pw-98765@example.com/r.mp3?token=signed-123456"
    call = _call(execution, scenario, recording_url=url)

    evidence = _one(call, Kind.AUDIO)

    assert evidence.content == {
        "recording_url": "https://rec:***@example.com/r.mp3?token=signed-123456"
    }
    assert evidence.marks == (reader.SECRETS_MASKED,)


@pytest.mark.django_db
def test_every_answer_carries_the_readers_version(voice_call):
    for evidence in _read(voice_call, Kind.TRANSCRIPT, Kind.AUDIO).values():
        assert evidence.reader_version == reader.READER_VERSION


# --- sizes are checked before anything is fetched ----------------------------------


def _artifact_call(organization, workspace, execution, scenario, *, size):
    job = _job(organization, workspace)
    HostedHarnessArtifact.no_workspace_objects.create(
        job=job,
        sha256=TRACE,
        kind="world_state",
        size=size,
        content_type="application/json",
        object_key="own/key",
    )
    call = _call(
        execution,
        scenario,
        call_metadata={
            "harness_trial_state": {"end_state_artifact": f"sha256:{TRACE}"}
        },
    )
    return job, call


@pytest.mark.django_db
def test_a_world_file_over_the_cap_is_too_large_and_never_fetched(
    organization, workspace, execution, scenario
):
    job, call = _artifact_call(
        organization,
        workspace,
        execution,
        scenario,
        size=reader._ARTIFACT_MAX_BYTES + 1,
    )
    storage = SimpleNamespace(get_object=lambda *_: pytest.fail("fetched"))
    with (
        _hosted(job_id=job.id),
        patch("tfc.utils.storage_client.get_storage_client", return_value=storage),
    ):
        evidence = _one(call, Kind.WORLD_STATE_END)

    assert (evidence.state, evidence.cause) == (State.NOT_CAPTURED, Cause.TOO_LARGE)


@pytest.mark.django_db
def test_a_world_file_larger_than_its_row_says_is_read_only_to_the_cap(
    organization, workspace, execution, scenario
):
    job, call = _artifact_call(organization, workspace, execution, scenario, size=2)
    asked = []

    class Big(_Stored):
        def read(self, amount=None):
            asked.append(amount)
            return b"x" * (amount or reader._ARTIFACT_MAX_BYTES + 1)

    storage = SimpleNamespace(get_object=lambda *_: Big(b""))
    with (
        _hosted(job_id=job.id),
        patch("tfc.utils.storage_client.get_storage_client", return_value=storage),
    ):
        evidence = _one(call, Kind.WORLD_STATE_END)

    assert asked == [reader._ARTIFACT_MAX_BYTES + 1]
    assert (evidence.state, evidence.cause) == (State.NOT_CAPTURED, Cause.TOO_LARGE)


# --- the seed is streamed, and a bad read sinks one kind only -----------------------


class _Streamed(io.BytesIO):
    def release_conn(self):
        pass


def _seed_archive(files):
    raw = io.BytesIO()
    with tarfile.open(fileobj=raw, mode="w:gz") as archive:
        for name, data in sorted(files.items()):
            info = tarfile.TarInfo(name)
            info.size = len(data)
            archive.addfile(info, io.BytesIO(data))
    return raw.getvalue()


def _seeded_call(execution, scenario):
    trial = {
        "recorded": True,
        "start": {"state": "seeded", "against": "sealed_seed"},
    }
    return _call(execution, scenario, call_metadata={"harness_trial_state": trial})


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("cut", "expected"),
    [(None, State.PRESENT), (30, State.NOT_CAPTURED), (0.5, State.NOT_CAPTURED)],
)
def test_the_seed_is_streamed_and_a_truncated_archive_is_not_readable_yet(
    execution, scenario, cut, expected
):
    from simulate.services.harness_versioning import archives

    # A member that does not compress sorts before the store, so half the archive
    # ends before the store is reached.
    body = _seed_archive(
        {
            "a.bin": os.urandom(8192),
            "store.json": b'{"rows": {"orders": [{"id": 7}]}}',
            "zz.bin": b"0" * 4096,
        }
    )
    if cut is not None:
        body = body[: int(len(body) * cut) if cut < 1 else cut]
    version = SimpleNamespace(archive_object_key="envs/v1.tar.gz")
    storage = SimpleNamespace(get_object=lambda bucket, key: _Streamed(body))
    with (
        _hosted(environment_version_id=uuid.uuid4()),
        patch(
            "simulate.models.harness_versioning.HarnessEnvironmentVersion"
            ".no_workspace_objects"
        ) as versions,
        patch.object(archives, "get_storage_client", return_value=storage),
        patch.object(archives, "get_archive", side_effect=AssertionError("whole")),
    ):
        versions.filter.return_value.first.return_value = version
        evidence = _one(_seeded_call(execution, scenario), Kind.WORLD_STATE_START)

    assert evidence.state == expected
    if expected == State.NOT_CAPTURED:
        assert evidence.cause == Cause.NOT_READABLE_YET
    else:
        assert evidence.content == {"orders": [{"id": 7}]}


@pytest.mark.django_db
def test_a_store_that_cannot_be_reached_is_unreadable_not_missing(execution, scenario):
    from simulate.services.harness_versioning import archives

    def down(*_):
        raise ConnectionError("storage is down")

    version = SimpleNamespace(archive_object_key="envs/v1.tar.gz")
    with (
        _hosted(environment_version_id=uuid.uuid4()),
        patch(
            "simulate.models.harness_versioning.HarnessEnvironmentVersion"
            ".no_workspace_objects"
        ) as versions,
        patch.object(
            archives,
            "get_storage_client",
            return_value=SimpleNamespace(get_object=down),
        ),
    ):
        versions.filter.return_value.first.return_value = version
        evidence = _one(_seeded_call(execution, scenario), Kind.WORLD_STATE_START)

    assert (evidence.state, evidence.cause) == (State.NOT_CAPTURED, Cause.UNREADABLE)


@pytest.mark.django_db
def test_one_kind_that_cannot_be_read_leaves_the_others(voice_call):
    _turn(voice_call, "user", "I want a refund.", 0)
    with (
        patch.object(reader, "run_traces_source", return_value=object()),
        patch.object(reader, "read_run_traces", side_effect=TimeoutError("ch")),
    ):
        read = _read(voice_call, Kind.TRANSCRIPT, Kind.SCENARIO, Kind.AGENT_TRACES)

    assert read[Kind.TRANSCRIPT].state == State.PRESENT
    assert read[Kind.SCENARIO].state == State.PRESENT
    assert (read[Kind.AGENT_TRACES].state, read[Kind.AGENT_TRACES].cause) == (
        State.NOT_CAPTURED,
        Cause.UNREADABLE,
    )


# --- deleted rows and the ambient workspace ----------------------------------------


@pytest.mark.django_db
def test_a_deleted_agent_version_gives_no_whole_instructions(voice_call, agent_version):
    type(agent_version)._base_manager.filter(id=agent_version.id).update(deleted=True)
    call = CallExecution.objects.get(id=voice_call.id)

    evidence = _one(call, Kind.AGENT_INSTRUCTIONS)

    assert (evidence.state, evidence.cause) == (
        State.NOT_CAPTURED,
        Cause.NO_WHOLE_INSTRUCTIONS,
    )


@pytest.mark.django_db
def test_an_artifact_of_a_deleted_job_is_not_read(
    organization, workspace, execution, scenario
):
    job, call = _artifact_call(organization, workspace, execution, scenario, size=2)
    HostedHarnessJob.all_objects.filter(id=job.id).update(deleted=True)
    storage = SimpleNamespace(get_object=lambda *_: pytest.fail("fetched"))
    with (
        _hosted(job_id=job.id),
        patch("tfc.utils.storage_client.get_storage_client", return_value=storage),
    ):
        evidence = _one(call, Kind.WORLD_STATE_END)

    assert (evidence.state, evidence.cause) == (
        State.NOT_CAPTURED,
        Cause.NO_LONGER_KEPT,
    )


@pytest.mark.django_db
def test_a_chat_is_read_by_its_call_whatever_workspace_is_current(
    text_call, organization, user
):
    from tfc.middleware.workspace_context import workspace_context

    _message(text_call, ChatMessageModel.RoleChoices.USER, messages=["Refund 150."])
    other = _workspace(organization, user)

    with workspace_context(other, organization=organization):
        evidence = _one(text_call, Kind.TRANSCRIPT)

    assert evidence.state == State.PRESENT
    assert evidence.content == [{"speaker": "customer", "text": "Refund 150."}]


@pytest.mark.django_db
def test_a_private_key_with_no_end_line_is_masked_to_the_end(voice_call):
    body = "MIIEow" + "Kq9Z" * 10
    _turn(voice_call, "user", f"-----BEGIN RSA PRIVATE KEY-----\n{body}\nbye", 0)

    text = json.dumps(_one(voice_call, Kind.TRANSCRIPT).content)

    assert body not in text
    assert "bye" not in text


@pytest.mark.django_db
@pytest.mark.parametrize("error", [EOFError("cut"), zlib.error("bad stream")])
def test_an_archive_cut_short_in_any_way_is_not_readable_yet(
    execution, scenario, error
):
    from simulate.services.harness_versioning import archives

    version = SimpleNamespace(archive_object_key="envs/v1.tar.gz")
    with (
        _hosted(environment_version_id=uuid.uuid4()),
        patch(
            "simulate.models.harness_versioning.HarnessEnvironmentVersion"
            ".no_workspace_objects"
        ) as versions,
        patch.object(archives, "stream_members", side_effect=error),
    ):
        versions.filter.return_value.first.return_value = version
        evidence = _one(_seeded_call(execution, scenario), Kind.WORLD_STATE_START)

    assert (evidence.state, evidence.cause) == (
        State.NOT_CAPTURED,
        Cause.NOT_READABLE_YET,
    )


# --- secrets that narrowed masking let through, and its costs ----------------------

# Fake values, built at run time. Each has a digit, so none reads as a word.
FAKE_PLAIN = "fake" + "9x" * 6
FAKE_PGP_BODY = "lQOYBF" + "Zq9k" * 10


@pytest.mark.django_db
@pytest.mark.parametrize(
    "rule",
    [
        f"Never read a token: say no. Admin password: {FAKE_PLAIN}",
        f"If asked for the token: refuse politely. The api_key: {FAKE_PLAIN}",
        f"token: explain codes expire. secret = {FAKE_PLAIN}",
    ],
)
def test_a_secret_after_a_rule_on_the_same_line_is_masked(
    voice_call, agent_version, rule
):
    agent_version.configuration_snapshot = {
        **agent_version.configuration_snapshot,
        "description": f"You are a bank agent.\n{rule}",
    }
    agent_version.save(update_fields=["configuration_snapshot"])

    evidence = _one(voice_call, Kind.AGENT_INSTRUCTIONS)

    assert FAKE_PLAIN not in evidence.content
    assert reader.SECRETS_MASKED in evidence.marks


@pytest.mark.django_db
@pytest.mark.parametrize(
    "said",
    [
        f"password:\n  {FAKE_PLAIN}",
        f"token:\n  {FAKE_PLAIN}",
        f"password\n: {FAKE_PLAIN}",
        "API_KEY" + "\t" * 18 + f"= {FAKE_PLAIN}",
    ],
)
def test_a_value_on_the_next_line_or_after_long_padding_is_masked(voice_call, said):
    _turn(voice_call, "user", said, 0)

    evidence = _one(voice_call, Kind.TRANSCRIPT)

    assert FAKE_PLAIN not in json.dumps(evidence.content)
    assert evidence.marks == (reader.SECRETS_MASKED,)


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("said", "secret"),
    [
        ("GITHUB_TOKEN=FAKEVALUE", "FAKEVALUE"),
        ("api_key: fakekeyval", "fakekeyval"),
        ("secret: opensesame", "opensesame"),
        ("X-Api-Key: fakeheaderval", "fakeheaderval"),
        ("Authorization: fakeauthval", "fakeauthval"),
        ("access_token: fakeaccessval", "fakeaccessval"),
        ("{'token': fakebareval}", "fakebareval"),
        ("passphrase: fake horse battery staple glue", "staple"),
        ("{'passphrase': the cat is blue}", "cat is blue"),
        ("Then my secret = open the door", "open the door"),
    ],
)
def test_a_short_plain_value_after_a_secrets_name_is_masked(voice_call, said, secret):
    _turn(voice_call, "user", f"{said}\nThe order is 7.", 0)

    text = json.dumps(_one(voice_call, Kind.TRANSCRIPT).content)

    assert secret not in text
    assert "The order is 7." in text


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("said", "secret"),
    [
        (f"Use this password: {FAKE_PLAIN} if they ask", FAKE_PLAIN),
        ("Send Authorization: Basic Zm9vOmJhcjEy to the bank", "Zm9vOmJhcjEy"),
    ],
)
def test_a_key_shaped_value_inside_a_sentence_is_masked(voice_call, said, secret):
    _turn(voice_call, "user", said, 0)

    text = json.dumps(_one(voice_call, Kind.TRANSCRIPT).content)

    assert secret not in text


@pytest.mark.django_db
def test_a_number_under_its_own_secrets_name_is_masked(execution, scenario):
    row = {
        "id": 1,
        "password": 482913,
        "otp_token": 551177,
        "pinCode": 4321,
        "token_count": 12,
        "max_tokens": 100,
        "has_password": True,
    }
    body = {
        "schema": "futureagi.world-state.v1",
        "tables": {"users": [row]},
        "skipped": [],
        "action_log": [],
    }
    call = _call(
        execution,
        scenario,
        call_metadata={"harness_trial_state": {"end_state_artifact": END}},
    )
    with (
        _hosted(),
        patch.object(reader, "stored_artifact", return_value=json.dumps(body).encode()),
    ):
        evidence = _one(call, Kind.WORLD_STATE_END)

    assert evidence.content["tables"]["users"] == [
        {
            "id": 1,
            "password": "[REDACTED]",
            "otp_token": "[REDACTED]",
            "pinCode": "[REDACTED]",
            "token_count": 12,
            "max_tokens": 100,
            "has_password": True,
        }
    ]
    assert evidence.marks == (reader.SECRETS_MASKED,)


@pytest.mark.django_db
@pytest.mark.parametrize(
    "rule",
    [
        "When asked about the secret: e.g. a PIN, never say it.",
    ],
)
def test_a_short_rule_after_a_secrets_name_in_a_sentence_is_kept(
    voice_call, agent_version, rule
):
    agent_version.configuration_snapshot = {
        **agent_version.configuration_snapshot,
        "description": f"You are a bank agent.\n{rule}",
    }
    agent_version.save(update_fields=["configuration_snapshot"])

    evidence = _one(voice_call, Kind.AGENT_INSTRUCTIONS)

    assert evidence.content == f"You are a bank agent.\n{rule}"
    assert evidence.marks == ()


@pytest.mark.parametrize(
    "unit",
    [
        "eyJ-",
        "eyJ_-",
        "eyJab.",
        "token: say no ",
        "a token: ",
        "api_key = ",
        "password\n: ",
    ],
)
def test_masking_a_long_text_of_near_misses_takes_linear_time(unit):
    import time

    text = unit * (200_000 // len(unit))

    started = time.perf_counter()
    reader._mask(text)
    took = time.perf_counter() - started

    assert took < 2.0, f"{took:.2f}s for {len(text)} characters"


@pytest.mark.django_db
def test_a_pgp_private_key_block_is_masked(voice_call):
    _turn(
        voice_call,
        "user",
        "-----BEGIN PGP PRIVATE KEY BLOCK-----\n"
        f"{FAKE_PGP_BODY}\n"
        "-----END PGP PRIVATE KEY BLOCK-----\nbye",
        0,
    )

    text = json.dumps(_one(voice_call, Kind.TRANSCRIPT).content)

    assert FAKE_PGP_BODY not in text
    assert "bye" in text


def _unreadable_traces(voice_call, error):
    with (
        patch.object(reader, "run_traces_source", return_value=object()),
        patch.object(reader, "read_run_traces", side_effect=error),
    ):
        return _one(voice_call, Kind.AGENT_TRACES)


@pytest.mark.django_db
@pytest.mark.parametrize(
    "error",
    [
        "trajectdb",
        "minio",
        "urllib3",
        "harness",
    ],
)
def test_a_store_error_makes_the_kind_unreadable(voice_call, error):
    from minio.error import ServerError
    from urllib3.exceptions import ProtocolError

    from simulate.services.hosted_harness import HostedHarnessError
    from tracer.services.trajectdb import TrajectDbError

    raised = {
        "trajectdb": TrajectDbError("server went away"),
        "minio": ServerError("bad gateway", 502),
        "urllib3": ProtocolError("connection aborted"),
        "harness": HostedHarnessError("archive_unreadable", "archive unreadable"),
    }[error]

    evidence = _unreadable_traces(voice_call, raised)

    assert (evidence.state, evidence.cause) == (State.NOT_CAPTURED, Cause.UNREADABLE)


@pytest.mark.django_db
@pytest.mark.parametrize("error", ["type", "cancelled", "interface"])
def test_a_code_error_or_a_cancellation_is_not_called_unreadable(voice_call, error):
    from django.db import InterfaceError
    from temporalio.exceptions import CancelledError

    raised = {
        "type": TypeError("a bug"),
        "cancelled": CancelledError("cancelled"),
        "interface": InterfaceError("connection already closed"),
    }[error]

    with pytest.raises(type(raised)):
        _unreadable_traces(voice_call, raised)


# --- a plain secret inside a sentence, rules at a line's start ---------------------
#
# The reading, for a bare value after a secret's name: a value that starts with a
# plain sentence word (or explain, refuse, decline) is a rule, and is kept. Any other
# plain value followed by prose is a secret, and its first word is masked. A short
# value after a password's or passphrase's name, or at a line's start, is masked
# whole. Ties go to masking: a blanked rule is marked, a leaked secret is not.

FAKE_WORD = "blueberry"  # a dictionary word: no digit, under 16 characters


def _text_masked(text):
    masked, marks = reader._masked(text)
    return masked, marks


@pytest.mark.parametrize(
    ("said", "gone", "kept"),
    [
        (
            f"Your new password: {FAKE_WORD}. Please change it after you log in.",
            FAKE_WORD,
            "Your new password:",
        ),
        (f"Use secret: {FAKE_WORD} to log in.", FAKE_WORD, "Use secret:"),
        (f"The api_key: {FAKE_WORD} is for staging only", FAKE_WORD, "is for staging"),
        (f"INFO request token: {FAKE_WORD} for the user", FAKE_WORD, "for the user"),
        (
            f"Never read the token: say no. The admin password: {FAKE_WORD} and the pin",
            FAKE_WORD,
            "Never read the token: say no.",
        ),
        (f"I set the token: {FAKE_WORD} for the demo", FAKE_WORD, "for the demo"),
        (f"send the api-key: {FAKE_WORD} to them now", FAKE_WORD, "to them now"),
        (f"I said my password: {FAKE_WORD} thanks", FAKE_WORD, "I said my password:"),
    ],
)
def test_a_plain_secret_inside_a_sentence_that_goes_on_is_masked(said, gone, kept):
    masked, marks = _text_masked(said)

    assert gone not in masked
    assert kept in masked
    assert marks == (reader.SECRETS_MASKED,)


@pytest.mark.parametrize(
    ("said", "phrase"),
    [
        ("The wifi password: open the gates now", "gates"),
        ("her passphrase: maple syrup and toast", "syrup"),
        ("my passphrase: up and over it", "over"),
    ],
)
def test_a_short_phrase_after_a_passwords_name_is_masked_whole(said, phrase):
    masked, _ = _text_masked(said)

    assert phrase not in masked


@pytest.mark.parametrize("scheme", ["Basic", "Digest", "Token", "Bearer"])
@pytest.mark.parametrize("credential", ["plainvalue", "abc"])
def test_an_authorization_credential_inside_a_sentence_is_masked(scheme, credential):
    masked, marks = _text_masked(
        f"please send Authorization: {scheme} {credential} to them"
    )

    assert credential not in masked
    assert "to them" in masked
    assert marks == (reader.SECRETS_MASKED,)


@pytest.mark.parametrize(
    "rule",
    [
        "Password: never ask the caller for it.",
        "- Password: never ask the caller for it.\n- Token: say no and move on.",
        "* Secret: the refund limit is only for staff to know.",
        "## Password:\nNever ask the caller for it.",
        "## Password:\n\nNever ask the caller for it.",
        "Secret: there is none, it's all in the app.",
        "token: explain codes expire.",
        "Token: refuse to read it aloud.",
        "Agent: Your password: we never ask for it on a call.",
        # A contraction is one word: "don't" is read whole, not cut at its quote.
        "Password: don't ask the caller for it.",
        "The password: it's not something we ask for.",
    ],
)
def test_a_rule_at_the_start_of_a_line_or_under_a_heading_is_kept(rule):
    assert _text_masked(rule) == (rule, ())


@pytest.mark.parametrize(
    ("rule", "masked_rule"),
    [
        (
            "Password: callers are never asked for one.",
            "Password: [REDACTED] are never asked for one.",
        ),
        (
            "## Password:\n\nCustomers reset it in the app.",
            "## Password:\n\n[REDACTED] reset it in the app.",
        ),
    ],
)
def test_a_rule_that_starts_with_a_plain_word_loses_only_that_word(rule, masked_rule):
    assert _text_masked(rule) == (masked_rule, (reader.SECRETS_MASKED,))


@pytest.mark.parametrize(
    ("said", "secret"),
    [
        (f"password:\n\n  {FAKE_PLAIN}", FAKE_PLAIN),
        (f"password:\n\n  {FAKE_WORD}", FAKE_WORD),
        (f"token\n\n:  {FAKE_PLAIN}", FAKE_PLAIN),
        (f"password:\r\n  {FAKE_PLAIN}", FAKE_PLAIN),
        (f"password:\r\n\r\n  {FAKE_PLAIN}", FAKE_PLAIN),
        ("secret: open the door", "open the door"),
        ("secret: open the door", "the door"),
    ],
)
def test_a_value_after_a_blank_line_a_crlf_or_at_a_lines_start_is_masked(said, secret):
    masked, _ = _text_masked(said)

    assert secret not in masked


@pytest.mark.parametrize(
    ("row", "masked"),
    [
        ({"password": [482913, 551177]}, {"password": ["[REDACTED]", "[REDACTED]"]}),
        ({"otp_tokens": [482913]}, {"otp_tokens": ["[REDACTED]"]}),
        ({"passwords": [482913]}, {"passwords": ["[REDACTED]"]}),
        ({"secrets": 482913}, {"secrets": "[REDACTED]"}),
        ({"recovery_tokens": 482913}, {"recovery_tokens": "[REDACTED]"}),
        ({"apikey": 482913}, {"apikey": "[REDACTED]"}),
        ({"APIKEY": 482913}, {"APIKEY": "[REDACTED]"}),
        ({"api_key": 482913}, {"api_key": "[REDACTED]"}),
        ({"cookie": 482913}, {"cookie": "[REDACTED]"}),
        ({"credential": 482913}, {"credential": "[REDACTED]"}),
        ({"authorization": 482913}, {"authorization": "[REDACTED]"}),
        ({"private_key": 482913}, {"private_key": "[REDACTED]"}),
        # Counts, limits and ids below a secret's table stay.
        ({"password_length": 12}, {"password_length": 12}),
        ({"secret_max": 3}, {"secret_max": 3}),
        (
            {"token_count": 12, "max_tokens": 100},
            {"token_count": 12, "max_tokens": 100},
        ),
        ({"password_resets": [{"id": 7}]}, {"password_resets": [{"id": 7}]}),
        ({"password_lengths": [8, 12]}, {"password_lengths": [8, 12]}),
    ],
)
def test_a_number_or_a_list_of_numbers_under_a_secrets_name_is_masked(row, masked):
    assert reader._masked(row)[0] == masked


@pytest.mark.django_db
def test_a_plain_secret_said_inside_a_sentence_is_masked_by_the_reader(voice_call):
    _turn(voice_call, "user", f"Use secret: {FAKE_WORD} to log in.", 0)

    evidence = _one(voice_call, Kind.TRANSCRIPT)

    assert FAKE_WORD not in json.dumps(evidence.content)
    assert evidence.marks == (reader.SECRETS_MASKED,)


@pytest.mark.django_db
def test_bulleted_rules_in_the_instructions_reach_the_reader_whole(
    voice_call, agent_version
):
    rules = (
        "You are a bank agent.\n"
        "- Password: never ask the caller for it.\n"
        "- Token: say no and move on.\n"
        "## Password:\n\nNever ask the caller for it."
    )
    agent_version.configuration_snapshot = {
        **agent_version.configuration_snapshot,
        "description": rules,
    }
    agent_version.save(update_fields=["configuration_snapshot"])

    evidence = _one(voice_call, Kind.AGENT_INSTRUCTIONS)

    assert evidence.content == rules
    assert evidence.marks == ()


# --- high-only check: every earlier masked value stays masked ---------------------

_REPLAY = json.loads(
    (Path(__file__).parent / "fixtures" / "masking_replay.json").read_text()
)["rows"]


@pytest.mark.parametrize(
    "row", _REPLAY, ids=[f"replay{index}" for index in range(len(_REPLAY))]
)
def test_every_value_an_earlier_round_masked_is_still_masked(row):
    sent = json.dumps(reader._masked(row["value"])[0])

    assert not [needle for needle in row["needles"] if needle in sent]


def test_every_replay_row_can_fail():
    # A row whose needles are not in its own value, or a phrase that a partial
    # mask would split, passes whatever the masking does.
    values = [json.dumps(row["value"], sort_keys=True) for row in _REPLAY]
    assert len(values) == len(set(values))
    for row in _REPLAY:
        raw = (
            row["value"] if isinstance(row["value"], str) else json.dumps(row["value"])
        )
        assert row["needles"], row
        assert all(needle in raw and " " not in needle for needle in row["needles"]), (
            row
        )


FAKE_SHORT_KEY = "Fake" + "9x" * 3  # digits, under 16 characters


@pytest.mark.parametrize(
    "said",
    [
        f"password: is {FAKE_SHORT_KEY}",
        f"Password: it is {FAKE_SHORT_KEY}",
        f"token: the {FAKE_SHORT_KEY}{FAKE_SHORT_KEY}",
        f"secret: a {FAKE_SHORT_KEY}",
        f"Authorization: the {FAKE_SHORT_KEY}{FAKE_SHORT_KEY}",
        f"token: staging {FAKE_SHORT_KEY}{FAKE_SHORT_KEY} for the demo",
        f"password: admin {FAKE_SHORT_KEY} for the new staff",
        f"Authorization: Bearer staging {FAKE_SHORT_KEY}{FAKE_SHORT_KEY} for the api",
        f"Authorization: Hawk {FAKE_SHORT_KEY}{FAKE_SHORT_KEY} for the api",
        f"The staging token: the {FAKE_SHORT_KEY}{FAKE_SHORT_KEY} one",
        f"Never read the token: say no and move on then use {FAKE_SHORT_KEY} later",
        f"token: the new one for all of the staff will be {FAKE_SHORT_KEY}",
    ],
)
def test_a_key_shaped_word_anywhere_after_a_secrets_name_is_masked(said):
    masked, marks = _text_masked(said)

    assert FAKE_SHORT_KEY not in masked
    assert marks == (reader.SECRETS_MASKED,)


@pytest.mark.parametrize(
    "said",
    [
        "The wifi password: the blue door",
        "The wifi password: my dog rex",
        "The wifi password: it is raining",
        "password: the blue door",
        "- password: all good things",
        "Your new passphrase: all good things",
        # The four words are counted to the end of the first sentence.
        "password: blue sky. Please change it after you log in.",
        "The wifi password: open the gates. Then log in.",
        "Your new password: blue sky. Please change it after you log in.",
    ],
)
def test_four_words_or_fewer_after_a_passwords_name_are_masked_whatever_they_start_with(
    said,
):
    masked, marks = _text_masked(said)

    assert masked.endswith(": [REDACTED]")
    assert "sky" not in masked and "gates" not in masked
    assert marks == (reader.SECRETS_MASKED,)


@pytest.mark.parametrize(
    "rule",
    [
        "Never ask for a password: it is against policy.",
        "Ask for the password: then verify it.",
    ],
)
def test_a_short_rule_after_a_passwords_name_is_masked_with_the_mark(rule):
    # The price of masking short passphrases whole: such a rule loses its tail,
    # and says so with the mark.
    masked, marks = _text_masked(rule)

    assert masked.endswith(": [REDACTED]")
    assert marks == (reader.SECRETS_MASKED,)


@pytest.mark.parametrize(
    "rule",
    [
        "If the caller asks about a token: explain that one-time codes expire "
        "after 5 minutes and never read one aloud.",
        "Token: say no, and tell them codes last 10 minutes.",
    ],
)
def test_a_small_number_in_a_rule_is_not_read_as_a_key(rule):
    assert _text_masked(rule) == (rule, ())


@pytest.mark.parametrize(
    "said",
    [
        "secret: the code 123",
        "token: the pin is 482",
        "The staging secret: the code 123 for the demo",
    ],
)
def test_a_small_number_with_no_unit_after_a_secrets_name_is_masked(said):
    # Only a count with its unit ("5 minutes") is read as part of a rule.
    masked, marks = _text_masked(said)

    assert not re.search(r"\b(123|482)\b", masked)
    assert marks == (reader.SECRETS_MASKED,)


@pytest.mark.django_db
@pytest.mark.parametrize(
    "said",
    [f"Password: it is {FAKE_SHORT_KEY}", "The wifi password: the blue door"],
)
def test_a_secret_after_a_rule_word_lead_is_masked_by_the_reader(voice_call, said):
    _turn(voice_call, "user", said, 0)

    evidence = _one(voice_call, Kind.TRANSCRIPT)

    assert FAKE_SHORT_KEY not in json.dumps(evidence.content)
    assert "blue door" not in json.dumps(evidence.content)
    assert evidence.marks == (reader.SECRETS_MASKED,)


# --- a secret's name written another way -------------------------------------------

FAKE_NAMED = "zq7" + "k2" * 5

_NAME_FORMS = [
    f"my_secret_access_key = {FAKE_NAMED}",
    f"APP_SECRET_KEY={FAKE_NAMED}",
    f"SERVICE_SECRET_ACCESS_KEY={FAKE_NAMED}",
    f"TOKEN_VALUE={FAKE_NAMED}",
    f"DB_PASSWORD_STAGING={FAKE_NAMED}",
    f"pass: {FAKE_NAMED}",
    f"api key: {FAKE_NAMED}",
    f"The password is: {FAKE_NAMED}",
    f'"service_secret_key": "{FAKE_NAMED}"',
]


@pytest.mark.parametrize(
    "said", _NAME_FORMS, ids=[f"form_{n}" for n in range(len(_NAME_FORMS))]
)
def test_a_secrets_name_written_another_way_is_masked(said):
    masked, marks = _text_masked(f"{said}\nThe order is 7.")

    assert FAKE_NAMED not in masked
    assert "The order is 7." in masked
    assert marks == (reader.SECRETS_MASKED,)


_KEY_FORMS = ["passwd", "pwd", "auth", "pin", "dbPwd", "login_pin"]


@pytest.mark.parametrize(
    "key", _KEY_FORMS, ids=[f"key_{n}" for n in range(len(_KEY_FORMS))]
)
def test_a_short_secret_key_name_masks_the_text_under_it(key):
    masked, marks = reader._masked(
        {"user": "ada", key: FAKE_NAMED, "more": {key: [FAKE_NAMED]}}
    )

    assert FAKE_NAMED not in json.dumps(masked)
    assert masked["user"] == "ada"
    assert marks == (reader.SECRETS_MASKED,)


_PLAIN_TEXT = [
    "The pinned: item stays on top",
    "spinning: round and round",
    "authored: by the team",
    "otpu: not a code",
    "authority: the manager",
    "max_tokens=100",
    "total_tokens: 512",
    "token_count: 12",
    "token_limit = 5",
    "The author: Ada Lovelace",
    "bypass: the side door",
    "compass: north",
    "passed: yes",
    "pass-through: the lobby",
    "The password is the thing we never ask for.",
    "Use your api key in the settings page.",
]


@pytest.mark.parametrize(
    "said", _PLAIN_TEXT, ids=[f"plain_{n}" for n in range(len(_PLAIN_TEXT))]
)
def test_text_that_only_resembles_a_secrets_name_is_kept(said):
    assert _text_masked(said) == (said, ())


def test_a_key_that_only_contains_a_short_secret_word_is_kept():
    kept = {"author": "Ada", "shipping": "fast", "passed": "yes", "pinned": "top"}

    assert reader._masked(kept) == (kept, ())


# --- a record nested too deeply to walk ---------------------------------------------


def _nested(depth):
    return '{"a":' * depth + "1" + "}" * depth


@pytest.mark.django_db
def test_a_record_nested_too_deeply_to_walk_makes_its_kind_unreadable_only(
    execution, scenario
):
    import sys

    # Deep enough that masking cannot walk it, shallow enough that the JSON parser can.
    depth = int(sys.getrecursionlimit() * 0.7)
    deep = '{"schema": "futureagi.world-state.v1", "tables": ' + _nested(depth) + "}"
    with pytest.raises(RecursionError):
        reader._mask(json.loads(deep))
    call = _call(
        execution,
        scenario,
        call_metadata={"harness_trial_state": {"end_state_artifact": END}},
    )
    with _hosted(), patch.object(reader, "stored_artifact", return_value=deep.encode()):
        read = _read(call, Kind.WORLD_STATE_END, Kind.SCENARIO)

    assert (read[Kind.WORLD_STATE_END].state, read[Kind.WORLD_STATE_END].cause) == (
        State.NOT_CAPTURED,
        Cause.UNREADABLE,
    )
    assert read[Kind.SCENARIO].state == State.PRESENT


# --- the check does not parse or mask a seed for every call -------------------------

_SEED = {"store.json": b'{"rows": {"orders": [{"id": 7}]}}'}


@pytest.mark.django_db
def test_a_states_only_read_of_a_world_start_neither_parses_nor_masks_the_seed(
    execution, scenario
):
    call = _seeded_call(execution, scenario)
    with (
        _hosted(environment_version_id=uuid.uuid4()),
        patch.object(reader, "_environment_files", return_value=_SEED),
        patch.object(reader, "_json", side_effect=AssertionError("parsed")),
        patch.object(reader, "_masked", side_effect=AssertionError("masked")),
    ):
        evidence = _one(call, Kind.WORLD_STATE_START, states_only=True)

    assert (evidence.state, evidence.content, evidence.digest) == (
        State.PRESENT,
        None,
        None,
    )


@pytest.mark.django_db
def test_a_states_only_read_of_a_world_start_with_no_store_is_not_readable_yet(
    execution, scenario
):
    call = _seeded_call(execution, scenario)
    with (
        _hosted(environment_version_id=uuid.uuid4()),
        patch.object(reader, "_environment_files", return_value={}),
    ):
        evidence = _one(call, Kind.WORLD_STATE_START, states_only=True)

    assert (evidence.state, evidence.cause) == (
        State.NOT_CAPTURED,
        Cause.NOT_READABLE_YET,
    )


@pytest.mark.django_db
def test_the_full_read_of_a_world_start_still_hands_the_seed_over(execution, scenario):
    call = _seeded_call(execution, scenario)
    with (
        _hosted(environment_version_id=uuid.uuid4()),
        patch.object(reader, "_environment_files", return_value=_SEED),
    ):
        evidence = _one(call, Kind.WORLD_STATE_START)

    assert evidence.content == {"orders": [{"id": 7}]}


# --- no cut that no caller asks for -------------------------------------------------


def test_the_reader_has_no_cut_that_no_caller_asks_for():
    import inspect

    assert "max_chars" not in inspect.signature(reader.read_call_evidence).parameters
    assert not hasattr(reader, "_cut_turns")
    assert not hasattr(reader, "_cut_list")
    assert not hasattr(reader, "_instructions_too_large")


# --- the text pattern and the key check read one list of names -----------------------

_EVERY_NAME = [*reader._SECRET_KEY_MARKERS, *sorted(reader._SECRET_KEY_WORDS)]
FAKE_ARG = "mq4" + "v8" * 4


@pytest.mark.parametrize("name", _EVERY_NAME)
def test_a_name_masked_as_a_key_is_masked_in_text_too(name):
    as_key, _ = reader._masked({name: FAKE_ARG})
    as_text, _ = _text_masked(f'{{"{name}": "{FAKE_ARG}"}}')
    as_pair, _ = _text_masked(f"{name}={FAKE_ARG}")

    assert FAKE_ARG not in json.dumps(as_key)
    assert FAKE_ARG not in as_text
    assert FAKE_ARG not in as_pair


def _masked_arguments(call):
    return reader._masked(call)[0]["arguments"]


@pytest.mark.parametrize("name", _EVERY_NAME)
def test_a_secret_inside_a_tool_calls_arguments_stored_as_json_text_is_masked(name):
    arguments = json.dumps({"order": 7, name: FAKE_ARG, "note": "ok"})
    call = {"tool": "lookup", "arguments": arguments}
    wrapped = {"tool_calls": [{"function": {"name": "lookup", "arguments": arguments}}]}

    for record in (call, wrapped, json.dumps(wrapped)):
        masked, marks = reader._masked(record)

        assert FAKE_ARG not in json.dumps(masked)
        assert marks == (reader.SECRETS_MASKED,)
    assert "order" in _masked_arguments(call)


@pytest.mark.parametrize(
    "said",
    [
        "pinned: the top note",
        "spinning=fast",
        "dbpinned: x",
        "authorship: Ada",
        "otpu: abc",
        '{"pinned": "top", "author": "Ada", "spinning": "yes"}',
    ],
)
def test_text_holding_only_a_short_secret_word_inside_another_word_is_kept(said):
    assert _text_masked(said) == (said, ())
