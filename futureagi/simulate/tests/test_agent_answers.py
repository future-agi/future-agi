"""The simulation reads an agent makes stay small; the web app's answers do not change."""

from __future__ import annotations

import json
from datetime import timedelta

import pytest
from django.utils import timezone

from mcp_server.api_executor import MCPRequestContext, executor
from mcp_server.generated_registry import registry
from simulate.models import (
    HostedHarnessAttempt,
    HostedHarnessConversation,
    HostedHarnessConversationMessage,
    HostedHarnessEvent,
    HostedHarnessScenario,
    HostedHarnessStageOutput,
    TestExecution,
)
from simulate.models.test_execution import CallExecutionSnapshot
from simulate.services.agent_answers import (
    BUILD_EVENTS,
    BUILD_MESSAGES,
    compact_build,
    compact_environment,
    compact_environment_row,
)
from simulate.tests.test_agent_overview_api import (
    _agent,
    _environment,
    _execution,
    _job,
    _receipts,
    _register,
)
from simulate.tests.test_simulation_read_surfaces import (  # noqa: F401 - a fixture
    simulation_tree,
)

pytestmark = pytest.mark.django_db

ENVIRONMENTS = "/simulate/api/harness-environments/"
BUILDS = "/simulate/api/harness-jobs/"
SCENARIOS = 60
LONG = "The caller wants a refund for a late order. " * 20
SOURCE = {
    "path": "tools.py",
    "line_start": 1,
    "line_end": 2,
    "code": "def refund_order():\n    ...",
}


def _ask(user, workspace, name, **arguments):
    return executor.execute_sync(
        registry.get(name),
        arguments,
        MCPRequestContext(user, user.organization, workspace),
    )


def _size(value):
    return len(json.dumps(value, default=str).encode())


@pytest.fixture
def built(organization, workspace):
    """A finished build with a normal suite: 60 scenarios with their texts, the world's
    documents, 40 events and a builder chat."""
    environment = _environment(_agent(organization, workspace, "Support"), 1)
    keys = [f"refund-{number}" for number in range(SCENARIOS)]
    _register(environment, *keys, minutes=2)
    HostedHarnessScenario.objects.filter(job=environment).update(instruction=LONG)
    environment.scenario_count = SCENARIOS
    environment.save(update_fields=["scenario_count"])
    for kind, data in (
        (
            "contract",
            {
                "agent": "support",
                "one_liner": "Answers refund questions.",
                "tools": [{"name": "refund_order", "description": "Refunds an order."}],
                "hard_constraints": ["Never refund after 30 days."],
                "tool_entrypoints": [
                    {"tool": "refund_order", "mode": "import", "source": SOURCE}
                ],
            },
        ),
        (
            "scenarios",
            [
                {
                    "scenario_key": key,
                    "name": key,
                    "instruction": LONG,
                    "situation": LONG,
                    "outcome": "The refund is refused.",
                    "persona": {"name": "Omar"},
                }
                for key in keys
            ],
        ),
        ("environment", {"managed": True}),
    ):
        HostedHarnessStageOutput.objects.create(
            job=environment, title=kind, kind=kind, data=data
        )
    attempt = HostedHarnessAttempt.objects.create(
        job=environment,
        attempt_number=1,
        token_hash="t" * 64,
        fence_hash="f" * 64,
        expires_at=timezone.now() + timedelta(hours=1),
    )
    for sequence in range(1, 41):
        HostedHarnessEvent.objects.create(
            attempt=attempt,
            event_id=f"event-{sequence}",
            sequence=sequence,
            stage="building",
            event_type="log",
            payload={"message": f"step {sequence}"},
            emitted_at=timezone.now(),
            accepted=True,
        )
    conversation = HostedHarnessConversation.objects.create(
        job=environment,
        organization=organization,
        workspace=workspace,
        next_message_sequence=21,
    )
    for sequence in range(1, 21):
        HostedHarnessConversationMessage.objects.create(
            conversation=conversation,
            sequence=sequence,
            role=HostedHarnessConversationMessage.Role.ASSISTANT,
            content=f"message {sequence}",
        )
    return environment


