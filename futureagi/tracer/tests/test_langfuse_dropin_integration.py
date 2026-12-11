"""Integration tests for Langfuse drop-in endpoints (/api/public/projects & /api/public/ingestion)."""

from __future__ import annotations

import base64
import uuid
from unittest import mock

import pytest

from accounts.models.organization import Organization
from accounts.models.user import OrgApiKey
from accounts.models.workspace import Workspace
from model_hub.models.ai_model import AIModel
from tracer.models.observation_span import EvalLogger, ObservationSpan
from tracer.models.project import Project
from tracer.models.trace import Trace
from tracer.utils import langfuse_upsert

pytestmark = [pytest.mark.integration, pytest.mark.django_db]

PROJECTS_URL = "/api/public/projects"
INGESTION_URL = "/api/public/ingestion"


def _basic_auth_header(api_key: str, secret_key: str) -> str:
    encoded = base64.b64encode(f"{api_key}:{secret_key}".encode()).decode("ascii")
    return f"Basic {encoded}"


def _create_org_key(organization, workspace=None):
    return OrgApiKey.no_workspace_objects.create(
        organization=organization,
        workspace=workspace,
        type="system",
    )


class TestLangfuseCompatProjectsEndpoint:
    def test_requires_authentication(self, api_client):
        response = api_client.get(PROJECTS_URL)
        assert response.status_code in (401, 403)

    def test_returns_scoped_projects_for_langfuse_basic_auth(
        self, api_client, user, organization, workspace
    ):
        own_project = Project.no_workspace_objects.create(
            name="Observe Alpha",
            organization=organization,
            workspace=workspace,
            model_type=AIModel.ModelTypes.GENERATIVE_LLM,
            trace_type="observe",
        )
        Project.no_workspace_objects.create(
            name="Deleted Observe",
            organization=organization,
            workspace=workspace,
            model_type=AIModel.ModelTypes.GENERATIVE_LLM,
            trace_type="observe",
            deleted=True,
        )
        other_ws = Workspace.objects.create(
            name=f"Other WS {uuid.uuid4().hex[:6]}",
            organization=organization,
            created_by=user,
        )
        Project.no_workspace_objects.create(
            name="Other Workspace Project",
            organization=organization,
            workspace=other_ws,
            model_type=AIModel.ModelTypes.GENERATIVE_LLM,
            trace_type="observe",
        )
        other_org = Organization.objects.create(
            name=f"Other Org {uuid.uuid4().hex[:6]}"
        )
        Project.no_workspace_objects.create(
            name="Other Org Project",
            organization=other_org,
            model_type=AIModel.ModelTypes.GENERATIVE_LLM,
            trace_type="observe",
        )

        key = _create_org_key(organization, workspace)
        api_client.credentials(
            HTTP_AUTHORIZATION=_basic_auth_header(key.api_key, key.secret_key)
        )

        response = api_client.get(PROJECTS_URL)

        assert response.status_code == 200, response.content
        assert response.json() == {
            "data": [{"id": str(own_project.id), "name": "Observe Alpha"}]
        }

    def test_accepts_api_key_headers(self, api_client, organization, workspace):
        own_project = Project.no_workspace_objects.create(
            name="Header Auth Project",
            organization=organization,
            workspace=workspace,
            model_type=AIModel.ModelTypes.GENERATIVE_LLM,
            trace_type="observe",
        )
        key = _create_org_key(organization, workspace)
        api_client.credentials(
            HTTP_X_API_KEY=key.api_key,
            HTTP_X_SECRET_KEY=key.secret_key,
        )

        response = api_client.get(PROJECTS_URL)

        assert response.status_code == 200, response.content
        assert {
            "id": str(own_project.id),
            "name": "Header Auth Project",
        } in response.json()["data"]


