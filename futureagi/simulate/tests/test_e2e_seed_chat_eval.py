"""The E2E environment seed's ``chat_eval`` option (``e2e/lib/harness_environment_seed.py``).

A flow reads the run page's eval table off a seeded run, because the E2E stack starts no
simulation runner to grade one. The seed writes each call's result for a live eval config in
the shape the eval writer stores, so the run analytics the page reads count a seeded run the
way they count a graded one. These tests hold the seed to that."""

import importlib.util
import uuid
from pathlib import Path
from types import SimpleNamespace

import pytest

from simulate.models import AgentDefinition
from simulate.models.eval_config import SimulateEvalConfig
from simulate.models.run_test import RunTest
from simulate.models.simulator_agent import SimulatorAgent
from simulate.models.test_execution import TestExecution
from simulate.services.run_results_v3_queries import build_run_analytics

SEED_PATH = (
    Path(__file__).resolve().parents[3] / "e2e" / "lib" / "harness_environment_seed.py"
)


def _seed_module():
    spec = importlib.util.spec_from_file_location("harness_environment_seed", SEED_PATH)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


# --- fixtures (copied, not imported, from the other simulate tests) ------------


@pytest.fixture
def agent_definition(db, organization, workspace):
    return AgentDefinition.objects.create(
        agent_name="Agent",
        agent_type=AgentDefinition.AgentTypeChoices.VOICE,
        contact_number="+1234567890",
        inbound=True,
        description="Agent under test",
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
def run_test(db, organization, workspace, agent_definition, simulator_agent):
    return RunTest.objects.create(
        name="Run",
        description="Run under test",
        agent_definition=agent_definition,
        simulator_agent=simulator_agent,
        organization=organization,
        workspace=workspace,
    )


@pytest.fixture
def environment(run_test, organization, workspace):
    # The three attributes _finished_chat_calls reads off the seeded Environment.
    return SimpleNamespace(
        run_test_id=run_test.id, organization=organization, workspace=workspace
    )


DOCUMENTS = [
    {"name": f"Case {index}", "scenario_key": f"case-{index}"} for index in range(3)
]


def _row(seeded):
    execution = TestExecution.objects.get(id=seeded["testExecutionId"])
    (row,) = [
        item
        for item in build_run_analytics(execution)["evaluations"]
        if item["id"] == seeded["evalConfigId"]
    ]
    return row


def test_each_seeded_eval_result_is_counted_as_the_run_page_reads_it(
    environment, agent_definition, run_test
):
    """One call passed, one failed, one with its input missing: the eval's row counts
    1 passed of 2 evaluated, 1 input missing, nothing errored."""
    name = f"e2e-eval-{uuid.uuid4().hex[:6]}"
    calls = [
        {"reply": "Refunded.", "outcome": "passed", "eval": "passed"},
        {"reply": "No.", "outcome": "failed", "eval": "failed"},
        {"reply": "Looking.", "outcome": "passed", "eval": "input_missing"},
    ]

    seeded = _seed_module()._finished_chat_calls(
        environment, agent_definition, DOCUMENTS, calls, {"name": name}
    )

    config = SimulateEvalConfig.objects.get(id=seeded["evalConfigId"])
    assert (config.run_test_id, config.name) == (run_test.id, name)
    row = _row(seeded)
    assert (row["passed"], row["failed"], row["measured"]) == (1, 1, 2)
    assert (row["input_missing"], row["errored"], row["missing"]) == (1, 0, 0)


def test_flipping_the_missing_call_to_failed_moves_it_into_the_evaluated_count(
    environment, agent_definition
):
    """The flow's one proof that it can fail flips the seed's input_missing call to failed;
    the row must then read 3 evaluated and no input missing, or that proof proves nothing."""
    calls = [
        {"reply": "Refunded.", "outcome": "passed", "eval": "passed"},
        {"reply": "No.", "outcome": "failed", "eval": "failed"},
        {"reply": "Looking.", "outcome": "passed", "eval": "failed"},
    ]

    seeded = _seed_module()._finished_chat_calls(
        environment, agent_definition, DOCUMENTS, calls, {"name": "e2e-eval"}
    )

    row = _row(seeded)
    assert (row["passed"], row["failed"], row["measured"], row["input_missing"]) == (
        1,
        2,
        3,
        0,
    )


def test_without_chat_eval_the_run_has_no_live_eval(
    environment, agent_definition, run_test
):
    """The existing chat_calls flows seed no eval config, so their runs stay as they were."""
    calls = [{"reply": "Refunded.", "outcome": "passed"}]

    seeded = _seed_module()._finished_chat_calls(
        environment, agent_definition, DOCUMENTS, calls
    )

    assert "evalConfigId" not in seeded
    assert not SimulateEvalConfig.objects.filter(run_test_id=run_test.id).exists()
    execution = TestExecution.objects.get(id=seeded["testExecutionId"])
    assert build_run_analytics(execution)["evaluations"] == []


@pytest.mark.parametrize(
    "calls, chat_eval",
    [
        ([{"reply": "Hi.", "outcome": "passed"}], {"name": "e2e-eval"}),
        (
            [{"reply": "Hi.", "outcome": "passed", "eval": "errored"}],
            {"name": "e2e-eval"},
        ),
        ([{"reply": "Hi.", "outcome": "passed", "eval": "passed"}], None),
        ([{"reply": "Hi.", "outcome": "passed", "eval": "passed"}], {"name": ""}),
    ],
    ids=[
        "a call with no result",
        "an unknown result",
        "a result with no eval",
        "an eval with no name",
    ],
)
def test_the_seed_refuses_an_eval_it_cannot_write(
    environment, agent_definition, calls, chat_eval
):
    with pytest.raises(ValueError):
        _seed_module()._finished_chat_calls(
            environment, agent_definition, DOCUMENTS, calls, chat_eval
        )
