"""Shared usage and comparison HTTP contracts against real ClickHouse."""

from datetime import timedelta
from uuid import uuid4

import pytest
from django.urls import resolve
from django.utils import timezone
from rest_framework.test import APIRequestFactory, force_authenticate

from model_hub.models.skills_hub import HubSkillLabelEvent, HubSkillUsageDaily
from model_hub.services.skills_hub import runtime_api
from model_hub.services.skills_hub.versions import create_skill
from model_hub.tests.skills_hub.test_runtime_usage import END, START, span
from tracer.models.project import Project

pytestmark = [pytest.mark.django_db, pytest.mark.integration]


@pytest.fixture
def project(organization, workspace):
    return Project.objects.create(
        organization=organization,
        workspace=workspace,
        name="Runtime QA",
        trace_type="observe",
        model_type="GenerativeLLM",
    )


def get(user, organization, workspace, query, route="usage"):
    url = f"/model-hub/skills/{route}/"
    request = APIRequestFactory().get(url, query)
    force_authenticate(request, user=user)
    request.organization, request.workspace = organization, workspace
    return resolve(url).func(request)


def params(skill, **changes):
    return {
        "resource_id": str(skill.pk),
        "from": START.isoformat(),
        "to": END.isoformat(),
        **changes,
    }


def load(project, version, trace=None, **changes):
    row = span(str(project.pk), trace or str(uuid4()), **changes)
    row["resource_attributes"] = {"service.name": row["service_name"]}
    row["span_attributes"] = {
        **row["span_attributes"],
        "fi.skill.id": str(version.skill_id),
        "fi.skill.version_id": str(version.pk),
        "fi.skill.digest": version.digest,
        "fi.skill.name": version.skill.name,
        "fi.skill.version": version.number,
    }
    return row


def fetch_bucket(skill, version, key, day, last_at):
    return HubSkillUsageDaily.objects.create(
        skill=skill,
        version=version,
        day=day,
        channel="sdk",
        consumer_key=f"credential:{key}",
        consumer_label=f"{key} credential",
        sdk_version="0.7.9",
        sdk_language="python",
        tracing_mode="on",
        count=1,
        last_at=last_at,
    )


@pytest.mark.parametrize(
    "extra",
    [
        {"group_by": "sql"},
        {"from": "bad"},
        {"limit": 0},
        {"cursor": "bad"},
        {"project_ids": "bad"},
        {"unknown": "bad"},
    ],
)
def test_invalid_usage(user, organization, workspace, hub_skill, extra):
    response = get(user, organization, workspace, params(hub_skill, **extra))
    assert (
        response.status_code == 400 and response.data["code"] == "invalid_runtime_query"
    )


def test_foreign_project_and_resource(user, organization, workspace, hub_skill):
    denied = get(
        user, organization, workspace, params(hub_skill, project_ids=str(uuid4()))
    )
    assert denied.status_code == 403 and denied.data["code"] == "project_not_readable"
    missing = get(
        user, organization, workspace, params(hub_skill, resource_id=str(uuid4()))
    )
    assert missing.status_code == 404


def test_comparison_rejects_foreign_event_and_bad_windows(
    user, organization, workspace, hub_skill
):
    base = {"resource_id": str(hub_skill.pk)}
    response = get(
        user, organization, workspace, {**base, "event_id": str(uuid4())}, "comparison"
    )
    assert response.status_code == 404
    for extra in (
        {"window": "8d"},
        {"before_from": timezone.now().isoformat()},
        {"window": "0h"},
    ):
        response = get(user, organization, workspace, {**base, **extra}, "comparison")
        assert (
            response.status_code == 400
            and response.data["code"] == "invalid_runtime_query"
        )


@pytest.mark.parametrize("route", ["usage", "comparison"])
def test_unavailable_read_is_typed_not_zero(
    user, organization, workspace, hub_skill, project, monkeypatch, route
):
    from tracer.services.read_deadlines import ReadDeadlineExceeded

    class Unavailable:
        def execute(self, *args, **kwargs):
            raise ReadDeadlineExceeded("internal diagnostic")

    monkeypatch.setattr(runtime_api, "TrajectDbQueryService", Unavailable)
    query = (
        params(hub_skill) if route == "usage" else {"resource_id": str(hub_skill.pk)}
    )
    response = get(user, organization, workspace, query, route)
    assert response.status_code == 503, response.data
    assert response.data["code"] == "runtime_read_budget_exceeded"
    assert "internal diagnostic" not in str(response.data)


