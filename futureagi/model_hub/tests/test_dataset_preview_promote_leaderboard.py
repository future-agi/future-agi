"""End-to-end PG16 tests: dataset preview promotion creates a real ExperimentRun ranked on leaderboards."""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from django.urls import resolve
from rest_framework.test import APIClient

from accounts.models.organization import Organization
from accounts.models.workspace import Workspace
from conftest import WorkspaceAwareAPIClient
from model_hub.models.choices import CellStatus
from model_hub.models.dataset_versions import DatasetVersion
from model_hub.models.develop_dataset import Cell, Column, Dataset, Row
from model_hub.models.evals_metric import (
    EvalTemplate,
    EvalTemplateVersion,
    UserEvalMetric,
)
from model_hub.models.experiments import ExperimentRun, ExperimentRunItem
from model_hub.services.dataset_preview_promote_job import run_preview_promotion
from tracer.models.custom_eval_config import CustomEvalConfig
from tracer.models.project import Project

pytestmark = [
    # The job scores rows in its own threads and connections.
    pytest.mark.django_db(transaction=True),
    pytest.mark.usefixtures("urlconf_loaded_without_workspace_context"),
]

LEADERBOARDS_URL = "/model-hub/leaderboards/"
QUEUE = "model_hub.tasks.dataset_preview_promote.score_promoted_run.apply_async"
EVALUATE = (
    "model_hub.services.dataset_preview_promote."
    "PreviewPromoteEvaluationRunner._process_eval_result"
)


def _promote_url(dataset_id) -> str:
    return f"/model-hub/datasets/{dataset_id}/experiment-runs/promote-preview/"


@pytest.fixture(autouse=True)
def credits():
    with patch(
        "ee.usage.services.metering.check_usage",
        return_value=SimpleNamespace(allowed=True),
    ) as check:
        yield check


def _promote_and_score(client, dataset_id, body, evaluate):
    """The request, the queued job and the progress read the page ends with."""
    with patch(QUEUE) as queue:
        queued = client.post(_promote_url(dataset_id), body, format="json")
    assert queued.status_code == 200, queued.data
    result = queued.data["result"]
    # The request scores nothing: every row is still to do.
    assert result["status"] == "queued"
    assert result["persisted_score"] is None
    assert result["progress"]["scored_rows"] == 0
    assert result["progress"]["pending_rows"] == result["progress"]["total_rows"] > 0
    assert queue.call_args.kwargs["args"] == (result["run_id"],)
    with patch(EVALUATE, evaluate):
        run_preview_promotion(result["run_id"])
    return client.get(_promote_url(dataset_id), {"run_id": result["run_id"]})


def _seed_dataset_with_rows(
    organization, workspace, user, *, name="Support QA", rows_data=None
):
    dataset = Dataset.no_workspace_objects.create(
        name=name,
        organization=organization,
        workspace=workspace,
        user=user,
    )
    prompt_col = Column.no_workspace_objects.create(
        dataset=dataset,
        name="prompt_text",
        data_type="text",
        source="OTHERS",
    )
    answer_col = Column.no_workspace_objects.create(
        dataset=dataset,
        name="model_answer",
        data_type="text",
        source="OTHERS",
    )
    samples = rows_data or [
        ("How do I reset my password?", "Use the reset password link."),
        ("Where is my invoice?", "Download it from Billing."),
    ]
    for idx, (prompt_val, answer_val) in enumerate(samples):
        row = Row.no_workspace_objects.create(dataset=dataset, order=idx)
        Cell.no_workspace_objects.create(
            dataset=dataset, column=prompt_col, row=row, value=prompt_val
        )
        Cell.no_workspace_objects.create(
            dataset=dataset, column=answer_col, row=row, value=answer_val
        )
    return dataset


def _create_eval_template(organization, workspace, *, name="answer_quality"):
    template = EvalTemplate.no_workspace_objects.create(
        name=name,
        organization=organization,
        workspace=workspace,
        owner="user",
        eval_type="llm",
        template_type="single",
        # An open-source install refuses a run on a Turing model up front.
        model="gpt-4o",
        config={"eval_type_id": "custom_llm"},
    )
    EvalTemplateVersion.objects.create(
        eval_template=template,
        version_number=1,
        is_default=True,
        organization=organization,
        workspace=workspace,
        config_snapshot={"prompt": "Score answer quality from 0 to 1"},
    )
    return template


