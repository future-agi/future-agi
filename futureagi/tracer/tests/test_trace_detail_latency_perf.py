"""Regression tests for trace-detail ClickHouse index pruning and PG admission reads."""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
from django.db import connection, transaction
from django.test.utils import CaptureQueriesContext
from rest_framework.exceptions import PermissionDenied

from accounts.models.organization_membership import OrganizationMembership
from accounts.models.workspace import WorkspaceMembership
from model_hub.models.develop_annotations import AnnotationsLabels
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles
from tracer.services.trajectdb.trace_detail_reads import read_trace_detail
from tracer.utils.request_authority import (
    project_queryset_for_request,
    write_access_under_lock,
)
from tracer.views.trace import TraceView


class _RecordingAnalytics:
    def __init__(self, responses: list[list[dict]]):
        self.responses = list(responses)
        self.calls: list[tuple[str, dict, dict]] = []

    def execute_ch_query(self, query, params=None, *, timeout_ms=None, settings=None):
        self.calls.append((query, dict(params or {}), dict(settings or {})))
        rows = self.responses.pop(0) if self.responses else []
        return SimpleNamespace(data=rows, complete=True)


def _sample_identity_row(project_id: str, trace_id: str = "T1") -> dict:
    return {
        "project_id": project_id,
        "trace_id": trace_id,
        "span_id": "S1",
        "start_time": datetime(2026, 1, 1, tzinfo=UTC),
        "latest_is_deleted": 0,
        "latest_version": 1,
        "has_superseded_rows": 0,
    }


def _sample_span_row(project_id: str, trace_id: str = "T1") -> dict:
    return {
        "id": "S1",
        "trace_id": trace_id,
        "parent_span_id": None,
        "name": "root-span",
        "observation_type": "llm",
        "start_time": datetime(2026, 1, 1, tzinfo=UTC),
        "end_time": datetime(2026, 1, 1, 0, 0, 1, tzinfo=UTC),
        "input": '{"q": "hi"}',
        "output": '{"a": "ok"}',
        "model": "gpt-4o",
        "latency_ms": 120,
        "prompt_tokens": 10,
        "completion_tokens": 5,
        "total_tokens": 15,
        "cost": 0.001,
        "status": "OK",
        "status_message": None,
        "tags": "[]",
        "span_events": "[]",
        "provider": "openai",
        "span_attributes": "{}",
        "project_version_id": None,
        "custom_eval_config_id": None,
        "trace_session_id": None,
        "metadata_json": "{}",
        "attrs_string": {},
        "attrs_number": {},
        "attrs_bool": {},
    }


@pytest.mark.unit
class TestClickHouseKeyPruningAndSettings:


    def test_read_trace_detail_skips_clickhouse_annotation_query_on_empty_label_list(
        self,
    ):
        analytics = _RecordingAnalytics(
            [[_sample_identity_row("P1")], [_sample_span_row("P1")]]
        )
        detail = read_trace_detail(
            analytics=analytics,
            project_ids=["P1"],
            trace_id="T1",
            annotation_label_ids_resolver=lambda _pid: (),
        )
        assert detail.query_count == 2
        assert detail.annotations == ()
        assert len(analytics.calls) == 2
        assert all("model_hub_score" not in call[0] for call in analytics.calls)


def _numeric_label(name, organization, workspace, *, deleted=False):
    from model_hub.models.choices import AnnotationTypeChoices

    return AnnotationsLabels.no_workspace_objects.create(
        name=name,
        type=AnnotationTypeChoices.NUMERIC.value,
        organization=organization,
        workspace=workspace,
        deleted=deleted,
        settings={"min": 0, "max": 1, "step_size": 0.1, "display_type": "slider"},
    )


@pytest.mark.django_db
@pytest.mark.integration
class TestRequestAuthorityQueryDeduplication:
    def test_owner_workspace_admission_queries_org_membership_once(
        self, user, organization, workspace
    ):
        req = SimpleNamespace(
            user=user, organization=organization, workspace=workspace, method="GET"
        )
        view = TraceView()
        view.action = "retrieve"

        with CaptureQueriesContext(connection) as queries:
            view.check_permissions(req)

        org_mem_queries = [
            q["sql"]
            for q in queries.captured_queries
            if '"accounts_organization_membership"' in q["sql"]
        ]
        assert len(org_mem_queries) == 1

    def test_member_workspace_admission_queries_org_and_workspace_membership_once(
        self, user, organization, workspace
    ):
        OrganizationMembership.no_workspace_objects.filter(
            user=user, organization=organization
        ).update(level=Level.MEMBER, role=OrganizationRoles.MEMBER)
        WorkspaceMembership.no_workspace_objects.filter(
            user=user, workspace=workspace
        ).update(level=Level.WORKSPACE_VIEWER, role=OrganizationRoles.WORKSPACE_VIEWER)

        req = SimpleNamespace(
            user=user, organization=organization, workspace=workspace, method="GET"
        )
        view = TraceView()
        view.action = "retrieve"

        with CaptureQueriesContext(connection) as queries:
            view.check_permissions(req)

        org_mem_queries = [
            q["sql"]
            for q in queries.captured_queries
            if '"accounts_organization_membership"' in q["sql"]
        ]
        ws_mem_queries = [
            q["sql"]
            for q in queries.captured_queries
            if '"accounts_workspacemembership"' in q["sql"]
        ]
        assert len(org_mem_queries) == 1
        assert len(ws_mem_queries) == 1

    def test_no_workspace_owner_read_reuses_admitted_decision_in_scope_query(
        self, user, organization, project
    ):
        req = SimpleNamespace(
            user=user, organization=organization, workspace=None, method="GET"
        )
        view = TraceView()
        view.action = "retrieve"
        view.check_permissions(req)

        with CaptureQueriesContext(connection) as queries:
            ids = list(project_queryset_for_request(req).values_list("id", flat=True))

        assert project.id in ids
        membership_queries = [
            q["sql"]
            for q in queries.captured_queries
            if '"accounts_organization_membership"' in q["sql"]
            or '"accounts_user"' in q["sql"]
        ]
        assert membership_queries == []

    def test_revoked_membership_still_denied_across_checks_and_under_write_lock(
        self, user, organization, workspace
    ):
        from accounts.models.user import scoped_membership_read_memo

        req = SimpleNamespace(
            user=user, organization=organization, workspace=workspace, method="POST"
        )
        view = TraceView()
        view.action = "create"
        view.check_permissions(req)

        OrganizationMembership.no_workspace_objects.filter(
            user=user, organization=organization
        ).update(is_active=False)

        with pytest.raises(PermissionDenied):
            view.check_permissions(req)

        with scoped_membership_read_memo():
            # Prime memo with another org, then verify write_access_under_lock
            # ignores any surrounding memo and reads live rows under FOR SHARE.
            assert user.get_membership(organization) is None
            with transaction.atomic():
                assert write_access_under_lock(req) is False
