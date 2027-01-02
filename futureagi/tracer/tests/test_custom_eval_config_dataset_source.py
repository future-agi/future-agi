"""Tests for dataset-mode CustomEvalConfig creation."""

from datetime import UTC, datetime, timedelta

import pytest
from rest_framework import status

from tracer.models.custom_eval_config import CustomEvalConfig
from tracer.models.project import Project


def _result(response):
    body = response.json()
    return body.get("result", body)


@pytest.mark.django_db
class TestCustomEvalConfigDatasetModeCreate:
    """POST /tracer/custom-eval-config/ with source_type=dataset."""

    def test_dataset_source_resolves_oldest_workspace_project(
        self, auth_client, organization, project, eval_template
    ):
        newer = Project.objects.create(
            organization=organization,
            workspace=project.workspace,
            name="Newer Project",
            model_type=project.model_type,
            trace_type="observe",
        )
        old_ts = datetime.now(UTC) - timedelta(days=5)
        Project.no_workspace_objects.filter(pk=project.pk).update(created_at=old_ts)
        Project.no_workspace_objects.filter(pk=newer.pk).update(
            created_at=old_ts + timedelta(days=2)
        )

        resp = auth_client.post(
            "/tracer/custom-eval-config/",
            {
                "source_type": "dataset",
                "eval_template": str(eval_template.id),
                "name": "Dataset Eval",
                "mapping": {"input": "input", "output": "output"},
            },
            format="json",
        )

        assert resp.status_code == status.HTTP_200_OK
        result = _result(resp)
        assert result["name"] == "Dataset Eval"
        saved = CustomEvalConfig.no_workspace_objects.get(id=result["id"])
        assert saved.project_id == project.id

    def test_dataset_source_deduplicates_name_collisions_in_host_project(
        self, auth_client, project, eval_template
    ):
        CustomEvalConfig.objects.create(
            project=project,
            eval_template=eval_template,
            name="Toxicity",
            mapping={"input": "input", "output": "output"},
        )

        first = auth_client.post(
            "/tracer/custom-eval-config/",
            {
                "source_type": "dataset",
                "eval_template": str(eval_template.id),
                "name": "Toxicity",
                "mapping": {"input": "input", "output": "output"},
            },
            format="json",
        )
        second = auth_client.post(
            "/tracer/custom-eval-config/",
            {
                "source_type": "dataset",
                "eval_template": str(eval_template.id),
                "name": "Toxicity",
                "mapping": {"input": "input", "output": "output"},
            },
            format="json",
        )

        assert first.status_code == status.HTTP_200_OK
        assert second.status_code == status.HTTP_200_OK
        assert _result(first)["name"] == "Toxicity (2)"
        assert _result(second)["name"] == "Toxicity (3)"

    def test_missing_project_without_dataset_marker_still_returns_400(
        self, auth_client, eval_template
    ):
        resp = auth_client.post(
            "/tracer/custom-eval-config/",
            {
                "project": "",
                "eval_template": str(eval_template.id),
                "name": "Trace Mode Missing Project",
                "mapping": {"input": "input", "output": "output"},
            },
            format="json",
        )
        assert resp.status_code == status.HTTP_400_BAD_REQUEST
