import inspect
import re
import sys
import uuid
from datetime import timedelta
from unittest.mock import Mock

import pytest
from clickhouse_driver.errors import ServerException
from django.urls import get_resolver
from django.utils import timezone
from rest_framework import status

from accounts.authentication import APIKeyAuthentication
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.workspace import Workspace, WorkspaceMembership
from accounts.no_workspace_access import NO_WORKSPACE_ACCESS_CODE
from model_hub.models.ai_model import AIModel
from model_hub.models.evals_metric import EvalTemplate
from tfc.constants.levels import Level
from tracer.models.custom_eval_config import CustomEvalConfig
from tracer.models.observation_span import EvalLogger, ObservationSpan
from tracer.models.project import Project
from tracer.models.project_version import ProjectVersion
from tracer.models.trace import Trace
from tracer.models.trace_session import TraceSession
from tracer.models.why import RESCORE_CONFIG_KEY


def make_same_org_other_workspace_trace(organization, user, *, trace_type="experiment"):
    suffix = uuid.uuid4().hex[:8]
    other_workspace = Workspace.objects.create(
        name=f"Other Trace Workspace {suffix}",
        organization=organization,
        is_active=True,
        created_by=user,
    )
    other_project = Project.objects.create(
        name=f"Other Trace Project {suffix}",
        organization=organization,
        workspace=other_workspace,
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        trace_type=trace_type,
        metadata={},
    )
    other_project_version = ProjectVersion.objects.create(
        project=other_project,
        name=f"Other Trace Run {suffix}",
        version="v1",
        metadata={},
        config=[],
    )
    other_session = TraceSession.objects.create(
        project=other_project,
        name=f"Other Trace Session {suffix}",
    )
    other_trace = Trace.objects.create(
        project=other_project,
        project_version=other_project_version,
        session=other_session if trace_type == "observe" else None,
        name=f"Other Trace {suffix}",
        input={"prompt": "hidden"},
        output={"response": "hidden"},
        tags=["hidden"],
    )
    other_span = ObservationSpan.objects.create(
        id=f"other_trace_span_{suffix}",
        project=other_project,
        project_version=other_project_version,
        trace=other_trace,
        name="Other Trace Span",
        observation_type="llm",
        start_time=timezone.now() - timedelta(seconds=3),
        end_time=timezone.now(),
        latency_ms=250,
        cost=0.02,
        status="OK",
    )
    return (
        other_workspace,
        other_project,
        other_project_version,
        other_session,
        other_trace,
        other_span,
    )