def evidence_ids(user, organization, workspace, skill, as_of, **params):
    from model_hub.services.skills_hub.v11.types import SkillPrincipal, SkillScope

    principal = SkillPrincipal(
        SkillScope(organization.pk, workspace.pk), user.pk, None, "human"
    )
    return runtime_api.library_evidence_ids(
        principal=principal,
        workspace=workspace,
        candidate_ids=[skill.pk],
        as_of=as_of,
        **params,
    )


def rooted_loads(project, version, at, *, failed=0, agent="worker", count=30):
    rows = []
    for index in range(count):
        row = load(project, version, start_time=at)
        row["span_attributes"]["gen_ai.agent.name"] = agent
        rows.extend(
            [
                row,
                span(
                    str(project.pk),
                    row["trace_id"],
                    id="root",
                    parent_span_id="",
                    name="request",
                    span_attributes={},
                    start_time=at - timedelta(seconds=1),
                    status="ERROR" if index < failed else "OK",
                    latency_ms=100,
                ),
            ]
        )
    return rows


def moved_skill(hub_skill, publish_skill, make_skill_files):
    v1 = publish_skill(hub_skill).version
    v2 = publish_skill(
        hub_skill,
        files=make_skill_files(hub_skill.name, body="Second published instructions."),
    ).version
    event = HubSkillLabelEvent.objects.create(
        skill=hub_skill, label="production", from_version=1, to_version=2
    )
    HubSkillLabelEvent.objects.filter(pk=event.pk).update(created_at=START)
    return v1, v2, event


# The library move window is one day, so a library read ending here is complete.
LIST_CLOSED = START + timedelta(days=1)
# Verdicts a move with too few moved-to loads must never reach.
TOO_FEW_FORBIDDEN = {"no_change", "worse", "worse_so_far"}


def library_move(user, organization, workspace, hub_skill, to=END):
    library_query = {
        "from": (to - timedelta(days=7)).isoformat(),
        "to": to.isoformat(),
        "group_by": "skill",
        "skill_ids": str(hub_skill.pk),
    }
    library = get(user, organization, workspace, library_query)
    assert library.status_code == 200, library.data
    return library.data["result"]["rows"][0]["runtime"]


def landing_ids(client, link, candidates):
    """Exercise the same serializer and bounded trace-list query as Observe."""
    from tracer.serializers.filters import FilterListField
    from tracer.services.trajectdb.query_builders.trace_list import (
        TraceListQueryBuilderV2,
    )

    filters = FilterListField().run_validation(
        [
            *link["filters"],
            {
                "column_id": "created_at",
                "filter_config": {
                    "filter_type": "datetime",
                    "filter_op": "between",
                    "filter_value": [link["from"].isoformat(), link["to"].isoformat()],
                },
            },
        ]
    )
    sql, query = TraceListQueryBuilderV2(
        project_id=link["project_id"], filters=filters
    ).build_filter_match_query(candidates)
    return {
        str(row["trace_id"])
        for row in client.query(sql, parameters=query).named_results()
    }


def new_skill(
    organization, workspace, hub_actor, publish_skill, make_skill_files, name
):
    """A second skill in the workspace, with two published versions."""
    skill = create_skill(
        organization=organization,
        workspace=workspace,
        actor=hub_actor,
        name=name,
        description="Use when a support request needs a clear and verifiable next step.",
        tags=[],
    )
    one = publish_skill(skill).version
    two = publish_skill(
        skill, files=make_skill_files(skill.name, body=f"Second {name} instructions.")
    ).version
    return skill, one, two


def co_loads(project, rows, version, indexes):
    """Load another skill inside traces of `rows`, adding no cost, tokens or root."""
    loads = [row for row in rows if row["name"] == "skill.load"]
    return [
        load(
            project,
            version,
            trace=loads[index]["trace_id"],
            start_time=loads[index]["start_time"],
            cost=0,
            total_tokens=0,
        )
        for index in indexes
    ]


def trace_ids(rows):
    return [row["trace_id"] for row in rows if row["name"] == "skill.load"]


def attribution_query(skill, event):
    return {
        "resource_id": str(skill.pk),
        "event_id": str(event.pk),
        "window": "1h",
        "as_of": END.isoformat(),
    }


def metric_row(metrics, name):
    return next(row for row in metrics if row["metric"] == name)


def without_attribution(result):
    return {key: value for key, value in result.items() if key != "attribution"}


def break_member_reads(monkeypatch, error):
    healthy = runtime_api.TrajectDbQueryService

    class Service(healthy):
        def execute(self, sql, params, **kwargs):
            if "member_trace_ids" in params:
                raise error
            return super().execute(sql, params, **kwargs)

    monkeypatch.setattr(runtime_api, "TrajectDbQueryService", Service)


