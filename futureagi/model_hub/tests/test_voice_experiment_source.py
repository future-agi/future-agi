"""Voice agent experiments: a voice row starts one call and settles from its transcript.

A voice agent is saved as an HTTP source with http.protocol = "voice", so it runs
on the HTTP source workflow. The provider is never reached: every call goes
through the start_call, read_call, cancel_call and read_call_allowance seams of
model_hub.services.voice_experiment_source, which these tests replace.
"""

import json
import uuid
from unittest.mock import patch

import pytest

from model_hub.models.choices import CellStatus
from model_hub.serializers.experiments import PromptConfigEntrySerializer
from model_hub.services import http_experiment_source as http_source
from model_hub.tests import test_experiment_v2_results_tenancy as tenancy

tenants = tenancy.tenants
SEAM = "model_hub.services.voice_experiment_source"


def voice_entry(agent, scenario=None, **http):
    settings = {"protocol": "voice", "agent_definition_id": str(agent)}
    if scenario is not None:
        settings["scenario_id"] = str(scenario)
    return {
        "target_type": "http",
        "name": "Voice agent",
        "http": {**settings, **http},
        "variable_mapping": {},
    }


def make_agent(actor):
    from simulate.models.agent_definition import AgentDefinition

    return AgentDefinition.objects.create(
        agent_name="Support line",
        agent_type=AgentDefinition.AgentTypeChoices.VOICE,
        contact_number="+15550100",
        inbound=True,
        organization=actor["org"],
        workspace=actor["workspace"],
        languages=["en"],
    )


def stage_voice_execution(actor, agent):
    from django.db import transaction

    from model_hub.models.experiments import ExperimentsTable
    from model_hub.services.dataset_snapshot import create_dataset_snapshot
    from model_hub.services.experiment_submit import stage_submission
    from model_hub.tests.test_http_runner_integration import acknowledge

    dataset = actor["exp"]["dataset"]
    experiment = ExperimentsTable.no_workspace_objects.create(
        name="Voice runner",
        dataset=dataset,
        user=actor["user"],
        experiment_type="llm",
        prompt_config=[],
    )
    create_dataset_snapshot(dataset, experiment)
    source = http_source.persist_http_source(experiment, voice_entry(agent.pk))
    http_source.create_http_output_column(experiment, source)
    with (
        patch(
            f"{SEAM}.read_call_allowance",
            return_value={"allowed": True, "reason": None, "remaining": None},
        ),
        transaction.atomic(),
    ):
        submission = stage_submission(
            experiment, {}, "create", authorized_workspace=actor["workspace"]
        )
        http_source.bind_http_submission(experiment, submission["admission_id"])
    acknowledge(experiment, submission["admission_id"])
    from model_hub.models.choices import StatusType

    experiment.status = StatusType.RUNNING.value
    experiment.save(update_fields=["status"])
    plan = http_source.setup_http_source(
        str(experiment.pk), str(source.pk), submission["admission_id"]
    )
    return experiment, source, plan


def start_row(experiment, source, plan, row_id):
    from model_hub.views.experiment_runner import ExperimentRunner

    return ExperimentRunner(experiment.pk).process_http_row(
        source_id=str(source.pk), row_id=row_id, admission_id=plan["admission_id"]
    )


def settle_row(experiment, source, plan, row_id):
    from model_hub.services import voice_experiment_source as voice

    return voice.settle_voice_row(
        str(experiment.pk), str(source.pk), row_id, plan["admission_id"]
    )


def cell_of(plan, row_id):
    from model_hub.models.develop_dataset import Cell

    return Cell.no_workspace_objects.get(row_id=row_id, column_id=plan["column_id"])


# --- Contract ----------------------------------------------------------------


def test_voice_entry_is_saved_without_a_url():
    agent, scenario = uuid.uuid4(), uuid.uuid4()
    serializer = PromptConfigEntrySerializer(data=voice_entry(agent, scenario))
    assert serializer.is_valid(), serializer.errors
    http = serializer.validated_data["http"]
    assert http["protocol"] == "voice"
    assert http["agent_definition_id"] == str(agent)
    assert http["scenario_id"] == str(scenario)
    assert "url" not in http


def test_voice_scenario_is_optional():
    serializer = PromptConfigEntrySerializer(data=voice_entry(uuid.uuid4()))
    assert serializer.is_valid(), serializer.errors