def test_a_build_poll_is_small_and_still_says_where_the_build_is(
    auth_client, user, workspace, built
):
    web = auth_client.get(f"{BUILDS}{built.id}/").json()
    answer = _ask(user, workspace, "get_environment_build", id=str(built.id))

    assert _size(web) > 64 * 1024
    assert "_mcp" not in answer, "nothing had to be cut"
    assert _size(answer) < 12 * 1024
    assert answer["status"] == web["status"]
    assert answer["job"]["job_id"] == str(built.id)
    assert answer["job"]["run_test_id"] == str(built.run_test_id)
    assert [event["sequence"] for event in answer["events"]] == list(range(31, 41))
    assert [one["content"] for one in answer["conversation"]["messages"]] == [
        "message 18",
        "message 19",
        "message 20",
    ]
    assert answer["conversation"]["blocking_input"] is None
    assert not {"scenarios", "stage_outputs", "receipts"} & set(answer)
    # The web app draws the build page from the whole read.
    assert len(web["scenarios"]) == SCENARIOS
    assert len(web["stage_outputs"]) == 3
    assert len(web["events"]) == 40
    assert len(web["conversation"]["messages"]) == 20


def test_an_environment_opens_without_the_scenarios_another_tool_pages(
    auth_client, user, workspace, built
):
    web = auth_client.get(f"{ENVIRONMENTS}{built.id}/").json()
    answer = _ask(user, workspace, "get_harness_environment", id=str(built.id))

    assert _size(web) > 64 * 1024
    assert "_mcp" not in answer, "nothing had to be cut"
    assert _size(answer) < 16 * 1024
    assert answer["overview"]["scenario_count"] == SCENARIOS
    assert answer["overview"]["run"]["run_test_id"] == str(built.run_test_id)
    assert answer["contract"]["tools"] == web["contract"]["tools"]
    assert answer["contract"]["hard_constraints"] == ["Never refund after 30 days."]
    assert answer["contract"]["tool_entrypoints"][0]["source"] == {
        "path": "tools.py",
        "line_start": 1,
        "line_end": 2,
    }
    assert "scenarios" not in answer
    assert "personas" not in answer["world"]
    assert "results" not in answer["evaluations"]
    assert len(web["scenarios"]) == SCENARIOS
    assert len(web["world"]["personas"]) >= 1
    assert web["contract"]["tool_entrypoints"][0]["source"] == SOURCE
    assert web["evaluations"]["results"] == []


def test_the_newer_contract_format_stays_readable_for_an_agent(
    rf, user, workspace, built
):
    """``contract_version`` is no input of the tool, but a caller may still send it."""
    from rest_framework.test import force_authenticate

    from simulate.views.harness_environment import HarnessEnvironmentViewSet

    request = rf.get("/", {"contract_version": 2})
    request.mcp_response = True
    request.organization, request.workspace = user.organization, workspace
    force_authenticate(request, user=user)
    response = HarnessEnvironmentViewSet.as_view({"get": "retrieve"})(
        request, pk=str(built.id)
    )

    assert response.status_code == 200
    assert response.data["overview"]["scenario_count"] == SCENARIOS
    assert "scenarios" not in response.data


def test_a_listed_environment_leads_to_its_runs(
    auth_client, organization, user, workspace
):
    environment = _environment(_agent(organization, workspace, "Support"), 1)
    run = _execution(environment.run_test, 10, completed_at=timezone.now())
    job = _job(environment.run_test, minutes=10, environment=environment, execution=run)
    _receipts(job, "passed", "failed")

    row = _ask(user, workspace, "list_harness_environments")["results"][0]
    runs = _ask(
        user,
        workspace,
        "list_environment_runs",
        run_test_id=row["last_run"]["run_test_id"],
    )

    assert row["id"] == str(environment.id)
    assert row["last_run"]["test_execution_id"] == str(run.id)
    assert row["last_run"]["pass_rate"] == 50
    assert [one["id"] for one in runs["results"]] == [str(run.id)]
    # The same run is not given twice; the web app keeps both.
    assert "last_completed_run" not in row
    web = auth_client.get(ENVIRONMENTS).json()["results"][0]
    assert web["last_completed_run"] == web["last_run"]

    # A newer run that is still going is another run, so both stay.
    live = _execution(
        environment.run_test, 20, status=TestExecution.ExecutionStatus.RUNNING
    )
    _job(environment.run_test, minutes=20, environment=environment, execution=live)
    row = _ask(user, workspace, "list_harness_environments")["results"][0]
    assert row["last_run"]["test_execution_id"] == str(live.id)
    assert row["last_completed_run"]["test_execution_id"] == str(run.id)


