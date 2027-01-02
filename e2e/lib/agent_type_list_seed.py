"""Seed the Scenarios and Run Simulation lists in one workspace."""

import json
import os
import sys

import django
from django.db import transaction


def seed_finished_runs(run, scenario, prefix):
    from simulate.models import AgentOptimiser, AgentOptimiserRun
    from simulate.models.test_execution import CallExecution, TestExecution

    executions = {}
    analysis = None
    # Voice calls connect when their duration is positive, regardless of completion.
    # Each execution has 14 completed calls and one connected call that failed.
    for key, last_completed_duration in (
        ("belowMinimum", 0),
        ("atMinimum", 30),
        ("analysed", 30),
    ):
        execution = TestExecution.objects.create(
            run_test=run,
            agent_definition=run.agent_definition,
            status=TestExecution.ExecutionStatus.COMPLETED,
            total_scenarios=1,
            scenario_ids=[str(scenario.id)],
            total_calls=15,
            completed_calls=14,
            failed_calls=1,
        )
        calls = [(CallExecution.CallStatus.COMPLETED, 30)] * 13
        calls.extend(
            (
                (CallExecution.CallStatus.COMPLETED, last_completed_duration),
                (CallExecution.CallStatus.FAILED, 30),
            )
        )
        CallExecution.objects.bulk_create(
            [
                CallExecution(
                    test_execution=execution,
                    scenario=scenario,
                    simulation_call_type=CallExecution.SimulationCallType.VOICE,
                    status=status,
                    duration_seconds=duration,
                )
                for status, duration in calls
            ]
        )
        if key == "analysed":
            summary = f"Run {prefix} failed call needs clearer handoff."
            heading = f"Clarify handoff for {prefix}"
            recommendation = (
                f"Update the greeting prompt in {prefix} to confirm handoff "
                "before ending the call."
            )
            optimiser = AgentOptimiser.objects.create(name=f"{prefix}-optimiser")
            execution.agent_optimiser = optimiser
            execution.save(update_fields=["agent_optimiser"])
            AgentOptimiserRun.objects.create(
                agent_optimiser=optimiser,
                status=AgentOptimiserRun.OptimiserStatus.COMPLETED,
                input_data={"test_execution_id": str(execution.id)},
                result={
                    "insights": summary,
                    "agent_level": {
                        "actionable_recommendations": [
                            {
                                "heading": heading,
                                "recommendation": recommendation,
                                "priority": "high",
                                "breaking_points": [],
                                "call_execution_ids": [],
                            }
                        ]
                    },
                    "domain_level": {"actionable_recommendations": []},
                    "system_level": {
                        "human_comparison_summary": "",
                        "actionable_recommendations": [],
                    },
                },
            )
            analysis = {
                "summary": summary,
                "heading": heading,
                "recommendation": recommendation,
            }
        executions[key] = str(execution.id)
    return executions, analysis


def seed():
    from accounts.models.workspace import Workspace
    from model_hub.models.choices import StatusType
    from simulate.models import AgentDefinition, RunTest, Scenarios

    workspace = Workspace.objects.get(
        id=os.environ["SEED_WORKSPACE_ID"], organization_id=os.environ["SEED_ORG_ID"]
    )
    scope = {"organization_id": workspace.organization_id, "workspace": workspace}
    prefix = os.environ["SEED_NAME"]
    rows = {"scenario": {}, "run": {}}
    with transaction.atomic():
        for label, agent_type in (
            ("voice", AgentDefinition.AgentTypeChoices.VOICE),
            ("chat", AgentDefinition.AgentTypeChoices.TEXT),
        ):
            agent = AgentDefinition.objects.create(
                agent_name=f"{prefix}-agent-{label}",
                agent_type=agent_type,
                inbound=True,
                languages=["en"],
                **scope,
            )
            scenario = Scenarios.objects.create(
                name=f"{prefix}-scenario-{label}",
                source="test",
                scenario_type=Scenarios.ScenarioTypes.DATASET,
                agent_definition=agent,
                status=StatusType.COMPLETED.value,
                **scope,
            )
            run = RunTest.objects.create(
                name=f"{prefix}-run-{label}", agent_definition=agent, **scope
            )
            run.scenarios.add(scenario)
            rows["scenario"][label] = {"id": str(scenario.id), "name": scenario.name}
            rows["run"][label] = {"id": str(run.id), "name": run.name}
            if agent_type == AgentDefinition.AgentTypeChoices.VOICE:
                rows["executions"], rows["analysis"] = seed_finished_runs(
                    run, scenario, prefix
                )
    return rows


if __name__ == "__main__":
    os.environ.setdefault("DJANGO_SETTINGS_MODULE", "tfc.settings.settings")
    django.setup()
    sys.stdout.write(json.dumps(seed()) + "\n")
