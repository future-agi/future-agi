"""Regression tests for native dataset run contracts (OME-1834) and OpenAPI parity (OME-1667)."""

from __future__ import annotations

import json
import re
import uuid
from pathlib import Path
from unittest.mock import patch

import pytest
from rest_framework import status

from model_hub.models.annotation_queues import AnnotationQueue, QueueItem
from model_hub.models.choices import (
    AnnotationTypeChoices,
    CellStatus,
    DatasetSourceChoices,
    DataTypeChoices,
    OwnerChoices,
    QueueItemSourceType,
    SourceChoices,
    StatusType,
)
from model_hub.models.develop_annotations import AnnotationsLabels
from model_hub.models.develop_dataset import Cell, Column, Dataset, Row
from model_hub.models.evals_metric import EvalTemplate, UserEvalMetric
from model_hub.models.experiments import ExperimentsTable
from model_hub.models.run_prompt import PromptTemplate, PromptVersion, RunPrompter
from model_hub.models.score import Score
from model_hub.serializers.prompt_template import PromptExecutionSerializer
from tfc.temporal.agent_playground.activities import _call_sinks_safe
from tracer.models.custom_eval_config import CustomEvalConfig
from tracer.models.project import Project

REPO_ROOT = Path(__file__).resolve().parents[3]
SWAGGER_PATH = REPO_ROOT / "api_contracts" / "openapi" / "swagger.json"


@pytest.mark.django_db
class TestExperimentStartContracts:
    def test_v2_create_returns_structured_run_object(
        self, auth_client, organization, workspace, user
    ):
        dataset = Dataset.objects.create(
            name=f"v2-start-{uuid.uuid4().hex[:8]}",
            organization=organization,
            workspace=workspace,
            source=DatasetSourceChoices.BUILD.value,
        )
        col = Column.objects.create(
            name="input",
            data_type=DataTypeChoices.TEXT.value,
            dataset=dataset,
            source=SourceChoices.OTHERS.value,
        )
        row = Row.objects.create(dataset=dataset, order=1)
        Cell.objects.create(
            row=row, column=col, value="hello", status=CellStatus.PASS.value
        )
        template = EvalTemplate.objects.create(
            name=f"tpl-{uuid.uuid4().hex[:8]}",
            organization=organization,
            workspace=workspace,
            owner=OwnerChoices.USER.value,
            config={"custom_eval": True, "config": {}},
        )
        prompt_tpl = PromptTemplate.objects.create(
            name=f"pt-{uuid.uuid4().hex[:8]}",
            organization=organization,
            workspace=workspace,
            created_by=user,
        )
        prompt_ver = PromptVersion.objects.create(
            original_template=prompt_tpl,
            template_version="v1",
        )
        payload = {
            "name": f"exp-v2-{uuid.uuid4().hex[:8]}",
            "dataset_id": str(dataset.id),
            "experiment_type": "llm",
            "prompt_config": [
                {
                    "name": "variant-1",
                    "prompt_id": str(prompt_tpl.id),
                    "prompt_version": str(prompt_ver.id),
                    "model": "gpt-4o-mini",
                }
            ],
            "user_eval_metrics": [
                {
                    "name": "eval-1",
                    "template_id": str(template.id),
                    "config": {"mapping": {"output": "output"}},
                }
            ],
        }
        with (
            patch("model_hub.views.experiment_runner.ExperimentRunner"),
            patch(
                "tfc.temporal.experiments.start_experiment_v2_workflow",
                return_value="wf-v2-test-123",
            ),
        ):
            response = auth_client.post(
                "/model-hub/experiments/v2/", payload, format="json"
            )

        assert response.status_code == status.HTTP_200_OK, response.data
        result = response.data["result"]
        assert isinstance(result, dict)
        assert uuid.UUID(str(result["experiment_id"]))
        assert result["run_id"] == "wf-v2-test-123"
        assert result["status"]
        assert str(result["experiment_id"]) in result["message"]

    def test_v2_rerun_returns_structured_run_object(
        self, auth_client, organization, workspace, user
    ):
        dataset = Dataset.objects.create(
            name=f"v2-rerun-{uuid.uuid4().hex[:8]}",
            organization=organization,
            workspace=workspace,
            source=DatasetSourceChoices.BUILD.value,
        )
        experiment = ExperimentsTable.objects.create(
            name=f"exp-rerun-{uuid.uuid4().hex[:8]}",
            dataset=dataset,
            user=user,
            status=StatusType.COMPLETED.value,
        )
        with patch(
            "tfc.temporal.experiments.start_experiment_v2_workflow",
            return_value="wf-rerun-456",
        ):
            response = auth_client.post(
                "/model-hub/experiments/v2/re-run/",
                {"experiment_ids": [str(experiment.id)]},
                format="json",
            )

        assert response.status_code == status.HTTP_200_OK, response.data
        result = response.data["result"]
        assert result["experiment_id"] == str(experiment.id)
        assert result["run_id"] == "wf-rerun-456"
        assert result["experiment_ids"] == [str(experiment.id)]
        assert result["run_ids"] == ["wf-rerun-456"]
        assert result["status"] == StatusType.QUEUED.value
        assert result["message"] == "Re-Run has started for the experiments."


