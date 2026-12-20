"""Query-budget, no-write GET, and regression tests for legacy simulate run pages."""

from __future__ import annotations

import copy
import uuid
from datetime import timedelta

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from rest_framework import status

from model_hub.models.choices import DatasetSourceChoices, SourceChoices
from model_hub.models.develop_dataset import Cell, Column, Dataset, Row
from model_hub.models.error_localizer_model import (
    ErrorLocalizerSource,
    ErrorLocalizerStatus,
    ErrorLocalizerTask,
)
from model_hub.models.evals_metric import EvalTemplate
from simulate.models import (
    AgentDefinition,
    CallExecution,
    CallTranscript,
    ChatMessageModel,
    RunTest,
    Scenarios,
    SimulateEvalConfig,
    SimulatorAgent,
)
from simulate.models.scenario_graph import ScenarioGraph
from simulate.models.test_execution import CallExecutionSnapshot
from simulate.models.test_execution import TestExecution as SimTestExecution
from simulate.serializers.test_execution import TestExecutionSerializer

pytestmark = pytest.mark.django_db

_WRITE_PREFIXES = ("INSERT", "UPDATE", "DELETE")


def _write_queries(captured: CaptureQueriesContext) -> list[str]:
    return [
        q["sql"]
        for q in captured.captured_queries
        if q["sql"].lstrip().upper().startswith(_WRITE_PREFIXES)
    ]


def _create_run_fixture(
    organization,
    workspace,
    user,
    *,
    num_calls: int = 10,
    enable_tool_evaluation: bool = False,
    with_eval_localizer: bool = True,
    execution_metadata: dict | None = None,
    with_dataset: bool = True,
    with_graph: bool = True,
    with_snapshots: bool = False,
    execution_status: str = SimTestExecution.ExecutionStatus.COMPLETED,
):
    suffix = uuid.uuid4().hex[:8]
    agent = AgentDefinition.objects.create(
        agent_name=f"Query Budget Agent {suffix}",
        agent_type=AgentDefinition.AgentTypeChoices.VOICE,
        inbound=True,
        description="Voice agent for query budget tests.",
        organization=organization,
        workspace=workspace,
        languages=["en"],
    )
    simulator = SimulatorAgent.objects.create(
        name=f"Query Budget Simulator {suffix}",
        prompt="Simulate a customer.",
        organization=organization,
        workspace=workspace,
        voice_provider="openai",
        voice_name="alloy",
        model="gpt-4o-mini",
    )

    dataset = None
    column = None
    if with_dataset:
        dataset = Dataset.no_workspace_objects.create(
            name=f"Query Budget Dataset {suffix}",
            organization=organization,
            workspace=workspace,
            user=user,
            source=DatasetSourceChoices.SCENARIO.value,
        )
        column = Column.objects.create(
            dataset=dataset,
            name="situation",
            data_type="text",
            source=SourceChoices.OTHERS.value,
        )
        dataset.column_order = [str(column.id)]
        dataset.save(update_fields=["column_order"])

    scenario = Scenarios.objects.create(
        name=f"Query Budget Scenario {suffix}",
        description="Scenario for query budget tests.",
        source="test",
        scenario_type=Scenarios.ScenarioTypes.DATASET,
        organization=organization,
        workspace=workspace,
        dataset=dataset,
        agent_definition=agent,
        simulator_agent=simulator,
    )

    graph = None
    if with_graph:
        graph = ScenarioGraph.objects.create(
            name=f"Active Graph {suffix}",
            scenario=scenario,
            organization=organization,
            is_active=True,
            graph_config={"graph_data": {"nodes": [{"id": "n1"}], "edges": []}},
        )

    run_test = RunTest.objects.create(
        name=f"Query Budget Run {suffix}",
        description="Run for query budget tests.",
        agent_definition=agent,
        simulator_agent=simulator,
        organization=organization,
        workspace=workspace,
        enable_tool_evaluation=enable_tool_evaluation,
    )
    run_test.scenarios.add(scenario)

    eval_config = None
    if with_eval_localizer:
        template = EvalTemplate.objects.create(
            name=f"Budget Eval Template {suffix}",
            config={"output_type": "Pass/Fail"},
            organization=organization,
        )
        eval_config = SimulateEvalConfig.objects.create(
            name=f"Budget Eval {suffix}",
            eval_template=template,
            run_test=run_test,
            error_localizer=True,
        )

    test_execution = SimTestExecution.objects.create(
        run_test=run_test,
        status=execution_status,
        total_scenarios=1,
        total_calls=num_calls,
        completed_calls=num_calls,
        scenario_ids=[str(scenario.id)],
        agent_definition=agent,
        simulator_agent=simulator,
        execution_metadata=(
            copy.deepcopy(execution_metadata) if execution_metadata is not None else {}
        ),
    )

    calls = _bulk_add_calls(
        test_execution=test_execution,
        scenario=scenario,
        organization=organization,
        workspace=workspace,
        dataset=dataset,
        column=column,
        eval_config=eval_config,
        count=num_calls,
        start_order=0,
        with_snapshots=with_snapshots,
    )
    return {
        "agent": agent,
        "simulator": simulator,
        "dataset": dataset,
        "column": column,
        "scenario": scenario,
        "graph": graph,
        "run_test": run_test,
        "eval_config": eval_config,
        "test_execution": test_execution,
        "calls": calls,
    }


