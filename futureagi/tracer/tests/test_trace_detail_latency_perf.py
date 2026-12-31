"""Regression tests for the reads a trace page saves, in the store and in PG."""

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
from tracer.services.trajectdb.client import TrajectDbClient
from tracer.services.trajectdb.trace_detail_reads import read_trace_detail
from tracer.tests._tdb_seed import seed_spans
from tracer.utils.request_authority import (
    project_queryset_for_request,
    write_access_under_lock,
)
from tracer.views.trace import TraceView


@pytest.mark.django_db
@pytest.mark.parametrize("labels, reads_scores", [((), False), (None, True)])
def test_a_trace_without_labels_to_show_reads_no_scores(
    observe_project, monkeypatch, labels, reads_scores
):
    trace_id = f"{observe_project.id}-trace"
    seed_spans(
        [
            {
                "project_id": str(observe_project.id),
                "trace_id": trace_id,
                "id": "S1",
                "name": "root-span",
                "observation_type": "llm",
                "status": "OK",
                "start_time": datetime(2026, 1, 1, tzinfo=UTC),
                "end_time": datetime(2026, 1, 1, 0, 0, 1, tzinfo=UTC),
            }
        ]
    )
    statements: list[str] = []
    query = TrajectDbClient.query

    def recorded(self, sql, *args, **kwargs):
        statements.append(sql)
        return query(self, sql, *args, **kwargs)

    monkeypatch.setattr(TrajectDbClient, "query", recorded)
    detail = read_trace_detail(
        project_ids=[str(observe_project.id)],
        trace_id=trace_id,
        annotation_label_ids_resolver=lambda _project_id: labels,
    )

    assert [span["id"] for span in detail.spans] == ["S1"]
    assert detail.annotations == ()
    assert detail.query_count == len(statements)
    assert any("model_hub_score" in sql for sql in statements) is reads_scores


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