@pytest.mark.django_db
class TestDatasetColumnRunsStatus:
    def test_column_runs_status_reports_prompt_eval_and_dynamic_columns(
        self, auth_client, organization, workspace, user
    ):
        dataset = Dataset.objects.create(
            name=f"col-status-{uuid.uuid4().hex[:8]}",
            organization=organization,
            workspace=workspace,
            source=DatasetSourceChoices.BUILD.value,
        )
        row_1 = Row.objects.create(dataset=dataset, order=1)
        row_2 = Row.objects.create(dataset=dataset, order=2)

        run_prompter = RunPrompter.objects.create(
            dataset=dataset,
            organization=organization,
            workspace=workspace,
            messages=[{"role": "user", "content": "hi"}],
            status=StatusType.RUNNING.value,
        )
        prompt_col = Column.objects.create(
            name="prompt_out",
            data_type=DataTypeChoices.TEXT.value,
            dataset=dataset,
            source=SourceChoices.RUN_PROMPT.value,
            source_id=str(run_prompter.id),
            status=StatusType.RUNNING.value,
        )
        Cell.objects.create(
            row=row_1, column=prompt_col, value="ok", status=CellStatus.PASS.value
        )
        Cell.objects.create(
            row=row_2, column=prompt_col, value="", status=CellStatus.RUNNING.value
        )

        template = EvalTemplate.objects.create(
            name=f"tpl-col-{uuid.uuid4().hex[:8]}",
            organization=organization,
            workspace=workspace,
            owner=OwnerChoices.USER.value,
            config={"custom_eval": True, "config": {}},
        )
        eval_metric = UserEvalMetric.objects.create(
            name="eval_out",
            organization=organization,
            workspace=workspace,
            dataset=dataset,
            template=template,
            config={"mapping": {}},
            status=StatusType.COMPLETED.value,
            user=user,
        )
        eval_col = Column.objects.create(
            name="eval_out",
            data_type=DataTypeChoices.FLOAT.value,
            dataset=dataset,
            source=SourceChoices.EVALUATION.value,
            source_id=str(eval_metric.id),
            status=StatusType.COMPLETED.value,
        )
        Cell.objects.create(
            row=row_1, column=eval_col, value="1.0", status=CellStatus.PASS.value
        )
        Cell.objects.create(
            row=row_2, column=eval_col, value="0.0", status=CellStatus.ERROR.value
        )

        dyn_col = Column.objects.create(
            name="dyn_out",
            data_type=DataTypeChoices.TEXT.value,
            dataset=dataset,
            source=SourceChoices.PYTHON_CODE.value,
            status=StatusType.COMPLETED.value,
        )
        Cell.objects.create(
            row=row_1, column=dyn_col, value="x", status=CellStatus.PASS.value
        )

        response = auth_client.get(
            f"/model-hub/develops/{dataset.id}/column-runs/status/"
        )
        assert response.status_code == status.HTTP_200_OK, response.data
        res = response.data["result"]
        assert res["dataset_id"] == str(dataset.id)
        assert res["status"] == StatusType.RUNNING.value
        assert res["total_columns"] == 3
        assert res["running_columns"] == 1
        assert res["completed_columns"] == 2
        by_id = {c["column_id"]: c for c in res["columns"]}
        assert by_id[str(prompt_col.id)]["completed_cells"] == 1
        assert by_id[str(prompt_col.id)]["running_cells"] == 1
        assert by_id[str(eval_col.id)]["failed_cells"] == 1
        assert by_id[str(dyn_col.id)]["total_cells"] == 1

        # Filter by source=eval and specific column_ids
        filtered = auth_client.get(
            f"/model-hub/develops/{dataset.id}/column-runs/status/"
            f"?source=eval&column_ids={eval_col.id}"
        )
        assert filtered.status_code == status.HTTP_200_OK, filtered.data
        assert filtered.data["result"]["total_columns"] == 1
        assert filtered.data["result"]["status"] == StatusType.COMPLETED.value

        # Invalid UUID returns 400
        bad = auth_client.get(
            f"/model-hub/develops/{dataset.id}/column-runs/status/?column_ids=not-a-uuid"
        )
        assert bad.status_code == status.HTTP_400_BAD_REQUEST

    def test_column_runs_status_ignores_cells_of_deleted_rows(
        self, auth_client, organization, workspace
    ):
        dataset = Dataset.objects.create(
            name=f"col-status-deleted-{uuid.uuid4().hex[:8]}",
            organization=organization,
            workspace=workspace,
            source=DatasetSourceChoices.BUILD.value,
        )
        live_row = Row.objects.create(dataset=dataset, order=1)
        deleted_row = Row.objects.create(dataset=dataset, order=2)
        column = Column.objects.create(
            name="dyn_out",
            data_type=DataTypeChoices.TEXT.value,
            dataset=dataset,
            source=SourceChoices.CLASSIFICATION.value,
            status=StatusType.COMPLETED.value,
        )
        Cell.objects.create(
            row=live_row, column=column, value="x", status=CellStatus.PASS.value
        )
        Cell.objects.create(
            row=deleted_row, column=column, value="", status=CellStatus.RUNNING.value
        )
        # Save version deletes the row and leaves its cells live.
        deleted_row.delete()

        response = auth_client.get(
            f"/model-hub/develops/{dataset.id}/column-runs/status/"
        )
        assert response.status_code == status.HTTP_200_OK, response.data
        result = response.data["result"]
        assert result["status"] == StatusType.COMPLETED.value
        assert result["running_columns"] == 0
        assert result["columns"][0]["total_cells"] == 1
        assert result["columns"][0]["running_cells"] == 0