def _bulk_add_calls(
    *,
    test_execution: SimTestExecution,
    scenario: Scenarios,
    organization,
    workspace,
    dataset: Dataset | None,
    column: Column | None,
    eval_config: SimulateEvalConfig | None,
    count: int,
    start_order: int = 0,
    with_snapshots: bool = False,
    simulation_call_type: str = CallExecution.SimulationCallType.VOICE,
) -> list[CallExecution]:
    if count <= 0:
        return []

    rows: list[Row] = []
    if dataset is not None:
        rows = Row.objects.bulk_create(
            [
                Row(
                    id=uuid.uuid4(),
                    dataset=dataset,
                    order=start_order + i,
                    metadata={"session_id": f"sess-{start_order + i}"},
                )
                for i in range(count)
            ]
        )
        if column is not None:
            Cell.objects.bulk_create(
                [
                    Cell(
                        id=uuid.uuid4(),
                        dataset=dataset,
                        column=column,
                        row=row,
                        value=f"Situation value {start_order + i}",
                    )
                    for i, row in enumerate(rows)
                ]
            )

    eval_outputs = (
        {
            str(eval_config.id): {
                "name": eval_config.name,
                "output": "Passed",
                "output_type": "Pass/Fail",
                "status": "completed",
            }
        }
        if eval_config is not None
        else {}
    )

    calls = CallExecution.objects.bulk_create(
        [
            CallExecution(
                id=uuid.uuid4(),
                test_execution=test_execution,
                scenario=scenario,
                row_id=rows[i].id if rows else None,
                phone_number=f"+1555000{(start_order + i) % 10000:04d}",
                status=CallExecution.CallStatus.COMPLETED,
                simulation_call_type=simulation_call_type,
                duration_seconds=30 + (i % 10),
                overall_score=0.85,
                eval_outputs=eval_outputs,
                call_metadata={
                    "call_direction": "outbound",
                    **({"row_id": str(rows[i].id)} if rows else {}),
                },
                provider_call_data={
                    "vapi": {"recordingUrl": "https://example.com/recording.mp3"}
                },
            )
            for i in range(count)
        ]
    )

    transcripts: list[CallTranscript] = []
    for i, call in enumerate(calls):
        transcripts.append(
            CallTranscript(
                id=uuid.uuid4(),
                call_execution=call,
                speaker_role=CallTranscript.SpeakerRole.USER,
                content=f"Customer turn {start_order + i}",
                start_time_ms=0,
                end_time_ms=1000,
            )
        )
        transcripts.append(
            CallTranscript(
                id=uuid.uuid4(),
                call_execution=call,
                speaker_role=CallTranscript.SpeakerRole.UNKNOWN,
                content="Unknown speaker turn",
                start_time_ms=1000,
                end_time_ms=1500,
            )
        )
    CallTranscript.objects.bulk_create(transcripts)

    el_metadata_extra = (
        {"eval_config_id": str(eval_config.id)} if eval_config is not None else {}
    )
    ErrorLocalizerTask.objects.bulk_create(
        [
            ErrorLocalizerTask(
                id=uuid.uuid4(),
                source=ErrorLocalizerSource.SIMULATE,
                source_id=uuid.uuid4(),
                status=ErrorLocalizerStatus.COMPLETED,
                organization=organization,
                workspace=workspace,
                input_data={"conversation": f"turn {start_order + i}"},
                input_keys=["conversation"],
                input_types={"conversation": "text"},
                error_analysis={"root_cause": "none"},
                selected_input_key="conversation",
                metadata={
                    "call_execution_id": str(call.id),
                    **el_metadata_extra,
                },
            )
            for i, call in enumerate(calls)
        ]
    )

    if simulation_call_type == CallExecution.SimulationCallType.TEXT:
        now = timezone.now()
        chat_messages: list[ChatMessageModel] = []
        for i, call in enumerate(calls):
            chat_messages.append(
                ChatMessageModel(
                    id=uuid.uuid4(),
                    call_execution=call,
                    role=ChatMessageModel.RoleChoices.USER,
                    messages=[f"User msg {start_order + i}"],
                    content=[{"type": "text", "text": f"User msg {start_order + i}"}],
                    session_id=f"chat-sess-{call.id}",
                    organization=organization,
                    workspace=workspace,
                )
            )
            chat_messages.append(
                ChatMessageModel(
                    id=uuid.uuid4(),
                    call_execution=call,
                    role=ChatMessageModel.RoleChoices.ASSISTANT,
                    messages=[f"Assistant msg {start_order + i}"],
                    content=[
                        {"type": "text", "text": f"Assistant msg {start_order + i}"}
                    ],
                    session_id=f"chat-sess-{call.id}",
                    organization=organization,
                    workspace=workspace,
                )
            )
        ChatMessageModel.objects.bulk_create(chat_messages)
        for idx, msg in enumerate(chat_messages):
            ChatMessageModel.objects.filter(id=msg.id).update(
                created_at=now + timedelta(seconds=idx)
            )

    if with_snapshots:
        CallExecutionSnapshot.objects.bulk_create(
            [
                CallExecutionSnapshot(
                    id=uuid.uuid4(),
                    call_execution=call,
                    rerun_type=CallExecutionSnapshot.RerunType.CALL_AND_EVAL,
                    status=CallExecution.CallStatus.COMPLETED,
                    duration_seconds=30,
                    eval_outputs=eval_outputs,
                    recording_url="https://example.com/recording.mp3",
                    provider_call_data={
                        "vapi": {"recordingUrl": "https://example.com/recording.mp3"}
                    },
                )
                for call in calls
            ]
        )

    return calls