def test_promote_preview_route_resolves_and_requires_auth():
    url = _promote_url(uuid.uuid4())
    assert resolve(url).func.view_class.__name__ == "DatasetPreviewPromoteRunView"
    resp = APIClient().post(url, data={}, format="json")
    assert resp.status_code in (401, 403)


def test_promote_preview_creates_persisted_experiment_run_ranked_in_get_leaderboard(
    auth_client, organization, workspace, user
):
    dataset = _seed_dataset_with_rows(organization, workspace, user)
    template = _create_eval_template(organization, workspace)

    # Mock only the evaluator model call inside PreviewPromoteEvaluationRunner;
    # run creation, item recording, finalization, results_catalog, and leaderboards
    # all execute against real PG16 with ZERO mocks.
    observed_inputs = []

    def fake_process_eval_result(self, row, mappings):
        keys, values = self._prepare_mapping_data(row, self._mapping)
        mapped = dict(zip(keys, values, strict=True))
        observed_inputs.append(mapped)
        score = 0.9 if "reset password" in str(mapped.get("output", "")) else 0.7
        return (
            {"output": score, "reason": "grounded"},
            CellStatus.PASS.value,
            {"score": score},
        )

    promote_resp = _promote_and_score(
        auth_client,
        dataset.id,
        {
            "name": "Support QA ranked run",
            "eval_template_id": str(template.id),
            "column_mapping": {"input": "prompt_text", "output": "model_answer"},
        },
        fake_process_eval_result,
    )

    assert promote_resp.status_code == 200, promote_resp.data
    promoted = promote_resp.data["result"]
    assert promoted["status"] == "completed", list(
        ExperimentRunItem.no_workspace_objects.filter(run_id=promoted["run_id"]).values(
            "status", "error", "score_refs"
        )
    )
    assert promoted["ordinal"] == 1
    assert promoted["label"] == "#1"
    assert promoted["dataset_id"] == str(dataset.id)
    assert promoted["persisted_score"] == pytest.approx(0.8)
    assert promoted["progress"] == {
        "status": "completed",
        "total_rows": 2,
        "scored_rows": 2,
        "failed_rows": 0,
        "pending_rows": 0,
        "percent_complete": 100.0,
        "stalled": False,
    }
    assert promoted["metric_key"]
    assert (
        promoted["app_url"]
        == f"/dashboard/develop/{dataset.id}/compare/data?runs={promoted['run_id']}"
    )
    assert len(observed_inputs) == 2

    # Confirm real ExperimentRun and ExperimentRunItems exist in PG16
    run = ExperimentRun.no_workspace_objects.get(id=promoted["run_id"])
    assert run.status == ExperimentRun.Status.COMPLETED
    items = list(ExperimentRunItem.no_workspace_objects.filter(run=run, deleted=False))
    assert len(items) == 2
    assert all(
        item.status == "completed" and len(item.score_refs) == 1 for item in items
    )

    # Confirm GET /model-hub/datasets/<id>/experiment-runs/ lists the run
    runs_resp = auth_client.get(f"/model-hub/datasets/{dataset.id}/experiment-runs/")
    assert runs_resp.status_code == 200, runs_resp.data
    listed_ids = [r["id"] for r in runs_resp.data["result"]["runs"]]
    assert promoted["run_id"] in listed_ids

    # Create a real leaderboard on this dataset and verify GET ranks the promoted run!
    board_create = auth_client.post(
        LEADERBOARDS_URL,
        {
            "name": "Support QA Leaderboard",
            "dataset_ids": [str(dataset.id)],
            "columns": [{"key": promoted["metric_key"], "label": "Answer Quality"}],
            "run_filter": "",
        },
        format="json",
    )
    assert board_create.status_code == 200, board_create.data
    board_id = board_create.data["result"]["definition"]["id"]

    board_get = auth_client.get(f"{LEADERBOARDS_URL}{board_id}/")
    assert board_get.status_code == 200, board_get.data
    board = board_get.data["result"]
    assert len(board["rows"]) == 1
    assert board["rows"][0]["rank"] == 1
    assert board["rows"][0]["run_id"] == promoted["run_id"]
    assert board["rows"][0]["label"] == "#1"
    assert board["rows"][0]["values"][promoted["metric_key"]] == pytest.approx(0.8)
    assert board["rows"][0]["n"][promoted["metric_key"]] == 2

    # Promote a second run with higher scores and verify GET leaderboard ranks #2 above #1!
    def fake_higher_eval_result(self, row, mappings):
        return (
            {"output": 0.95, "reason": "excellent"},
            CellStatus.PASS.value,
            {"score": 0.95},
        )

    second_resp = _promote_and_score(
        auth_client,
        dataset.id,
        {
            "name": "Support QA ranked run v2",
            "eval_template_id": str(template.id),
            "column_mapping": {"input": "prompt_text", "output": "model_answer"},
        },
        fake_higher_eval_result,
    )
    assert second_resp.status_code == 200, second_resp.data
    second = second_resp.data["result"]
    assert second["ordinal"] == 2
    assert second["label"] == "#2"

    board_after = auth_client.get(f"{LEADERBOARDS_URL}{board_id}/").data["result"]
    assert [(r["run_id"], r["rank"]) for r in board_after["rows"]] == [
        (second["run_id"], 1),
        (promoted["run_id"], 2),
    ]
    assert board_after["rows"][0]["values"][promoted["metric_key"]] == pytest.approx(
        0.95
    )
    assert board_after["rows"][1]["values"][promoted["metric_key"]] == pytest.approx(
        0.8
    )


