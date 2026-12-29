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
from tracer.tests.test_skill_filters import assert_skill_span_source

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
        def execute_ch_query(self, sql, params, **kwargs):
            statements.append((sql, params, kwargs))
            data = rows(params) if callable(rows) else rows
            return SimpleNamespace(row_count=len(data), data=data)

    monkeypatch.setattr(runtime_reads, "V2AnalyticsQueryService", Service)
    return statements


def test_route_is_shared():
    assert resolve(URL).func.view_class is SkillFilterValuesView


@pytest.mark.parametrize(
    "field",
    [
        "skill.name",
        "skill.version_id",
        "skill.agent",
        "skill.service",
        "skill.requested_label",
        "skill.context_id",
    ],
)
def test_first_day_empty(user, organization, workspace, query, monkeypatch, field):
    service(monkeypatch, [])
    response = get(user, organization, workspace, {**query, "field": field})
    assert response.status_code == 200, response.data
    assert response.data["result"] == {
        "values": [],
        "next_cursor": None,
        "truncated": False,
    }


def test_blank_agent_is_a_valid_value(
    user, organization, workspace, query, monkeypatch
):
    service(monkeypatch, [{"value": ""}])
    response = get(user, organization, workspace, query)
    assert response.data["result"]["values"] == [{"value": "", "label": ""}]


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
        "V2AnalyticsQueryService",
        lambda: pytest.fail("invalid read reached CH"),
    )
    response = get(user, organization, workspace, {**query, **params})
    assert response.status_code == 400, response.data
    assert response.data["code"] == "invalid_runtime_query"


def test_window_can_end_a_little_after_server_time(
    user, organization, workspace, query, monkeypatch
):
    # The page sends its own clock, which can run up to five minutes ahead.
    now = timezone.now()
    monkeypatch.setattr(timezone, "now", lambda: now)
    statements = service(monkeypatch, [])
    for ahead in (timedelta(0), timedelta(seconds=1), timedelta(minutes=5)):
        end = (now + ahead).isoformat()
        response = get(user, organization, workspace, {**query, "to": end})
        assert response.status_code == 200, response.data

    end = (now + timedelta(minutes=5, microseconds=1)).isoformat()
    response = get(user, organization, workspace, {**query, "to": end})
    assert response.status_code == 400, response.data
    assert response.data["code"] == "invalid_runtime_query"
    assert len(statements) == 3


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
        "V2AnalyticsQueryService",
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


def test_cursor_cannot_be_replayed_in_another_readable_project(
    user, organization, workspace, query, monkeypatch
):
    other = Project.objects.create(
        organization=organization,
        workspace=workspace,
        name="Second project",
        trace_type="observe",
        model_type="GenerativeLLM",
    )
    statements = service(monkeypatch, [{"value": "a"}, {"value": "b"}])
    query = {**query, "limit": 1}
    first = get(user, organization, workspace, query)
    assert first.status_code == 200
    cursor = first.data["result"]["next_cursor"]
    assert cursor
    response = get(
        user,
        organization,
        workspace,
        {**query, "project_id": str(other.pk), "cursor": cursor},
    )
    assert response.status_code == 400
    assert response.data["code"] == "invalid_runtime_query"
    assert len(statements) == 1


def test_foreign_skill_denied(user, organization, workspace, query, monkeypatch):
    monkeypatch.setattr(
        runtime_reads,
        "V2AnalyticsQueryService",
        lambda: pytest.fail("foreign read reached CH"),
    )
    response = get(user, organization, workspace, {**query, "skill_id": str(uuid4())})
    assert response.status_code == 404


def test_version_enrichment_and_identity_fence(
    user, organization, workspace, query, hub_skill, publish_skill, monkeypatch
):
    version = publish_skill(hub_skill).version
    statements = service(monkeypatch, [{"value": str(version.pk)}])
    response = get(
        user, organization, workspace, {**query, "field": "skill.version_id"}
    )
    assert response.status_code == 200, response.data
    item = response.data["result"]["values"][0]
    assert item["skill_name"] == hub_skill.name and item["version"] == version.number
    assert item["version_id"] == str(version.pk)
    assert statements[0][1]["verified_identities"] == (
        (str(hub_skill.pk), str(version.pk), version.digest),
    )
    assert statements[0][1]["project_ids"] == (query["project_id"],)
    assert 0 < statements[0][2]["server_execution_cap_ms"] <= 3000