def test_detail_get_makes_no_writes(auth_client, organization, workspace, user):
    legacy_metadata = {
        "column_order": [
            {"columnName": "Call Details", "id": "callDetails", "visible": True},
            {"columnName": "Overall Score", "id": "overall_score", "visible": False},
        ]
    }
    fx = _create_run_fixture(
        organization,
        workspace,
        user,
        num_calls=2,
        enable_tool_evaluation=True,
        execution_metadata=legacy_metadata,
    )
    test_execution = fx["test_execution"]
    tool_col_id = str(uuid.uuid4())
    tool_col = {
        "column_name": "lookup_order #1",
        "id": tool_col_id,
        "eval_config": {
            "eval_type_id": "tool_evaluation",
            "tool_name": "lookup_order",
            "tool_call_id": "tc-1",
            "tool_index": 1,
            "name": "lookup_order #1",
        },
        "visible": True,
        "type": "tool_evaluation",
    }
    first_call = fx["calls"][0]
    first_call.evaluation_data = {"tool_column_order": [tool_col]}
    first_call.save(update_fields=["evaluation_data"])

    persisted_before = copy.deepcopy(test_execution.execution_metadata)

    with CaptureQueriesContext(connection) as captured:
        resp1 = auth_client.get(f"/simulate/test-executions/{test_execution.id}/")

    assert resp1.status_code == status.HTTP_200_OK, resp1.data
    assert _write_queries(captured) == []

    col_order = resp1.data["column_order"]
    assert all("columnName" not in col and "column_name" in col for col in col_order)
    col_by_id = {col["id"]: col for col in col_order}
    for default_id in (
        "timestamp",
        "call_details",
        "overall_score",
        "turn_count",
        "agent_talk_percentage",
    ):
        assert default_id in col_by_id
    assert col_by_id["overall_score"]["column_name"] == "CSAT"
    assert col_by_id["overall_score"]["visible"] is True
    assert tool_col_id in col_by_id
    assert col_by_id[tool_col_id]["column_name"] == "lookup_order #1"

    test_execution.refresh_from_db()
    assert test_execution.execution_metadata == persisted_before

    resp2 = auth_client.get(f"/simulate/test-executions/{test_execution.id}/")
    assert resp2.status_code == status.HTTP_200_OK, resp2.data
    assert resp2.data["column_order"] == col_order


