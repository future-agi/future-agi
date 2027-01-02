"""Tracer views require a request organization and never fall back to the
legacy ``User.organization`` FK.
"""

import uuid
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from django.db.models import Q
from rest_framework import status
from rest_framework.test import APIRequestFactory, force_authenticate

from accounts.tests.legacy_org_helpers import (
    member_of_b_with_fk_a,
    org_with_workspace,
    signed_in,
)
from model_hub.models.ai_model import AIModel
from tfc.middleware.workspace_context import clear_workspace_context
from tracer.models.project import Project
from tracer.services.clickhouse.v2.trace_detail_reads import TraceDetailRead
from tracer.services.observability_providers import ObservabilityService
from tracer.views import trace as trace_view
from tracer.views.trace import TraceView, UsersView

LIST_TRACES_URL = "/tracer/trace/list_traces_of_session/"
VOICE_CALL_DETAIL_URL = "/tracer/trace/voice_call_detail/"
USERS_URL = "/tracer/users/"


@pytest.fixture
def orgs(db):
    org_a, ws_a = org_with_workspace("Legacy Org A")
    org_b, ws_b = org_with_workspace("Working Org B")
    return org_a, ws_a, org_b, ws_b


def _observe_project(organization, workspace, name):
    return Project.no_workspace_objects.create(
        name=name,
        organization=organization,
        workspace=workspace,
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        trace_type="observe",
        metadata={},
        config=[],
    )


def _voice_detail(project_id, trace_id):
    return TraceDetailRead(
        project_id=str(project_id),
        spans=(
            {
                "id": "root",
                "project_id": str(project_id),
                "trace_id": str(trace_id),
                "parent_span_id": "",
                "name": "conversation",
                "observation_type": "conversation",
                "start_time": datetime(2026, 7, 30, tzinfo=UTC),
                "end_time": datetime(2026, 7, 30, 0, 0, 1, tzinfo=UTC),
                "latency_ms": 1000,
                "status": "OK",
                "provider": "vapi",
                "span_attributes": "{}",
                "metadata_json": "{}",
                "attrs_string": {},
                "attrs_number": {},
                "attrs_bool": {},
            },
        ),
        eval_config_ids=(),
        evals=(),
        annotations=(),
        query_count=3,
        elapsed_ms=1.0,
    )


class TestTracerHelpersRequireRequestOrganization:
    def test_get_request_organization_raises_when_missing_even_with_user_org(self):
        org_a = SimpleNamespace(id="org-a")
        org_b = SimpleNamespace(id="org-b")
        user_with_fk = SimpleNamespace(organization=org_a)

        with pytest.raises(ValueError, match="request organization is required"):
            trace_view._get_request_organization(
                SimpleNamespace(organization=None, user=user_with_fk)
            )

        with pytest.raises(ValueError, match="request organization is required"):
            trace_view._get_request_organization(SimpleNamespace(user=user_with_fk))

        resolved = trace_view._get_request_organization(
            SimpleNamespace(organization=org_b, user=user_with_fk)
        )
        assert resolved is org_b

    def test_has_verified_organization_wide_access_raises_without_request_org(
        self, monkeypatch
    ):
        org_a = SimpleNamespace(id="org-a")
        org_b = SimpleNamespace(id="org-b")
        checked = []

        def check_access(organization):
            checked.append(organization)
            return True

        missing_org_request = SimpleNamespace(
            organization=None,
            workspace=None,
            user=SimpleNamespace(
                organization=org_a,
                has_global_workspace_access=check_access,
            ),
        )

        with pytest.raises(ValueError, match="request organization is required"):
            trace_view._has_verified_organization_wide_access(missing_org_request)

        monkeypatch.setattr(trace_view, "ProjectVersion", MagicMock())
        with pytest.raises(ValueError, match="request organization is required"):
            trace_view._project_version_queryset_for_request(missing_org_request)

        assert checked == []

        valid_request = SimpleNamespace(
            organization=org_b,
            workspace=None,
            user=SimpleNamespace(
                organization=org_a,
                has_global_workspace_access=check_access,
            ),
        )
        assert trace_view._has_verified_organization_wide_access(valid_request) is True
        assert checked == [org_b]

    def test_list_traces_of_session_fails_closed_before_queries_without_request_org(
        self, monkeypatch
    ):
        org_a = SimpleNamespace(id="org-a")
        request = SimpleNamespace(
            organization=None,
            workspace=None,
            user=SimpleNamespace(id="user-1", organization=org_a),
            validated_query_data={
                "filters": [],
                "page_number": 0,
                "page_size": 10,
            },
        )
        forbidden = MagicMock(
            side_effect=AssertionError("must not query without request organization")
        )
        monkeypatch.setattr(trace_view, "_project_queryset_for_request", forbidden)
        monkeypatch.setattr(trace_view, "V2AnalyticsQueryService", forbidden)

        response = TraceView.list_traces_of_session.__wrapped__(TraceView(), request)

        assert response.status_code == status.HTTP_500_INTERNAL_SERVER_ERROR
        assert response.data["code"] == "server_error"
        forbidden.assert_not_called()

    def test_voice_call_detail_clickhouse_raises_without_request_org(self, monkeypatch):
        org_a = SimpleNamespace(id="org-a")
        project_id = str(uuid.uuid4())
        trace_id = str(uuid.uuid4())
        request = SimpleNamespace(
            organization=None,
            user=SimpleNamespace(organization=org_a),
            validated_query_data={},
        )
        sim_context = MagicMock(
            side_effect=AssertionError("must not build context without request org")
        )
        monkeypatch.setattr(
            trace_view,
            "ObservabilityService",
            SimpleNamespace(
                process_raw_logs=lambda *_a, **_kw: {},
                resolve_voice_provider=ObservabilityService.resolve_voice_provider,
            ),
        )
        monkeypatch.setattr(
            trace_view, "_simulation_context_for_voice_call", sim_context
        )

        with pytest.raises(ValueError, match="request organization is required"):
            TraceView()._voice_call_detail_clickhouse(
                request,
                trace_id,
                _voice_detail(project_id, trace_id),
                [],
            )

        sim_context.assert_not_called()

    @pytest.mark.django_db
    def test_users_view_returns_403_without_request_org_even_with_user_org(
        self, orgs, monkeypatch
    ):
        org_a, ws_a, org_b, ws_b = orgs
        user = member_of_b_with_fk_a(org_a, ws_a, org_b, ws_b)
        raw = APIRequestFactory().get(USERS_URL)
        raw.organization = None
        raw.workspace = None
        force_authenticate(raw, user=user)
        manager_cls = MagicMock(
            side_effect=AssertionError("UsersListManager must not run without org")
        )
        monkeypatch.setattr(trace_view, "UsersListManager", manager_cls)

        response = UsersView.as_view()(raw)

        assert response.status_code == status.HTTP_403_FORBIDDEN
        assert response.data["result"] == "A current organization is required."
        manager_cls.assert_not_called()


