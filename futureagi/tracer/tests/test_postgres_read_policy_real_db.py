"""Real-PostgreSQL qualification tests for per-statement application_postgres_reads."""

import uuid
from types import SimpleNamespace
from unittest import mock

import pytest
from django.contrib.auth import get_user_model
from django.db import connection, transaction
from rest_framework.test import APIRequestFactory, force_authenticate

from accounts.models import Organization, Workspace
from model_hub.models import AIModel
from tracer.models.project import Project
from tracer.services.clickhouse.list_request_deadline import (
    ReadDeadline,
    bounded_list_postgres_reads,
)
from tracer.services.postgres_read_policy import application_postgres_reads
from tracer.views.trace_session import (
    TraceSessionView,
    _bounded_session_list_postgres_reads,
    _read_session_filter_project_in_scope,
)

User = get_user_model()


def _create_org_and_project(suffix: str):
    org = Organization.objects.create(name=f"ReadPolicy Org {suffix}")
    user = User.objects.create_user(
        email=f"readpolicy-{suffix}@example.com",
        password="StrongPass123!",
        organization=org,
    )
    ws = Workspace.objects.create(
        name=f"ReadPolicy WS {suffix}",
        organization=org,
        is_default=True,
        created_by=user,
    )
    project = Project.objects.create(
        name=f"ReadPolicy Project {suffix}",
        organization=org,
        workspace=ws,
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        trace_type="observe",
    )
    return org, ws, project, user


@pytest.mark.django_db(transaction=True)
def test_bounded_list_postgres_reads_returns_real_rows_and_releases_tx():
    assert connection.vendor == "postgresql"
    assert connection.in_atomic_block is False

    _, _, project, _ = _create_org_and_project(uuid.uuid4().hex[:8])
    missing_id = uuid.uuid4()
    deadline = ReadDeadline.start(10_000)

    expected_ids = list(
        Project.no_workspace_objects.filter(id=project.id).values_list("id", flat=True)
    )
    expected_count = Project.no_workspace_objects.filter(id=project.id).count()

    with bounded_list_postgres_reads(deadline):
        ids = list(
            Project.no_workspace_objects.filter(id=project.id).values_list(
                "id", flat=True
            )
        )
        assert connection.in_atomic_block is False

        count = Project.no_workspace_objects.filter(id=project.id).count()
        assert connection.in_atomic_block is False

        present = Project.no_workspace_objects.filter(id=project.id).exists()
        assert connection.in_atomic_block is False

        absent = Project.no_workspace_objects.filter(id=missing_id).exists()
        assert connection.in_atomic_block is False

        fetched = Project.no_workspace_objects.get(id=project.id)
        assert connection.in_atomic_block is False

        iterated = [
            row.id for row in Project.no_workspace_objects.filter(id=project.id)
        ]
        assert connection.in_atomic_block is False

    assert ids == expected_ids == [project.id]
    assert count == expected_count == 1
    assert present is True
    assert absent is False
    assert fetched.id == project.id
    assert fetched.name == project.name
    assert iterated == [project.id]
    assert connection.in_atomic_block is False


@pytest.mark.django_db(transaction=True)
def test_bounded_session_list_postgres_reads_returns_real_rows_and_releases_tx():
    assert connection.vendor == "postgresql"
    assert connection.in_atomic_block is False

    _, _, project, _ = _create_org_and_project(uuid.uuid4().hex[:8])
    missing_id = uuid.uuid4()
    deadline = ReadDeadline.start(10_000)

    with _bounded_session_list_postgres_reads(deadline):
        ids = list(
            Project.no_workspace_objects.filter(id=project.id).values_list(
                "id", flat=True
            )
        )
        assert connection.in_atomic_block is False

        count = Project.no_workspace_objects.filter(id=project.id).count()
        assert connection.in_atomic_block is False

        present = Project.no_workspace_objects.filter(id=project.id).exists()
        assert connection.in_atomic_block is False

        absent = Project.no_workspace_objects.filter(id=missing_id).exists()
        assert connection.in_atomic_block is False

        fetched = Project.no_workspace_objects.get(id=project.id)
        assert connection.in_atomic_block is False

        iterated = [
            row.id for row in Project.no_workspace_objects.filter(id=project.id)
        ]
        assert connection.in_atomic_block is False

    assert ids == [project.id]
    assert count == 1
    assert present is True
    assert absent is False
    assert fetched.id == project.id
    assert iterated == [project.id]
    assert connection.in_atomic_block is False


@pytest.mark.django_db(transaction=True)
def test_nested_read_scope_does_not_leave_transaction_open_on_real_postgres():
    assert connection.vendor == "postgresql"
    assert connection.in_atomic_block is False

    _, _, project, _ = _create_org_and_project(uuid.uuid4().hex[:8])
    deadline = ReadDeadline.start(10_000)

    with bounded_list_postgres_reads(deadline):
        assert Project.no_workspace_objects.filter(id=project.id).exists() is True
        assert connection.in_atomic_block is False

        with application_postgres_reads(
            connection=connection,
            atomic=transaction.atomic,
            statement_timeout_ms=lambda: 5_000,
        ):
            assert Project.no_workspace_objects.filter(id=project.id).count() == 1
            assert connection.in_atomic_block is False
            fetched = Project.no_workspace_objects.get(id=project.id)
            assert fetched.id == project.id
            assert connection.in_atomic_block is False

        assert Project.no_workspace_objects.filter(id=project.id).exists() is True
        assert connection.in_atomic_block is False


@pytest.mark.django_db(transaction=True)
def test_session_filter_values_refuses_other_org_project_on_real_postgres():
    assert connection.vendor == "postgresql"
    assert connection.in_atomic_block is False

    suffix = uuid.uuid4().hex[:8]
    org_a, ws_a, project_a, user_a = _create_org_and_project(f"a-{suffix}")
    org_b, ws_b, project_b, _ = _create_org_and_project(f"b-{suffix}")

    factory = APIRequestFactory()
    drf_request = factory.get(
        "/tracer/trace-session/get_session_filter_values/",
        {"project_id": str(project_b.id), "column": "session_id"},
    )
    drf_request.organization = org_a
    drf_request.workspace = ws_a
    force_authenticate(drf_request, user=user_a)

    view = TraceSessionView.as_view({"get": "get_session_filter_values"})
    with mock.patch(
        "tracer.views.trace_session.V2AnalyticsQueryService",
        side_effect=AssertionError(
            "ClickHouse must not be queried for unauthorized project"
        ),
    ):
        response = view(drf_request)

    assert response.status_code == 400
    assert "Project not found" in str(response.data)
    assert connection.in_atomic_block is False

    # Own project is authorized; other org's project is refused.
    own_request = SimpleNamespace(
        user=user_a, organization=org_a, workspace=ws_a
    )
    assert (
        _read_session_filter_project_in_scope(
            request=own_request,
            project_id=str(project_a.id),
            deadline=ReadDeadline.start(10_000),
        )
        is True
    )
    assert (
        _read_session_filter_project_in_scope(
            request=own_request,
            project_id=str(project_b.id),
            deadline=ReadDeadline.start(10_000),
        )
        is False
    )
    assert connection.in_atomic_block is False