def test_detail_get_keeps_user_order_after_put(
    auth_client, organization, workspace, user
):
    fx = _create_run_fixture(
        organization,
        workspace,
        user,
        num_calls=2,
        with_eval_localizer=False,
        with_dataset=False,
        execution_metadata={},
    )
    test_execution = fx["test_execution"]

    custom_order = [
        {"column_name": "CSAT", "id": "overall_score", "visible": True},
        {
            "column_name": "Agent Talk (%)",
            "id": "agent_talk_percentage",
            "visible": True,
        },
        {"column_name": "Turn Count", "id": "turn_count", "visible": True},
        {"column_name": "Call Details", "id": "call_details", "visible": True},
        {"column_name": "Timestamp", "id": "timestamp", "visible": False},
    ]
    put_resp = auth_client.put(
        f"/simulate/test-executions/{test_execution.id}/column-order/",
        {"column_order": custom_order},
        format="json",
    )
    assert put_resp.status_code == status.HTTP_200_OK, put_resp.data

    get_resp = auth_client.get(f"/simulate/test-executions/{test_execution.id}/")
    assert get_resp.status_code == status.HTTP_200_OK, get_resp.data
    assert get_resp.data["column_order"] == custom_order


def test_detail_get_keeps_worker_tool_columns_without_provider(
    auth_client, organization, workspace, user
):
    tool_col_id = str(uuid.uuid4())
    tool_col = {
        "column_name": "lookup_order #1",
        "id": tool_col_id,
        "eval_config": {
            "eval_type_id": "tool_evaluation",
            "tool_name": "lookup_order",
            "tool_call_id": "tc-1",
            "tool_index": 1,
            "name": "lookup_order #1",
        },
        "visible": True,
        "type": "tool_evaluation",
    }
    fx = _create_run_fixture(
        organization,
        workspace,
        user,
        num_calls=1,
        enable_tool_evaluation=True,
        with_eval_localizer=False,
        with_dataset=True,
        execution_status=SimTestExecution.ExecutionStatus.RUNNING,
        execution_metadata={"column_order": [tool_col]},
    )
    test_execution = fx["test_execution"]
    persisted_before = copy.deepcopy(test_execution.execution_metadata)

    with CaptureQueriesContext(connection) as captured:
        resp = auth_client.get(f"/simulate/test-executions/{test_execution.id}/")

    assert resp.status_code == status.HTTP_200_OK, resp.data
    assert _write_queries(captured) == []

    col_order = resp.data["column_order"]
    col_by_id = {col["id"]: col for col in col_order}
    for default_id in (
        "timestamp",
        "call_details",
        "overall_score",
        "turn_count",
        "agent_talk_percentage",
    ):
        assert default_id in col_by_id
    assert tool_col_id in col_by_id
    assert col_by_id[tool_col_id]["column_name"] == "lookup_order #1"

    scenario_indices = [
        idx
        for idx, col in enumerate(col_order)
        if col.get("type") == "scenario_dataset_column"
    ]
    assert scenario_indices, "expected at least one scenario column"
    tool_idx = next(
        idx for idx, col in enumerate(col_order) if col.get("id") == tool_col_id
    )
    assert tool_idx > max(scenario_indices)

    test_execution.refresh_from_db()
    assert test_execution.execution_metadata == persisted_before


