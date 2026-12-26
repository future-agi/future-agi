"""The results and runs engine's second layer: run writes, submit, summary, comparison.

Each module imports on its own on top of the layer-1 leaves. The run-traces
view reads only a run whose dataset is in the caller's organization and
workspace; any other run is a 404, and a bad page size is a 400. A stored
summary result handed to the evaluation task is processed by the summary
service.
"""

import importlib
import uuid

import pytest
from rest_framework.test import APIRequestFactory, force_authenticate

from accounts.models.organization import Organization
from accounts.models.workspace import Workspace
from model_hub.models.dataset_versions import DatasetVersion
from model_hub.models.develop_dataset import Dataset
from model_hub.models.experiments import ExperimentRun

LAYER_2_MODULES = (
    "model_hub.management.commands.reconcile_pending_credit_holds",
    "model_hub.services.credit_ledger_port",
    "model_hub.services.dataset_runs",
    "model_hub.services.evaluator_comparison_identity",
    "model_hub.services.experiment_carry_over",
    "model_hub.services.experiment_recording",
    "model_hub.services.experiment_release_gate",
    "model_hub.services.experiment_run_control",
    "model_hub.services.experiment_run_ingestion",
    "model_hub.services.experiment_run_read",
    "model_hub.services.experiment_run_scope",
    "model_hub.services.experiment_run_state",
    "model_hub.services.experiment_run_writes",
    "model_hub.services.experiment_submit",
    "model_hub.services.experiment_summary",
    "model_hub.services.native_run_projection",
    "model_hub.services.persisted_run_comparison",
    "model_hub.services.results_feedback",
    "model_hub.services.stored_graph_evaluations",
    "model_hub.services.trial_stability",
    "model_hub.views.experiment_run_traces",
)


@pytest.mark.parametrize("module", LAYER_2_MODULES)
def test_layer_2_module_imports(module):
    assert importlib.import_module(module).__name__ == module


def _run_in(organization, workspace, user):
    dataset = Dataset.objects.create(
        name=f"Run traces {uuid.uuid4().hex[:6]}",
        organization=organization,
        workspace=workspace,
        user=user,
        column_order=[],
        column_config={},
    )
    version = DatasetVersion.objects.create(dataset=dataset)
    return ExperimentRun.objects.create(dataset_version=version)


def _get_traces(user, organization, workspace, run_id, query=None):
    from model_hub.views.experiment_run_traces import ExperimentRunTracesView

    request = APIRequestFactory().get(f"/runs/{run_id}/traces/", query or {})
    force_authenticate(request, user=user)
    request.organization = organization
    request.workspace = workspace
    return ExperimentRunTracesView.as_view()(request, run_id=run_id)


@pytest.mark.django_db
def test_run_traces_lists_the_callers_own_run(user, organization, workspace):
    run = _run_in(organization, workspace, user)

    response = _get_traces(user, organization, workspace, run.id)

    assert response.status_code == 200, response.data
    body = response.data.get("result", response.data)
    assert str(body["run_id"]) == str(run.id)
    assert body["traces"] == []
    assert body["not_joined"] == []
    assert body["items_with_trace"] == 0
    assert body["has_more"] is False


@pytest.mark.django_db
def test_run_traces_refuses_a_run_in_another_organization(
    user, organization, workspace
):
    other_org = Organization.objects.create(name="Other organization")
    other_ws = Workspace.objects.create(
        name="Other workspace",
        organization=other_org,
        is_default=True,
        is_active=True,
        created_by=user,
    )
    foreign_run = _run_in(other_org, other_ws, user)

    response = _get_traces(user, organization, workspace, foreign_run.id)

    assert response.status_code == 404
    assert ExperimentRun.objects.filter(id=foreign_run.id).exists()


@pytest.mark.django_db
def test_run_traces_refuses_a_run_in_another_workspace_of_the_same_organization(
    user, organization, workspace
):
    team_ws = Workspace.objects.create(
        name="Team workspace",
        organization=organization,
        is_default=False,
        is_active=True,
        created_by=user,
    )
    team_run = _run_in(organization, team_ws, user)

    response = _get_traces(user, organization, workspace, team_run.id)

    assert response.status_code == 404
    assert ExperimentRun.objects.filter(id=team_run.id).exists()


@pytest.mark.django_db
def test_run_traces_refuses_a_caller_without_organization(
    user, organization, workspace
):
    run = _run_in(organization, workspace, user)

    response = _get_traces(user, None, None, run.id)

    assert response.status_code == 404


@pytest.mark.django_db
@pytest.mark.parametrize("limit", [0, 101, "many"])
def test_run_traces_rejects_an_invalid_page_size(user, organization, workspace, limit):
    run = _run_in(organization, workspace, user)

    response = _get_traces(user, organization, workspace, run.id, {"limit": limit})

    assert response.status_code == 400


@pytest.mark.django_db
def test_get_run_reads_only_runs_in_the_given_datasets(user, organization, workspace):
    from model_hub.services.experiment_run_read import get_run

    run = _run_in(organization, workspace, user)
    other_org = Organization.objects.create(name="Elsewhere")

    own = Dataset.no_workspace_objects.filter(organization=organization)
    foreign = Dataset.no_workspace_objects.filter(organization=other_org)
    assert get_run(run_id=run.id, datasets=own) == run
    assert get_run(run_id=run.id, datasets=foreign) is None
    assert get_run(run_id=uuid.uuid4(), datasets=own) is None


def test_summary_payload_is_processed_by_the_summary_service(monkeypatch):
    from model_hub.services import experiment_summary
    from model_hub.tasks import user_evaluation

    seen = []
    monkeypatch.setattr(
        experiment_summary,
        "process_summary_result",
        lambda result_id: seen.append(result_id) or "processed",
    )
    monkeypatch.setattr(user_evaluation, "close_old_connections", lambda: None)

    task = user_evaluation.process_evaluation_single_task
    run_task = getattr(task, "_original_func", task)
    result_id = str(uuid.uuid4())

    assert run_task({"type": "summary_run", "result_id": result_id}) == "processed"
    assert seen == [result_id]
