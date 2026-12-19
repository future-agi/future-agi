"""Regression tests for formula-safe cell text in legacy simulate CSV exports."""

import csv
import io
import uuid
from decimal import Decimal

import pytest
from rest_framework import status

from accounts.tests.test_rbac_regressions import _jwt_client
from simulate.models import AgentDefinition, HostedHarnessJob, Scenarios
from simulate.models.run_test import RunTest
from simulate.models.simulator_agent import SimulatorAgent
from simulate.models.test_execution import CallExecution
from simulate.models.test_execution import TestExecution as SimulationTestExecution
from simulate.services.hosted_harness import create_hosted_job
from simulate.tests.test_hosted_harness_channels import _payload
from simulate.utils.csv_export import (
    CSV_FORMULA_PREFIXES,
    escape_csv_cell,
    prepare_csv_cell,
)
from simulate.views import run_results_v3

EXPORT_URL = "/simulate/export/{item_id}/"


def _seed_export_run(
    organization,
    workspace,
    *,
    scenario_name: str,
    eval_outputs: dict,
    tool_outputs: dict | None = None,
    overall_score: float | None = -0.5,
    customer_call_id: str | None = "@call-123",
    recording_url: str | None = None,
):
    suffix = uuid.uuid4().hex[:8]
    agent_definition = AgentDefinition.objects.create(
        agent_name=f"CSV Export Agent {suffix}",
        agent_type=AgentDefinition.AgentTypeChoices.TEXT,
        inbound=True,
        description="Agent for legacy CSV export tests.",
        organization=organization,
        workspace=workspace,
        languages=["en"],
    )
    simulator_agent = SimulatorAgent.objects.create(
        name=f"CSV Export Simulator {suffix}",
        prompt="Simulate a customer.",
        organization=organization,
        workspace=workspace,
        voice_provider="openai",
        voice_name="alloy",
        model="gpt-4o-mini",
    )
    scenario = Scenarios.objects.create(
        name=scenario_name,
        description="Scenario for legacy CSV export tests.",
        source="test",
        scenario_type=Scenarios.ScenarioTypes.DATASET,
        organization=organization,
        workspace=workspace,
        agent_definition=agent_definition,
        simulator_agent=simulator_agent,
    )
    run_test = RunTest.objects.create(
        name=f"CSV Export Run {suffix}",
        description="Run for legacy CSV export tests.",
        agent_definition=agent_definition,
        simulator_agent=simulator_agent,
        organization=organization,
        workspace=workspace,
    )
    run_test.scenarios.add(scenario)
    test_execution = SimulationTestExecution.objects.create(
        run_test=run_test,
        status=SimulationTestExecution.ExecutionStatus.COMPLETED,
        total_scenarios=1,
        total_calls=1,
        completed_calls=1,
        agent_definition=agent_definition,
        simulator_agent=simulator_agent,
    )
    call_execution = CallExecution.objects.create(
        test_execution=test_execution,
        scenario=scenario,
        phone_number="+15550001111",
        status=CallExecution.CallStatus.COMPLETED,
        simulation_call_type=CallExecution.SimulationCallType.TEXT,
        call_metadata={},
        duration_seconds=30,
        overall_score=overall_score,
        response_time_ms=1250,
        customer_call_id=customer_call_id,
        recording_url=recording_url,
        eval_outputs=eval_outputs,
        tool_outputs=tool_outputs,
    )
    return run_test, test_execution, call_execution


def _parse_csv(response) -> tuple[list[str], list[list[str]]]:
    rows = list(csv.reader(io.StringIO(response.content.decode(), newline="")))
    assert rows, "CSV response is empty"
    return rows[0], rows[1:]


