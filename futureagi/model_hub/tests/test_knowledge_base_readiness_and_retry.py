"""Tests for OME-2096 KB readiness endpoint and failed-file retry re-indexing."""

import json
from datetime import timedelta
from unittest.mock import patch

import pytest
from django.utils import timezone
from rest_framework import status

from accounts.models import Organization
from model_hub.models.choices import StatusType
from model_hub.models.develop_dataset import Files, KnowledgeBaseFile
from model_hub.services.knowledge_base_search import GIVEN_UP, SIGNS_ARE_MISSING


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

    def test_files_that_were_given_up_or_lack_signs_can_be_read_again(
        self, auth_client, organization, workspace
    ):
        kb = KnowledgeBaseFile.objects.create(
            organization=organization, workspace=workspace, name="Old KB"
        )
        given_up, in_work, without_signs, exact = (
            Files.objects.create(
                name=f"{name}.pdf",
                status=file_status,
                metadata=json.dumps({"size": 1, **notes}),
            )
            for name, file_status, notes in (
                ("given-up", StatusType.PROCESSING.value, {}),
                ("in-work", StatusType.PROCESSING.value, {}),
                ("without-signs", StatusType.COMPLETED.value, {}),
                ("exact", StatusType.COMPLETED.value, {"exact_text": True}),
            )
        )
        kb.files.set([given_up, in_work, without_signs, exact])
        Files.objects.filter(pk=given_up.pk).update(
            updated_at=timezone.now() - timedelta(hours=13)
        )

        shown = auth_client.post(
            "/model-hub/knowledge-base/files/", {"kb_id": str(kb.id)}, format="json"
        ).json()["result"]["table_data"]
        rows = {row["name"]: row for row in shown}
        assert rows["given-up.pdf"]["status"] == StatusType.FAILED.value
        assert rows["given-up.pdf"]["error"] == GIVEN_UP
        assert rows["in-work.pdf"]["status"] == StatusType.PROCESSING.value
        assert rows["without-signs.pdf"]["read_again"] == SIGNS_ARE_MISSING
        assert "read_again" not in rows["exact.pdf"]

        with (
            patch(
                "agentic_eval.core.embeddings.serving_client.serving_available",
                return_value=True,
            ),
            patch("model_hub.views.develop_dataset.schedule_kb_ingestion_on_commit"),
        ):

            def retried(**asked):
                body = {"kb_id": str(kb.id), **asked}
                url = "/model-hub/knowledge-base/files/retry/"
                resp = auth_client.post(url, body, format="json")
                return resp.json()["result"]["retried_file_ids"]

            assert retried() == [str(given_up.pk)]
            every = [str(f.pk) for f in (in_work, without_signs, exact)]
            assert retried(file_ids=every) == [str(without_signs.pk)]

        without_signs.refresh_from_db()
        assert without_signs.status == StatusType.PROCESSING.value
        assert json.loads(without_signs.metadata) == {"size": 1, "read_again": True}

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
