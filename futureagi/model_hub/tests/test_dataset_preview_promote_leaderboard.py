"""End-to-end PG16 tests: dataset preview promotion creates a real ExperimentRun ranked on leaderboards."""

from __future__ import annotations

import uuid
from unittest.mock import patch

import pytest
from django.urls import resolve
from rest_framework.test import APIClient

from accounts.models.organization import Organization
from accounts.models.workspace import Workspace
from model_hub.models.choices import CellStatus
from model_hub.models.develop_dataset import Cell, Column, Dataset, Row
from model_hub.models.evals_metric import EvalTemplate, EvalTemplateVersion
from model_hub.models.experiments import ExperimentRun, ExperimentRunItem
from tracer.models.custom_eval_config import CustomEvalConfig
from tracer.models.project import Project

pytestmark = [
    pytest.mark.django_db,
    pytest.mark.usefixtures("urlconf_loaded_without_workspace_context"),
]

LEADERBOARDS_URL = "/model-hub/leaderboards/"


def _promote_url(dataset_id) -> str:
    return f"/model-hub/datasets/{dataset_id}/experiment-runs/promote-preview/"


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

    with patch(
        "model_hub.services.dataset_preview_promote.PreviewPromoteEvaluationRunner._process_eval_result",
        fake_process_eval_result,
    ):
        promote_resp = auth_client.post(
            _promote_url(dataset.id),
            {
                "name": "Support QA ranked run",
                "eval_template_id": str(template.id),
                "column_mapping": {
                    "input": "prompt_text",
                    "output": "model_answer",
                },
            },
            format="json",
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

    with patch(
        "model_hub.services.dataset_preview_promote.PreviewPromoteEvaluationRunner._process_eval_result",
        fake_higher_eval_result,
    ):
        second_resp = auth_client.post(
            _promote_url(dataset.id),
            {
                "name": "Support QA ranked run v2",
                "eval_template_id": str(template.id),
                "column_mapping": {"input": "prompt_text", "output": "model_answer"},
            },
            format="json",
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

    with patch(
        "model_hub.services.dataset_preview_promote.PreviewPromoteEvaluationRunner._process_eval_result",
        fake_score,
    ):
        resp = auth_client.post(
            _promote_url(dataset.id),
            {"custom_eval_config_id": str(cfg.id)},
            format="json",
        )
    assert resp.status_code == 200, resp.data
    promoted = resp.data["result"]
    assert promoted["persisted_score"] == pytest.approx(0.65)
    assert ExperimentRun.no_workspace_objects.filter(id=promoted["run_id"]).exists()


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