def test_promote_preview_resolves_custom_eval_config_id_and_rejects_preview_score_injection(
    auth_client, organization, workspace, user
):
    dataset = _seed_dataset_with_rows(organization, workspace, user, name="Config QA")
    template = _create_eval_template(organization, workspace, name="config_quality")
    project = Project.no_workspace_objects.create(
        name="Observe Proj",
        model_type="GenerativeLLM",
        trace_type="observe",
        organization=organization,
        workspace=workspace,
    )
    cfg = CustomEvalConfig.no_workspace_objects.create(
        eval_template=template,
        project=project,
        name="Config Quality cfg",
        mapping={"input": "prompt_text", "output": "model_answer"},
    )

    # Unknown fields (such as trying to pass a fake local preview_score) must be rejected 400
    bad_resp = auth_client.post(
        _promote_url(dataset.id),
        {
            "custom_eval_config_id": str(cfg.id),
            "preview_score": 0.99,
        },
        format="json",
    )
    assert bad_resp.status_code == 400

    # Valid promotion via custom_eval_config_id alone
    def fake_score(self, row, mappings):
        return {"output": 0.65}, CellStatus.PASS.value, {"score": 0.65}

    resp = _promote_and_score(
        auth_client, dataset.id, {"custom_eval_config_id": str(cfg.id)}, fake_score
    )
    assert resp.status_code == 200, resp.data
    promoted = resp.data["result"]
    assert promoted["persisted_score"] == pytest.approx(0.65)
    assert ExperimentRun.no_workspace_objects.filter(id=promoted["run_id"]).exists()


def test_promote_preview_finds_the_config_of_a_project_without_a_workspace(
    auth_client, organization, workspace, user
):
    """Such a project belongs to the organization's default workspace only."""
    second = Workspace.no_workspace_objects.create(
        name="Second", organization=organization, is_default=False, created_by=user
    )
    own, other = (
        _seed_dataset_with_rows(organization, scope, user, name=scope.name)
        for scope in (workspace, second)
    )
    template = _create_eval_template(organization, workspace, name="older_quality")
    project = Project.no_workspace_objects.create(
        name="Older Observe Proj",
        model_type="GenerativeLLM",
        trace_type="observe",
        organization=organization,
        workspace=workspace,
    )
    cfg = CustomEvalConfig.no_workspace_objects.create(
        eval_template=template,
        project=project,
        name="Older cfg",
        mapping={"input": "prompt_text", "output": "model_answer"},
    )

    def promote(dataset, project_workspace):
        # Not by save(): the save signals would fill in the current workspace.
        Project.no_workspace_objects.filter(pk=project.pk).update(
            workspace=project_workspace
        )
        EvalTemplate.no_workspace_objects.filter(pk=template.pk).update(workspace=None)
        EvalTemplateVersion.objects.filter(eval_template=template).update(
            workspace=None
        )
        client = WorkspaceAwareAPIClient()
        client.force_authenticate(user=user)
        client.set_workspace(dataset.workspace or workspace)
        with patch(QUEUE):
            return client.post(
                _promote_url(dataset.id),
                {"custom_eval_config_id": str(cfg.id)},
                format="json",
            )

    for dataset, project_workspace, status in (
        (own, None, 200),
        (own, second, 404),
        (other, None, 404),
        (other, second, 200),
    ):
        response = promote(dataset, project_workspace)
        assert response.status_code == status, response.data

    # A dataset without a workspace is the default workspace's too.
    Dataset.no_workspace_objects.filter(pk=own.pk).update(workspace=None)
    own.refresh_from_db()
    assert own.workspace_id is None
    refused = promote(own, second)
    assert refused.status_code == 404
    assert "Evaluator config not found" in str(refused.data)


