"""Tests for OME-2096 KB readiness endpoint and failed-file retry re-indexing."""

import json
from unittest.mock import patch

import pytest
from rest_framework import status

from accounts.models import Organization
from model_hub.models.choices import StatusType
from model_hub.models.develop_dataset import Files, KnowledgeBaseFile


@pytest.mark.django_db
class TestKnowledgeBaseReadinessAndRetry:
    def test_readiness_reports_unavailable_with_start_hint(self, auth_client):
        with patch(
            "agentic_eval.core.embeddings.serving_client.serving_available",
            return_value=False,
        ):
            resp = auth_client.get("/model-hub/knowledge-base/readiness/")
        assert resp.status_code == status.HTTP_200_OK
        body = resp.json()["result"]
        assert body["ready"] is False
        assert "Model serving is not running" in body["message"]

    def test_readiness_reports_ready_when_serving_is_up(self, auth_client):
        with patch(
            "agentic_eval.core.embeddings.serving_client.serving_available",
            return_value=True,
        ):
            resp = auth_client.get("/model-hub/knowledge-base/readiness/")
        assert resp.status_code == status.HTTP_200_OK
        body = resp.json()["result"]
        assert body["ready"] is True
        assert body["message"] == ""

    def test_retry_reindexes_failed_files_and_clears_error(
        self, auth_client, organization, workspace
    ):
        kb = KnowledgeBaseFile.objects.create(
            organization=organization,
            workspace=workspace,
            name="Docs KB",
            status=StatusType.FAILED.value,
            last_error="Model serving unavailable",
        )
        failed_file = Files.objects.create(
            name="guide.pdf",
            status=StatusType.FAILED.value,
            metadata=json.dumps({"size": 1024, "error": "Model serving unavailable"}),
            uploaded_url="https://example.invalid/guide.pdf",
        )
        completed_file = Files.objects.create(
            name="done.txt",
            status=StatusType.COMPLETED.value,
            metadata=json.dumps({"size": 128}),
            uploaded_url="https://example.invalid/done.txt",
        )
        kb.files.set([failed_file, completed_file])

        with (
            patch(
                "agentic_eval.core.embeddings.serving_client.serving_available",
                return_value=True,
            ),
            patch(
                "model_hub.views.develop_dataset.schedule_kb_ingestion_on_commit"
            ) as mock_sched,
        ):
            resp = auth_client.post(
                "/model-hub/knowledge-base/files/retry/",
                {"kb_id": str(kb.id)},
                format="json",
            )

        assert resp.status_code == status.HTTP_200_OK
        result = resp.json()["result"]
        assert result["kb_id"] == str(kb.id)
        assert result["retried_file_ids"] == [str(failed_file.id)]
        mock_sched.assert_called_once()
        file_meta_arg = mock_sched.call_args[0][0]
        assert list(file_meta_arg.keys()) == [str(failed_file.id)]

        failed_file.refresh_from_db()
        kb.refresh_from_db()
        assert failed_file.status == StatusType.PROCESSING.value
        assert "error" not in json.loads(failed_file.metadata)
        assert kb.status == StatusType.PROCESSING.value
        assert kb.last_error is None

    def test_retry_skips_completed_file_ids(self, auth_client, organization, workspace):
        kb = KnowledgeBaseFile.objects.create(
            organization=organization,
            workspace=workspace,
            name="Ready KB",
            status=StatusType.COMPLETED.value,
        )
        completed_file = Files.objects.create(
            name="done.txt",
            status=StatusType.COMPLETED.value,
            metadata=json.dumps({"size": 128, "exact_text": True}),
            uploaded_url="https://example.invalid/done.txt",
        )
        kb.files.set([completed_file])

        with (
            patch(
                "agentic_eval.core.embeddings.serving_client.serving_available",
                return_value=True,
            ),
            patch(
                "model_hub.views.develop_dataset.schedule_kb_ingestion_on_commit"
            ) as mock_sched,
        ):
            resp = auth_client.post(
                "/model-hub/knowledge-base/files/retry/",
                {"kb_id": str(kb.id), "file_ids": [str(completed_file.id)]},
                format="json",
            )

        assert resp.status_code == status.HTTP_400_BAD_REQUEST
        assert "No failed files" in json.dumps(resp.json())
        mock_sched.assert_not_called()
        completed_file.refresh_from_db()
        kb.refresh_from_db()
        assert completed_file.status == StatusType.COMPLETED.value
        assert kb.status == StatusType.COMPLETED.value

    def test_retry_refuses_when_serving_is_down(
        self, auth_client, organization, workspace
    ):
        kb = KnowledgeBaseFile.objects.create(
            organization=organization,
            workspace=workspace,
            name="Offline KB",
            status=StatusType.FAILED.value,
        )
        failed_file = Files.objects.create(
            name="guide.pdf",
            status=StatusType.FAILED.value,
            metadata=json.dumps({"size": 1024}),
            uploaded_url="https://example.invalid/guide.pdf",
        )
        kb.files.set([failed_file])

        with patch(
            "agentic_eval.core.embeddings.serving_client.serving_available",
            return_value=False,
        ):
            resp = auth_client.post(
                "/model-hub/knowledge-base/files/retry/",
                {"kb_id": str(kb.id)},
                format="json",
            )
        assert resp.status_code == status.HTTP_503_SERVICE_UNAVAILABLE

    def test_retry_enforces_tenant_isolation(self, auth_client):
        other_org = Organization.objects.create(name="Other KB Org")
        other_kb = KnowledgeBaseFile.objects.create(
            organization=other_org,
            name="Other Org KB",
            status=StatusType.FAILED.value,
        )
        with patch(
            "agentic_eval.core.embeddings.serving_client.serving_available",
            return_value=True,
        ):
            resp = auth_client.post(
                "/model-hub/knowledge-base/files/retry/",
                {"kb_id": str(other_kb.id)},
                format="json",
            )
        assert resp.status_code == status.HTTP_404_NOT_FOUND