@pytest.mark.django_db
class TestAddUserEvalExperimentScopeAndQueueMetadata:
    def test_add_user_eval_honours_experiment_id(
        self, auth_client, organization, workspace, user
    ):
        dataset = Dataset.objects.create(
            name=f"e6-ds-{uuid.uuid4().hex[:8]}",
            organization=organization,
            workspace=workspace,
            source=DatasetSourceChoices.BUILD.value,
        )
        snapshot = Dataset.objects.create(
            name=f"e6-snap-{uuid.uuid4().hex[:8]}",
            organization=organization,
            workspace=workspace,
            source=DatasetSourceChoices.BUILD.value,
        )
        experiment = ExperimentsTable.objects.create(
            name=f"e6-exp-{uuid.uuid4().hex[:8]}",
            dataset=dataset,
            snapshot_dataset=snapshot,
            user=user,
            status=StatusType.COMPLETED.value,
        )
        template = EvalTemplate.objects.create(
            name=f"e6-tpl-{uuid.uuid4().hex[:8]}",
            organization=organization,
            workspace=workspace,
            owner=OwnerChoices.USER.value,
            config={"custom_eval": True, "config": {}},
        )

        response = auth_client.post(
            f"/model-hub/develops/{dataset.id}/add_user_eval/",
            {
                "name": "exp-linked-eval",
                "template_id": str(template.id),
                "config": {"mapping": {"output": "output"}},
                "experiment_id": str(experiment.id),
                "run": False,
            },
            format="json",
        )
        assert response.status_code == status.HTTP_200_OK, response.data
        experiment.refresh_from_db()
        attached = list(experiment.user_eval_template_ids.all())
        assert len(attached) == 1
        assert attached[0].name == "exp-linked-eval"
        assert str(attached[0].source_id) == str(experiment.id)
        assert attached[0].dataset_id == snapshot.id

        # Non-existent experiment_id returns 404
        missing = auth_client.post(
            f"/model-hub/develops/{dataset.id}/add_user_eval/",
            {
                "name": "exp-missing-eval",
                "template_id": str(template.id),
                "config": {"mapping": {"output": "output"}},
                "experiment_id": str(uuid.uuid4()),
                "run": False,
            },
            format="json",
        )
        assert missing.status_code == status.HTTP_404_NOT_FOUND

    def test_add_queue_items_accepts_and_persists_metadata(
        self, auth_client, organization, workspace, user
    ):
        dataset = Dataset.objects.create(
            name=f"x6-ds-{uuid.uuid4().hex[:8]}",
            organization=organization,
            workspace=workspace,
            source=DatasetSourceChoices.BUILD.value,
        )
        row = Row.objects.create(dataset=dataset, order=1)
        queue = AnnotationQueue.objects.create(
            name=f"x6-q-{uuid.uuid4().hex[:8]}",
            organization=organization,
            workspace=workspace,
            created_by=user,
        )
        binding = {"experiment_id": str(uuid.uuid4()), "run_id": "run-xyz"}
        response = auth_client.post(
            f"/model-hub/annotation-queues/{queue.id}/items/add-items/",
            {
                "items": [
                    {
                        "source_type": QueueItemSourceType.DATASET_ROW.value,
                        "source_id": str(row.id),
                        "metadata": binding,
                    }
                ]
            },
            format="json",
        )
        assert response.status_code == status.HTTP_200_OK, response.data
        assert response.data["result"]["added"] == 1
        item = QueueItem.objects.get(queue=queue, dataset_row_id=row.id)
        assert item.metadata == binding