@pytest.mark.django_db
@pytest.mark.parametrize("export_type", ["testexecution", "runtest"])
def test_legacy_csv_export_escapes_formula_headers_and_cells(
    user, organization, workspace, export_type
):
    run_test, test_execution, call_execution = _seed_export_run(
        organization,
        workspace,
        scenario_name="+x",
        overall_score=-0.5,
        customer_call_id="@call-123",
        eval_outputs={
            "harness-formula": {
                "source": "harness",
                "name": "=cmd",
                "output": "=1+1",
                "reason": "@SUM(A1)",
                "status": "completed",
            },
            "harness-whitespace": {
                "source": "harness",
                "name": "\tmetric",
                "output": "\r=2+2",
                "reason": "-diff",
                "status": "completed",
            },
            "harness-numeric": {
                "source": "harness",
                "name": "Numeric Score",
                "output": -0.5,
                "reason": "within range",
                "status": "completed",
            },
            "harness-plain": {
                "source": "harness",
                "name": "Plain Eval",
                "output": "Passed",
                "reason": 'clean, "quoted" text',
                "status": "completed",
            },
        },
        tool_outputs={
            "tool-formula": {
                "name": "+t",
                "value": "-1+1",
                "reason": "\t@TOOL(1)",
            },
            "tool-numeric": {
                "name": "Tool Delta",
                "value": -2,
                "reason": "ok",
            },
        },
    )
    client = _jwt_client(user, organization, workspace)
    item_id = test_execution.id if export_type == "testexecution" else run_test.id

    response = client.get(EXPORT_URL.format(item_id=item_id), {"type": export_type})

    assert response.status_code == status.HTTP_200_OK
    assert response["Content-Type"].startswith("text/csv")
    header, data_rows = _parse_csv(response)
    assert len(data_rows) == 1
    row = dict(zip(header, data_rows[0], strict=True))

    # Formula-like dynamic column names are escaped in the CSV header.
    assert "'=cmd" in header
    assert "'=cmd_reason" in header
    assert "'+t" in header
    assert "'+t_reason" in header
    assert "'\tmetric" in header
    assert "'\tmetric_reason" in header
    assert "=cmd" not in header
    assert "+t" not in header

    # Formula-prefixed string cells are prefixed with a leading apostrophe.
    assert row["ID"] == str(call_execution.id)
    assert row["Scenario"] == "'+x"
    assert row["Provider call ID"] == "'@call-123"
    assert row["'=cmd"] == "'=1+1"
    assert row["'=cmd_reason"] == "'@SUM(A1)"
    assert row["'\tmetric"] == "'\r=2+2"
    assert row["'\tmetric_reason"] == "'-diff"
    assert row["'+t"] == "'-1+1"
    assert row["'+t_reason"] == "'\t@TOOL(1)"

    # Numeric scores and benign text remain unprefixed.
    assert row["Overall Score"] == "-0.5"
    assert row["Numeric Score"] == "-0.5"
    assert row["Tool Delta"] == "-2"
    assert row["Duration"] == "30"
    assert row["Response Time"] == "1.25"
    assert row["Plain Eval"] == "Passed"
    assert row["Plain Eval_reason"] == 'clean, "quoted" text'
    assert row["Numeric Score_reason"] == "within range"
    assert row["Tool Delta_reason"] == "ok"

    # No header or non-numeric cell begins with an unescaped formula trigger.
    numeric_columns = {"Overall Score", "Numeric Score", "Tool Delta"}
    for column in header:
        assert not column.startswith(CSV_FORMULA_PREFIXES), column
    for column, value in zip(header, data_rows[0], strict=True):
        if column in numeric_columns:
            continue
        assert not value.startswith(CSV_FORMULA_PREFIXES), (column, value)


@pytest.mark.django_db
def test_legacy_csv_export_keeps_colliding_escaped_column_names_distinct(
    user, organization, workspace
):
    _, test_execution, _ = _seed_export_run(
        organization,
        workspace,
        scenario_name="Safe Scenario",
        eval_outputs={
            "raw-formula-name": {
                "source": "harness",
                "name": "=cmd",
                "output": "from-raw",
                "reason": "raw-reason",
                "status": "completed",
            },
            "already-prefixed-name": {
                "source": "harness",
                "name": "'=cmd",
                "output": "from-prefixed",
                "reason": "prefixed-reason",
                "status": "completed",
            },
        },
    )
    client = _jwt_client(user, organization, workspace)

    response = client.get(
        EXPORT_URL.format(item_id=test_execution.id), {"type": "testexecution"}
    )

    assert response.status_code == status.HTTP_200_OK
    header, data_rows = _parse_csv(response)
    assert len(data_rows) == 1
    cmd_cells = [
        value
        for column, value in zip(header, data_rows[0], strict=True)
        if column == "'=cmd"
    ]
    reason_cells = [
        value
        for column, value in zip(header, data_rows[0], strict=True)
        if column == "'=cmd_reason"
    ]
    assert sorted(cmd_cells) == ["from-prefixed", "from-raw"]
    assert sorted(reason_cells) == ["prefixed-reason", "raw-reason"]