def test_run_call_executions_chat_transcript_ascending(
    auth_client, organization, workspace, user
):
    fx = _create_run_fixture(
        organization,
        workspace,
        user,
        num_calls=0,
        with_eval_localizer=False,
        with_dataset=False,
        with_graph=False,
    )
    text_call = CallExecution.objects.create(
        test_execution=fx["test_execution"],
        scenario=fx["scenario"],
        phone_number="+15550009999",
        status=CallExecution.CallStatus.COMPLETED,
        simulation_call_type=CallExecution.SimulationCallType.TEXT,
        duration_seconds=12,
        call_metadata={},
    )
    now = timezone.now()
    # Insert out of chronological order, then stamp distinct created_at values.
    m_mid = ChatMessageModel.objects.create(
        call_execution=text_call,
        role=ChatMessageModel.RoleChoices.ASSISTANT,
        messages=["second"],
        content=[{"type": "text", "text": "second"}],
        session_id="chat-order-sess",
        organization=organization,
        workspace=workspace,
    )
    m_late = ChatMessageModel.objects.create(
        call_execution=text_call,
        role=ChatMessageModel.RoleChoices.USER,
        messages=["third"],
        content=[{"type": "text", "text": "third"}],
        session_id="chat-order-sess",
        organization=organization,
        workspace=workspace,
    )
    m_early = ChatMessageModel.objects.create(
        call_execution=text_call,
        role=ChatMessageModel.RoleChoices.USER,
        messages=["first"],
        content=[{"type": "text", "text": "first"}],
        session_id="chat-order-sess",
        organization=organization,
        workspace=workspace,
    )
    ChatMessageModel.objects.filter(id=m_early.id).update(
        created_at=now - timedelta(minutes=2)
    )
    ChatMessageModel.objects.filter(id=m_mid.id).update(
        created_at=now - timedelta(minutes=1)
    )
    ChatMessageModel.objects.filter(id=m_late.id).update(created_at=now)

    resp = auth_client.get(f"/simulate/run-tests/{fx['run_test'].id}/call-executions/")
    assert resp.status_code == status.HTTP_200_OK, resp.data
    row = next(r for r in resp.data["results"] if r["id"] == str(text_call.id))
    assert [m["id"] for m in row["transcript"]] == [
        str(m_early.id),
        str(m_mid.id),
        str(m_late.id),
    ]
    assert [m["messages"] for m in row["transcript"]] == [
        ["first"],
        ["second"],
        ["third"],
    ]


def test_scenario_columns_use_newest_duplicate_cell(
    auth_client, organization, workspace, user
):
    fx = _create_run_fixture(
        organization,
        workspace,
        user,
        num_calls=1,
        with_eval_localizer=False,
        with_dataset=True,
        with_graph=False,
    )
    call = fx["calls"][0]
    row_obj = Row.all_objects.get(id=call.row_id)
    column = fx["column"]
    now = timezone.now()

    existing_cell = Cell.all_objects.get(row=row_obj, column=column)
    Cell.all_objects.filter(id=existing_cell.id).update(
        value="older situation",
        created_at=now - timedelta(hours=1),
    )
    newer_cell = Cell.objects.create(
        dataset=fx["dataset"],
        column=column,
        row=row_obj,
        value="newer situation",
    )
    Cell.all_objects.filter(id=newer_cell.id).update(created_at=now)

    detail_resp = auth_client.get(
        f"/simulate/test-executions/{fx['test_execution'].id}/"
    )
    assert detail_resp.status_code == status.HTTP_200_OK, detail_resp.data
    assert (
        detail_resp.data["results"][0]["scenario_columns"]["situation"]["value"]
        == "newer situation"
    )

    list_resp = auth_client.get(
        f"/simulate/run-tests/{fx['run_test'].id}/call-executions/"
    )
    assert list_resp.status_code == status.HTTP_200_OK, list_resp.data
    assert (
        list_resp.data["results"][0]["scenario_columns"]["situation"]["value"]
        == "newer situation"
    )