@pytest.mark.integration
@pytest.mark.api
@pytest.mark.django_db
class TestTraceWorkspaceScopeAPI:
    def test_create_rejects_same_org_other_workspace_project(
        self, auth_client, organization, user
    ):
        _, other_project, other_project_version, _, _, _ = (
            make_same_org_other_workspace_trace(organization, user)
        )

        response = auth_client.post(
            "/tracer/trace/",
            {
                "project": str(other_project.id),
                "project_version": str(other_project_version.id),
                "name": "Cross Workspace Trace",
                "input": {"prompt": "cross"},
                "output": {"response": "cross"},
            },
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert not Trace.no_workspace_objects.filter(
            project=other_project,
            name="Cross Workspace Trace",
        ).exists()

    def test_patch_rejects_same_org_other_workspace_project(
        self, auth_client, organization, user, trace
    ):
        _, other_project, _, _, _, _ = make_same_org_other_workspace_trace(
            organization, user
        )

        response = auth_client.patch(
            f"/tracer/trace/{trace.id}/",
            {"project": str(other_project.id)},
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        trace.refresh_from_db()
        assert trace.project_id != other_project.id

    def test_update_tags_rejects_same_org_other_workspace_trace_without_mutating(
        self, auth_client, organization, user
    ):
        _, _, _, _, other_trace, _ = make_same_org_other_workspace_trace(
            organization, user
        )

        response = auth_client.patch(
            f"/tracer/trace/{other_trace.id}/tags/",
            {"tags": ["leaked"]},
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        other_trace.refresh_from_db()
        assert other_trace.tags == ["hidden"]

    def test_custom_actions_reject_same_org_other_workspace_project_or_run(
        self, auth_client, organization, user
    ):
        _, other_project, other_project_version, _, other_trace, _ = (
            make_same_org_other_workspace_trace(
                organization, user, trace_type="observe"
            )
        )

        list_response = auth_client.get(
            "/tracer/trace/list_traces/",
            {"project_version_id": str(other_project_version.id)},
        )
        index_response = auth_client.get(
            "/tracer/trace/get_trace_id_by_index/",
            {
                "project_version_id": str(other_project_version.id),
                "trace_id": str(other_trace.id),
            },
        )
        observe_index_response = auth_client.get(
            "/tracer/trace/get_trace_id_by_index_observe/",
            {
                "project_id": str(other_project.id),
                "trace_id": str(other_trace.id),
            },
        )
        export_response = auth_client.get(
            "/tracer/trace/get_trace_export_data/",
            {"project_id": str(other_project.id)},
        )
        eval_names_response = auth_client.get(
            "/tracer/trace/get_eval_names/",
            {"project_id": str(other_project.id)},
        )
        graph_response = auth_client.post(
            "/tracer/trace/get_graph_methods/",
            {
                "project_id": str(other_project.id),
                "property": "Average",
                "filters": [],
                "interval": "day",
                "req_data_config": {"type": "SYSTEM_METRIC", "id": "latency"},
            },
            format="json",
        )
        agent_graph_response = auth_client.get(
            "/tracer/trace/agent_graph/",
            {"project_id": str(other_project.id)},
        )
        compare_response = auth_client.post(
            "/tracer/trace/compare_traces/",
            {
                "project_version_ids": [str(other_project_version.id)],
                "index": 0,
            },
            format="json",
        )

        assert list_response.status_code == status.HTTP_400_BAD_REQUEST
        assert index_response.status_code == status.HTTP_400_BAD_REQUEST
        assert observe_index_response.status_code == status.HTTP_400_BAD_REQUEST
        assert export_response.status_code == status.HTTP_400_BAD_REQUEST
        assert eval_names_response.status_code == status.HTTP_400_BAD_REQUEST
        assert graph_response.status_code == status.HTTP_400_BAD_REQUEST
        assert agent_graph_response.status_code == status.HTTP_400_BAD_REQUEST
        assert compare_response.status_code == status.HTTP_200_OK
        assert compare_response.data["result"]["total_traces"] == 0
        assert compare_response.data["result"]["trace_comparison"] == {}

    @pytest.mark.parametrize("level", [Level.MEMBER, Level.ADMIN, Level.OWNER])
    def test_eval_options_without_workspace_follow_org_membership(
        self,
        api_client,
        user,
        organization,
        observe_project,
        eval_template,
        level,
        monkeypatch,
    ):
        login = api_client.post(
            "/accounts/token/",
            {"email": user.email, "password": "testpassword123"},
            format="json",
        )
        assert login.status_code == status.HTTP_200_OK
        api_client.credentials(
            HTTP_AUTHORIZATION=f"Bearer {login.data['access']}",
            HTTP_X_ORGANIZATION_ID=str(organization.pk),
        )
        OrganizationMembership.no_workspace_objects.filter(
            user=user, organization=organization
        ).update(level=level)
        monkeypatch.setattr(
            APIKeyAuthentication, "_get_user_default_workspace", lambda *_, **__: None
        )
        eval_template.config = {"output": "Pass/Fail"}
        eval_template.choices = ["Passed", "Failed"]
        eval_template.save(update_fields=["config", "choices"])
        selected, other = [
            CustomEvalConfig.objects.create(
                name=name, project=observe_project, eval_template=eval_template
            )
            for name in ("Selected", "Other")
        ]
        catalog = Mock()
        lookup = catalog.return_value.get_eval_config_ids_with_data_ch
        lookup.return_value = [str(selected.pk), str(other.pk)]
        monkeypatch.setattr("tracer.views.trace.V2AnalyticsQueryService", catalog)
        # No workspace resolves: the caller holds no seat, and none is chosen.
        WorkspaceMembership.no_workspace_objects.filter(user=user).update(
            is_active=False
        )

        response = api_client.get(
            "/tracer/trace/get_eval_names/",
            {"project_id": str(observe_project.pk), "eval_id": str(selected.pk)},
        )
        if level == Level.MEMBER:
            # Below Admin with no seat: refused before the view runs.
            assert response.status_code == status.HTTP_403_FORBIDDEN, response.content
            assert response.json()["code"] == NO_WORKSPACE_ACCESS_CODE
            catalog.assert_not_called()
            return

        assert response.status_code == status.HTTP_200_OK, response.content
        lookup.assert_called_once_with(
            str(observe_project.pk),
            candidate_config_ids=[str(selected.pk)],
            window_days=None,
        )
        assert response.json() == {
            "status": True,
            "result": [
                {
                    "id": str(selected.pk),
                    "name": selected.name,
                    "output_type": "Pass/Fail",
                    "choices": ["Passed", "Failed"],
                }
            ],
        }

    def test_eval_names_leave_out_a_rescore_copy(
        self, auth_client, observe_project, eval_template, monkeypatch
    ):
        """A Why re-score's pinned copy of an eval has results in the project,
        and still is not offered as one of the project's evals."""
        eval_template.config = {"output": "Pass/Fail"}
        eval_template.choices = ["Passed", "Failed"]
        eval_template.save(update_fields=["config", "choices"])
        own = CustomEvalConfig.objects.create(
            name="Helpfulness", project=observe_project, eval_template=eval_template
        )
        copy = CustomEvalConfig.objects.create(
            name="Helpfulness · old v2 · re-score 1a2b3c4d",
            project=observe_project,
            eval_template=eval_template,
            config={RESCORE_CONFIG_KEY: {"side": "old"}},
        )
        catalog = Mock()
        lookup = catalog.return_value.get_eval_config_ids_with_data_ch
        # ClickHouse holds results for both, as a finished re-score leaves them.
        lookup.return_value = [str(own.pk), str(copy.pk)]
        monkeypatch.setattr("tracer.views.trace.V2AnalyticsQueryService", catalog)

        response = auth_client.get(
            "/tracer/trace/get_eval_names/",
            {"project_id": str(observe_project.pk)},
        )
        by_id = auth_client.get(
            "/tracer/trace/get_eval_names/",
            {"project_id": str(observe_project.pk), "eval_id": str(copy.pk)},
        )

        assert response.status_code == status.HTTP_200_OK, response.content
        assert [row["id"] for row in response.json()["result"]] == [str(own.pk)]
        # Asked for by id, the copy is not found either: ClickHouse is asked
        # about the project's own eval only, once.
        assert by_id.status_code == status.HTTP_200_OK, by_id.content
        assert by_id.json()["result"] == []
        lookup.assert_called_once_with(
            str(observe_project.pk),
            candidate_config_ids=[str(own.pk)],
            window_days=None,
        )

    def test_eval_names_eval_ref_matches_config_or_template_id(
        self,
        auth_client,
        organization,
        workspace,
        observe_project,
        eval_template,
        monkeypatch,
    ):
        """eval_ref takes a config id or a template id; only configs with
        data come back and ClickHouse is asked about the matching ones only."""
        eval_template.config = {"output": "Pass/Fail"}
        eval_template.choices = ["Passed", "Failed"]
        eval_template.save(update_fields=["config", "choices"])
        other_template = EvalTemplate.objects.create(
            name="Other Eval Template",
            description="Another test evaluation template",
            organization=organization,
            workspace=workspace,
            config={"output": "Pass/Fail"},
            choices=["Passed", "Failed"],
        )
        c1, c2, no_data = [
            CustomEvalConfig.objects.create(
                name=name, project=observe_project, eval_template=eval_template
            )
            for name in ("toxicity_23_Dec_2026", "toxicity_24_Dec_2026", "No data")
        ]
        other = CustomEvalConfig.objects.create(
            name="Other", project=observe_project, eval_template=other_template
        )
        catalog = Mock()
        lookup = catalog.return_value.get_eval_config_ids_with_data_ch
        lookup.return_value = [str(c1.pk), str(c2.pk), str(other.pk)]
        monkeypatch.setattr("tracer.views.trace.V2AnalyticsQueryService", catalog)

        def eval_names(eval_ref):
            return auth_client.get(
                "/tracer/trace/get_eval_names/",
                {"project_id": str(observe_project.pk), "eval_ref": eval_ref},
            )

        by_template = eval_names(str(eval_template.pk))
        by_config = eval_names(str(c1.pk))
        unknown = eval_names(str(uuid.uuid4()))
        invalid = eval_names("not-a-uuid")

        assert by_template.status_code == status.HTTP_200_OK, by_template.content
        assert {row["id"] for row in by_template.json()["result"]} == {
            str(c1.pk),
            str(c2.pk),
        }
        assert by_config.status_code == status.HTTP_200_OK, by_config.content
        assert [row["id"] for row in by_config.json()["result"]] == [str(c1.pk)]
        assert unknown.status_code == status.HTTP_200_OK, unknown.content
        assert unknown.json()["result"] == []
        assert invalid.status_code == status.HTTP_400_BAD_REQUEST
        asked = [
            set(call.kwargs["candidate_config_ids"]) for call in lookup.call_args_list
        ]
        assert asked == [
            {str(c1.pk), str(c2.pk), str(no_data.pk)},
            {str(c1.pk)},
        ]

    def test_get_properties_returns_graph_property_catalog(self, auth_client):
        response = auth_client.get("/tracer/trace/get_properties/")

        assert response.status_code == status.HTTP_200_OK
        assert "Average" in response.data["result"]
        assert "P95" in response.data["result"]

    def test_agent_graph_preserves_sanitized_500_without_pg_fallback(
        self, auth_client, project, monkeypatch
    ):
        # Post-migration contract (DECISIONS #027): agent_graph is CH-only.
        # The legacy "CH fails → silently rebuild graph from PG" path was
        # removed because PG is no longer the source of truth — falling back
        # would return a partial graph that operators wrongly trust. Programming
        # failures now preserve the sanitized 500 boundary instead of silently
        # degrading or exposing private query details.
        # The public endpoint now schedules exact CH aggregation out of band.
        # Patch the view's CH service boundary so this remains an HTTP error
        # classification test rather than accidentally exercising eager-task
        # wrappers used only by the Django test settings.
        monkeypatch.setattr(
            "tracer.views.trace.fetch_agent_graph_ch",
            lambda *args, **kwargs: (_ for _ in ()).throw(RuntimeError("ch down")),
        )

        # AST-walk guard (per codex P2 findings 2026-05-25 and 2026-05-26):
        # asserting "got 400" is necessary but not sufficient — a future
        # regression could re-introduce the PG-fallback helper, have it ALSO
        # error, and still hand the operator a 400. The contract is "PG
        # fallback is never called from agent_graph". We assert this
        # statically by walking the function's bytecode and rejecting calls
        # to ANY name that pattern-matches a PG-fallback path. Catches:
        #   • direct call: _build_agent_graph_pg(...)
        #   • aliased call: _pg_agent_graph_fallback(...) or _agent_graph_pg(...)
        #   • module-attr call: trace_helpers._build_agent_graph_pg(...)
        # Stays robust against tracer.views.trace circular-import path at
        # test setup time that defeated a runtime-sentinel approach.
        _ = get_resolver().reverse_dict  # forces URL conf + view imports

        trace_module = sys.modules["tracer.views.trace"]
        agent_graph_fn = trace_module.TraceView.agent_graph
        src = inspect.getsource(agent_graph_fn)

        # Forbid ANY identifier matching a PG-fallback pattern. The check is
        # over the function source so aliases and module-prefixed calls are
        # caught equally — re.search rather than substring to allow word-
        # boundary detection.
        forbidden = [
            r"\b_build_agent_graph_pg\b",
            r"\b_agent_graph_pg\b",
            r"\b_pg_agent_graph\w*\b",
            r"\b_fallback_to_pg\b",
            r"\bagent_graph_pg_fallback\b",
        ]
        for pat in forbidden:
            assert not re.search(pat, src), (
                f"PG-fallback identifier {pat!r} appears in agent_graph view "
                f"source. Post-D-027 contract: agent_graph is CH-only. Remove "
                f"any PG-fallback invocation in tracer/views/trace.py::agent_graph."
            )

        response = auth_client.get(
            "/tracer/trace/agent_graph/",
            {"project_id": str(project.id)},
        )

        assert response.status_code == status.HTTP_500_INTERNAL_SERVER_ERROR, (
            f"expected 500 when CH fails (no PG fallback); got {response.status_code}: "
            f"{getattr(response, 'data', None)!r}"
        )
        # Diagnostic must mention agent_graph so operators can route the alert.
        body = getattr(response, "data", {}) or {}
        message = (body.get("message") or body.get("detail") or "").lower()
        assert "agent graph" in message, (
            f"diagnostic must identify the failing endpoint; got {body!r}"
        )
        assert "ch down" not in str(body)

    @pytest.mark.parametrize(
        ("failure", "expected_status"),
        [
            (
                ServerException("secret timeout stack", 159),
                status.HTTP_503_SERVICE_UNAVAILABLE,
            ),
            (
                ServerException("secret unknown identifier", 47),
                status.HTTP_500_INTERNAL_SERVER_ERROR,
            ),
            (
                ServerException("secret unknown table", 60),
                status.HTTP_500_INTERNAL_SERVER_ERROR,
            ),
            (
                ServerException("secret syntax error", 62),
                status.HTTP_500_INTERNAL_SERVER_ERROR,
            ),
        ],
    )
    def test_agent_graph_classifies_clickhouse_failures_without_leaking_details(
        self,
        auth_client,
        project,
        monkeypatch,
        failure,
        expected_status,
    ):
        monkeypatch.setattr(
            "tracer.views.trace.fetch_agent_graph_ch",
            lambda *args, **kwargs: (_ for _ in ()).throw(failure),
        )

        response = auth_client.get(
            "/tracer/trace/agent_graph/",
            {"project_id": str(project.id)},
        )

        assert response.status_code == expected_status
        rendered = str(response.data)
        assert "secret" not in rendered
        assert "unknown identifier" not in rendered
        assert "unknown table" not in rendered
        assert "syntax error" not in rendered

    def test_generic_delete_cascades_trace_spans_and_eval_logs(
        self, auth_client, trace, observation_span, custom_eval_config
    ):
        eval_log = EvalLogger.objects.create(
            trace=trace,
            observation_span=observation_span,
            custom_eval_config=custom_eval_config,
            output_float=0.8,
        )

        response = auth_client.delete(f"/tracer/trace/{trace.id}/")

        assert response.status_code == status.HTTP_204_NO_CONTENT
        trace.refresh_from_db()
        observation_span.refresh_from_db()
        eval_log.refresh_from_db()
        assert trace.deleted is True
        assert observation_span.deleted is True
        assert eval_log.deleted is True