@pytest.mark.django_db
def test_legacy_csv_export_escapes_formula_exposed_after_recording_redaction(
    user, organization, workspace
):
    recording_url = "https://recordings.example.test/call-redacted.wav"
    run_test, test_execution, _ = _seed_export_run(
        organization,
        workspace,
        scenario_name="Redacted Recording Scenario",
        overall_score=-0.5,
        recording_url=recording_url,
        eval_outputs={
            "recording-eval": {
                "source": "harness",
                "name": "Check",
                "output": -0.5,
                "reason": f"{recording_url}\t=SUM(A1)",
                "status": "completed",
            },
        },
    )
    job, _ = create_hosted_job(
        organization,
        _payload(),
        idempotency_key=f"csv-formula-redaction-{uuid.uuid4().hex}",
        workspace=workspace,
    )
    HostedHarnessJob._base_manager.filter(id=job.id).update(
        run_test_id=run_test.id, artifact_level="metadata-only"
    )
    client = _jwt_client(user, organization, workspace)

    response = client.get(
        EXPORT_URL.format(item_id=test_execution.id), {"type": "testexecution"}
    )

    assert response.status_code == status.HTTP_200_OK
    body = response.content.decode()
    assert recording_url not in body
    header, data_rows = _parse_csv(response)
    assert len(data_rows) == 1
    row = dict(zip(header, data_rows[0], strict=True))
    assert row["Audio URL"] == ""
    assert row["Overall Score"] == "-0.5"
    assert row["Check"] == "-0.5"
    assert row["Check_reason"] == "'\t=SUM(A1)"


def test_shared_csv_cell_helpers_and_v3_parity():
    assert run_results_v3._escape_csv_cell is escape_csv_cell

    for prefix in CSV_FORMULA_PREFIXES:
        assert escape_csv_cell(f"{prefix}1+1") == f"'{prefix}1+1"

    assert escape_csv_cell(None) == ""
    assert escape_csv_cell(-0.5) == -0.5
    assert escape_csv_cell(-2) == -2
    assert escape_csv_cell(Decimal("-0.5")) == Decimal("-0.5")
    assert escape_csv_cell("Passed") == "Passed"
    assert escape_csv_cell("") == ""

    assert prepare_csv_cell(None) == ""
    assert prepare_csv_cell(-0.5) == -0.5
    assert prepare_csv_cell(-2) == -2
    assert prepare_csv_cell(0) == 0
    assert prepare_csv_cell(Decimal("-0.5")) == Decimal("-0.5")
    assert prepare_csv_cell(True) == "True"
    assert prepare_csv_cell(False) == "False"
    assert prepare_csv_cell("=1+1") == "=1+1"
    assert prepare_csv_cell({"k": "v"}) == "{'k': 'v'}"

    v3_input = {
        "id": "call-1",
        "scenario": "+x",
        "scenario_details": "",
        "goal": "",
        "ideal_outcome": "",
        "conversation_branch": "",
        "sub_goal_results": [],
        "persona": "",
        "outcome": "passed",
        "execution_status": "completed",
        "provider": "phone",
        "modality": "voice",
        "duration_seconds": 10,
        "latency_ms": 100,
        "turn_count": 2,
        "tokens": 50,
        "cost_cents": 1,
        "csat": -0.5,
        "ended_reason": "completed",
        "error_message": "",
        "evaluations": [{"id": "e1", "value": "=1+1", "score": None}],
    }
    v3_csv = "".join(
        run_results_v3._csv_rows([v3_input], [{"id": "e1", "name": "=cmd"}])
    )
    v3_rows = list(csv.reader(io.StringIO(v3_csv, newline="")))
    v3_row = dict(zip(v3_rows[0], v3_rows[1], strict=True))
    assert v3_row["scenario"] == "'+x"
    assert v3_row["csat"] == "-0.5"
    assert v3_row["evaluation:=cmd"] == "'=1+1"
