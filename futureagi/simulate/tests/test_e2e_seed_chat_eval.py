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


def test_the_seeded_missing_input_row_is_the_one_the_eval_writer_stores(
    environment, agent_definition
):
    """The input-missing call's row is what record_missing_eval_input stores for the
    evaluator's own refusal of that call's empty summary (its timestamp aside), and
    the graded call's row carries the output type the writer derives for the
    same template."""
    from model_hub.utils.eval_input_validation import (
        MissingEvalInputError,
        validate_eval_inputs,
    )
    from simulate.models.test_execution import CallExecution
    from simulate.utils.processing_outcomes import record_missing_eval_input

    calls = [
        {"reply": "Refunded.", "outcome": "passed", "eval": "passed"},
        {"reply": "Looking.", "outcome": "passed", "eval": "input_missing"},
    ]
    seeded = _seed_module()._finished_chat_calls(
        environment, agent_definition, DOCUMENTS, calls, {"name": "e2e-eval"}
    )

    config = SimulateEvalConfig.objects.get(id=seeded["evalConfigId"])
    key = str(config.id)
    graded = CallExecution.objects.get(id=seeded["callIds"]["case-0"])
    missing = CallExecution.objects.get(id=seeded["callIds"]["case-1"])
    with pytest.raises(MissingEvalInputError) as refused:
        validate_eval_inputs(config.eval_template, {"summary": ""})
    written = SimpleNamespace(eval_outputs={}, save=lambda **_: None)
    expected = record_missing_eval_input(written, config, refused.value)

    stored = dict(missing.eval_outputs[key])
    assert stored.pop("timestamp")
    expected.pop("timestamp")
    assert stored == expected
    assert graded.eval_outputs[key]["output_type"] == expected["output_type"]


def test_the_seeded_eval_template_is_listed_only_for_the_seeding_org(
    environment, agent_definition, organization, workspace
):
    """A flow's eval template belongs to its worker's org: listed in that org's catalog
    as a user eval, and not in another org's."""
    from accounts.models import Organization
    from model_hub.models.choices import OwnerChoices
    from model_hub.utils.eval_list import build_eval_list_queryset
    from model_hub.utils.eval_validators import validate_eval_name

    calls = [{"reply": "Refunded.", "outcome": "passed", "eval": "passed"}]
    seeded = _seed_module()._finished_chat_calls(
        environment, agent_definition, DOCUMENTS, calls, {"name": "E2E eval w0"}
    )

    template = SimulateEvalConfig.objects.get(id=seeded["evalConfigId"]).eval_template
    assert template.owner == OwnerChoices.USER.value
    validate_eval_name(template.name)
    assert (template.organization_id, template.workspace_id) == (
        organization.id,
        workspace.id,
    )
    assert (
        build_eval_list_queryset(organization, workspace)
        .filter(id=template.id)
        .exists()
    )
    other = Organization.objects.create(name=f"Other {uuid.uuid4().hex[:6]}")
    assert not build_eval_list_queryset(other, None).filter(id=template.id).exists()


def test_seed_environment_refuses_chat_eval_without_chat_calls_before_writing(
    organization, workspace
):
    """seed_environment checks its chat options before it builds anything, so a refused
    seed leaves no half-built Environment in the worker's org."""
    from simulate.models import HostedHarnessJob

    before = HostedHarnessJob.no_workspace_objects.count()

    with pytest.raises(ValueError, match="chat_eval grades the chat_calls run"):
        _seed_module().seed_environment(
            organization,
            workspace,
            suffix=uuid.uuid4().hex[:6],
            chat_eval={"name": "e2e-eval"},
        )

    assert HostedHarnessJob.no_workspace_objects.count() == before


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


def test_harness_managed_eval_uses_real_ingestion_helper(
    run_test, organization, workspace, monkeypatch
):
    """The harness_managed_eval option delegates to _get_or_create_harness_eval_config."""
    import simulate.services.alk_simulate_ingestion as ingestion

    calls = []
    real_helper = ingestion._get_or_create_harness_eval_config

    def spy(rt, template, name):
        calls.append((rt.id, template.id, name))
        return real_helper(rt, template, name)

    monkeypatch.setattr(ingestion, "_get_or_create_harness_eval_config", spy)
    env = SimpleNamespace(
        run_test=run_test,
        run_test_id=run_test.id,
        organization=organization,
        workspace=workspace,
    )
    name = f"e2e-harness-col-{uuid.uuid4().hex[:6]}"

    config = _seed_module()._harness_managed_eval_config(env, {"name": name})

    assert len(calls) == 1
    assert calls[0] == (run_test.id, config.eval_template_id, name)
    assert config.run_test_id == run_test.id
    assert config.name == name
    assert config.harness_managed is True
    assert config.mapping == {}
    assert config.eval_template.organization_id == organization.id
    assert config.eval_template.workspace_id == workspace.id


@pytest.mark.parametrize(
    "bad_eval",
    [{}, {"name": ""}, {"name": "   "}, "not-a-dict"],
    ids=["missing-name", "empty-name", "blank-name", "not-a-dict"],
)
def test_seed_environment_refuses_invalid_harness_managed_eval_before_writing(
    organization, workspace, bad_eval
):
    from simulate.models import HostedHarnessJob

    before = HostedHarnessJob.no_workspace_objects.count()

    with pytest.raises(ValueError, match="harness_managed_eval"):
        _seed_module().seed_environment(
            organization,
            workspace,
            suffix=uuid.uuid4().hex[:6],
            harness_managed_eval=bad_eval,
        )

    assert HostedHarnessJob.no_workspace_objects.count() == before
