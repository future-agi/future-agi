"""Rows read under the per-statement release path, against a real PostgreSQL."""

import pytest
from django.contrib.auth import get_user_model
from django.db import connection, transaction

from tracer.services.postgres_read_policy import application_postgres_reads


def _scope(release):
    return application_postgres_reads(
        connection=connection,
        atomic=transaction.atomic,
        check_request=lambda: 1000,
        release_after_statement=release,
    )


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("release", [False, True])
def test_raw_select_rows_survive(release):
    with _scope(release):
        with connection.cursor() as cur:
            cur.execute("SELECT 7 AS a, 'x' AS b UNION ALL SELECT 8, 'y'")
            rows = cur.fetchall()
    assert rows == [(7, "x"), (8, "y")]


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("release", [False, True])
def test_orm_count_and_list_survive(release):
    User = get_user_model()
    with _scope(release):
        n = User.objects.count()
        ids = list(User.objects.values_list("pk", flat=True)[:5])
    assert isinstance(n, int)
    assert len(ids) == min(n, 5)


@pytest.mark.django_db(transaction=True)
def test_release_path_leaves_no_transaction_or_setting_behind():
    with connection.cursor() as cur:
        cur.execute("SELECT current_setting('statement_timeout')")
        before = cur.fetchone()[0]
    with _scope(True):
        with connection.cursor() as cur:
            cur.execute("SELECT current_setting('statement_timeout')")
            inside = cur.fetchone()[0]
        assert not connection.in_atomic_block
    with connection.cursor() as cur:
        cur.execute("SELECT current_setting('statement_timeout')")
        after = cur.fetchone()[0]
    assert inside == "0"
    assert after == before


# The Observe list and session list views run their ORM reads inside these two
# scopes. Each test below is transactional so the per-statement path (which is
# skipped inside an outer atomic block) is the one exercised.


def _list_scope(deadline):
    from tracer.services.clickhouse.list_request_deadline import (
        bounded_list_postgres_reads,
    )

    return bounded_list_postgres_reads(deadline)


def _session_scope(deadline):
    from tracer.views.trace_session import _bounded_session_list_postgres_reads

    return _bounded_session_list_postgres_reads(deadline)


def _deadline():
    from tracer.services.clickhouse.read_budget import ReadDeadline

    return ReadDeadline.start(30_000)


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize(
    "scope", [_list_scope, _session_scope], ids=["observe_list", "session_list"]
)
def test_view_scopes_return_the_same_rows_as_outside(scope, observe_project):
    import uuid

    from tracer.models.project import Project

    projects = Project.no_workspace_objects
    missing_id = uuid.uuid4()

    expected_ids = sorted(projects.values_list("id", flat=True))
    expected_count = projects.count()
    assert observe_project.id in expected_ids

    with scope(_deadline()):
        present = projects.filter(id=observe_project.id).exists()
        assert not connection.in_atomic_block
        absent = projects.filter(id=missing_id).exists()
        count = projects.count()
        ids = sorted(projects.values_list("id", flat=True))
        loaded = projects.get(id=observe_project.id)
        iterated = sorted(p.id for p in projects.all())
        with pytest.raises(Project.DoesNotExist):
            projects.get(id=missing_id)
        assert not connection.in_atomic_block

    assert present is True
    assert absent is False
    assert count == expected_count
    assert ids == expected_ids
    assert loaded.id == observe_project.id
    assert loaded.name == observe_project.name
    assert iterated == expected_ids


def _other_org_project():
    from accounts.models import Organization
    from accounts.models.workspace import Workspace
    from model_hub.models.ai_model import AIModel
    from tracer.models.project import Project

    other_org = Organization.objects.create(name="Other Org")
    other_workspace = Workspace.objects.create(
        name="Other Workspace",
        organization=other_org,
        is_default=True,
        is_active=True,
    )
    return Project.no_workspace_objects.create(
        name="Other Org Observe Project",
        organization=other_org,
        workspace=other_workspace,
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        trace_type="observe",
    )


def _session_filter_request(*, user, organization, workspace, project_id):
    from types import SimpleNamespace

    return SimpleNamespace(
        method="GET",
        data={},
        query_params={"project_id": str(project_id), "column": "session_id"},
        user=user,
        organization=organization,
        workspace=workspace,
    )


@pytest.mark.django_db(transaction=True)
def test_session_filter_project_check_refuses_another_org(
    user, organization, workspace, observe_project
):
    from tracer.views.trace_session import _read_session_filter_project_in_scope

    other_project = _other_org_project()
    assert other_project.organization_id != organization.id

    def allowed(project_id):
        request = _session_filter_request(
            user=user,
            organization=organization,
            workspace=workspace,
            project_id=project_id,
        )
        return _read_session_filter_project_in_scope(
            request=request, project_id=str(project_id), deadline=_deadline()
        )

    assert allowed(observe_project.id) is True
    assert allowed(other_project.id) is False
    assert not connection.in_atomic_block


@pytest.mark.django_db(transaction=True)
def test_session_filter_values_for_another_org_project_is_not_found(
    monkeypatch, user, organization, workspace, observe_project
):
    from tracer.views import trace_session as trace_session_view

    other_project = _other_org_project()

    class Analytics:
        def execute_ch_query(self, *_args, **_kwargs):
            pytest.fail("ClickHouse must not be read for another org's project")

    monkeypatch.setattr(trace_session_view, "V2AnalyticsQueryService", Analytics)

    request = _session_filter_request(
        user=user,
        organization=organization,
        workspace=workspace,
        project_id=other_project.id,
    )
    response = trace_session_view.TraceSessionView().get_session_filter_values(request)

    assert response.status_code == 400
    assert "Project not found" in str(response.data)


@pytest.mark.django_db(transaction=True)
def test_nested_scope_inside_release_path_preserves_rows_and_leaves_no_open_transaction():
    with connection.cursor() as cur:
        cur.execute("SELECT current_setting('statement_timeout')")
        before = cur.fetchone()[0]

    with _scope(True):
        with application_postgres_reads(
            connection=connection,
            atomic=transaction.atomic,
            check_request=lambda: 1000,
            statement_timeout_ms=lambda: 2500,
            read_only=True,
        ):
            with connection.cursor() as cur:
                cur.execute("SELECT 11 AS a, current_setting('statement_timeout')")
                inner_row = cur.fetchone()
            assert not connection.in_atomic_block
        with connection.cursor() as cur:
            cur.execute("SELECT 22 AS b, current_setting('statement_timeout')")
            outer_row = cur.fetchone()
        assert not connection.in_atomic_block

    with connection.cursor() as cur:
        cur.execute("SELECT current_setting('statement_timeout')")
        after = cur.fetchone()[0]

    assert inner_row == (11, "2500ms")
    assert outer_row == (22, "0")
    assert after == before