def test_a_call_leaves_out_its_earlier_attempts_and_the_scenario_graph(
    auth_client,
    user,
    workspace,
    simulation_tree,  # noqa: F811
):
    call = simulation_tree["call_execution"]
    snapshot = CallExecutionSnapshot.objects.create(
        call_execution=call,
        rerun_type=CallExecutionSnapshot.RerunType.CALL_AND_EVAL,
        status="failed",
        provider_call_data={"vapi": {"raw": "x" * 70_000}},
    )

    web = auth_client.get(f"/simulate/v3/call-executions/{call.id}/").json()
    answer = _ask(user, workspace, "get_call_execution", call_execution_id=str(call.id))

    assert "_mcp" not in answer, "nothing had to be cut"
    assert not {"rerun_snapshots", "scenario_graph"} & set(answer)
    assert answer["outcome"] == web["outcome"]
    assert answer["evaluations"] == web["evaluations"]
    # What get_call_workers takes for an earlier attempt is still there.
    assert [one["attempt"] for one in answer["earlier_attempts"]] == [str(snapshot.id)]
    assert len(web["rerun_snapshots"]) == 1
    assert "scenario_graph" in web


def test_a_build_keeps_what_the_design_review_tools_take():
    sources = [{"key": "file:policy.pdf", "name": "policy.pdf"}]
    read = {
        "job": {
            "job_id": "job",
            "metadata": {
                "name": "Refunds",
                "agent_definition_id": "agent",
                "review_sources": sources,
                "source_review": {"id": "review", "revision": 2},
                "default_pairs": {"a:b": {"at": "2026-12-31"}},
            },
        },
        "status": {"state": "parked", "input_request": {"question": "Which key?"}},
        "events": [{"sequence": number} for number in range(BUILD_EVENTS + 5)],
        "conversation": {
            "state": "waiting",
            "blocking_input": {"question": "Which key?"},
            "messages": [{"sequence": number} for number in range(BUILD_MESSAGES + 1)],
            "events": [{"sequence": 1}],
        },
    }

    answer = compact_build(read)

    assert answer["job"]["metadata"] == {
        "name": "Refunds",
        "agent_definition_id": "agent",
        "review_sources": sources,
        "source_review": {"id": "review", "revision": 2},
    }
    assert answer["status"] == read["status"]
    assert len(answer["events"]) == BUILD_EVENTS
    assert answer["conversation"]["blocking_input"] == {"question": "Which key?"}
    assert len(answer["conversation"]["messages"]) == BUILD_MESSAGES
    assert "events" not in answer["conversation"]
    assert "default_pairs" in read["job"]["metadata"], "the read itself is not changed"
    assert compact_build({"job": None, "conversation": None})["events"] == []


def test_an_environment_still_being_built_keeps_its_empty_sections():
    detail = {
        "id": "environment",
        "contract": None,
        "world": None,
        "scenarios": None,
        "evaluations": {"selected": [], "suggested": [], "results": []},
    }

    assert compact_environment(detail) == {
        "id": "environment",
        "contract": None,
        "world": None,
        "evaluations": {"selected": [], "suggested": []},
    }


def test_a_list_kept_twice_is_given_once_with_its_details():
    detail = {
        "contract": {
            "hard_constraints": ["No refund after 30 days."],
            "hard_constraint_details": [{"id": "rule-1", "text": "No refund."}],
            "real_use_cases": ["Refund a late order."],
            "real_use_case_details": None,
        },
        "world": {
            "tables": [{"name": "orders", "rows": 3}],
            "stores": [{"tables": [{"name": "orders"}]}],
            "total_rows": 3,
        },
    }

    answer = compact_environment(detail)

    assert set(answer["contract"]) == {
        "hard_constraint_details",
        "real_use_cases",
        "real_use_case_details",
    }
    assert answer["world"] == {
        "tables": [{"name": "orders", "rows": 3}],
        "total_rows": 3,
    }


def test_an_environment_never_run_keeps_its_row():
    row = {"id": "environment", "last_run": None, "last_completed_run": None}

    assert compact_environment_row(row) == row