def test_exact_version_label_requires_a_load_in_the_selected_project(
    user, organization, workspace, query, hub_skill, publish_skill, monkeypatch
):
    version = publish_skill(hub_skill).version
    selected = {**query, "field": "skill.version_id", "q": str(version.pk), "limit": 1}
    statements = service(monkeypatch, [])
    assert get(user, organization, workspace, selected).data["result"]["values"] == []
    assert statements[0][1]["project_ids"] == (query["project_id"],)
    assert statements[0][1]["verified_identities"] == (
        (str(hub_skill.pk), str(version.pk), version.digest),
    )
    service(monkeypatch, [{"value": str(version.pk)}])
    [row] = get(user, organization, workspace, selected).data["result"]["values"]
    assert row["label"] == f"{hub_skill.name} v{version.number}"


def test_cursor_is_bound_to_the_exact_read(
    user, organization, workspace, query, monkeypatch
):
    def rows(params):
        return (
            [{"value": "a"}, {"value": "b"}]
            if params["after"] is None
            else [{"value": "b"}]
        )

    statements = service(monkeypatch, rows)
    query = {**query, "limit": 1}
    first = get(user, organization, workspace, query).data["result"]
    assert first["values"] == [{"value": "a", "label": "a"}]
    cursor = first["next_cursor"]
    second = get(user, organization, workspace, {**query, "cursor": cursor}).data[
        "result"
    ]
    assert second["values"] == [{"value": "b", "label": "b"}]
    assert second["next_cursor"] is None and statements[1][1]["after"] == "a"
    for changed in [
        {"field": "skill.service"},
        {"q": "x"},
        {"limit": 2},
        {"load_result": "failed"},
    ]:
        response = get(
            user, organization, workspace, {**query, "cursor": cursor, **changed}
        )
        assert response.status_code == 400, response.data
    assert len(statements) == 2


def test_timeout_is_not_an_empty_picker(
    user, organization, workspace, query, monkeypatch
):
    from tracer.services.clickhouse.read_budget import ReadDeadlineExceeded

    def timeout(params):
        raise ReadDeadlineExceeded("private diagnostic")

    service(monkeypatch, timeout)
    response = get(user, organization, workspace, query)
    assert response.status_code == 503
    assert response.data["code"] == "runtime_read_budget_exceeded"
    assert "private diagnostic" not in str(response.data)


def test_current_skill_name_and_labels_are_authoritative(
    user, organization, workspace, query, hub_skill, publish_skill, monkeypatch
):
    from model_hub.models.skills_hub import HubSkillLabel

    version = publish_skill(hub_skill).version
    HubSkillLabel.objects.update_or_create(
        skill=hub_skill, name="production", defaults={"version": version}
    )
    hub_skill.name = "renamed-skill"
    hub_skill.save(update_fields=["name"])
    service(monkeypatch, [{"value": str(hub_skill.pk)}])
    response = get(
        user, organization, workspace, {**query, "field": "skill.name", "q": "RENAMED"}
    )
    assert response.status_code == 200, response.data
    assert response.data["result"]["values"] == [
        {
            "value": str(hub_skill.pk),
            "skill_id": str(hub_skill.pk),
            "label": "renamed-skill",
            "name": "renamed-skill",
            "production_version": version.number,
        }
    ]
    service(monkeypatch, [{"value": str(version.pk)}])
    response = get(
        user,
        organization,
        workspace,
        {**query, "field": "skill.version_id", "q": "production"},
    )
    assert response.data["result"]["values"][0]["labels_now"] == ["production"]


def test_context_names_come_from_workspace_catalog(
    user, organization, workspace, query, hub_skill, monkeypatch
):
    hub_skill.kind = "agent_context"
    hub_skill.save(update_fields=["kind"])
    statements = service(monkeypatch, [{"value": str(hub_skill.pk)}])
    response = get(
        user, organization, workspace, {**query, "field": "skill.context_id"}
    )
    assert response.status_code == 200
    assert response.data["result"]["values"] == [
        {"value": str(hub_skill.pk), "label": hub_skill.name}
    ]
    assert statements[0][1]["context_ids"] == (str(hub_skill.pk),)


def test_foreign_catalog_identity_is_never_enriched(
    user, organization, workspace, query, monkeypatch
):
    service(monkeypatch, [{"value": str(uuid4())}])
    response = get(
        user, organization, workspace, {**query, "field": "skill.version_id"}
    )
    assert response.status_code == 503
    assert response.data["code"] == "runtime_scope_mismatch"


def test_missing_workspace_is_denied(user, organization, query):
    assert get(user, organization, None, query).status_code == 403