def test_detail_get_query_count_constant(auth_client, organization, workspace, user):
    fx = _create_run_fixture(
        organization, workspace, user, num_calls=9, with_snapshots=True
    )
    _bulk_add_calls(
        test_execution=fx["test_execution"],
        scenario=fx["scenario"],
        organization=organization,
        workspace=workspace,
        dataset=fx["dataset"],
        column=fx["column"],
        eval_config=fx["eval_config"],
        count=1,
        start_order=9,
        with_snapshots=True,
        simulation_call_type=CallExecution.SimulationCallType.TEXT,
    )
    test_execution = fx["test_execution"]
    url = f"/simulate/test-executions/{test_execution.id}/?limit=500"

    with CaptureQueriesContext(connection) as ctx_10:
        resp_10 = auth_client.get(url)
    assert resp_10.status_code == status.HTTP_200_OK, resp_10.data
    assert len(resp_10.data["results"]) == 10
    assert len(resp_10.data["results"][0]["rerun_snapshots"]) == 1
    assert resp_10.data["results"][0]["scenario_graph_id"] == str(fx["graph"].id)
    assert resp_10.data["results"][0]["scenario_columns"]
    eval_metric = resp_10.data["results"][0]["eval_metrics"][str(fx["eval_config"].id)]
    assert eval_metric["error_localizer_status"] == ErrorLocalizerStatus.COMPLETED

    _bulk_add_calls(
        test_execution=test_execution,
        scenario=fx["scenario"],
        organization=organization,
        workspace=workspace,
        dataset=fx["dataset"],
        column=fx["column"],
        eval_config=fx["eval_config"],
        count=490,
        start_order=10,
        with_snapshots=True,
    )

    with CaptureQueriesContext(connection) as ctx_500:
        resp_500 = auth_client.get(url)
    assert resp_500.status_code == status.HTTP_200_OK, resp_500.data
    assert len(resp_500.data["results"]) == 200
    assert len(ctx_500) == len(ctx_10)


def test_run_call_executions_query_count_constant(
    auth_client, organization, workspace, user
):
    fx = _create_run_fixture(
        organization, workspace, user, num_calls=9, with_snapshots=True
    )
    text_call = _bulk_add_calls(
        test_execution=fx["test_execution"],
        scenario=fx["scenario"],
        organization=organization,
        workspace=workspace,
        dataset=fx["dataset"],
        column=fx["column"],
        eval_config=fx["eval_config"],
        count=1,
        start_order=9,
        with_snapshots=True,
        simulation_call_type=CallExecution.SimulationCallType.TEXT,
    )[0]
    url = f"/simulate/run-tests/{fx['run_test'].id}/call-executions/?limit=500"

    with CaptureQueriesContext(connection) as ctx_10:
        resp_10 = auth_client.get(url)
    assert resp_10.status_code == status.HTTP_200_OK, resp_10.data
    assert len(resp_10.data["results"]) == 20
    voice_row = next(
        r
        for r in resp_10.data["results"]
        if not r["is_snapshot"] and r["id"] != str(text_call.id)
    )
    text_row = next(
        r
        for r in resp_10.data["results"]
        if not r["is_snapshot"] and r["id"] == str(text_call.id)
    )
    assert any(r["is_snapshot"] for r in resp_10.data["results"])
    assert voice_row["scenario_graph_id"] == str(fx["graph"].id)
    assert voice_row["scenario_columns"]
    assert len(voice_row["transcript"]) == 1  # unknown speaker excluded
    assert len(text_row["transcript"]) == 2

    _bulk_add_calls(
        test_execution=fx["test_execution"],
        scenario=fx["scenario"],
        organization=organization,
        workspace=workspace,
        dataset=fx["dataset"],
        column=fx["column"],
        eval_config=fx["eval_config"],
        count=490,
        start_order=10,
        with_snapshots=True,
    )

    # Interleave timestamps so the top-500 page exercises both call_execution rows
    # (including the TEXT call) and snapshot rows, matching the 10-call page shape.
    now = timezone.now()
    all_snapshot_ids = list(
        CallExecutionSnapshot.objects.filter(
            call_execution__test_execution=fx["test_execution"]
        ).values_list("id", flat=True)
    )
    CallExecutionSnapshot.objects.filter(id__in=all_snapshot_ids[:250]).update(
        snapshot_timestamp=now + timedelta(seconds=10)
    )
    CallExecutionSnapshot.objects.filter(id__in=all_snapshot_ids[250:]).update(
        snapshot_timestamp=now - timedelta(hours=1)
    )
    CallExecution.objects.filter(test_execution=fx["test_execution"]).update(
        updated_at=now
    )
    CallExecution.objects.filter(id=text_call.id).update(
        updated_at=now + timedelta(seconds=5)
    )

    with CaptureQueriesContext(connection) as ctx_500:
        resp_500 = auth_client.get(url)
    assert resp_500.status_code == status.HTTP_200_OK, resp_500.data
    assert len(resp_500.data["results"]) == 500
    assert any(not r["is_snapshot"] for r in resp_500.data["results"])
    assert any(r["is_snapshot"] for r in resp_500.data["results"])
    assert len(ctx_500) == len(ctx_10)