def test_promote_preview_enforces_tenant_isolation_and_empty_dataset_validation(
    auth_client, organization, workspace, user
):
    # Cross-org dataset -> 404
    other_org = Organization.objects.create(name="Other Org")
    other_ws = Workspace.objects.create(
        name="Other WS", organization=other_org, is_default=True
    )
    other_dataset = Dataset.no_workspace_objects.create(
        name="Private DS", organization=other_org, workspace=other_ws
    )
    template = _create_eval_template(organization, workspace, name="scoped_eval")

    cross_ds_resp = auth_client.post(
        _promote_url(other_dataset.id),
        {"eval_template_id": str(template.id)},
        format="json",
    )
    assert cross_ds_resp.status_code == 404

    # Cross-org template -> 404
    other_template = _create_eval_template(other_org, other_ws, name="other_eval")
    own_dataset = _seed_dataset_with_rows(organization, workspace, user, name="Own DS")
    cross_tpl_resp = auth_client.post(
        _promote_url(own_dataset.id),
        {"eval_template_id": str(other_template.id)},
        format="json",
    )
    assert cross_tpl_resp.status_code == 404

    # Empty dataset -> 400
    empty_ds = Dataset.no_workspace_objects.create(
        name="Empty DS", organization=organization, workspace=workspace, user=user
    )
    empty_resp = auth_client.post(
        _promote_url(empty_ds.id),
        {"eval_template_id": str(template.id)},
        format="json",
    )
    assert empty_resp.status_code == 400


# With a version already saved, a promote would not have to create one. An
# organization on the row does not make a built-in evaluator its own.
@pytest.mark.parametrize(
    ("has_version", "has_organization"), [(False, False), (True, False), (False, True)]
)
@pytest.mark.parametrize("sent_id", ["eval_template_id", "custom_eval_config_id"])
def test_promote_preview_refuses_a_built_in_evaluator_and_saves_nothing(
    sent_id,
    has_version,
    has_organization,
    auth_client,
    organization,
    workspace,
    user,
):
    dataset = _seed_dataset_with_rows(organization, workspace, user, name="Shared QA")
    template = EvalTemplate.no_workspace_objects.create(
        name=f"built-in-{uuid.uuid4().hex[:8]}",
        owner="system",
        eval_type="code",
        config={
            "eval_type_id": "CustomCodeEval",
            "code": "def evaluate(output, **kwargs):\n    return True\n",
            "required_keys": ["output"],
            "output": "Pass/Fail",
        },
    )
    # Saving fills in the test's own organization and workspace.
    EvalTemplate.no_workspace_objects.filter(pk=template.pk).update(
        organization=organization if has_organization else None, workspace=None
    )
    if has_version:
        EvalTemplateVersion.objects.create(
            eval_template=template,
            version_number=1,
            is_default=True,
            organization=organization,
            workspace=workspace,
            config_snapshot=template.config,
        )
    sent = str(template.id)
    if sent_id == "custom_eval_config_id":
        project = Project.no_workspace_objects.create(
            name="Built-in Proj",
            model_type="GenerativeLLM",
            trace_type="observe",
            organization=organization,
            workspace=workspace,
        )
        config = CustomEvalConfig.no_workspace_objects.create(
            eval_template=template,
            project=project,
            name="Built-in cfg",
            mapping={"output": "model_answer"},
        )
        sent = str(config.id)

    response = auth_client.post(
        _promote_url(dataset.id),
        {sent_id: sent, "column_mapping": {"output": "model_answer"}},
        format="json",
    )

    assert response.status_code == 400, response.data
    assert "Built-in evaluators cannot be promoted" in str(response.data)
    versions = EvalTemplateVersion.all_objects.filter(eval_template=template)
    assert versions.count() == int(has_version)
    assert not DatasetVersion.all_objects.filter(dataset=dataset).exists()
    assert not UserEvalMetric.all_objects.filter(dataset=dataset).exists()
    assert not ExperimentRun.all_objects.filter(
        dataset_version__dataset=dataset
    ).exists()