def test_voice_entry_needs_an_agent_definition():
    entry = voice_entry(uuid.uuid4())
    del entry["http"]["agent_definition_id"]
    serializer = PromptConfigEntrySerializer(data=entry)
    assert not serializer.is_valid()
    assert "agent_definition_id" in json.dumps(serializer.errors)


@pytest.mark.parametrize("protocol", [None, "a2a"])
def test_url_is_still_required_for_other_protocols(protocol):
    from model_hub.tests.test_http_experiment_source import entry

    body = entry()
    del body["http"]["url"]
    if protocol:
        body["http"]["protocol"] = protocol
    serializer = PromptConfigEntrySerializer(data=body)
    assert not serializer.is_valid()
    assert "url" in json.dumps(serializer.errors)


def test_agent_ids_are_refused_on_a_plain_http_source():
    from model_hub.tests.test_http_experiment_source import entry

    body = entry()
    body["http"]["agent_definition_id"] = str(uuid.uuid4())
    serializer = PromptConfigEntrySerializer(data=body)
    assert not serializer.is_valid()
    assert "agent_definition_id" in json.dumps(serializer.errors)


# --- Create route: workspace scoping and the call allowance -------------------


def create_body(actor, entry):
    from model_hub.models.choices import OwnerChoices
    from model_hub.models.evals_metric import EvalTemplate

    evaluator = EvalTemplate.no_workspace_objects.create(
        name="voice-output-check",
        organization=actor["org"],
        workspace=actor["workspace"],
        owner=OwnerChoices.USER.value,
        criteria="Evaluate {{output}}",
        config={"output": "score", "eval_type_id": "Equals"},
    )
    return {
        "name": "Voice run",
        "dataset_id": str(actor["exp"]["dataset"].pk),
        "prompt_config": [entry],
        "user_eval_metrics": [
            {
                "template_id": str(evaluator.pk),
                "name": "voice-output-check",
                "config": {"mapping": {"output": "output"}},
            }
        ],
    }


@pytest.mark.django_db
def test_another_workspaces_agent_definition_answers_404(tenants):
    foreign = make_agent(tenants["b"])
    actor = tenants["a"]
    with (
        patch("tfc.temporal.experiments.start_experiment_v2_workflow") as start,
        patch(f"{SEAM}.start_call") as call,
    ):
        response = actor["client"].post(
            "/model-hub/experiments/v2/",
            create_body(actor, voice_entry(foreign.pk)),
            format="json",
        )
    assert response.status_code == 404, response.content
    start.assert_not_called()
    call.assert_not_called()


@pytest.mark.django_db
def test_another_workspaces_scenario_answers_404(tenants):
    from simulate.models.scenarios import Scenarios

    actor = tenants["a"]
    own = make_agent(actor)
    foreign = Scenarios.objects.create(
        name="Other",
        source="x",
        organization=tenants["b"]["org"],
        workspace=tenants["b"]["workspace"],
    )
    with patch("tfc.temporal.experiments.start_experiment_v2_workflow"):
        response = actor["client"].post(
            "/model-hub/experiments/v2/",
            create_body(actor, voice_entry(own.pk, foreign.pk)),
            format="json",
        )
    assert response.status_code == 404, response.content


@pytest.mark.django_db
def test_too_little_call_allowance_answers_400_and_starts_no_calls(tenants):
    from model_hub.models.experiments import ExperimentsTable

    actor = tenants["a"]
    agent = make_agent(actor)
    rows = actor["exp"]["dataset"].row_set.filter(deleted=False).count()
    assert rows >= 1
    short = {"allowed": False, "reason": "Voice call limit reached", "remaining": 0}
    with (
        patch(f"{SEAM}.read_call_allowance", return_value=short) as allowance,
        patch(f"{SEAM}.start_call") as call,
        patch("tfc.temporal.experiments.start_experiment_v2_workflow") as start,
    ):
        response = actor["client"].post(
            "/model-hub/experiments/v2/",
            create_body(actor, voice_entry(agent.pk)),
            format="json",
        )
    assert response.status_code == 400, response.content
    # It names the shortfall: how many calls the run needs and what is left.
    text = response.content.decode()
    assert f"{rows} call" in text
    assert "0" in text
    allowance.assert_called_once()
    assert allowance.call_args.args[1] == rows
    call.assert_not_called()
    start.assert_not_called()
    assert not ExperimentsTable.no_workspace_objects.filter(name="Voice run").exists()


