"""Mounted picker reads: authorization, enrichment, bounded paging and errors."""

from datetime import timedelta
from types import SimpleNamespace
from uuid import uuid4

import pytest
from django.urls import resolve
from django.utils import timezone
from rest_framework.test import APIRequestFactory, force_authenticate

from accounts.models.workspace import Workspace
from model_hub.services.skills_hub import runtime_reads
from model_hub.views.skills_hub_runtime import SkillFilterValuesView
from tracer.models.project import Project

pytestmark = pytest.mark.django_db
URL = "/model-hub/skills/filter-values/"


@pytest.fixture
def project(organization, workspace):
    return Project.objects.create(
        organization=organization,
        workspace=workspace,
        name="Visible",
        trace_type="observe",
        model_type="GenerativeLLM",
    )


@pytest.fixture
def query(project):
    end = timezone.now()
    return {
        "project_id": str(project.pk),
        "field": "skill.agent",
        "from": (end - timedelta(days=7)).isoformat(),
        "to": end.isoformat(),
    }


def get(user, organization, workspace, query):
    request = APIRequestFactory().get(URL, query)
    force_authenticate(request, user=user)
    request.organization, request.workspace = organization, workspace
    return resolve(URL).func(request)


def service(monkeypatch, rows):
    statements = []

    class Service:
        def execute(self, sql, params, **kwargs):
            statements.append((sql, params, kwargs))
            data = rows(params) if callable(rows) else rows
            return SimpleNamespace(row_count=len(data), data=data)

    monkeypatch.setattr(runtime_reads, "TrajectDbQueryService", Service)
    return statements


def test_route_is_shared():
    assert resolve(URL).func.view_class is SkillFilterValuesView


@pytest.mark.parametrize(
    "params",
    [
        {"field": "sql"},
        {"limit": 0},
        {"limit": 101},
        {"from": "bad"},
        {"from": "2000-01-01T00:00:00Z"},
        {"to": "2999-01-01T00:00:00Z"},
        {"field": "skill.version_id", "load_result": "failed"},
        {"unknown": "x"},
        {"cursor": "not-a-cursor"},
    ],
)
def test_invalid_queries_are_typed_before_ch(
    user, organization, workspace, query, monkeypatch, params
):
    monkeypatch.setattr(
        runtime_reads,
        "TrajectDbQueryService",
        lambda: pytest.fail("invalid read reached CH"),
    )
    response = get(user, organization, workspace, {**query, **params})
    assert response.status_code == 400, response.data
    assert response.data["code"] == "invalid_runtime_query"


def test_foreign_project_denied(
    user, organization, workspace, query, project, monkeypatch
):
    other = Workspace.objects.create(
        organization=organization, name="Other", created_by=user
    )
    project.workspace = other
    project.save(update_fields=["workspace"])
    monkeypatch.setattr(
        runtime_reads,
        "TrajectDbQueryService",
        lambda: pytest.fail("foreign read reached CH"),
    )
    response = get(user, organization, workspace, query)
    assert response.status_code == 403
    assert response.data["code"] == "project_not_readable"


def test_missing_project_does_not_widen_read(
    user, organization, workspace, query, monkeypatch
):
    statements = service(monkeypatch, [])
    query.pop("project_id")
    response = get(user, organization, workspace, query)
    assert response.status_code == 400
    assert response.data["code"] == "invalid_runtime_query"
    assert not statements


@pytest.mark.parametrize("legacy_null_workspace", [False, True])
def test_default_workspace_never_includes_another_organization(
    user,
    organization,
    workspace,
    query,
    project,
    hub_other_org_workspace,
    monkeypatch,
    legacy_null_workspace,
):
    assert workspace.is_default
    # Exercise both compatibility branches: a foreign default and a legacy
    # project with no workspace. Neither is part of this organization.
    hub_other_org_workspace.is_default = True
    hub_other_org_workspace.save(update_fields=["is_default"])
    Project.no_workspace_objects.filter(pk=project.pk).update(
        organization_id=hub_other_org_workspace.organization_id,
        workspace=None if legacy_null_workspace else hub_other_org_workspace,
    )
    statements = service(monkeypatch, [])
    response = get(user, organization, workspace, query)
    assert response.status_code == 403
    assert response.data["code"] == "project_not_readable"
    assert not statements


def test_foreign_skill_denied(user, organization, workspace, query, monkeypatch):
    monkeypatch.setattr(
        runtime_reads,
        "TrajectDbQueryService",
        lambda: pytest.fail("foreign read reached CH"),
    )
    response = get(user, organization, workspace, {**query, "skill_id": str(uuid4())})
    assert response.status_code == 404


def test_timeout_is_not_an_empty_picker(
    user, organization, workspace, query, monkeypatch
):
    from tracer.services.read_deadlines import ReadDeadlineExceeded

    def timeout(params):
        raise ReadDeadlineExceeded("private diagnostic")

    service(monkeypatch, timeout)
    response = get(user, organization, workspace, query)
    assert response.status_code == 503
    assert response.data["code"] == "runtime_read_budget_exceeded"
    assert "private diagnostic" not in str(response.data)


def test_missing_workspace_is_denied(user, organization, query):
    assert get(user, organization, None, query).status_code == 403


def publish_versions(publish_skill, make_skill_files, skill, count):
    return [
        publish_skill(
            skill, files=make_skill_files(skill.name, body=f"Procedure {number}.")
        ).version
        for number in range(count)
    ]


def loaded_versions(versions, picker_rows=()):
    """Answer the loaded-version read with these ids, the picker with rows."""

    def rows(params):
        if "loaded_version_found" in params:
            return [{"skill_version_id": str(version)} for version in versions]
        return list(picker_rows)

    return rows


def picker_statements(statements):
    return [params for _, params, _ in statements if "picker_identities" in params]


def test_loaded_version_ids_read_budget_exceeded(
    user,
    organization,
    workspace,
    query,
    hub_skill,
    publish_skill,
    make_skill_files,
    monkeypatch,
):
    from tracer.services.read_deadlines import ReadDeadlineExceeded

    publish_versions(publish_skill, make_skill_files, hub_skill, 2)
    monkeypatch.setattr(runtime_reads, "CATALOG_LIMIT", 1)

    def timeout(params):
        raise ReadDeadlineExceeded("private diagnostic")

    statements = service(monkeypatch, timeout)
    response = get(user, organization, workspace, query)
    assert response.status_code == 503
    assert response.data["code"] == "runtime_read_budget_exceeded"
    assert statements and not picker_statements(statements)


def test_cursor_expiry_is_typed(user, organization, workspace, query, monkeypatch):
    from django.core import signing

    def expired(*args, **kwargs):
        raise signing.SignatureExpired("expired")

    monkeypatch.setattr(runtime_reads.signing, "loads", expired)
    monkeypatch.setattr(
        runtime_reads,
        "TrajectDbQueryService",
        lambda: pytest.fail("expired cursor reached CH"),
    )
    response = get(user, organization, workspace, {**query, "cursor": "expired"})
    assert response.status_code == 400
    assert response.data["code"] == "invalid_runtime_query"