def test_unavailable_read_is_typed(user, organization, workspace, query, monkeypatch):
    def unavailable(params):
        raise EOFError("private connection details")

    service(monkeypatch, unavailable)
    response = get(user, organization, workspace, query)
    assert response.status_code == 503
    assert response.data["code"] == "runtime_read_unavailable"
    assert "private connection details" not in str(response.data)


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


@pytest.mark.parametrize("field", ["skill.agent", "skill.name", "skill.version_id"])
def test_oversized_catalog_narrows_to_project_loads(
    user,
    organization,
    workspace,
    query,
    hub_skill,
    publish_skill,
    make_skill_files,
    monkeypatch,
    field,
):
    _, loaded = publish_versions(publish_skill, make_skill_files, hub_skill, 2)
    monkeypatch.setattr(runtime_reads, "CATALOG_LIMIT", 1)
    value = {
        "skill.agent": "support-agent",
        "skill.name": str(hub_skill.pk),
        "skill.version_id": str(loaded.pk),
    }[field]
    statements = service(monkeypatch, loaded_versions([loaded.pk], [{"value": value}]))
    response = get(user, organization, workspace, {**query, "field": field})
    assert response.status_code == 200, response.data
    assert [item["value"] for item in response.data["result"]["values"]] == [value]
    [picker] = picker_statements(statements)
    assert picker["picker_identities"] == [
        (str(hub_skill.pk), str(loaded.pk), loaded.digest)
    ]


def test_loaded_version_ids_outside_workspace_are_ignored(
    user,
    organization,
    workspace,
    query,
    hub_skill,
    publish_skill,
    make_skill_files,
    hub_other_workspace,
    actor_for_workspace,
    monkeypatch,
):
    from model_hub.services.skills_hub.versions import create_skill

    publish_versions(publish_skill, make_skill_files, hub_skill, 4)
    foreign_actor = actor_for_workspace(hub_other_workspace)
    foreign = create_skill(
        organization=organization,
        workspace=hub_other_workspace,
        actor=foreign_actor,
        name="foreign-desk",
        description="Use when a support request needs a clear and verifiable next step.",
        tags=["support"],
    )
    foreign_version = publish_skill(foreign, actor=foreign_actor).version
    monkeypatch.setattr(runtime_reads, "CATALOG_LIMIT", 3)
    statements = service(monkeypatch, loaded_versions([uuid4(), foreign_version.pk]))
    response = get(user, organization, workspace, query)
    assert response.status_code == 200, response.data
    assert response.data["result"]["values"] == []
    [picker] = picker_statements(statements)
    assert picker["picker_identities"] == []


def test_too_many_loaded_versions_is_typed(
    user,
    organization,
    workspace,
    query,
    hub_skill,
    publish_skill,
    make_skill_files,
    monkeypatch,
):
    versions = publish_versions(publish_skill, make_skill_files, hub_skill, 2)
    monkeypatch.setattr(runtime_reads, "CATALOG_LIMIT", 1)
    statements = service(
        monkeypatch, loaded_versions([version.pk for version in versions])
    )
    response = get(user, organization, workspace, query)
    assert response.status_code == 503
    assert response.data["code"] == "runtime_read_too_large"
    assert statements and not picker_statements(statements)


def test_narrowed_skill_name_keeps_production_version(
    user,
    organization,
    workspace,
    query,
    hub_skill,
    publish_skill,
    make_skill_files,
    monkeypatch,
):
    from model_hub.models.skills_hub import HubSkillLabel

    first, loaded = publish_versions(publish_skill, make_skill_files, hub_skill, 2)
    HubSkillLabel.objects.update_or_create(
        skill=hub_skill, name="production", defaults={"version": first}
    )
    monkeypatch.setattr(runtime_reads, "CATALOG_LIMIT", 1)
    statements = service(
        monkeypatch, loaded_versions([loaded.pk], [{"value": str(hub_skill.pk)}])
    )
    response = get(user, organization, workspace, {**query, "field": "skill.name"})
    assert response.status_code == 200, response.data
    assert response.data["result"]["values"] == [
        {
            "value": str(hub_skill.pk),
            "skill_id": str(hub_skill.pk),
            "label": hub_skill.name,
            "name": hub_skill.name,
            "production_version": first.number,
        }
    ]
    assert first.number == 1
    [picker] = picker_statements(statements)
    assert picker["picker_identities"] == [
        (str(hub_skill.pk), str(loaded.pk), loaded.digest)
    ]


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
    from tracer.services.clickhouse.read_budget import ReadDeadlineExceeded

    publish_versions(publish_skill, make_skill_files, hub_skill, 2)
    monkeypatch.setattr(runtime_reads, "CATALOG_LIMIT", 1)

    def timeout(params):
        raise ReadDeadlineExceeded("private diagnostic")

    statements = service(monkeypatch, timeout)
    response = get(user, organization, workspace, query)
    assert response.status_code == 503
    assert response.data["code"] == "runtime_read_budget_exceeded"
    assert statements and not picker_statements(statements)