@pytest.mark.django_db
def test_enough_call_allowance_creates_the_run_without_placing_a_call(tenants):
    actor = tenants["a"]
    agent = make_agent(actor)
    enough = {"allowed": True, "reason": None, "remaining": 10_000}
    with (
        patch(f"{SEAM}.read_call_allowance", return_value=enough),
        patch(f"{SEAM}.start_call") as call,
        patch(
            "tfc.temporal.experiments.start_experiment_v2_workflow", return_value="ok"
        ) as start,
    ):
        response = actor["client"].post(
            "/model-hub/experiments/v2/",
            create_body(actor, voice_entry(agent.pk)),
            format="json",
        )
    assert response.status_code == 200, response.content
    start.assert_called_once()
    call.assert_not_called()


# --- One call per row, settled from the transcript ----------------------------


@pytest.mark.django_db
def test_each_row_starts_one_call_and_settles_from_its_transcript(tenants):
    actor = tenants["a"]
    agent = make_agent(actor)
    experiment, source, plan = stage_voice_execution(actor, agent)
    assert plan["row_ids"]
    started = []

    def fake_start(**kwargs):
        started.append(kwargs)
        return str(uuid.uuid4())

    calls = {}

    def fake_read(call_id):
        return calls[call_id]

    with (
        patch(f"{SEAM}.start_call", side_effect=fake_start),
        patch(f"{SEAM}.read_call", side_effect=fake_read),
    ):
        ids = {}
        for row_id in plan["row_ids"]:
            result = start_row(experiment, source, plan, row_id)
            # Starting returns at once; the row stays running.
            assert result["status"] == "RUNNING", result
            assert cell_of(plan, row_id).status == CellStatus.RUNNING.value
            ids[row_id] = result["call_execution_id"]
        assert len(started) == len(plan["row_ids"])
        assert {str(item["agent_definition_id"]) for item in started} == {str(agent.pk)}

        # Still ongoing: settling changes nothing and places no second call.
        for row_id, call_id in ids.items():
            calls[call_id] = {"status": "ongoing", "transcript": [], "error": None}
            assert settle_row(experiment, source, plan, row_id)["status"] == "RUNNING"
            assert cell_of(plan, row_id).status == CellStatus.RUNNING.value
        assert len(started) == len(plan["row_ids"])

        for row_id, call_id in ids.items():
            calls[call_id] = {
                "status": "completed",
                "transcript": [
                    {"speaker_role": "simulator", "content": "I want a refund"},
                    {"speaker_role": "agent", "content": "Sure, one moment"},
                ],
                "error": None,
            }
            assert settle_row(experiment, source, plan, row_id)["status"] == "COMPLETED"
            cell = cell_of(plan, row_id)
            assert cell.status == CellStatus.PASS.value
            assert cell.value == "simulator: I want a refund\nagent: Sure, one moment"
            assert json.loads(cell.value_infos)["call_execution_id"] == call_id
    assert len(started) == len(plan["row_ids"])


@pytest.mark.django_db
def test_a_failed_call_is_a_row_error_with_the_reason(tenants):
    actor = tenants["a"]
    experiment, source, plan = stage_voice_execution(actor, make_agent(actor))
    row_id = plan["row_ids"][0]
    with (
        patch(f"{SEAM}.start_call", return_value=str(uuid.uuid4())),
        patch(
            f"{SEAM}.read_call",
            return_value={"status": "failed", "transcript": [], "error": "no answer"},
        ),
    ):
        start_row(experiment, source, plan, row_id)
        assert settle_row(experiment, source, plan, row_id)["status"] == "FAILED"
    cell = cell_of(plan, row_id)
    assert cell.status == CellStatus.ERROR.value
    assert "no answer" in cell.value


@pytest.mark.django_db
def test_a_call_that_cannot_start_is_a_row_error(tenants):
    actor = tenants["a"]
    experiment, source, plan = stage_voice_execution(actor, make_agent(actor))
    row_id = plan["row_ids"][0]
    with patch(f"{SEAM}.start_call", side_effect=RuntimeError("provider down")):
        result = start_row(experiment, source, plan, row_id)
    assert result["status"] == "FAILED"
    cell = cell_of(plan, row_id)
    assert cell.status == CellStatus.ERROR.value
    assert "provider down" not in cell.value


