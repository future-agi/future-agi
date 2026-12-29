"""Integration tests for Langfuse drop-in endpoints (/api/public/projects & /api/public/ingestion)."""

from __future__ import annotations

import base64
import sys
import uuid
from types import SimpleNamespace
from unittest import mock

import pytest
from django.db import OperationalError

from accounts.models.organization import Organization
from accounts.models.user import OrgApiKey
from accounts.models.workspace import Workspace
from model_hub.models.ai_model import AIModel
from tracer.ee_boundary import check_ingestion_rate
from tracer.models.observation_span import EvalLogger, ObservationSpan
from tracer.models.project import Project
from tracer.models.trace import Trace
from tracer.serializers.langfuse_ingestion import MAX_LANGFUSE_INGESTION_BATCH
from tracer.services.clickhouse.v2.deterministic_id import deterministic_end_user_id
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
            "data": [
                {"id": str(own_project.id), "name": "Observe Alpha", "metadata": {}}
            ]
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
            "metadata": {},
        } in response.json()["data"]

    def test_empty_workspace_returns_default_project_for_auth_check(
        self, api_client, organization, workspace
    ):
        key = _create_org_key(organization, workspace)
        api_client.credentials(
            HTTP_AUTHORIZATION=_basic_auth_header(key.api_key, key.secret_key)
        )

        response = api_client.get(PROJECTS_URL)

        assert response.status_code == 200, response.content
        body = response.json()
        assert len(body["data"]) == 1
        assert body["data"][0]["id"] == str(workspace.id)
        assert body["data"][0]["name"] == "Langfuse Ingest"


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

        assert Trace.no_workspace_objects.filter(project=project).exists()
        assert ObservationSpan.no_workspace_objects.filter(project=project).exists()
        assert EvalLogger.no_workspace_objects.filter(trace__project=project).exists()

    def _later_batch_setup(self, monkeypatch, api_client, organization, workspace):
        project = Project.no_workspace_objects.create(
            name="Langfuse Later Batch Project",
            organization=organization,
            workspace=workspace,
            model_type=AIModel.ModelTypes.GENERATIVE_LLM,
            trace_type="observe",
            metadata={"pii_redaction_enabled": False},
        )
        monkeypatch.setattr(
            langfuse_upsert, "langfuse_pii_redaction_enabled", lambda _project: False
        )
        key = _create_org_key(organization, workspace)
        api_client.credentials(
            HTTP_AUTHORIZATION=_basic_auth_header(key.api_key, key.secret_key)
        )
        return project

    @staticmethod
    def _trace_create(trace_id: str, user_id: str | None) -> dict:
        body = {"id": trace_id, "name": "chat"}
        if user_id is not None:
            body["userId"] = user_id
        return {
            "id": f"evt-{uuid.uuid4().hex[:8]}",
            "type": "trace-create",
            "body": body,
        }

    @staticmethod
    def _generation(trace_id: str, gen_id: str) -> list[dict]:
        return [
            {
                "id": f"evt-{uuid.uuid4().hex[:8]}",
                "type": "generation-create",
                "body": {
                    "id": gen_id,
                    "traceId": trace_id,
                    "name": "llm",
                    "model": "gpt-4o",
                    "startTime": "2026-12-23T10:00:00Z",
                },
            },
            {
                "id": f"evt-{uuid.uuid4().hex[:8]}",
                "type": "generation-update",
                "body": {
                    "id": gen_id,
                    "traceId": trace_id,
                    "endTime": "2026-12-23T10:00:02Z",
                    "usageDetails": {"input": 100, "output": 50},
                    "costDetails": {"total": 0.5},
                },
            },
        ]

    def _post_batch(self, api_client, events: list[dict]) -> None:
        response = api_client.post(INGESTION_URL, {"batch": events}, format="json")
        assert response.status_code == 207, response.content
        assert response.json()["errors"] == []

    def _span(self, project, span_id: str) -> ObservationSpan:
        return ObservationSpan.no_workspace_objects.get(project=project, id=span_id)

    def test_generation_in_later_batch_inherits_trace_end_user(
        self, monkeypatch, api_client, organization, workspace
    ):
        project = self._later_batch_setup(
            monkeypatch, api_client, organization, workspace
        )
        trace_id = f"lf-trace-{uuid.uuid4().hex[:8]}"
        gen_id = f"lf-gen-{uuid.uuid4().hex[:8]}"

        self._post_batch(api_client, [self._trace_create(trace_id, "alice")])
        self._post_batch(api_client, self._generation(trace_id, gen_id))

        alice = deterministic_end_user_id(
            str(project.id), organization.id, "alice", "custom"
        )
        root = self._span(project, f"root-{trace_id}")
        generation = self._span(project, gen_id)
        assert str(root.end_user_id) == str(alice)
        assert str(generation.end_user_id) == str(alice)
        assert generation.total_tokens == 150

    def test_later_batch_with_new_user_id_takes_that_user(
        self, monkeypatch, api_client, organization, workspace
    ):
        project = self._later_batch_setup(
            monkeypatch, api_client, organization, workspace
        )
        trace_id = f"lf-trace-{uuid.uuid4().hex[:8]}"
        gen_id = f"lf-gen-{uuid.uuid4().hex[:8]}"

        self._post_batch(api_client, [self._trace_create(trace_id, "alice")])
        self._post_batch(
            api_client,
            [
                self._trace_create(trace_id, "bob"),
                *self._generation(trace_id, gen_id),
            ],
        )

        bob = deterministic_end_user_id(
            str(project.id), organization.id, "bob", "custom"
        )
        assert str(self._span(project, gen_id).end_user_id) == str(bob)
        assert str(self._span(project, f"root-{trace_id}").end_user_id) == str(bob)

    def test_later_batch_of_trace_without_user_stays_unlinked(
        self, monkeypatch, api_client, organization, workspace
    ):
        project = self._later_batch_setup(
            monkeypatch, api_client, organization, workspace
        )
        trace_id = f"lf-trace-{uuid.uuid4().hex[:8]}"
        gen_id = f"lf-gen-{uuid.uuid4().hex[:8]}"

        self._post_batch(api_client, [self._trace_create(trace_id, None)])
        self._post_batch(api_client, self._generation(trace_id, gen_id))

        assert self._span(project, gen_id).end_user_id is None
        assert self._span(project, f"root-{trace_id}").end_user_id is None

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

    def test_real_langfuse_sdk_auth_check_and_ingestion_persists_rows(
        self, monkeypatch, api_client, organization, workspace
    ):
        """Drive the real Langfuse Python SDK over httpx against Django:
        auth_check() on an empty workspace plus batch trace+generation ingestion
        persists real rows in Postgres without mocking ingestion or storage."""
        import httpx
        from langfuse import Langfuse
        from langfuse.api.resources.ingestion.types import (
            CreateGenerationBody,
            IngestionEvent_GenerationCreate,
            IngestionEvent_TraceCreate,
            TraceBody,
        )

        monkeypatch.setattr(
            langfuse_upsert,
            "langfuse_pii_redaction_enabled",
            lambda _project: False,
        )

        key = _create_org_key(organization, workspace)

        def _dispatch(request: httpx.Request) -> httpx.Response:
            path = request.url.raw_path.decode("ascii")
            extra = {}
            for hdr_name, hdr_val in request.headers.items():
                key_upper = hdr_name.upper().replace("-", "_")
                if key_upper not in ("CONTENT_TYPE", "CONTENT_LENGTH"):
                    extra[f"HTTP_{key_upper}"] = hdr_val
            dj_resp = api_client.generic(
                request.method,
                path,
                data=request.content,
                content_type=request.headers.get("content-type", "application/json"),
                **extra,
            )
            return httpx.Response(
                status_code=dj_resp.status_code,
                headers=dict(dj_resp.items()),
                content=dj_resp.content,
                request=request,
            )

        http_client = httpx.Client(
            transport=httpx.MockTransport(_dispatch),
            base_url="http://testserver",
        )
        lf = Langfuse(
            public_key=key.api_key,
            secret_key=key.secret_key,
            host="http://testserver",
            httpx_client=http_client,
            tracing_enabled=False,
        )
        try:
            # AC2: auth_check() succeeds even on a fresh workspace with 0 projects.
            assert lf.auth_check() is True

            # AC1/AC4: ingest a trace + generation through the SDK ingestion client.
            trace_id = f"lf-sdk-trace-{uuid.uuid4().hex[:8]}"
            gen_id = f"lf-sdk-gen-{uuid.uuid4().hex[:8]}"
            result = lf.api.ingestion.batch(
                batch=[
                    IngestionEvent_TraceCreate(
                        id=f"evt-t-{uuid.uuid4().hex[:6]}",
                        timestamp="2026-06-15T10:00:00Z",
                        body=TraceBody(
                            id=trace_id,
                            name="sdk-dropin-trace",
                            input={"prompt": "ping"},
                            output={"answer": "pong"},
                        ),
                    ),
                    IngestionEvent_GenerationCreate(
                        id=f"evt-g-{uuid.uuid4().hex[:6]}",
                        timestamp="2026-06-15T10:00:01Z",
                        body=CreateGenerationBody(
                            id=gen_id,
                            trace_id=trace_id,
                            name="sdk-dropin-gen",
                            model="gpt-4o-mini",
                            input=[{"role": "user", "content": "ping"}],
                            output={"role": "assistant", "content": "pong"},
                        ),
                    ),
                ],
                metadata={"sdk_name": "python", "sdk_integration": "default"},
            )
        finally:
            http_client.close()

        assert result.errors == []
        assert len(result.successes) == 2

        project = Project.no_workspace_objects.filter(
            organization=organization, workspace=workspace, deleted=False
        ).first()
        assert project is not None
        assert Trace.no_workspace_objects.filter(project=project).exists()
        assert ObservationSpan.no_workspace_objects.filter(project=project).exists()

    def test_span_update_after_trace_delete_is_acknowledged(
        self, monkeypatch, api_client, auth_client, organization, workspace
    ):
        monkeypatch.setattr(
            langfuse_upsert,
            "langfuse_pii_redaction_enabled",
            lambda _project: False,
        )
        key = _create_org_key(organization, workspace)
        api_client.credentials(
            HTTP_AUTHORIZATION=_basic_auth_header(key.api_key, key.secret_key)
        )

        ext_trace_id = f"lf-del-{uuid.uuid4().hex[:8]}"
        span_id = f"span-del-{uuid.uuid4().hex[:8]}"
        create_payload = {
            "batch": [
                {
                    "id": "evt-create-trace",
                    "type": "trace-create",
                    "body": {"id": ext_trace_id, "name": "to-delete"},
                },
                {
                    "id": "evt-create-span",
                    "type": "span-create",
                    "body": {
                        "id": span_id,
                        "traceId": ext_trace_id,
                        "name": "child-span",
                        "startTime": "2026-06-15T10:00:00Z",
                        "endTime": "2026-06-15T10:00:01Z",
                    },
                },
            ]
        }
        create_resp = api_client.post(INGESTION_URL, create_payload, format="json")
        assert create_resp.status_code == 207, create_resp.content
        assert len(create_resp.json()["successes"]) == 2

        trace = Trace.no_workspace_objects.get(external_id=ext_trace_id)
        del_resp = auth_client.delete(f"/tracer/trace/{trace.id}/")
        assert del_resp.status_code == 204, del_resp.content

        update_payload = {
            "batch": [
                {
                    "id": "evt-late-update",
                    "type": "span-update",
                    "timestamp": "2026-06-15T10:05:00Z",
                    "body": {
                        "id": span_id,
                        "traceId": ext_trace_id,
                        "output": "done",
                    },
                }
            ]
        }
        update_resp = api_client.post(INGESTION_URL, update_payload, format="json")
        assert update_resp.status_code == 207, update_resp.content
        body = update_resp.json()
        assert body["errors"] == []
        assert [s["id"] for s in body["successes"]] == ["evt-late-update"]
        assert not Trace.no_workspace_objects.filter(external_id=ext_trace_id).exists()

    def test_inflight_trace_stays_with_original_project_after_new_project_created(
        self, monkeypatch, api_client, organization, workspace
    ):
        """Follow-up span updates/creates for an existing trace route to the
        trace's original observe project even after a newer observe project is
        created in the same workspace."""
        project_a = Project.no_workspace_objects.create(
            name="Observe Project A",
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

        trace_id = f"lf-inflight-{uuid.uuid4().hex[:8]}"
        span_1 = f"span-1-{uuid.uuid4().hex[:8]}"
        span_2 = f"span-2-{uuid.uuid4().hex[:8]}"

        first = api_client.post(
            INGESTION_URL,
            {
                "batch": [
                    {
                        "id": "evt-t",
                        "type": "trace-create",
                        "body": {"id": trace_id, "name": "inflight"},
                    },
                    {
                        "id": "evt-s1-create",
                        "type": "span-create",
                        "body": {
                            "id": span_1,
                            "traceId": trace_id,
                            "name": "step-1",
                            "startTime": "2026-12-23T10:00:00Z",
                        },
                    },
                ]
            },
            format="json",
        )
        assert first.status_code == 207, first.content
        assert first.json()["errors"] == []

        # Create a newer observe project in the same workspace mid-trace.
        project_b = Project.no_workspace_objects.create(
            name="Voice Agent B",
            organization=organization,
            workspace=workspace,
            model_type=AIModel.ModelTypes.GENERATIVE_LLM,
            trace_type="observe",
            metadata={"pii_redaction_enabled": False},
        )

        second = api_client.post(
            INGESTION_URL,
            {
                "batch": [
                    {
                        "id": "evt-s1-update",
                        "type": "span-update",
                        "body": {
                            "id": span_1,
                            "traceId": trace_id,
                            "endTime": "2026-12-23T10:00:05Z",
                            "output": "done",
                        },
                    },
                    {
                        "id": "evt-s2-create",
                        "type": "span-create",
                        "body": {
                            "id": span_2,
                            "traceId": trace_id,
                            "name": "step-2",
                            "startTime": "2026-12-23T10:00:02Z",
                        },
                    },
                ]
            },
            format="json",
        )
        assert second.status_code == 207, second.content
        assert second.json()["errors"] == []

        assert Trace.no_workspace_objects.filter(
            project=project_a, external_id=trace_id
        ).exists()
        assert not Trace.no_workspace_objects.filter(
            project=project_b, external_id=trace_id
        ).exists()
        assert ObservationSpan.no_workspace_objects.filter(
            project=project_a, id=span_2
        ).exists()
        updated_s1 = ObservationSpan.no_workspace_objects.get(
            project=project_a, id=span_1
        )
        assert updated_s1.end_time is not None

    def test_refused_trace_reports_error_instead_of_201(
        self, monkeypatch, api_client, organization, workspace
    ):
        """When upsert_langfuse_trace refuses every span of a trace and returns
        (None, 0, 0), ingestion reports an error instead of silent 201."""
        Project.no_workspace_objects.create(
            name="Langfuse Refused Project",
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

        trace_id = f"lf-refused-{uuid.uuid4().hex[:8]}"
        with mock.patch(
            "tracer.views.langfuse_ingestion.upsert_langfuse_trace",
            return_value=(None, 0, 0),
        ):
            resp = api_client.post(
                INGESTION_URL,
                {
                    "batch": [
                        {
                            "id": "evt-refused",
                            "type": "span-update",
                            "body": {
                                "id": f"span-{uuid.uuid4().hex[:8]}",
                                "traceId": trace_id,
                                "output": "done",
                            },
                        }
                    ]
                },
                format="json",
            )

        assert resp.status_code == 207, resp.content
        body = resp.json()
        assert body["successes"] == []
        assert len(body["errors"]) == 1
        assert body["errors"][0]["id"] == "evt-refused"
        assert body["errors"][0]["status"] == 500


_VIEW = "tracer.views.langfuse_ingestion"


@pytest.fixture
def ingest_limits():
    """Patch the ingestion rate limit, the quota check and the usage emit."""
    with (
        mock.patch(f"{_VIEW}.check_ingestion_rate", return_value=None) as rate,
        mock.patch(
            f"{_VIEW}.check_usage",
            return_value=SimpleNamespace(allowed=True, reason=""),
        ) as usage,
        mock.patch(f"{_VIEW}.emit_span_ingestion_usage") as emit,
    ):
        yield SimpleNamespace(rate=rate, usage=usage, emit=emit)


def _authorize(api_client, organization, workspace) -> None:
    key = _create_org_key(organization, workspace)
    api_client.credentials(
        HTTP_AUTHORIZATION=_basic_auth_header(key.api_key, key.secret_key)
    )


def _observe_project(monkeypatch, organization, workspace) -> Project:
    monkeypatch.setattr(
        langfuse_upsert,
        "langfuse_pii_redaction_enabled",
        lambda _project: False,
    )
    return Project.no_workspace_objects.create(
        name="Langfuse Limits Project",
        organization=organization,
        workspace=workspace,
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        trace_type="observe",
        metadata={"pii_redaction_enabled": False},
    )


def _trace_event(event_id: str, trace_id: str, **body) -> dict:
    return {
        "id": event_id,
        "type": "trace-create",
        "body": {"id": trace_id, **body},
    }


def _obs_event(event_id: str, event_type: str, obs_id, trace_id: str, **body):
    return {
        "id": event_id,
        "type": event_type,
        "body": {
            "id": obs_id,
            "traceId": trace_id,
            "name": "obs",
            "startTime": "2026-06-15T10:00:00Z",
            **body,
        },
    }


def _org_projects(organization) -> int:
    return Project.no_workspace_objects.filter(organization=organization).count()


class TestLangfuseIngestionLimits:
    def test_rate_limited_request_returns_429_and_stores_nothing(
        self, api_client, organization, workspace, ingest_limits
    ):
        _authorize(api_client, organization, workspace)
        ingest_limits.rate.return_value = SimpleNamespace(
            allowed=False,
            reason="Rate limit exceeded: 1 ingestion requests per minute",
            retry_after=17,
        )
        trace_id = f"lf-rl-{uuid.uuid4().hex[:8]}"
        projects_before = _org_projects(organization)

        response = api_client.post(
            INGESTION_URL,
            {
                "batch": [
                    _trace_event("evt-t", trace_id, name="limited"),
                    _obs_event("evt-s", "span-create", "span-rl", trace_id),
                ]
            },
            format="json",
        )

        assert response.status_code == 429, response.content
        assert response["Retry-After"] == "17"
        ingest_limits.rate.assert_called_once_with(str(organization.id))
        ingest_limits.usage.assert_not_called()
        ingest_limits.emit.assert_not_called()
        assert not Trace.no_workspace_objects.filter(external_id=trace_id).exists()
        assert not ObservationSpan.no_workspace_objects.filter(id="span-rl").exists()
        assert _org_projects(organization) == projects_before

    def test_real_ingestion_rate_limit_returns_429_and_stores_nothing(
        self, api_client, organization, workspace
    ):
        rate_limiter = pytest.importorskip("ee.usage.services.rate_limiter")
        _authorize(api_client, organization, workspace)
        trace_id = f"lf-rl-real-{uuid.uuid4().hex[:8]}"
        span_id = f"span-{uuid.uuid4().hex[:8]}"
        projects_before = _org_projects(organization)

        def deny_ingestion(org_id, limit_type="api", **kwargs):
            if limit_type == "ingestion":
                return rate_limiter.RateLimitResult(
                    allowed=False,
                    reason="Rate limit exceeded: 2 ingestion requests per minute",
                    retry_after=23,
                )
            return rate_limiter.RateLimitResult(allowed=True)

        with (
            mock.patch.object(
                rate_limiter.RateLimiter, "check", side_effect=deny_ingestion
            ) as check,
            mock.patch(f"{_VIEW}.check_usage") as usage,
            mock.patch(f"{_VIEW}.emit_span_ingestion_usage") as emit,
        ):
            response = api_client.post(
                INGESTION_URL,
                {
                    "batch": [
                        _trace_event("evt-t", trace_id, name="limited"),
                        _obs_event("evt-s", "span-create", span_id, trace_id),
                    ]
                },
                format="json",
            )

        assert response.status_code == 429, response.content
        assert response["Retry-After"] == "23"
        check.assert_any_call(str(organization.id), "ingestion")
        usage.assert_not_called()
        emit.assert_not_called()
        assert not Trace.no_workspace_objects.filter(external_id=trace_id).exists()
        assert not ObservationSpan.no_workspace_objects.filter(id=span_id).exists()
        assert _org_projects(organization) == projects_before

    def test_check_ingestion_rate_without_a_rate_limiter_returns_none(self):
        with mock.patch.dict(sys.modules, {"ee.usage.services.rate_limiter": None}):
            assert check_ingestion_rate("org-without-ee") is None

    def test_over_quota_returns_402_before_any_project_is_created(
        self, api_client, organization, workspace, ingest_limits
    ):
        _authorize(api_client, organization, workspace)
        ingest_limits.usage.return_value = SimpleNamespace(
            allowed=False, reason="Tracing limit reached"
        )
        trace_id = f"lf-quota-{uuid.uuid4().hex[:8]}"
        gen_id = f"gen-{uuid.uuid4().hex[:8]}"
        span_id = f"span-{uuid.uuid4().hex[:8]}"
        projects_before = _org_projects(organization)

        response = api_client.post(
            INGESTION_URL,
            {
                "batch": [
                    _trace_event("evt-t", trace_id, name="over-quota"),
                    _obs_event("evt-gc", "generation-create", gen_id, trace_id),
                    _obs_event("evt-gu", "generation-update", gen_id, trace_id),
                    _obs_event("evt-s", "span-create", span_id, trace_id),
                ]
            },
            format="json",
        )

        assert response.status_code == 402, response.content
        assert response.json()["code"] == "USAGE_LIMIT_EXCEEDED"
        # One trace plus two merged observations.
        ingest_limits.usage.assert_called_once_with(
            str(organization.id), "tracing_event", amount=3
        )
        ingest_limits.emit.assert_not_called()
        assert not Trace.no_workspace_objects.filter(external_id=trace_id).exists()
        assert not ObservationSpan.no_workspace_objects.filter(
            id__in=[gen_id, span_id]
        ).exists()
        assert _org_projects(organization) == projects_before
        assert not Project.no_workspace_objects.filter(
            organization=organization, name="Langfuse Ingest"
        ).exists()

    def test_clean_batch_bills_written_traces_and_spans_once(
        self, monkeypatch, api_client, organization, workspace, ingest_limits
    ):
        _observe_project(monkeypatch, organization, workspace)
        _authorize(api_client, organization, workspace)
        trace_1 = f"lf-bill-1-{uuid.uuid4().hex[:8]}"
        trace_2 = f"lf-bill-2-{uuid.uuid4().hex[:8]}"
        suffix = uuid.uuid4().hex[:8]

        response = api_client.post(
            INGESTION_URL,
            {
                "batch": [
                    _trace_event("evt-t1", trace_1, name="bill-1"),
                    _obs_event("evt-a", "span-create", f"a-{suffix}", trace_1),
                    _obs_event("evt-b", "generation-create", f"b-{suffix}", trace_1),
                    _trace_event("evt-t2", trace_2, name="bill-2"),
                    _obs_event("evt-c", "span-create", f"c-{suffix}", trace_2),
                ]
            },
            format="json",
        )

        assert response.status_code == 207, response.content
        assert response.json()["errors"] == []
        ingest_limits.emit.assert_called_once()
        billed = ingest_limits.emit.call_args.kwargs
        assert billed["organization_id"] == organization.id
        assert billed["num_traces"] == 2
        assert billed["num_spans"] == 3
        assert billed["payload_bytes"] > 0
        assert billed["source"] == "langfuse_ingestion"
        checked = ingest_limits.usage.call_args.kwargs["amount"]
        assert checked == billed["num_traces"] + billed["num_spans"]

    def test_create_and_update_of_one_generation_bill_one_span(
        self, monkeypatch, api_client, organization, workspace, ingest_limits
    ):
        _observe_project(monkeypatch, organization, workspace)
        _authorize(api_client, organization, workspace)
        trace_id = f"lf-merge-{uuid.uuid4().hex[:8]}"
        gen_id = f"gen-{uuid.uuid4().hex[:8]}"

        response = api_client.post(
            INGESTION_URL,
            {
                "batch": [
                    _trace_event("evt-t", trace_id, name="merged"),
                    _obs_event(
                        "evt-gc",
                        "generation-create",
                        gen_id,
                        trace_id,
                        startTime="2026-06-15T10:00:00Z",
                    ),
                    _obs_event(
                        "evt-gu",
                        "generation-update",
                        gen_id,
                        trace_id,
                        endTime="2026-06-15T10:00:01Z",
                    ),
                ]
            },
            format="json",
        )

        assert response.status_code == 207, response.content
        assert response.json()["errors"] == []
        assert ingest_limits.usage.call_args.kwargs["amount"] == 2
        billed = ingest_limits.emit.call_args.kwargs
        assert (billed["num_traces"], billed["num_spans"]) == (1, 1)

    def test_resent_existing_trace_with_a_span_is_billed_again(
        self, monkeypatch, api_client, organization, workspace, ingest_limits
    ):
        _observe_project(monkeypatch, organization, workspace)
        _authorize(api_client, organization, workspace)
        trace_id = f"lf-resend-{uuid.uuid4().hex[:8]}"
        suffix = uuid.uuid4().hex[:8]
        first = api_client.post(
            INGESTION_URL,
            {
                "batch": [
                    _trace_event("evt-t", trace_id, name="first"),
                    _obs_event("evt-s1", "span-create", f"s1-{suffix}", trace_id),
                ]
            },
            format="json",
        )
        assert first.status_code == 207, first.content
        ingest_limits.emit.reset_mock()

        second = api_client.post(
            INGESTION_URL,
            {
                "batch": [
                    _trace_event("evt-t-again", trace_id, name="second"),
                    _obs_event("evt-s2", "span-create", f"s2-{suffix}", trace_id),
                ]
            },
            format="json",
        )

        assert second.status_code == 207, second.content
        assert second.json()["errors"] == []
        ingest_limits.emit.assert_called_once()
        billed = ingest_limits.emit.call_args.kwargs
        assert (billed["num_traces"], billed["num_spans"]) == (1, 1)

    def test_new_trace_without_spans_bills_one_trace_once(
        self, monkeypatch, api_client, organization, workspace, ingest_limits
    ):
        _observe_project(monkeypatch, organization, workspace)
        _authorize(api_client, organization, workspace)
        trace_id = f"lf-trace-only-{uuid.uuid4().hex[:8]}"
        batch = {"batch": [_trace_event("evt-t", trace_id, name="trace-only")]}

        first = api_client.post(INGESTION_URL, batch, format="json")

        assert first.status_code == 207, first.content
        assert first.json()["errors"] == []
        assert Trace.no_workspace_objects.filter(external_id=trace_id).exists()
        ingest_limits.emit.assert_called_once()
        billed = ingest_limits.emit.call_args.kwargs
        assert (billed["num_traces"], billed["num_spans"]) == (1, 0)
        ingest_limits.emit.reset_mock()

        second = api_client.post(INGESTION_URL, batch, format="json")

        assert second.status_code == 207, second.content
        assert second.json()["errors"] == []
        ingest_limits.emit.assert_not_called()

    def test_later_update_of_a_stored_generation_bills_nothing(
        self, monkeypatch, api_client, organization, workspace, ingest_limits
    ):
        _observe_project(monkeypatch, organization, workspace)
        _authorize(api_client, organization, workspace)
        trace_id = f"lf-later-update-{uuid.uuid4().hex[:8]}"
        gen_id = f"gen-{uuid.uuid4().hex[:8]}"
        first = api_client.post(
            INGESTION_URL,
            {
                "batch": [
                    _trace_event("evt-t", trace_id, name="started"),
                    _obs_event("evt-gc", "generation-create", gen_id, trace_id),
                ]
            },
            format="json",
        )
        assert first.status_code == 207, first.content
        billed = ingest_limits.emit.call_args.kwargs
        assert (billed["num_traces"], billed["num_spans"]) == (1, 1)
        ingest_limits.emit.reset_mock()

        second = api_client.post(
            INGESTION_URL,
            {
                "batch": [
                    _obs_event(
                        "evt-gu",
                        "generation-update",
                        gen_id,
                        trace_id,
                        endTime="2026-06-15T10:00:01Z",
                    ),
                ]
            },
            format="json",
        )

        assert second.status_code == 207, second.content
        assert second.json()["errors"] == []
        assert ObservationSpan.no_workspace_objects.get(id=gen_id).end_time
        ingest_limits.emit.assert_not_called()

    def test_later_request_bills_only_its_new_span(
        self, monkeypatch, api_client, organization, workspace, ingest_limits
    ):
        _observe_project(monkeypatch, organization, workspace)
        _authorize(api_client, organization, workspace)
        trace_id = f"lf-mixed-{uuid.uuid4().hex[:8]}"
        stored_id = f"stored-{uuid.uuid4().hex[:8]}"
        new_id = f"new-{uuid.uuid4().hex[:8]}"
        first = api_client.post(
            INGESTION_URL,
            {
                "batch": [
                    _trace_event("evt-t", trace_id, name="mixed"),
                    _obs_event("evt-s1", "span-create", stored_id, trace_id),
                ]
            },
            format="json",
        )
        assert first.status_code == 207, first.content
        ingest_limits.emit.reset_mock()

        second = api_client.post(
            INGESTION_URL,
            {
                "batch": [
                    _obs_event(
                        "evt-su",
                        "span-update",
                        stored_id,
                        trace_id,
                        endTime="2026-06-15T10:00:01Z",
                    ),
                    _obs_event("evt-s2", "span-create", new_id, trace_id),
                ]
            },
            format="json",
        )

        assert second.status_code == 207, second.content
        assert second.json()["errors"] == []
        ingest_limits.emit.assert_called_once()
        billed = ingest_limits.emit.call_args.kwargs
        assert (billed["num_traces"], billed["num_spans"]) == (1, 1)

    def test_score_only_request_on_existing_trace_bills_nothing(
        self, monkeypatch, api_client, organization, workspace, ingest_limits
    ):
        _observe_project(monkeypatch, organization, workspace)
        _authorize(api_client, organization, workspace)
        trace_id = f"lf-score-only-{uuid.uuid4().hex[:8]}"
        first = api_client.post(
            INGESTION_URL,
            {
                "batch": [
                    _trace_event("evt-t", trace_id, name="scored"),
                    _obs_event(
                        "evt-s", "span-create", f"s-{uuid.uuid4().hex[:8]}", trace_id
                    ),
                ]
            },
            format="json",
        )
        assert first.status_code == 207, first.content
        ingest_limits.emit.reset_mock()
        ingest_limits.usage.reset_mock()

        second = api_client.post(
            INGESTION_URL,
            {
                "batch": [
                    {
                        "id": "evt-score",
                        "type": "score-create",
                        "body": {
                            "id": f"score-{uuid.uuid4().hex[:8]}",
                            "traceId": trace_id,
                            "name": "helpfulness",
                            "value": 0.9,
                            "dataType": "NUMERIC",
                        },
                    }
                ]
            },
            format="json",
        )

        assert second.status_code == 207, second.content
        assert second.json()["errors"] == []
        # The quota check is an upper bound; billing counts only what was written.
        assert ingest_limits.usage.call_args.kwargs["amount"] == 1
        ingest_limits.emit.assert_not_called()

    def test_failed_trace_is_not_billed_while_the_other_is(
        self, monkeypatch, api_client, organization, workspace, ingest_limits
    ):
        _observe_project(monkeypatch, organization, workspace)
        _authorize(api_client, organization, workspace)
        ok_trace = f"lf-ok-{uuid.uuid4().hex[:8]}"
        bad_trace = f"lf-bad-{uuid.uuid4().hex[:8]}"
        suffix = uuid.uuid4().hex[:8]
        store = langfuse_upsert.upsert_langfuse_trace

        def store_or_fail(*, assembled_trace, **kwargs):
            if assembled_trace["id"] == bad_trace:
                raise RuntimeError("db write failed")
            return store(assembled_trace=assembled_trace, **kwargs)

        with mock.patch(f"{_VIEW}.upsert_langfuse_trace", side_effect=store_or_fail):
            response = api_client.post(
                INGESTION_URL,
                {
                    "batch": [
                        _trace_event("evt-bad-t", bad_trace, name="bad"),
                        _obs_event(
                            "evt-bad-s", "span-create", f"bad-{suffix}", bad_trace
                        ),
                        _trace_event("evt-ok-t", ok_trace, name="ok"),
                        _obs_event("evt-ok-s", "span-create", f"ok-{suffix}", ok_trace),
                    ]
                },
                format="json",
            )

        assert response.status_code == 207, response.content
        body = response.json()
        assert {e["id"] for e in body["errors"]} == {"evt-bad-t", "evt-bad-s"}
        assert all(e["status"] == 500 for e in body["errors"])
        assert {s["id"] for s in body["successes"]} == {"evt-ok-t", "evt-ok-s"}
        billed = ingest_limits.emit.call_args.kwargs
        assert (billed["num_traces"], billed["num_spans"]) == (1, 1)

    def test_database_outage_mid_batch_still_bills_the_traces_already_written(
        self, monkeypatch, api_client, organization, workspace, ingest_limits
    ):
        _observe_project(monkeypatch, organization, workspace)
        _authorize(api_client, organization, workspace)
        ok_trace = f"lf-ok-{uuid.uuid4().hex[:8]}"
        down_trace = f"lf-down-{uuid.uuid4().hex[:8]}"
        suffix = uuid.uuid4().hex[:8]
        store = langfuse_upsert.upsert_langfuse_trace

        def store_or_go_down(*, assembled_trace, **kwargs):
            if assembled_trace["id"] == down_trace:
                raise OperationalError("database went away")
            return store(assembled_trace=assembled_trace, **kwargs)

        with mock.patch(f"{_VIEW}.upsert_langfuse_trace", side_effect=store_or_go_down):
            response = api_client.post(
                INGESTION_URL,
                {
                    "batch": [
                        # Stored first, then the database goes down.
                        _trace_event("evt-ok-t", ok_trace, name="ok"),
                        _obs_event("evt-ok-s", "span-create", f"ok-{suffix}", ok_trace),
                        _trace_event("evt-down-t", down_trace, name="down"),
                        _obs_event(
                            "evt-down-s", "span-create", f"down-{suffix}", down_trace
                        ),
                    ]
                },
                format="json",
            )

        # The view re-raises; the API exception handler answers 503.
        assert response.status_code == 503, response.content
        ingest_limits.emit.assert_called_once()
        billed = ingest_limits.emit.call_args.kwargs
        assert (billed["num_traces"], billed["num_spans"]) == (1, 1)

    def test_quota_check_failure_fails_every_event_and_stores_nothing(
        self, api_client, organization, workspace, ingest_limits
    ):
        _authorize(api_client, organization, workspace)
        ingest_limits.usage.side_effect = RuntimeError("billing unavailable")
        trace_id = f"lf-billing-down-{uuid.uuid4().hex[:8]}"
        span_id = f"span-{uuid.uuid4().hex[:8]}"
        projects_before = _org_projects(organization)

        response = api_client.post(
            INGESTION_URL,
            {
                "batch": [
                    _trace_event("evt-t", trace_id, name="billing-down"),
                    _obs_event("evt-s", "span-create", span_id, trace_id),
                ]
            },
            format="json",
        )

        assert response.status_code == 207, response.content
        body = response.json()
        assert body["successes"] == []
        assert {e["id"] for e in body["errors"]} == {"evt-t", "evt-s"}
        assert all(e["status"] == 500 for e in body["errors"])
        ingest_limits.emit.assert_not_called()
        assert not Trace.no_workspace_objects.filter(external_id=trace_id).exists()
        assert not ObservationSpan.no_workspace_objects.filter(id=span_id).exists()
        assert _org_projects(organization) == projects_before

    def test_batch_over_the_cap_is_refused_before_any_check(
        self, api_client, organization, workspace, ingest_limits
    ):
        _authorize(api_client, organization, workspace)
        batch = [
            {"id": f"evt-{i}", "type": "sdk-log", "body": {}}
            for i in range(MAX_LANGFUSE_INGESTION_BATCH + 1)
        ]

        response = api_client.post(INGESTION_URL, {"batch": batch}, format="json")

        assert response.status_code == 400, response.content
        ingest_limits.rate.assert_not_called()
        ingest_limits.usage.assert_not_called()
        ingest_limits.emit.assert_not_called()

    def test_non_scalar_observation_id_fails_only_its_trace(
        self, monkeypatch, api_client, organization, workspace, ingest_limits
    ):
        _observe_project(monkeypatch, organization, workspace)
        _authorize(api_client, organization, workspace)
        bad_trace = f"lf-dict-id-{uuid.uuid4().hex[:8]}"
        ok_trace = f"lf-scalar-id-{uuid.uuid4().hex[:8]}"

        response = api_client.post(
            INGESTION_URL,
            {
                "batch": [
                    _trace_event("evt-bad-t", bad_trace, name="dict-id"),
                    _obs_event("evt-bad-s", "span-create", {"x": 1}, bad_trace),
                    _trace_event("evt-ok-t", ok_trace, name="scalar-id"),
                    _obs_event(
                        "evt-ok-s",
                        "span-create",
                        f"ok-{uuid.uuid4().hex[:8]}",
                        ok_trace,
                    ),
                ]
            },
            format="json",
        )

        assert response.status_code == 207, response.content
        body = response.json()
        assert {e["id"] for e in body["errors"]} == {"evt-bad-t", "evt-bad-s"}
        assert all(e["status"] == 500 for e in body["errors"])
        assert {s["id"] for s in body["successes"]} == {"evt-ok-t", "evt-ok-s"}
        # The failed trace is neither checked nor billed.
        assert ingest_limits.usage.call_args.kwargs["amount"] == 2
        billed = ingest_limits.emit.call_args.kwargs
        assert (billed["num_traces"], billed["num_spans"]) == (1, 1)