def test_call_sinks_safe_passes_graph_execution_id():
    """Agent playground sink path passes graph_execution_id as typed arg and metadata."""
    exec_id = uuid.uuid4()
    sink_cfg = [{"type": "webhook", "url": "https://example.invalid/sink"}]
    with patch("agent_playground.services.engine.output_sink.call_sinks") as mock_call:
        _call_sinks_safe(
            sink_cfg,
            node_id="node-1",
            node_name="agent",
            template_name="tpl",
            inputs={"q": "hi"},
            outputs={"a": "hello"},
            status="SUCCESS",
            graph_execution_id=exec_id,
            metadata={"experiment_id": "exp-1"},
        )
    mock_call.assert_called_once()
    kwargs = mock_call.call_args.kwargs
    assert kwargs["sink_configs"] == sink_cfg
    ctx = kwargs["context_kwargs"]
    assert ctx["graph_execution_id"] == exec_id
    assert ctx["metadata"]["graph_execution_id"] == str(exec_id)
    assert ctx["metadata"]["experiment_id"] == "exp-1"


@pytest.mark.django_db
class TestOpenApiContractParityFixes:
    def test_scores_list_accepts_page_and_limit_query_params(
        self, auth_client, organization, workspace, user
    ):
        dataset = Dataset.objects.create(
            name=f"scores-ds-{uuid.uuid4().hex[:8]}",
            organization=organization,
            workspace=workspace,
            source=DatasetSourceChoices.BUILD.value,
        )
        row = Row.objects.create(dataset=dataset, order=1)
        label = AnnotationsLabels.objects.create(
            name=f"lbl-{uuid.uuid4().hex[:8]}",
            type=AnnotationTypeChoices.TEXT.value,
            organization=organization,
            workspace=workspace,
        )
        Score.objects.create(
            source_type=QueueItemSourceType.DATASET_ROW.value,
            dataset_row=row,
            label=label,
            organization=organization,
            workspace=workspace,
            annotator=user,
            value={"text": "good"},
        )
        response = auth_client.get("/model-hub/scores/?page=1&limit=5")
        assert response.status_code == status.HTTP_200_OK, response.data
        assert response.data["count"] >= 1

    def test_custom_eval_config_check_exists_and_list_match_contract(
        self, auth_client, organization, workspace
    ):
        project = Project.objects.create(
            name=f"ce-proj-{uuid.uuid4().hex[:8]}",
            organization=organization,
            workspace=workspace,
            trace_type="experiment",
            model_type="GenerativeLLM",
        )
        template = EvalTemplate.objects.create(
            name=f"ce-tpl-{uuid.uuid4().hex[:8]}",
            organization=organization,
            workspace=workspace,
            owner=OwnerChoices.USER.value,
            config={"custom_eval": True, "config": {}},
        )
        CustomEvalConfig.objects.create(
            name="eval-a",
            project=project,
            eval_template=template,
            mapping={"input": "x"},
        )
        check_resp = auth_client.post(
            "/tracer/custom-eval-config/check_exists/",
            {
                "project_name": project.name,
                "project_type": "experiment",
                "eval_tags": [
                    {
                        "custom_eval_name": "eval-a",
                        "eval_name": template.name,
                        "mapping": {"input": "y"},
                    }
                ],
            },
            format="json",
        )
        assert check_resp.status_code == status.HTTP_200_OK, check_resp.data
        assert check_resp.data["result"]["exists"] is True

        list_resp = auth_client.get(
            f"/tracer/custom-eval-config/list_custom_eval_configs/?project_id={project.id}&fresh=true"
        )
        assert list_resp.status_code == status.HTTP_200_OK, list_resp.data
        assert isinstance(list_resp.data["result"], list)
        assert len(list_resp.data["result"]) == 1

    def test_prompt_execution_is_sample_is_read_only(self):
        assert "is_sample" in PromptExecutionSerializer.Meta.read_only_fields
        field = PromptExecutionSerializer().fields["is_sample"]
        assert field.read_only is True

    def test_swagger_has_zero_dangling_refs_and_updated_operations(self):
        raw = SWAGGER_PATH.read_text()
        schema = json.loads(raw)
        defs = schema.get("definitions", {})
        refs = set(re.findall(r"#/definitions/([A-Za-z0-9_.-]+)", raw))
        dangling = sorted(refs - set(defs.keys()))
        assert dangling == [], f"Dangling swagger $refs: {dangling}"

        paths = schema["paths"]
        assert "/model-hub/develops/{dataset_id}/column-runs/status/" in paths
        assert paths["/model-hub/experiments/v2/"]["post"]["responses"]["200"][
            "schema"
        ]["$ref"] in {
            "#/definitions/ExperimentRunStartResponse",
            "#/definitions/ExperimentCreateV2Response",
        }
        assert (
            "200" in paths["/model-hub/annotation-queues/{id}/"]["delete"]["responses"]
        )
        assert (
            "200"
            in paths["/model-hub/develops/{dataset_id}/delete_user_eval/{eval_id}/"][
                "delete"
            ]["responses"]
        )
        assert (
            "200"
            in paths["/model-hub/develops/{dataset_id}/delete_column/{column_id}/"][
                "delete"
            ]["responses"]
        )
        assert (
            "200"
            in paths["/tracer/custom-eval-config/check_exists/"]["post"]["responses"]
        )
        list_params = {
            p["name"]
            for p in paths["/tracer/custom-eval-config/list_custom_eval_configs/"][
                "get"
            ].get("parameters", [])
        }
        assert {"project_id", "task_id", "fresh"}.issubset(list_params)
        score_params = {
            p["name"] for p in paths["/model-hub/scores/"]["get"].get("parameters", [])
        }
        assert {"page", "limit"}.issubset(score_params)
        assert (
            defs["PromptExecution"]["properties"]["is_sample"].get("readOnly") is True
        )