@pytest.mark.django_db
def test_a_row_past_its_deadline_fails_and_cancels_the_call(tenants, settings):
    actor = tenants["a"]
    experiment, source, plan = stage_voice_execution(actor, make_agent(actor))
    row_id = plan["row_ids"][0]
    call_id = str(uuid.uuid4())
    settings.EXPERIMENT_VOICE_ROW_DEADLINE_SECONDS = 0
    with (
        patch(f"{SEAM}.start_call", return_value=call_id),
        patch(
            f"{SEAM}.read_call",
            return_value={"status": "ongoing", "transcript": [], "error": None},
        ),
        patch(f"{SEAM}.cancel_call") as cancel,
    ):
        start_row(experiment, source, plan, row_id)
        assert settle_row(experiment, source, plan, row_id)["status"] == "FAILED"
    cancel.assert_called_once_with(call_id)
    cell = cell_of(plan, row_id)
    assert cell.status == CellStatus.ERROR.value
    assert "did not finish" in cell.value


@pytest.mark.django_db
def test_a_row_inside_its_deadline_keeps_waiting(tenants, settings):
    actor = tenants["a"]
    experiment, source, plan = stage_voice_execution(actor, make_agent(actor))
    row_id = plan["row_ids"][0]
    settings.EXPERIMENT_VOICE_ROW_DEADLINE_SECONDS = 900
    with (
        patch(f"{SEAM}.start_call", return_value=str(uuid.uuid4())),
        patch(
            f"{SEAM}.read_call",
            return_value={"status": "ongoing", "transcript": [], "error": None},
        ),
        patch(f"{SEAM}.cancel_call") as cancel,
    ):
        start_row(experiment, source, plan, row_id)
        assert settle_row(experiment, source, plan, row_id)["status"] == "RUNNING"
    cancel.assert_not_called()


def test_the_default_row_deadline_is_fifteen_minutes(settings):
    from model_hub.services import voice_experiment_source as voice

    if hasattr(settings, "EXPERIMENT_VOICE_ROW_DEADLINE_SECONDS"):
        del settings.EXPERIMENT_VOICE_ROW_DEADLINE_SECONDS
    assert voice.row_deadline_seconds() == 15 * 60


# --- The workflow waits with a timer, not a long activity ----------------------


def test_the_workflow_polls_a_voice_row_on_a_timer():
    import inspect

    from tfc.temporal.experiments import workflows

    source = inspect.getsource(workflows.ProcessHttpSourceWorkflow)
    assert "settle_voice_row_activity" in source
    assert "workflow.sleep" in source


def test_the_settle_activity_is_registered_with_the_worker():
    import tfc.temporal.experiments as experiments
    from tfc.temporal.experiments import activities

    assert activities.settle_voice_row_activity in experiments.get_activities()


# --- The capabilities report offers it ------------------------------------------


def test_the_capabilities_report_offers_voice():
    from types import SimpleNamespace

    from model_hub.services.experiment_source_capabilities import (
        get_experiment_run_sources,
    )

    organization = SimpleNamespace(id=uuid.uuid4())
    scope = SimpleNamespace(
        organization=organization,
        workspace=SimpleNamespace(
            id=uuid.uuid4(), organization_id=organization.id, is_active=True
        ),
    )
    report = get_experiment_run_sources(scope)
    assert report["sources"]["voice"] == {"available": True, "reason": None}


def test_voice_is_unavailable_when_the_settle_activity_is_not_registered(monkeypatch):
    from types import SimpleNamespace

    from model_hub.services.experiment_source_capabilities import (
        get_experiment_run_sources,
    )
    from tfc.temporal import experiments as worker

    real = worker.get_activities
    monkeypatch.setattr(
        worker,
        "get_activities",
        lambda: [a for a in real() if a.__name__ != "settle_voice_row_activity"],
    )
    organization = SimpleNamespace(id=uuid.uuid4())
    scope = SimpleNamespace(
        organization=organization,
        workspace=SimpleNamespace(
            id=uuid.uuid4(), organization_id=organization.id, is_active=True
        ),
    )
    report = get_experiment_run_sources(scope)
    assert report["sources"]["voice"]["available"] is False
    assert report["sources"]["http"]["available"] is True