class TestLangfuseDropInIngestion:
    def test_persists_trace_merged_generation_and_score(
        self, monkeypatch, api_client, organization, workspace
    ):
        project = Project.no_workspace_objects.create(
            name="Langfuse Drop-in Project",
            organization=organization,
            workspace=workspace,
            model_type=AIModel.ModelTypes.GENERATIVE_LLM,
            trace_type="observe",
            metadata={"pii_redaction_enabled": False},
        )
        monkeypatch.setattr(
            langfuse_upsert,
            "langfuse_pii_redaction_enabled",
            lambda _project: False,
        )

        key = _create_org_key(organization, workspace)
        api_client.credentials(
            HTTP_AUTHORIZATION=_basic_auth_header(key.api_key, key.secret_key)
        )

        trace_id = f"lf-trace-{uuid.uuid4().hex[:8]}"
        gen_id = f"lf-gen-{uuid.uuid4().hex[:8]}"
        score_id = f"lf-score-{uuid.uuid4().hex[:8]}"

        payload = {
            "metadata": {
                "sdk_integration": "default",
                "sdk_name": "python",
                "sdk_version": "2.60.0",
                "public_key": key.api_key,
            },
            "batch": [
                {
                    "id": "evt-trace",
                    "type": "trace-create",
                    "body": {
                        "id": trace_id,
                        "name": "qa-langfuse-chat",
                        "input": {"prompt": "Hello"},
                        "output": {"answer": "Hi there"},
                    },
                },
                {
                    "id": "evt-gen-create",
                    "type": "generation-create",
                    "body": {
                        "id": gen_id,
                        "traceId": trace_id,
                        "name": "llm-call",
                        "model": "gpt-4o-mini",
                        "input": [{"role": "user", "content": "Hello"}],
                        "startTime": "2026-06-15T10:00:00Z",
                    },
                },
                {
                    "id": "evt-gen-update",
                    "type": "generation-update",
                    "body": {
                        "id": gen_id,
                        "traceId": trace_id,
                        "output": {"role": "assistant", "content": "Hi there"},
                        "endTime": "2026-06-15T10:00:01Z",
                        "usage": {"input": 5, "output": 7, "total": 12},
                    },
                },
                {
                    "id": "evt-score",
                    "type": "score-create",
                    "body": {
                        "id": score_id,
                        "traceId": trace_id,
                        "name": "helpfulness",
                        "value": 0.95,
                        "dataType": "NUMERIC",
                    },
                },
            ],
        }

        response = api_client.post(INGESTION_URL, payload, format="json")

        assert response.status_code == 207, response.content
        body = response.json()
        assert body["errors"] == []
        assert len(body["successes"]) == 4

        assert Trace.no_workspace_objects.filter(
            organization=organization,
            project=project,
        ).exists()
        assert ObservationSpan.no_workspace_objects.filter(
            organization=organization,
            project=project,
        ).exists()
        assert EvalLogger.no_workspace_objects.filter(
            organization=organization,
            project=project,
        ).exists()

    def test_persist_failure_reports_500_error_instead_of_201(
        self, monkeypatch, api_client, organization, workspace
    ):
        Project.no_workspace_objects.create(
            name="Langfuse Persist Failure Project",
            organization=organization,
            workspace=workspace,
            model_type=AIModel.ModelTypes.GENERATIVE_LLM,
            trace_type="observe",
            metadata={"pii_redaction_enabled": False},
        )
        monkeypatch.setattr(
            langfuse_upsert,
            "langfuse_pii_redaction_enabled",
            lambda _project: False,
        )
        key = _create_org_key(organization, workspace)
        api_client.credentials(
            HTTP_AUTHORIZATION=_basic_auth_header(key.api_key, key.secret_key)
        )

        trace_id = f"lf-fail-{uuid.uuid4().hex[:8]}"
        payload = {
            "metadata": {"sdk_name": "python", "sdk_version": "2.60.0"},
            "batch": [
                {
                    "id": "evt-fail-trace",
                    "type": "trace-create",
                    "body": {"id": trace_id, "name": "failing-trace"},
                },
                {
                    "id": "evt-fail-gen",
                    "type": "generation-create",
                    "body": {
                        "id": f"gen-{uuid.uuid4().hex[:8]}",
                        "traceId": trace_id,
                        "name": "failing-gen",
                    },
                },
            ],
        }

        with mock.patch(
            "tracer.views.langfuse_ingestion.upsert_langfuse_trace",
            side_effect=RuntimeError("db write failed"),
        ):
            response = api_client.post(INGESTION_URL, payload, format="json")

        assert response.status_code == 207, response.content
        body = response.json()
        assert body["successes"] == []
        assert len(body["errors"]) == 2
        assert {e["id"] for e in body["errors"]} == {"evt-fail-trace", "evt-fail-gen"}
        assert all(e["status"] == 500 for e in body["errors"])

    def test_unresolvable_project_reports_500_error_instead_of_201(
        self, api_client, organization, workspace
    ):
        key = _create_org_key(organization, workspace)
        api_client.credentials(
            HTTP_AUTHORIZATION=_basic_auth_header(key.api_key, key.secret_key)
        )

        payload = {
            "batch": [
                {
                    "id": "evt-noproj",
                    "type": "trace-create",
                    "body": {
                        "id": f"lf-noproj-{uuid.uuid4().hex[:8]}",
                        "name": "no-proj",
                    },
                }
            ]
        }

        with mock.patch(
            "tracer.views.langfuse_ingestion._resolve_project",
            return_value=None,
        ):
            response = api_client.post(INGESTION_URL, payload, format="json")

        assert response.status_code == 207, response.content
        body = response.json()
        assert body["successes"] == []
        assert len(body["errors"]) == 1
        assert body["errors"][0]["id"] == "evt-noproj"
        assert body["errors"][0]["status"] == 500