def test_small_catalog_reads_once(
    user, organization, workspace, query, hub_skill, publish_skill, monkeypatch
):
    publish_skill(hub_skill)
    statements = service(monkeypatch, [])
    response = get(user, organization, workspace, query)
    assert response.status_code == 200, response.data
    [(_, params, _)] = statements
    assert "loaded_version_found" not in params


def test_small_catalog_session_starts_after_catalogue(
    user, organization, workspace, query, hub_skill, publish_skill, monkeypatch
):
    from django.db import connection

    from model_hub.models.skills_hub import HubSkillVersion
    from tracer.services.clickhouse.read_budget import ReadDeadline

    publish_skill(hub_skill)
    service(monkeypatch, [])
    events = []
    table = HubSkillVersion._meta.db_table

    def record(execute, sql, params, many, context):
        if table in sql:
            events.append("catalogue")
        return execute(sql, params, many, context)

    class Deadline:
        @staticmethod
        def start(total_ms, **kwargs):
            events.append("deadline")
            return ReadDeadline.start(total_ms, **kwargs)

    monkeypatch.setattr(runtime_reads, "ReadDeadline", Deadline)
    with connection.execute_wrapper(record):
        response = get(user, organization, workspace, query)
    assert response.status_code == 200, response.data
    assert events.count("deadline") == 1 and "catalogue" in events
    last_catalogue = max(i for i, event in enumerate(events) if event == "catalogue")
    assert events.index("deadline") > last_catalogue


def test_oversized_cursor_is_not_returned(
    user, organization, workspace, query, monkeypatch
):
    monkeypatch.setattr(runtime_reads, "MAX_CURSOR_LENGTH", 1)
    service(monkeypatch, [{"value": "a"}, {"value": "b"}])
    response = get(user, organization, workspace, {**query, "limit": 1})
    assert response.status_code == 503
    assert response.data["code"] == "runtime_read_too_large"


def test_oversized_read_is_not_empty_success(
    user, organization, workspace, query, monkeypatch
):
    service(monkeypatch, [{"value": "a"}] * 102)
    response = get(user, organization, workspace, query)
    assert response.status_code == 503
    assert response.data["code"] == "runtime_read_too_large"


def test_cursor_expiry_is_typed(user, organization, workspace, query, monkeypatch):
    from django.core import signing

    def expired(*args, **kwargs):
        raise signing.SignatureExpired("expired")

    monkeypatch.setattr(runtime_reads.signing, "loads", expired)
    monkeypatch.setattr(
        runtime_reads,
        "V2AnalyticsQueryService",
        lambda: pytest.fail("expired cursor reached CH"),
    )
    response = get(user, organization, workspace, {**query, "cursor": "expired"})
    assert response.status_code == 400
    assert response.data["code"] == "invalid_runtime_query"


def test_failed_names_are_unverified(user, organization, workspace, query, monkeypatch):
    statements = service(monkeypatch, [{"value": "not-published"}])
    response = get(
        user,
        organization,
        workspace,
        {**query, "field": "skill.name", "load_result": "failed"},
    )
    assert response.data["result"]["values"] == [
        {"value": "not-published", "label": "not-published"}
    ]
    assert_skill_span_source(statements[0][0], failed=True)


@pytest.mark.parametrize(
    "extra,failed",
    [({}, False), ({"field": "skill.name", "load_result": "failed"}, True)],
)
def test_picker_omits_values_seen_only_on_denied_loads(
    user, organization, workspace, query, project, monkeypatch, settings, extra, failed
):
    # The stub service returns no rows; the pin is on the statement sent.
    settings.SKILLS_LOAD_VIA_DENYLIST = {str(workspace.pk): ["host.codex"]}
    statements = service(monkeypatch, [])
    response = get(user, organization, workspace, {**query, **extra})
    assert response.status_code == 200, response.data
    assert_skill_span_source(statements[0][0], failed=failed)
    sql = " ".join(statements[0][0].split())
    for column in ("load_via", "attrs_string['fi.skill.load.via']"):
        assert (
            f"AND NOT (toString(project_id) IN ('{project.pk}') "
            f"AND {column} IN ('host.codex'))"
        ) in sql