def test_api_test_executions_query_count_constant(
    auth_client, organization, workspace, user
):
    fx1 = _create_run_fixture(organization, workspace, user, num_calls=10)
    fx2 = _create_run_fixture(organization, workspace, user, num_calls=10)
    # Mix statuses and durations so calls_attempted / calls_connected_percentage
    # exercise every branch (PENDING, REGISTERED, None, 0, >0).
    CallExecution.objects.filter(id=fx1["calls"][0].id).update(
        status=CallExecution.CallStatus.PENDING, duration_seconds=None
    )
    CallExecution.objects.filter(id=fx1["calls"][1].id).update(
        status=CallExecution.CallStatus.REGISTERED, duration_seconds=None
    )
    CallExecution.objects.filter(id=fx1["calls"][2].id).update(duration_seconds=None)
    CallExecution.objects.filter(id=fx1["calls"][3].id).update(duration_seconds=0)
    url = "/simulate/api/test-executions/?limit=10"

    with CaptureQueriesContext(connection) as ctx_10:
        resp_10 = auth_client.get(url)
    assert resp_10.status_code == status.HTTP_200_OK, resp_10.data
    assert len(resp_10.data["results"]) == 2
    by_id = {str(row["id"]): row for row in resp_10.data["results"]}
    for fx in (fx1, fx2):
        te = fx["test_execution"]
        served = by_id[str(te.id)]
        assert len(served["calls"]) == 10
        # The org-wide list does not load transcripts (bounded payload).
        assert served["calls"][0]["transcripts"] == []
        assert len(served["calls"][0]["error_localizer_tasks"]) == 1
        fresh = SimTestExecution.objects.get(id=te.id)
        unprefetched = TestExecutionSerializer(fresh).data
        assert served["calls_attempted"] == unprefetched["calls_attempted"]
        assert (
            served["calls_connected_percentage"]
            == unprefetched["calls_connected_percentage"]
        )
        assert served["duration_seconds"] == unprefetched["duration_seconds"]

    for fx in (fx1, fx2):
        _bulk_add_calls(
            test_execution=fx["test_execution"],
            scenario=fx["scenario"],
            organization=organization,
            workspace=workspace,
            dataset=fx["dataset"],
            column=fx["column"],
            eval_config=fx["eval_config"],
            count=490,
            start_order=10,
        )

    with CaptureQueriesContext(connection) as ctx_500:
        resp_500 = auth_client.get(url)
    assert resp_500.status_code == status.HTTP_200_OK, resp_500.data
    assert len(resp_500.data["results"]) == 2
    by_id_500 = {str(row["id"]): row for row in resp_500.data["results"]}
    # Nested calls are capped per listed execution; the counts stay exact.
    for fx in (fx1, fx2):
        served = by_id_500[str(fx["test_execution"].id)]
        assert len(served["calls"]) == 25
        fresh = SimTestExecution.objects.get(id=fx["test_execution"].id)
        unprefetched = TestExecutionSerializer(fresh).data
        assert served["calls_attempted"] == unprefetched["calls_attempted"]
        assert (
            served["calls_connected_percentage"]
            == unprefetched["calls_connected_percentage"]
        )
    assert len(ctx_500) == len(ctx_10)


def test_api_call_executions_query_count_constant(
    auth_client, organization, workspace, user
):
    fx = _create_run_fixture(organization, workspace, user, num_calls=10)
    url = "/simulate/api/call-executions/?limit=100"

    with CaptureQueriesContext(connection) as ctx_10:
        resp_10 = auth_client.get(url)
    assert resp_10.status_code == status.HTTP_200_OK, resp_10.data
    assert len(resp_10.data["results"]) == 10
    assert len(resp_10.data["results"][0]["transcripts"]) == 1
    assert len(resp_10.data["results"][0]["error_localizer_tasks"]) == 1

    _bulk_add_calls(
        test_execution=fx["test_execution"],
        scenario=fx["scenario"],
        organization=organization,
        workspace=workspace,
        dataset=fx["dataset"],
        column=fx["column"],
        eval_config=fx["eval_config"],
        count=90,
        start_order=10,
    )

    with CaptureQueriesContext(connection) as ctx_100:
        resp_100 = auth_client.get(url)
    assert resp_100.status_code == status.HTTP_200_OK, resp_100.data
    assert len(resp_100.data["results"]) == 100
    assert len(ctx_100) == len(ctx_10)