@pytest.mark.integration
@pytest.mark.api
@pytest.mark.django_db
class TestTracerHttpEndpointsFollowRequestOrganization:
    def test_http_list_traces_of_session_uses_working_org_never_legacy_fk_org(
        self, orgs, monkeypatch
    ):
        org_a, ws_a, org_b, ws_b = orgs
        project_a = _observe_project(org_a, ws_a, "Legacy Org Observe")
        project_b = _observe_project(org_b, ws_b, "Working Org Observe")
        user = member_of_b_with_fk_a(org_a, ws_a, org_b, ws_b, still_in_a=False)
        captured_orgs = []

        def fake_clickhouse_list(view_self, request, *args, **kwargs):
            captured_orgs.append(kwargs.get("org"))
            return view_self._gm.success_response(
                {"metadata": {"total_rows": 0}, "table": [], "config": []}
            )

        monkeypatch.setattr(
            TraceView, "_list_traces_of_session_clickhouse", fake_clickhouse_list
        )
        monkeypatch.setattr(trace_view, "V2AnalyticsQueryService", MagicMock)

        client = signed_in(user, org_b, ws_b)
        ok_response = client.get(LIST_TRACES_URL, {"project_id": str(project_b.id)})
        wrong_org_response = client.get(
            LIST_TRACES_URL, {"project_id": str(project_a.id)}
        )
        clear_workspace_context()

        assert ok_response.status_code == status.HTTP_200_OK, ok_response.content
        assert captured_orgs == [org_b]
        assert wrong_org_response.status_code == status.HTTP_400_BAD_REQUEST

    def test_http_voice_call_detail_passes_working_org_to_simulation_context(
        self, orgs, monkeypatch
    ):
        org_a, ws_a, org_b, ws_b = orgs
        project_b = _observe_project(org_b, ws_b, "Working Org Voice")
        user = member_of_b_with_fk_a(org_a, ws_a, org_b, ws_b, still_in_a=False)
        trace_id = str(uuid.uuid4())
        captured_org_ids = []
        captured_run_scope_qs = []

        def fake_sim_context(*, organization_id, run_scope_q, **_kwargs):
            captured_org_ids.append(organization_id)
            captured_run_scope_qs.append(run_scope_q)
            return {}

        monkeypatch.setattr(
            "tracer.views.trace.V2AnalyticsQueryService", lambda: object()
        )
        monkeypatch.setattr(
            "tracer.views.trace.read_trace_detail",
            lambda **_kwargs: _voice_detail(project_b.id, trace_id),
        )
        monkeypatch.setattr(
            "tracer.views.trace.ObservabilityService.process_raw_logs",
            lambda *_args, **_kwargs: {"recording_url": "", "call_summary": ""},
        )
        monkeypatch.setattr(
            "tracer.views.trace._simulation_context_for_voice_call",
            fake_sim_context,
        )

        response = signed_in(user, org_b, ws_b).get(
            VOICE_CALL_DETAIL_URL,
            {"trace_id": trace_id},
        )
        clear_workspace_context()

        assert response.status_code == status.HTTP_200_OK, response.content
        assert captured_org_ids == [org_b.id]
        assert len(captured_run_scope_qs) == 1
        assert isinstance(captured_run_scope_qs[0], Q)

    def test_http_users_view_uses_working_org_and_denies_removed_legacy_org(self, orgs):
        org_a, ws_a, org_b, ws_b = orgs
        user = member_of_b_with_fk_a(org_a, ws_a, org_b, ws_b, still_in_a=False)
        payload = {"table": [], "total_count": 0, "total_pages": 0}

        with patch("tracer.views.trace.UsersListManager") as manager_cls:
            manager_cls.return_value.list_payload.return_value = payload
            denied = signed_in(user, org_a, ws_a).get(USERS_URL)
            allowed = signed_in(user, org_b, ws_b).get(USERS_URL)
        clear_workspace_context()

        assert denied.status_code == status.HTTP_403_FORBIDDEN, denied.content
        assert denied.json()["code"] == "tenant_selection_unavailable"
        assert allowed.status_code == status.HTTP_200_OK, allowed.content
        manager_cls.assert_called_once()
        assert manager_cls.call_args.kwargs["organization_id"] == str(org_b.id)