def test_run_call_executions_limit_clamped(auth_client, organization, workspace, user):
    fx = _create_run_fixture(
        organization,
        workspace,
        user,
        num_calls=505,
        with_eval_localizer=False,
        with_dataset=False,
        with_graph=False,
    )
    base_url = f"/simulate/run-tests/{fx['run_test'].id}/call-executions/"

    resp_large = auth_client.get(f"{base_url}?limit=10000")
    assert resp_large.status_code == status.HTTP_200_OK, resp_large.data
    assert len(resp_large.data["results"]) == 500
    assert resp_large.data["count"] == 505

    resp_bad_limit = auth_client.get(f"{base_url}?limit=abc")
    assert resp_bad_limit.status_code == status.HTTP_400_BAD_REQUEST

    resp_bad_page = auth_client.get(f"{base_url}?page=abc")
    assert resp_bad_page.status_code == status.HTTP_400_BAD_REQUEST

    # Stamp strictly newer distinct updated_at on 5 calls for deterministic top-5 ordering.
    now = timezone.now()
    for idx, call in enumerate(fx["calls"][:5]):
        CallExecution.objects.filter(id=call.id).update(
            updated_at=now + timedelta(seconds=idx + 1)
        )

    resp_page_0 = auth_client.get(f"{base_url}?page=0&limit=5")
    resp_page_1 = auth_client.get(f"{base_url}?page=1&limit=5")
    assert resp_page_0.status_code == status.HTTP_200_OK, resp_page_0.data
    assert resp_page_1.status_code == status.HTTP_200_OK, resp_page_1.data
    assert resp_page_0.data["current_page"] == 1
    assert [r["id"] for r in resp_page_0.data["results"]] == [
        r["id"] for r in resp_page_1.data["results"]
    ]


def test_run_test_executions_duration_matches_property(
    auth_client, organization, workspace, user
):
    fx = _create_run_fixture(
        organization,
        workspace,
        user,
        num_calls=0,
        with_eval_localizer=False,
        with_dataset=False,
        with_graph=False,
    )
    te = fx["test_execution"]
    scenario = fx["scenario"]

    CallExecution.objects.create(
        test_execution=te,
        scenario=scenario,
        phone_number="+15551110001",
        status=CallExecution.CallStatus.COMPLETED,
        simulation_call_type=CallExecution.SimulationCallType.VOICE,
        duration_seconds=30,
    )
    CallExecution.objects.create(
        test_execution=te,
        scenario=scenario,
        phone_number="+15551110002",
        status=CallExecution.CallStatus.COMPLETED,
        simulation_call_type=CallExecution.SimulationCallType.VOICE,
        duration_seconds=45,
    )
    CallExecution.objects.create(
        test_execution=te,
        scenario=scenario,
        phone_number="+15551110003",
        status=CallExecution.CallStatus.COMPLETED,
        simulation_call_type=CallExecution.SimulationCallType.VOICE,
        duration_seconds=None,
    )
    deleted_call = CallExecution.objects.create(
        test_execution=te,
        scenario=scenario,
        phone_number="+15551110004",
        status=CallExecution.CallStatus.COMPLETED,
        simulation_call_type=CallExecution.SimulationCallType.VOICE,
        duration_seconds=100,
    )
    CallExecution.all_objects.filter(id=deleted_call.id).update(deleted=True)

    assert te.duration_seconds == 75

    with CaptureQueriesContext(connection) as captured:
        resp = auth_client.get(f"/simulate/run-tests/{fx['run_test'].id}/executions/")
    assert resp.status_code == status.HTTP_200_OK, resp.data
    rows = {str(r["id"]): r for r in resp.data["results"]}
    assert rows[str(te.id)]["duration"] == te.duration_seconds
    prefetch_calls_queries = [
        q["sql"]
        for q in captured.captured_queries
        if 'FROM "simulate_call_execution"' in q["sql"]
        and '"test_execution_id" IN (' in q["sql"]
        and "GROUP BY" not in q["sql"]
    ]
    assert prefetch_calls_queries == []
