"""Shared usage and comparison HTTP contracts against real ClickHouse."""

import json
from datetime import UTC, datetime, time, timedelta
from types import SimpleNamespace
from uuid import uuid4

import pytest
from django.core import signing
from django.urls import resolve
from django.utils import timezone
from rest_framework.test import APIRequestFactory, force_authenticate

from model_hub.models.skills_hub import HubSkillLabelEvent, HubSkillUsageDaily
from model_hub.services.skills_hub import runtime_api, runtime_reads
from model_hub.services.skills_hub.v11.types import SkillScope
from model_hub.services.skills_hub.versions import create_skill
from model_hub.tests.skills_hub.test_runtime_usage import END, START, span
from model_hub.tests.skills_hub.test_runtime_usage import (
    runtime_ch as shared_runtime_ch,
)
from tracer.models.project import Project
from tracer.services.clickhouse.v2.query_builders import skill_runtime
from tracer.tests._ch_seed import seed_ch_spans

pytestmark = [pytest.mark.django_db, pytest.mark.integration]
runtime_ch = shared_runtime_ch


@pytest.fixture
def project(organization, workspace):
    return Project.objects.create(
        organization=organization,
        workspace=workspace,
        name="Runtime QA",
        trace_type="observe",
        model_type="GenerativeLLM",
    )


@pytest.fixture
def live_service(runtime_ch, monkeypatch, settings):
    # This isolated CH25 fixture installs and seeds the direct-write eval schema.
    settings.CH25_EVAL_LOGGER_TABLE = "tracer_eval_logger_v2"

    class Service:
        def execute_ch_query(self, sql, params, **kwargs):
            data = list(runtime_ch.query(sql, parameters=params).named_results())
            return SimpleNamespace(data=data, row_count=len(data))

    monkeypatch.setattr(runtime_api, "V2AnalyticsQueryService", Service)
    return runtime_ch


def get(user, organization, workspace, query, route="usage", *, by_agent=False):
    url = f"/model-hub/skills/{route}/"
    request = APIRequestFactory().get(url, query)
    force_authenticate(request, user=user)
    request.organization, request.workspace = organization, workspace
    if by_agent:
        request.mcp_response = True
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


@pytest.mark.parametrize("group_by", ["skill", "version", "agent", "context"])
def test_empty_usage(
    user, organization, workspace, hub_skill, project, live_service, group_by
):
    response = get(user, organization, workspace, params(hub_skill, group_by=group_by))
    assert response.status_code == 200, response.data
    result = response.data["result"]
    assert result["summary"]["traces"] == 0
    if group_by == "skill":
        assert result["rows"][0]["runtime"]["loaded_7d"] is None
        assert result["rows"][0]["runtime"]["can_record"] is False
    else:
        assert result["rows"] == []
    assert result["summary"]["failed_requests"] == {
        "count": 0,
        "rate": None,
        "denominator": 0,
    }
    assert result["diagnosis"]["state"] == "never_fetched"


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


def test_diagnosis_counts_only_fetches_inside_the_window(
    user,
    organization,
    workspace,
    hub_skill,
    publish_skill,
    make_skill_files,
    project,
    live_service,
):
    version = publish_skill(hub_skill).version
    newer = publish_skill(
        hub_skill,
        files=make_skill_files(hub_skill.name, body="Second published contents."),
    ).version
    for key, row_version, day, last_at in (
        ("inside", version, END.date(), END),
        # The same consumer on another version is still one consumer.
        ("inside", newer, END.date(), END - timedelta(minutes=5)),
        # Same day as the window start, but every fetch came before it.
        ("before-start", version, START.date(), START - timedelta(minutes=30)),
        ("outside", version, START.date() - timedelta(days=30), END),
    ):
        fetch_bucket(hub_skill, row_version, key, day, last_at)
    response = get(user, organization, workspace, params(hub_skill))
    assert response.status_code == 200, response.data
    diagnosis = response.data["result"]["diagnosis"]
    assert diagnosis["state"] == "sdk_cannot_record"
    assert len(diagnosis["consumers"]) == 1


def test_fetches_only_before_the_window_are_not_never_fetched(
    user, organization, workspace, hub_skill, publish_skill, project, live_service
):
    version = publish_skill(hub_skill).version
    day = START.date() - timedelta(days=10)
    fetch_bucket(
        hub_skill,
        version,
        "old-sdk",
        day,
        datetime.combine(day, time(9), tzinfo=UTC),
    )
    response = get(user, organization, workspace, params(hub_skill))
    assert response.status_code == 200, response.data
    diagnosis = response.data["result"]["diagnosis"]
    assert diagnosis["state"] == "not_fetched_in_window"
    assert diagnosis["consumers"] == []


def test_live_usage_dedup_roots_and_costs(
    user,
    organization,
    workspace,
    hub_skill,
    publish_skill,
    make_skill_files,
    project,
    live_service,
):
    version = publish_skill(hub_skill).version
    one = load(project, version)
    root = span(
        str(project.pk),
        one["trace_id"],
        id="root",
        parent_span_id="",
        status="ERROR",
        latency_ms=90,
        cost=0.7,
        total_tokens=4,
        span_attributes={},
    )
    missing = load(project, version)
    seed_ch_spans(
        [one, one, root, missing], client=live_service, version_from_created_at=True
    )
    response = get(user, organization, workspace, params(hub_skill))
    assert response.status_code == 200, response.data
    row = response.data["result"]["rows"][0]
    assert (row["traces"], row["loads"], row["incomplete"]) == (2, 2, 1)
    assert row["failed_requests"] == {"count": 1, "rate": 1.0, "denominator": 1}
    assert row["latency_ms"] == {"p50": 90, "p95": 90}
    assert row["cost"]["total"] == pytest.approx(0.9)
    assert row["tokens"]["total"] == 6
    assert row["low_sample"] is True
    assert row["name"] == hub_skill.name
    assert row["agent_rows"][0]["agent"]["name"] == "worker"


def test_cursor_bound_to_window_and_tenant(
    user,
    organization,
    workspace,
    hub_skill,
    publish_skill,
    make_skill_files,
    project,
    live_service,
):
    v1 = publish_skill(hub_skill).version
    v2 = publish_skill(
        hub_skill,
        files=make_skill_files(
            hub_skill.name, body="Updated instructions for the second version."
        ),
    ).version
    seed_ch_spans(
        [load(project, v1), load(project, v2)],
        client=live_service,
        version_from_created_at=True,
    )
    first = get(user, organization, workspace, params(hub_skill, limit=1))
    assert first.status_code == 200, first.data
    cursor = first.data["result"]["next_cursor"]
    assert cursor
    second = get(
        user, organization, workspace, params(hub_skill, limit=1, cursor=cursor)
    )
    assert second.status_code == 200, second.data
    assert (
        first.data["result"]["rows"][0]["version_id"]
        != second.data["result"]["rows"][0]["version_id"]
    )
    assert second.data["result"]["next_cursor"] is None
    invalid = get(
        user,
        organization,
        workspace,
        params(hub_skill, limit=1, cursor=cursor, group_by="agent"),
    )
    assert (
        invalid.status_code == 400 and invalid.data["code"] == "invalid_runtime_query"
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


def test_explicit_comparison_is_pooled_not_sum(
    user,
    organization,
    workspace,
    hub_skill,
    publish_skill,
    make_skill_files,
    project,
    live_service,
):
    v1 = publish_skill(hub_skill).version
    v2 = publish_skill(
        hub_skill,
        files=make_skill_files(
            hub_skill.name, body="Updated instructions for the second version."
        ),
    ).version
    same_trace = str(uuid4())
    seed_ch_spans(
        [load(project, v1, same_trace), load(project, v2, same_trace)],
        client=live_service,
        version_from_created_at=True,
    )
    query = {
        "resource_id": str(hub_skill.pk),
        "before_from": (START - timedelta(hours=1)).isoformat(),
        "before_to": START.isoformat(),
        "after_from": START.isoformat(),
        "after_to": END.isoformat(),
    }
    response = get(user, organization, workspace, query, "comparison")
    assert response.status_code == 200, response.data
    result = response.data["result"]
    assert result["verdict"] == "not_enough_data"
    traces = next(
        row for row in result["all_agents"]["metrics"] if row["metric"] == "traces"
    )
    assert traces["after"] == 1 and traces["delta"] is None


def test_move_comparison_same_agent_adoption(
    user,
    organization,
    workspace,
    hub_skill,
    publish_skill,
    make_skill_files,
    project,
    live_service,
):
    v1 = publish_skill(hub_skill).version
    v2 = publish_skill(
        hub_skill,
        files=make_skill_files(
            hub_skill.name, body="Updated instructions for the second version."
        ),
    ).version
    event = HubSkillLabelEvent.objects.create(
        skill=hub_skill, label="production", from_version=1, to_version=2
    )
    HubSkillLabelEvent.objects.filter(pk=event.pk).update(created_at=START)
    rows = [
        load(project, v1, start_time=START - timedelta(minutes=5)),
        load(project, v2),
    ]
    seed_ch_spans(rows, client=live_service, version_from_created_at=True)
    response = get(
        user,
        organization,
        workspace,
        {"resource_id": str(hub_skill.pk), "event_id": str(event.pk), "window": "1h"},
        "comparison",
    )
    assert response.status_code == 200, response.data
    result = response.data["result"]
    assert result["same_agents"]["agents"] == 1
    assert result["adoption"][0]["not_moved_reason"] == "got_new"
    assert result["verdict"] == "not_enough_data"
    assert all(row["delta"] is None for row in result["same_agents"]["metrics"])


def test_usage_and_comparison_exclude_denied_via(
    user,
    organization,
    workspace,
    hub_skill,
    publish_skill,
    make_skill_files,
    project,
    live_service,
    settings,
    monkeypatch,
):
    from accounts.models.workspace import Workspace

    # This test checks filtering, not how quickly ClickHouse serves each request.
    monkeypatch.setattr(runtime_api.ReadDeadline, "elapsed_ms", lambda self: 0.0)
    v1 = publish_skill(hub_skill).version
    v2 = publish_skill(
        hub_skill,
        files=make_skill_files(
            hub_skill.name, body="Updated instructions for the second version."
        ),
    ).version
    event = HubSkillLabelEvent.objects.create(
        skill=hub_skill, label="production", from_version=1, to_version=2
    )
    HubSkillLabelEvent.objects.filter(pk=event.pk).update(created_at=START)
    rows = [
        load(project, v1, start_time=START - timedelta(minutes=5)),
        load(project, v2),
        # An old version after the move, reported only by the denied host.
        load(project, v1),
    ]
    for row, via in zip(
        rows, ["sdk.read_file", "sdk.read_file", "host.claude-code"], strict=True
    ):
        row["span_attributes"]["fi.skill.load.via"] = via
    seed_ch_spans(rows, client=live_service, version_from_created_at=True)
    other_workspace = Workspace.objects.create(
        organization=organization,
        created_by=workspace.created_by,
        name="other-runtime-via-workspace",
    )

    def observed():
        usage = get(user, organization, workspace, params(hub_skill))
        assert usage.status_code == 200, usage.data
        comparison = get(
            user,
            organization,
            workspace,
            {
                "resource_id": str(hub_skill.pk),
                "event_id": str(event.pk),
                "window": "1h",
            },
            "comparison",
        )
        assert comparison.status_code == 200, comparison.data
        result = comparison.data["result"]
        (adoption,) = result["adoption"]
        return (
            usage.data["result"]["summary"]["loads"],
            result["same_agents"]["agents"],
            adoption["share"],
            adoption["not_moved_reason"],
        )

    allowed = (2, 1, 0.5, "got_old_after_move")
    denied = (1, 1, 1.0, "got_new")
    for denylist, expected in (
        ({}, allowed),
        ({str(workspace.pk): ["host.claude-code"]}, denied),
        ({"*": ["host.claude-code"]}, denied),
        ({str(other_workspace.pk): ["host.claude-code"]}, allowed),
        ({str(workspace.pk): ["host.codex"]}, allowed),
    ):
        settings.SKILLS_LOAD_VIA_DENYLIST = denylist
        assert observed() == expected, denylist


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


def test_eval_any_live_span_has_trace_weight_and_coverage(
    user, organization, workspace, hub_skill, publish_skill, project, live_service
):
    from model_hub.models.evals_metric import EvalTemplate
    from tracer.models.custom_eval_config import CustomEvalConfig

    template = EvalTemplate.objects.create(
        name="runtime-quality",
        organization=organization,
        workspace=workspace,
        config={},
    )
    config = CustomEvalConfig.objects.create(
        name="Quality", project=project, eval_template=template
    )
    version = publish_skill(hub_skill).version
    one, two = load(project, version), load(project, version)
    child = span(str(project.pk), one["trace_id"], name="child", span_attributes={})
    seed_ch_spans([one, two, child], client=live_service, version_from_created_at=True)
    live_service.insert(
        "tracer_eval_logger_v2",
        [
            [uuid4(), one["trace_id"], one["id"], config.pk, 1.0, START, START],
            [uuid4(), one["trace_id"], child["id"], config.pk, 0.5, START, START],
        ],
        column_names=[
            "id",
            "trace_id",
            "observation_span_id",
            "custom_eval_config_id",
            "output_float",
            "created_at",
            "updated_at",
        ],
    )
    response = get(user, organization, workspace, params(hub_skill))
    assert response.status_code == 200, response.data
    evaluation = response.data["result"]["rows"][0]["evals"][0]
    assert evaluation == {
        "config_id": str(config.pk),
        "name": "Quality",
        "mean": 0.75,
        "pass_rate": 0.0,
        "evaluated": 1,
        "coverage": 0.5,
    }


def test_label_and_agent_filters_do_not_count_other_loads(
    user, organization, workspace, hub_skill, publish_skill, project, live_service
):
    version = publish_skill(hub_skill).version
    selected, other = load(project, version), load(project, version)
    selected["span_attributes"]["fi.skill.requested_label"] = "production"
    other["span_attributes"]["fi.skill.requested_label"] = "staging"
    seed_ch_spans([selected, other], client=live_service, version_from_created_at=True)
    response = get(
        user,
        organization,
        workspace,
        params(
            hub_skill,
            label="production",
            project_id=str(project.pk),
            service="support",
            agent="worker",
            group_by="agent",
        ),
    )
    assert response.status_code == 200, response.data
    assert response.data["result"]["summary"]["loads"] == 1
    assert response.data["result"]["rows"][0]["requested_labels"] == {"production": 1}


def test_mismatch_and_failed_loads_stay_outside_cohort(
    user, organization, workspace, hub_skill, publish_skill, project, live_service
):
    version = publish_skill(hub_skill).version
    mismatch = load(project, version)
    mismatch["span_attributes"]["fi.skill.digest"] = "sha256:" + "f" * 64
    failure = span(
        str(project.pk),
        str(uuid4()),
        status="ERROR",
        span_attributes={"fi.skill.name": hub_skill.name, "error.type": "integrity"},
    )
    seed_ch_spans(
        [mismatch, failure], client=live_service, version_from_created_at=True
    )
    response = get(user, organization, workspace, params(hub_skill))
    assert response.status_code == 200, response.data
    result = response.data["result"]
    assert result["summary"]["loads"] == 0
    assert result["mismatch"]["loads"] == 1
    assert result["failed_loads"]["total"] == 1
    assert result["failed_loads"]["links"][str(project.pk)]["all"]["project_id"] == str(
        project.pk
    )


@pytest.mark.parametrize("route", ["usage", "comparison"])
def test_unavailable_read_is_typed_not_zero(
    user, organization, workspace, hub_skill, project, monkeypatch, route
):
    from tracer.services.clickhouse.read_budget import ReadDeadlineExceeded

    class Unavailable:
        def execute_ch_query(self, *args, **kwargs):
            raise ReadDeadlineExceeded("internal diagnostic")

    monkeypatch.setattr(runtime_api, "V2AnalyticsQueryService", Unavailable)
    query = (
        params(hub_skill) if route == "usage" else {"resource_id": str(hub_skill.pk)}
    )
    response = get(user, organization, workspace, query, route)
    assert response.status_code == 503, response.data
    assert response.data["code"] == "runtime_read_budget_exceeded"
    assert "internal diagnostic" not in str(response.data)


def test_completed_move_flags_same_agent_regression(
    user,
    organization,
    workspace,
    hub_skill,
    publish_skill,
    make_skill_files,
    project,
    live_service,
):
    v1 = publish_skill(hub_skill).version
    v2 = publish_skill(
        hub_skill,
        files=make_skill_files(hub_skill.name, body="Second published instructions."),
    ).version
    event = HubSkillLabelEvent.objects.create(
        skill=hub_skill, label="production", from_version=1, to_version=2
    )
    HubSkillLabelEvent.objects.filter(pk=event.pk).update(created_at=START)
    rows = []
    for version, at in (
        (v1, START - timedelta(minutes=30)),
        (v2, START + timedelta(minutes=30)),
    ):
        for index in range(30):
            row = load(project, version, start_time=at)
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
                        status="ERROR" if version == v2 and index < 3 else "OK",
                        latency_ms=130 if version == v2 else 100,
                    ),
                ]
            )
    seed_ch_spans(rows, client=live_service, version_from_created_at=True)
    response = get(
        user,
        organization,
        workspace,
        {"resource_id": str(hub_skill.pk), "event_id": str(event.pk), "window": "1h"},
        "comparison",
    )
    assert response.status_code == 200, response.data
    result = response.data["result"]
    assert (
        result["verdict"] == "worse"
        and result["trigger"]["metric"] == "failed_requests"
    )
    assert (
        result["trigger"]["agents"] == 1 and result["primary_action"] == "review_failed"
    )
    assert result["same_agents"]["metrics"][0]["delta"] == pytest.approx(0.1)
    assert next(
        row
        for row in result["same_agents"]["metrics"]
        if row["metric"] == "latency_p95"
    )["delta"] == pytest.approx(0.3)
    assert result["links"]["after"]["failed_requests"]["source"]["event_id"] == str(
        event.pk
    )
    library_query = {
        "from": (END - timedelta(days=7)).isoformat(),
        "to": END.isoformat(),
        "group_by": "skill",
        "skill_ids": str(hub_skill.pk),
    }
    library = get(user, organization, workspace, library_query)
    assert library.status_code == 200, library.data
    runtime = library.data["result"]["rows"][0]["runtime"]
    assert runtime["loaded_7d"] == 60 and runtime["agents"] == 1
    assert (
        runtime["regression"] is True and runtime["move"]["verdict"] == "worse_so_far"
    )

    # The last actual event need not be production or within the badge horizon.
    HubSkillLabelEvent.objects.filter(pk=event.pk).update(label="canary")
    for clock, verdict in [
        (END, "worse_so_far"),
        (START + timedelta(days=10), "worse"),
    ]:
        detail = get(
            user,
            organization,
            workspace,
            {
                "resource_id": str(hub_skill.pk),
                "label": "canary",
                "as_of": clock.isoformat(),
            },
            "comparison",
        )
        assert detail.status_code == 200 and detail.data["result"]["verdict"] == verdict
        assert evidence_ids(
            user, organization, workspace, hub_skill, clock, regressed=True
        ) == {str(hub_skill.pk)}
    removed = HubSkillLabelEvent.objects.create(
        skill=hub_skill, label="staging", from_version=2, to_version=None
    )
    HubSkillLabelEvent.objects.filter(pk=removed.pk).update(created_at=END)
    assert not evidence_ids(
        user, organization, workspace, hub_skill, END, regressed=True
    )
    assert evidence_ids(
        user, organization, workspace, hub_skill, END, regressed=True, label="canary"
    )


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


def test_no_recorded_loads_is_verified_across_versions(
    user,
    organization,
    workspace,
    hub_skill,
    publish_skill,
    make_skill_files,
    project,
    live_service,
):
    old = publish_skill(hub_skill).version
    publish_skill(hub_skill, files=make_skill_files(body="Updated"))

    def matched():
        return evidence_ids(
            user, organization, workspace, hub_skill, END, no_runtime_load_days=1
        )

    assert not matched()
    bucket = fetch_bucket(hub_skill, old, "reader", START.date(), START)
    assert not matched()
    bucket.sdk_version = "99.0.0"
    bucket.last_at = END
    bucket.save(update_fields=["sdk_version", "last_at"])
    assert not matched()
    bucket.last_at = START
    bucket.save(update_fields=["last_at"])
    bad = load(project, old)
    bad["span_attributes"]["fi.skill.digest"] = "elsewhere"
    deleted = load(project, old)
    tombstone = {
        **deleted,
        "deleted": True,
        "created_at": START + timedelta(seconds=1),
        "span_attributes": {},
    }
    foreign = {**load(project, old), "project_id": str(uuid4())}
    seed_ch_spans(
        [
            bad,
            deleted,
            tombstone,
            foreign,
            load(project, old, status="ERROR"),
            load(project, old, start_time=END),
            load(project, old, start_time=END - timedelta(days=1, microseconds=1)),
        ],
        client=live_service,
        version_from_created_at=True,
    )
    assert matched() == {str(hub_skill.pk)}
    seed_ch_spans(
        [load(project, old, start_time=END - timedelta(days=1))],
        client=live_service,
        version_from_created_at=True,
    )
    assert not matched()


def test_idle_skill_uses_current_consumer_modes_and_ignores_unrelated_loads(
    user, organization, workspace, hub_skill, publish_skill, project, live_service
):
    version = publish_skill(hub_skill).version

    def bucket(key, at, mode):
        row = fetch_bucket(hub_skill, version, key, at.date(), at)
        row.sdk_version, row.tracing_mode = "99.0.0", mode
        row.save(update_fields=["sdk_version", "tracing_mode"])

    def idle():
        return evidence_ids(
            user, organization, workspace, hub_skill, END, no_runtime_load_days=2
        )

    bucket("reader", START - timedelta(days=1), "on")
    bucket("reader", START, "off")
    assert not idle()

    bucket("other", START, "on")
    # Same authorized project and window, but every physical key reports a
    # different catalogue identity. None consume this skill's replay budget.
    seed_ch_spans(
        [span(str(project.pk), str(uuid4())) for _ in range(1025)],
        client=live_service,
        version_from_created_at=True,
    )
    assert idle() == {str(hub_skill.pk)}


def test_no_recorded_loads_pages_past_one_key_batch_for_a_busy_skill(
    user, organization, workspace, hub_skill, publish_skill, project, live_service
):
    version = publish_skill(hub_skill).version
    bucket = fetch_bucket(hub_skill, version, "reader", START.date(), START)
    bucket.sdk_version = "99.0.0"
    bucket.save(update_fields=["sdk_version"])

    def idle():
        return evidence_ids(
            user, organization, workspace, hub_skill, END, no_runtime_load_days=1
        )

    assert idle() == {str(hub_skill.pk)}
    # Retired loads fill more than one key batch. The read pages through them
    # instead of refusing, and none of them is a live load. Each tombstone keeps
    # its load's logical span identity but has a different physical sort key,
    # so merges cannot replace the retired rows and leave one short page.
    retired = [load(project, version) for _ in range(1025)]
    tombstones = [
        {
            **row,
            "observation_type": "corrected",
            "deleted": True,
            "created_at": START + timedelta(seconds=1),
            "span_attributes": {},
        }
        for row in retired
    ]
    seed_ch_spans(
        retired + tombstones, client=live_service, version_from_created_at=True
    )
    assert idle() == {str(hub_skill.pk)}
    # A live load that sorts after every retired key is found on a later page.
    seed_ch_spans(
        [load(project, version, service_name="zz-after-retired")],
        client=live_service,
        version_from_created_at=True,
    )
    assert idle() == set()
    # More live loads than one key batch: an answer, not a refusal.
    seed_ch_spans(
        [load(project, version) for _ in range(1025)],
        client=live_service,
        version_from_created_at=True,
    )
    assert idle() == set()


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


def test_move_verdict_excludes_agent_pinned_to_old_version(
    user,
    organization,
    workspace,
    hub_skill,
    publish_skill,
    make_skill_files,
    project,
    live_service,
):
    v1, v2, event = moved_skill(hub_skill, publish_skill, make_skill_files)
    before, after = START - timedelta(minutes=30), START + timedelta(minutes=30)
    rows = [
        # The pinned agent keeps loading v1 after the move, with failures.
        *rooted_loads(project, v1, before),
        *rooted_loads(project, v1, after, failed=3),
        *rooted_loads(project, v1, before, agent="mover"),
        *rooted_loads(project, v2, after, agent="mover"),
    ]
    seed_ch_spans(rows, client=live_service, version_from_created_at=True)
    response = get(
        user,
        organization,
        workspace,
        {"resource_id": str(hub_skill.pk), "event_id": str(event.pk), "window": "1h"},
        "comparison",
    )
    assert response.status_code == 200, response.data
    result = response.data["result"]
    assert result["verdict"] == "no_change" and result["trigger"] is None
    assert result["primary_action"] is None
    assert result["same_agents"]["agents"] == 1
    assert [row["agent"]["name"] for row in result["by_agent"]] == ["mover"]
    pinned = next(row for row in result["adoption"] if row["agent"]["name"] == "worker")
    assert pinned["share"] == 0
    assert pinned["not_moved_reason"] == "got_old_after_move"
    assert result["control"]["agents"] == 1
    runtime = library_move(user, organization, workspace, hub_skill)
    assert runtime["regression"] is False and runtime["move"]["verdict"] == "watching"
    closed = library_move(user, organization, workspace, hub_skill, LIST_CLOSED)
    assert closed["regression"] is False and closed["move"]["verdict"] == "no_change"
    assert not evidence_ids(
        user, organization, workspace, hub_skill, LIST_CLOSED, regressed=True
    )


def test_move_verdict_without_new_version_loads_is_watching(
    user,
    organization,
    workspace,
    hub_skill,
    publish_skill,
    make_skill_files,
    project,
    live_service,
):
    v1, _, event = moved_skill(hub_skill, publish_skill, make_skill_files)
    rows = [
        *rooted_loads(project, v1, START - timedelta(minutes=30)),
        *rooted_loads(project, v1, START + timedelta(minutes=30), failed=3),
    ]
    seed_ch_spans(rows, client=live_service, version_from_created_at=True)
    query = {
        "resource_id": str(hub_skill.pk),
        "event_id": str(event.pk),
        "window": "1h",
    }
    collecting = get(
        user,
        organization,
        workspace,
        {**query, "as_of": (START + timedelta(minutes=45)).isoformat()},
        "comparison",
    )
    assert collecting.status_code == 200, collecting.data
    result = collecting.data["result"]
    assert result["complete"] is False
    assert result["verdict"] == "watching" and result["trigger"] is None
    assert result["so_far"] is False and result["primary_action"] is None
    assert result["same_agents"]["agents"] == 0 and result["by_agent"] == []
    # A completed window with no moved-to loads stays not_enough_data.
    completed = get(user, organization, workspace, query, "comparison")
    assert completed.status_code == 200, completed.data
    assert completed.data["result"]["verdict"] == "not_enough_data"
    assert completed.data["result"]["primary_action"] is None
    # The card names the short side from these pooled counts: before is full.
    pooled = next(
        row
        for row in completed.data["result"]["all_agents"]["metrics"]
        if row["metric"] == "traces"
    )
    assert pooled["before_traces"] == 30 and pooled["after_traces"] == 0
    runtime = library_move(user, organization, workspace, hub_skill)
    assert runtime["regression"] is False and runtime["move"]["verdict"] == "watching"
    closed = library_move(user, organization, workspace, hub_skill, LIST_CLOSED)
    assert closed["regression"] is False
    assert closed["move"]["verdict"] not in TOO_FEW_FORBIDDEN
    assert not evidence_ids(
        user, organization, workspace, hub_skill, LIST_CLOSED, regressed=True
    )


def test_move_verdict_counts_only_new_version_loads_of_mixed_agent(
    user,
    organization,
    workspace,
    hub_skill,
    publish_skill,
    make_skill_files,
    project,
    live_service,
):
    v1, v2, event = moved_skill(hub_skill, publish_skill, make_skill_files)
    after = START + timedelta(minutes=30)
    old_after = rooted_loads(project, v1, after, failed=3)
    new_after = rooted_loads(project, v2, after)
    rows = [
        *rooted_loads(project, v1, START - timedelta(minutes=30)),
        *old_after,
        *new_after,
    ]
    seed_ch_spans(rows, client=live_service, version_from_created_at=True)
    response = get(
        user,
        organization,
        workspace,
        {"resource_id": str(hub_skill.pk), "event_id": str(event.pk), "window": "1h"},
        "comparison",
    )
    assert response.status_code == 200, response.data
    result = response.data["result"]
    assert result["verdict"] == "no_change" and result["trigger"] is None
    assert result["same_agents"]["agents"] == 1

    def traces(metrics):
        return next(row for row in metrics if row["metric"] == "traces")["after"]

    assert traces(result["same_agents"]["metrics"]) == 30
    assert traces(result["by_agent"][0]["metrics"]) == 30
    same_source = result["same_agents"]["links"]["after"]["traces"]["source"]
    agent_source = result["by_agent"][0]["links"]["after"]["traces"]["source"]
    assert same_source["version_id"] == agent_source["version_id"] == str(v2.pk)
    # Both after links open exactly the v2 traces, never the agent's v1 traces.
    candidates = list(
        dict.fromkeys(row["trace_id"] for row in [*old_after, *new_after])
    )
    expected = {row["trace_id"] for row in new_after}
    assert len(candidates) == 60 and len(expected) == 30
    same_link = result["same_agents"]["links"]["after"]["traces"]
    agent_link = result["by_agent"][0]["links"]["after"]["traces"]
    assert landing_ids(live_service, same_link, candidates) == expected
    assert landing_ids(live_service, agent_link, candidates) == expected
    # Adoption still reads every after-window load of the agent.
    assert result["adoption"][0]["share"] == 0.5
    runtime = library_move(user, organization, workspace, hub_skill)
    assert runtime["regression"] is False and runtime["move"]["verdict"] == "watching"
    # Closed, the old all-version count (60 traces, 3 failed) would read worse.
    closed = library_move(user, organization, workspace, hub_skill, LIST_CLOSED)
    assert closed["regression"] is False and closed["move"]["verdict"] == "no_change"


def test_move_verdict_with_too_few_new_version_loads_is_watching(
    user,
    organization,
    workspace,
    hub_skill,
    publish_skill,
    make_skill_files,
    project,
    live_service,
):
    v1, v2, event = moved_skill(hub_skill, publish_skill, make_skill_files)
    after = START + timedelta(minutes=30)
    rows = [
        *rooted_loads(project, v1, START - timedelta(minutes=30)),
        # Counted with these v1 loads, the old all-version after side was eligible.
        *rooted_loads(project, v1, after),
        *rooted_loads(project, v2, after, failed=29, count=29),
    ]
    seed_ch_spans(rows, client=live_service, version_from_created_at=True)
    query = {
        "resource_id": str(hub_skill.pk),
        "event_id": str(event.pk),
        "window": "1h",
        "as_of": (START + timedelta(minutes=45)).isoformat(),
    }
    response = get(user, organization, workspace, query, "comparison")
    assert response.status_code == 200, response.data
    result = response.data["result"]
    assert result["complete"] is False
    assert result["verdict"] == "watching" and result["trigger"] is None
    assert result["so_far"] is False and result["primary_action"] is None
    assert result["same_agents"]["agents"] == 1 and len(result["by_agent"]) == 1
    after_traces = next(
        row for row in result["same_agents"]["metrics"] if row["metric"] == "traces"
    )["after"]
    assert after_traces == 29
    runtime = library_move(user, organization, workspace, hub_skill)
    assert runtime["regression"] is False and runtime["move"]["verdict"] == "watching"
    closed = library_move(user, organization, workspace, hub_skill, LIST_CLOSED)
    assert closed["regression"] is False
    assert closed["move"]["verdict"] not in TOO_FEW_FORBIDDEN
    assert not evidence_ids(
        user, organization, workspace, hub_skill, LIST_CLOSED, regressed=True
    )


def test_context_usage_and_closure_comparison(
    user, organization, workspace, hub_skill, publish_skill, project, live_service
):
    from model_hub.models.skills_hub import HubSkill, HubSkillVersion
    from model_hub.models.skills_hub_v12 import HubSkillContextDependency

    leaf = publish_skill(hub_skill).version
    context = HubSkill.objects.create(
        organization=organization,
        workspace=workspace,
        name="qa-context",
        kind="agent_context",
    )
    one, two = [
        HubSkillVersion.objects.create(
            skill=context,
            number=n,
            digest="sha256:" + str(n) * 64,
            file_count=1,
            total_bytes=1,
            frontmatter={},
            checks={},
        )
        for n in (1, 2)
    ]
    HubSkillContextDependency.objects.create(
        organization=organization,
        workspace=workspace,
        parent_version=two,
        child_version=leaf,
        child_skill=hub_skill,
        mount="skills/help-desk",
        requested_selector={"version": 1},
    )
    row = load(project, leaf)
    context_attrs = {
        "fi.context.id": str(context.pk),
        "fi.context.version_id": str(two.pk),
        "fi.context.digest": two.digest,
    }
    row["span_attributes"].update(context_attrs)
    context_only = span(
        str(project.pk),
        str(uuid4()),
        name="context.load",
        span_attributes=context_attrs,
    )
    seed_ch_spans(
        [row, context_only], client=live_service, version_from_created_at=True
    )
    response = get(
        user,
        organization,
        workspace,
        params(context, kind="agent_context", context_version_id=str(two.pk)),
    )
    assert response.status_code == 200, response.data
    result = response.data["result"]
    assert result["rows"][0]["skill_id"] == str(hub_skill.pk)
    assert result["links_summary"][0]["loaded_versions"] == [1]
    old = get(
        user,
        organization,
        workspace,
        params(context, kind="agent_context", context_version_id=str(one.pk)),
    )
    assert old.status_code == 200 and old.data["result"]["rows"] == []
    event = HubSkillLabelEvent.objects.create(
        skill=context, label="production", from_version=1, to_version=2
    )
    HubSkillLabelEvent.objects.filter(pk=event.pk).update(created_at=START)
    compared = get(
        user,
        organization,
        workspace,
        {
            "resource_id": str(context.pk),
            "kind": "agent_context",
            "event_id": str(event.pk),
            "window": "1h",
        },
        "comparison",
    )
    assert compared.status_code == 200, compared.data
    traces = next(
        row
        for row in compared.data["result"]["all_agents"]["metrics"]
        if row["metric"] == "traces"
    )
    assert traces["after"] == 2  # context.load without any leaf load is a cohort member
    # Attribution belongs to the skill card; a context lists changed_skills.
    assert compared.data["result"]["attribution"] is None
    assert compared.data["result"]["changed_skills"] == [
        {
            "skill_id": str(hub_skill.pk),
            "name": hub_skill.name,
            "from_version": None,
            "to_version": 1,
            "change": "added",
        }
    ]


def test_context_comparison_excludes_denied_via(
    user,
    organization,
    workspace,
    hub_skill,
    publish_skill,
    project,
    live_service,
    settings,
):
    from model_hub.models.skills_hub import HubSkill, HubSkillVersion
    from model_hub.models.skills_hub_v12 import HubSkillContextDependency

    leaf = publish_skill(hub_skill).version
    context = HubSkill.objects.create(
        organization=organization,
        workspace=workspace,
        name="qa-via-context",
        kind="agent_context",
    )
    _one, two = [
        HubSkillVersion.objects.create(
            skill=context,
            number=n,
            digest="sha256:" + str(n) * 64,
            file_count=1,
            total_bytes=1,
            frontmatter={},
            checks={},
        )
        for n in (1, 2)
    ]
    HubSkillContextDependency.objects.create(
        organization=organization,
        workspace=workspace,
        parent_version=two,
        child_version=leaf,
        child_skill=hub_skill,
        mount="skills/help-desk",
        requested_selector={"version": 1},
    )
    context_attrs = {
        "fi.context.id": str(context.pk),
        "fi.context.version_id": str(two.pk),
        "fi.context.digest": two.digest,
    }
    rows = [load(project, leaf), load(project, leaf)]
    for row, via in zip(rows, ["sdk.read_file", "host.claude-code"], strict=True):
        row["span_attributes"].update(context_attrs)
        row["span_attributes"]["fi.skill.load.via"] = via
    # context.load carries no via (''), which is never denied.
    rows.append(
        span(
            str(project.pk),
            str(uuid4()),
            name="context.load",
            span_attributes=context_attrs,
        )
    )
    seed_ch_spans(rows, client=live_service, version_from_created_at=True)
    event = HubSkillLabelEvent.objects.create(
        skill=context, label="production", from_version=1, to_version=2
    )
    HubSkillLabelEvent.objects.filter(pk=event.pk).update(created_at=START)

    def after_traces():
        compared = get(
            user,
            organization,
            workspace,
            {
                "resource_id": str(context.pk),
                "kind": "agent_context",
                "event_id": str(event.pk),
                "window": "1h",
            },
            "comparison",
        )
        assert compared.status_code == 200, compared.data
        traces = next(
            row
            for row in compared.data["result"]["all_agents"]["metrics"]
            if row["metric"] == "traces"
        )
        return traces["after"]

    # Cohort members: both leaf loads and the context.load, unless denied.
    for denylist, expected in (
        ({}, 3),
        ({str(workspace.pk): ["host.claude-code"]}, 2),
        ({"*": ["host.claude-code"]}, 2),
        ({str(workspace.pk): ["host.codex"]}, 3),
    ):
        settings.SKILLS_LOAD_VIA_DENYLIST = denylist
        assert after_traces() == expected, denylist


def test_context_comparison_fallback_links_are_empty_cohorts():
    from django.core.cache import cache

    from tracer.services.clickhouse.query_builders.base import _unix_microseconds

    project, second = str(uuid4()), str(uuid4())
    facts = SimpleNamespace(
        query={"_context_comparison": True},
        resource=SimpleNamespace(pk=uuid4(), kind="agent_context"),
        start=START,
        end=END,
        projects={project: "First", second: "Second"},
        configs={},
        evals=[],
        metrics=lambda rows: {"traces": len(rows), "failed_requests": None},
        root_failed=lambda project_id, trace_id: False,
    )
    latency = [_unix_microseconds(START), _unix_microseconds(END)]

    def cohort(link):
        (item,) = link["filters"]
        assert item["column_id"] == "skill.trace_cohort"
        return cache.get(f"runtime-cohort:{item['filter_config']['filter_value']}")

    loads = [
        {"project_id": project, "trace_id": str(uuid4())},
        {"project_id": second, "trace_id": str(uuid4())},
    ]
    # No members, and the multi-project wrapper: neither may fall back to a
    # raw fi.context.id filter, which the B7 denylist does not judge.
    for rows in ([], loads):
        links = runtime_api.RuntimeFacts.links(facts, rows)
        assert links["project_id"] is None
        for kind in ("all", "failed", "slowest"):
            value = cohort(links[kind])
            expected = latency if kind == "slowest" else None
            assert value["traces"] == [] and value.get("latency_window") == expected
    # Each project still gets its own members.
    assert {
        option["projectId"]: cohort(option["link"])["traces"]
        for option in links["all"]["projects"]
    } == {row["project_id"]: [row["trace_id"]] for row in loads}


def landing_ids(client, link, candidates):
    """Exercise the same serializer and bounded trace-list query as Observe."""
    from tracer.serializers.filters import FilterListField
    from tracer.services.clickhouse.v2.query_builders.trace_list import (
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


def test_large_same_agent_and_eval_links_land_exactly(
    user,
    organization,
    workspace,
    hub_skill,
    publish_skill,
    make_skill_files,
    project,
    live_service,
):
    import json

    from model_hub.models.evals_metric import EvalTemplate
    from tracer.models.custom_eval_config import CustomEvalConfig

    v1 = publish_skill(hub_skill).version
    v2 = publish_skill(
        hub_skill, files=make_skill_files(hub_skill.name, body="Next instructions.")
    ).version
    event = HubSkillLabelEvent.objects.create(
        skill=hub_skill, label="production", from_version=1, to_version=2
    )
    HubSkillLabelEvent.objects.filter(pk=event.pk).update(created_at=START)
    template = EvalTemplate.objects.create(
        name="large-runtime", organization=organization, workspace=workspace, config={}
    )
    config = CustomEvalConfig.objects.create(
        name="Quality", project=project, eval_template=template
    )
    old = load(project, v1, start_time=START - timedelta(minutes=5))
    selected = [load(project, v2) for _ in range(205)]
    other = load(project, v2)
    other["span_attributes"]["gen_ai.agent.name"] = "another-agent"
    roots = [
        span(
            str(project.pk),
            row["trace_id"],
            name="request",
            parent_span_id="",
            span_attributes={},
            status="ERROR" if index < 31 else "OK",
        )
        for index, row in enumerate([*selected, other])
    ]
    old_root = span(
        str(project.pk),
        old["trace_id"],
        name="request",
        parent_span_id="",
        span_attributes={},
        start_time=START - timedelta(minutes=6),
    )
    seed_ch_spans(
        [old, old_root, other, *selected, *roots],
        client=live_service,
        version_from_created_at=True,
    )
    live_service.insert(
        "tracer_eval_logger_v2",
        [
            [uuid4(), row["trace_id"], row["id"], config.pk, 0.0, START, START]
            for row in selected
        ],
        column_names=[
            "id",
            "trace_id",
            "observation_span_id",
            "custom_eval_config_id",
            "output_float",
            "created_at",
            "updated_at",
        ],
    )
    response = get(
        user,
        organization,
        workspace,
        {
            "resource_id": str(hub_skill.pk),
            "event_id": str(event.pk),
            "window": "1h",
            "as_of": END.isoformat(),
        },
        "comparison",
    )
    assert response.status_code == 200, response.data
    links = response.data["result"]["same_agents"]["links"]["after"]
    candidates = [row["trace_id"] for row in [*selected, other]]
    expected = {row["trace_id"] for row in selected}
    for metric in ("traces", "latency_p95", "cost_per_trace", f"eval:{config.pk}"):
        assert len(json.dumps(links[metric], default=str)) < 3500
        assert landing_ids(live_service, links[metric], candidates) == expected
        if metric == "traces":
            snapshot = links[metric]["source"]["snapshot"]
            assert landing_ids(
                live_service,
                snapshot["links"]["before"][metric],
                [old["trace_id"], *candidates],
            ) == {old["trace_id"]}
            assert "snapshot" not in snapshot["links"]["after"][metric]["source"]
    assert landing_ids(live_service, links["failed_requests"], candidates) == {
        row["trace_id"] for row in selected[:31]
    }


def test_mismatch_links_preserve_project_and_exact_membership(
    user, organization, workspace, hub_skill, publish_skill, project, live_service
):
    version = publish_skill(hub_skill).version
    good, bad = load(project, version), load(project, version)
    bad["span_attributes"]["fi.skill.digest"] = "sha256:" + "e" * 64
    roots = [
        span(
            str(project.pk),
            row["trace_id"],
            name="request",
            parent_span_id="",
            span_attributes={},
        )
        for row in (good, bad)
    ]
    seed_ch_spans(
        [good, bad, *roots], client=live_service, version_from_created_at=True
    )
    response = get(user, organization, workspace, params(hub_skill))
    assert response.status_code == 200, response.data
    link = response.data["result"]["mismatch"]["links"]["all"]
    assert landing_ids(live_service, link, [good["trace_id"], bad["trace_id"]]) == {
        bad["trace_id"]
    }


def test_agent_and_adoption_navigation_is_authoritative(
    user,
    organization,
    workspace,
    hub_skill,
    publish_skill,
    make_skill_files,
    project,
    live_service,
):
    from model_hub.models.skills_hub import HubSkill, HubSkillVersion
    from model_hub.models.skills_hub_v12 import (
        HubSkillContextBinding,
        HubSkillContextDependency,
    )

    leaf = publish_skill(hub_skill).version
    publish_skill(
        hub_skill, files=make_skill_files(hub_skill.name, body="Next instructions.")
    )
    context = HubSkill.objects.create(
        organization=organization,
        workspace=workspace,
        name="support-context",
        kind="agent_context",
    )
    version = HubSkillVersion.objects.create(
        skill=context,
        number=1,
        digest="sha256:" + "1" * 64,
        file_count=1,
        total_bytes=1,
        frontmatter={},
        checks={},
    )
    HubSkillContextDependency.objects.create(
        organization=organization,
        workspace=workspace,
        parent_version=version,
        child_skill=hub_skill,
        child_version=leaf,
        mount="skills/support",
        requested_selector={"label": "production"},
    )
    binding = HubSkillContextBinding.objects.create(
        organization=organization,
        workspace=workspace,
        context=context,
        name="Runtime app",
        kind="runtime",
        selector={"label": "production"},
        update_mode="manual",
        profile="qa",
        profile_version="1",
        expected_report_interval_seconds=60,
    )
    row = load(project, leaf)
    row["span_attributes"].update(
        {
            "fi.context.id": str(context.pk),
            "fi.context.version_id": str(version.pk),
            "fi.skill.via_context.version_id": str(version.pk),
            "fi.context.binding_id": str(binding.pk),
        }
    )
    seed_ch_spans([row], client=live_service, version_from_created_at=True)
    response = get(
        user,
        organization,
        workspace,
        params(
            hub_skill, project_id=str(project.pk), service="support", agent="worker"
        ),
    )
    assert response.status_code == 200, response.data
    agent = response.data["result"]["agent"]
    assert agent["context"] == {
        "id": str(context.pk),
        "name": context.name,
        "version_id": str(version.pk),
        "version": 1,
    }
    assert agent["binding_id"] == str(binding.pk)
    event = HubSkillLabelEvent.objects.create(
        skill=hub_skill, label="production", from_version=1, to_version=2
    )
    HubSkillLabelEvent.objects.filter(pk=event.pk).update(created_at=START)
    compared = get(
        user,
        organization,
        workspace,
        {"resource_id": str(hub_skill.pk), "event_id": str(event.pk), "window": "1h"},
        "comparison",
    )
    assert compared.status_code == 200, compared.data
    adoption = compared.data["result"]["adoption"][0]
    assert adoption["not_moved_reason"] == "waiting_for_context_release"
    assert adoption["context"]["id"] == str(context.pk)
    assert adoption["binding_id"] == str(binding.pk)


def test_comparison_cursor_pins_as_of(
    user, organization, workspace, hub_skill, publish_skill, project, live_service
):
    version = publish_skill(hub_skill).version
    first, second = load(project, version), load(project, version)
    second["span_attributes"]["gen_ai.agent.name"] = "second-agent"
    seed_ch_spans([first, second], client=live_service, version_from_created_at=True)
    event = HubSkillLabelEvent.objects.create(
        skill=hub_skill, label="production", from_version=None, to_version=1
    )
    HubSkillLabelEvent.objects.filter(pk=event.pk).update(created_at=START)
    query = {
        "resource_id": str(hub_skill.pk),
        "event_id": str(event.pk),
        "as_of": END.isoformat(),
        "window": "1h",
        "limit": 1,
    }
    first_page = get(user, organization, workspace, query, "comparison")
    assert first_page.status_code == 200, first_page.data
    cursor = first_page.data["result"]["next_cursor"]
    assert cursor
    second_page = get(
        user, organization, workspace, {**query, "cursor": cursor}, "comparison"
    )
    assert second_page.status_code == 200, second_page.data
    assert second_page.data["result"]["next_cursor"] is None
    assert (
        first_page.data["result"]["adoption"][0]["agent"]["key"]
        != second_page.data["result"]["adoption"][0]["agent"]["key"]
    )
    changed = get(
        user,
        organization,
        workspace,
        {**query, "cursor": cursor, "as_of": (END - timedelta(seconds=1)).isoformat()},
        "comparison",
    )
    assert (
        changed.status_code == 400 and changed.data["code"] == "invalid_runtime_query"
    )


def two_agent_move(hub_skill, publish_skill, project, live_service):
    version = publish_skill(hub_skill).version
    first, second = load(project, version), load(project, version)
    second["span_attributes"]["gen_ai.agent.name"] = "second-agent"
    seed_ch_spans([first, second], client=live_service, version_from_created_at=True)
    event = HubSkillLabelEvent.objects.create(
        skill=hub_skill, label="production", from_version=None, to_version=1
    )
    HubSkillLabelEvent.objects.filter(pk=event.pk).update(created_at=START)
    return event


def test_comparison_cursor_keeps_first_page_move(
    user, organization, workspace, hub_skill, publish_skill, project, live_service
):
    moved = two_agent_move(hub_skill, publish_skill, project, live_service)
    query = {"resource_id": str(hub_skill.pk), "window": "1h", "limit": 1}
    first_page = get(user, organization, workspace, query, "comparison")
    assert first_page.status_code == 200, first_page.data
    assert first_page.data["result"]["event_id"] == str(moved.pk)
    cursor = first_page.data["result"]["next_cursor"]
    assert cursor
    # A newer move lands between the page reads, before the server's clock.
    newer = HubSkillLabelEvent.objects.create(
        skill=hub_skill, label="production", from_version=1, to_version=None
    )
    HubSkillLabelEvent.objects.filter(pk=newer.pk).update(
        created_at=START + timedelta(minutes=10)
    )
    second_page = get(
        user, organization, workspace, {**query, "cursor": cursor}, "comparison"
    )
    assert second_page.status_code == 200, second_page.data
    assert second_page.data["result"]["event_id"] == str(moved.pk)
    assert second_page.data["result"]["next_cursor"] is None
    assert (
        first_page.data["result"]["adoption"][0]["agent"]["key"]
        != second_page.data["result"]["adoption"][0]["agent"]["key"]
    )
    # Cursors issued before the pin existed keep per-page resolution.
    payload = signing.loads(cursor, salt=runtime_reads.CURSOR_SALT)
    assert payload.pop("pin")["event_id"] == str(moved.pk)
    unpinned = signing.dumps(payload, salt=runtime_reads.CURSOR_SALT, compress=True)
    old = get(
        user, organization, workspace, {**query, "cursor": unpinned}, "comparison"
    )
    assert old.status_code == 200, old.data
    assert old.data["result"]["event_id"] == str(newer.pk)
    naive = signing.dumps(
        {**payload, "pin": {"event_id": str(moved.pk), "now": "2026-11-01T12:20"}},
        salt=runtime_reads.CURSOR_SALT,
        compress=True,
    )
    rejected = get(
        user, organization, workspace, {**query, "cursor": naive}, "comparison"
    )
    assert (
        rejected.status_code == 400 and rejected.data["code"] == "invalid_runtime_query"
    )
    # A pinned move that no longer resolves never falls back to the latest move.
    HubSkillLabelEvent.objects.filter(pk=moved.pk).delete()
    deleted = get(
        user, organization, workspace, {**query, "cursor": cursor}, "comparison"
    )
    assert deleted.status_code == 404, deleted.data
    assert deleted.data["code"] == "runtime_event_not_found"


def test_comparison_cursor_keeps_first_page_clock(
    user,
    organization,
    workspace,
    hub_skill,
    publish_skill,
    project,
    live_service,
    monkeypatch,
):
    two_agent_move(hub_skill, publish_skill, project, live_service)
    # This agent loads after page 1's clock but inside the after window, and its
    # page key sorts after page 1's last row.
    late_at = START + timedelta(minutes=30)
    late = load(
        project,
        hub_skill.versions.latest("number"),
        start_time=late_at,
        end_time=late_at + timedelta(milliseconds=7),
        created_at=late_at,
    )
    late["span_attributes"]["gen_ai.agent.name"] = "third-agent"
    seed_ch_spans([late], client=live_service, version_from_created_at=True)
    clock = [START + timedelta(minutes=20)]
    monkeypatch.setattr(
        runtime_api,
        "timezone",
        SimpleNamespace(now=lambda: clock[0], is_naive=timezone.is_naive),
    )
    query = {"resource_id": str(hub_skill.pk), "window": "1h", "limit": 1}
    first_page = get(user, organization, workspace, query, "comparison")
    assert first_page.status_code == 200, first_page.data
    assert first_page.data["result"]["complete"] is False
    assert first_page.data["result"]["collecting"] is not None
    cursor = first_page.data["result"]["next_cursor"]
    assert cursor
    # Page 2 is read after the after window would have closed.
    clock[0] = END + timedelta(minutes=5)
    second_page = get(
        user, organization, workspace, {**query, "cursor": cursor}, "comparison"
    )
    assert second_page.status_code == 200, second_page.data
    assert second_page.data["result"]["complete"] is False
    assert second_page.data["result"]["next_cursor"] is None
    # The after window still ends at page 1's clock, START + 20 minutes.
    collecting = second_page.data["result"]["collecting"]
    assert collecting == first_page.data["result"]["collecting"]
    assert collecting["hours_elapsed"] == pytest.approx(20 / 60)
    assert (
        second_page.data["result"]["all_agents"]["metrics"]
        == first_page.data["result"]["all_agents"]["metrics"]
    )
    agents = {
        row["agent"]["name"]
        for page in (first_page, second_page)
        for row in page.data["result"]["adoption"]
    }
    assert agents == {"second-agent", "worker"}


def test_mult_project_usage_links_keep_verified_sets(
    user, organization, workspace, hub_skill, publish_skill, project, live_service
):
    second = Project.objects.create(
        organization=organization,
        workspace=workspace,
        name="Second project",
        trace_type="observe",
        model_type="GenerativeLLM",
    )
    version = publish_skill(hub_skill).version
    shared = str(uuid4())
    good = load(project, version, shared)
    other = load(second, version)
    mismatch = load(second, version, shared)
    mismatch["span_attributes"]["fi.skill.digest"] = "sha256:" + "e" * 64
    rows = [good, other, mismatch]
    roots = [
        span(
            row["project_id"],
            row["trace_id"],
            name="request",
            parent_span_id="",
            span_attributes={},
        )
        for row in rows
    ]
    seed_ch_spans([*rows, *roots], client=live_service, version_from_created_at=True)
    response = get(user, organization, workspace, params(hub_skill))
    assert response.status_code == 200, response.data
    links = response.data["result"]["rows"][0]["links"]["all"]
    assert links["project_id"] is None
    by_project = {item["projectId"]: item["link"] for item in links["projects"]}
    assert landing_ids(
        live_service, by_project[str(project.pk)], [shared, other["trace_id"]]
    ) == {shared}
    assert landing_ids(
        live_service, by_project[str(second.pk)], [shared, other["trace_id"]]
    ) == {other["trace_id"]}


def test_unavailable_cohort_store_is_typed(
    user,
    organization,
    workspace,
    hub_skill,
    publish_skill,
    project,
    live_service,
    monkeypatch,
):
    version = publish_skill(hub_skill).version
    seed_ch_spans(
        [load(project, version)], client=live_service, version_from_created_at=True
    )

    def unavailable(*args, **kwargs):
        raise OSError("internal connection details")

    monkeypatch.setattr(runtime_api.runtime_cohorts, "cohort_filter", unavailable)
    response = get(user, organization, workspace, params(hub_skill))
    assert (
        response.status_code == 503
        and response.data["code"] == "runtime_read_unavailable"
    )
    assert "internal connection details" not in str(response.data)


def test_version_selection_does_not_call_other_published_contents_mismatched(
    user,
    organization,
    workspace,
    hub_skill,
    publish_skill,
    make_skill_files,
    project,
    live_service,
):
    one = publish_skill(hub_skill).version
    two = publish_skill(
        hub_skill,
        files=make_skill_files(hub_skill.name, body="Second published contents."),
    ).version
    seed_ch_spans(
        [load(project, one), load(project, two)],
        client=live_service,
        version_from_created_at=True,
    )
    response = get(
        user, organization, workspace, params(hub_skill, version_ids=str(one.pk))
    )
    assert response.status_code == 200, response.data
    assert response.data["result"]["summary"]["loads"] == 1
    assert response.data["result"]["mismatch"] is None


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


def test_move_attribution_names_changed_co_loaded_skills_and_only_this_skill(
    user,
    organization,
    workspace,
    hub_actor,
    hub_skill,
    publish_skill,
    make_skill_files,
    project,
    live_service,
):
    v1, v2, event = moved_skill(hub_skill, publish_skill, make_skill_files)
    args = (organization, workspace, hub_actor, publish_skill, make_skill_files)
    triage, t1, t2 = new_skill(*args, "triage")
    steady, s1, _ = new_skill(*args, "steady")
    before_at, after_at = START - timedelta(minutes=30), START + timedelta(minutes=30)
    old = rooted_loads(project, v1, before_at, count=60)
    new = rooted_loads(project, v2, after_at, count=60, failed=6)
    # An agent pinned to v1 is outside the same-agent cohort, so it is not counted.
    pinned = rooted_loads(project, v1, START - timedelta(minutes=20), agent="pinned")
    rows = [
        *old,
        *new,
        *pinned,
        *co_loads(project, old, t1, range(10)),
        *co_loads(project, new, t2, range(12)),
        *co_loads(project, old, s1, range(50, 55)),
        *co_loads(project, new, s1, range(50, 55)),
        *co_loads(project, pinned, t1, range(5)),
    ]
    seed_ch_spans(rows, client=live_service, version_from_created_at=True)
    response = get(
        user,
        organization,
        workspace,
        attribution_query(hub_skill, event),
        "comparison",
    )
    assert response.status_code == 200, response.data
    result = response.data["result"]
    attribution = result["attribution"]
    assert attribution["available"] is True and "reason" not in attribution
    assert attribution["before"] == {"traces": 60, "multi_skill_traces": 15}
    assert attribution["after"] == {"traces": 60, "multi_skill_traces": 17}
    assert attribution["unrecognized"] == {"before": 0, "after": 0}
    # Changed rows come first; versions are the observed version numbers.
    assert attribution["co_loaded"] == [
        {
            "skill_id": str(triage.pk),
            "name": triage.name,
            "before_versions": [t1.number],
            "after_versions": [t2.number],
            "before_traces": 10,
            "after_traces": 12,
            "changed": True,
        },
        {
            "skill_id": str(steady.pk),
            "name": steady.name,
            "before_versions": [s1.number],
            "after_versions": [s1.number],
            "before_traces": 5,
            "after_traces": 5,
            "changed": False,
        },
    ]
    only = attribution["only_this_skill"]
    assert only["agents"] == 1
    traces = metric_row(only["metrics"], "traces")
    assert (traces["before"], traces["after"]) == (45, 43)
    # Every failed after-trace also loaded another skill: only this skill is clean,
    # while the verdict's pooled cohort still carries all six failures.
    failed = metric_row(only["metrics"], "failed_requests")
    assert failed["after_count"] == 0 and failed["delta"] == pytest.approx(0)
    pooled = metric_row(result["same_agents"]["metrics"], "failed_requests")
    assert pooled["after_count"] == 6 and pooled["delta"] == pytest.approx(0.1)
    # The links open exactly the traces with no other skill load.
    old_ids, new_ids = trace_ids(old), trace_ids(new)
    skipped_old = {*range(10), *range(50, 55)}
    skipped_new = {*range(12), *range(50, 55)}
    clean_old = {old_ids[i] for i in range(60) if i not in skipped_old}
    clean_new = {new_ids[i] for i in range(60) if i not in skipped_new}
    before_link = only["links"]["before"]["traces"]
    after_link = only["links"]["after"]["traces"]
    assert landing_ids(live_service, before_link, old_ids) == clean_old
    assert landing_ids(live_service, after_link, new_ids) == clean_new
    assert after_link["source"]["version_id"] == str(v2.pk)


def test_attribution_leaves_verdict_trigger_and_cohorts_byte_identical(
    user,
    organization,
    workspace,
    hub_actor,
    hub_skill,
    publish_skill,
    make_skill_files,
    project,
    live_service,
):
    v1, v2, event = moved_skill(hub_skill, publish_skill, make_skill_files)
    args = (organization, workspace, hub_actor, publish_skill, make_skill_files)
    _, t1, t2 = new_skill(*args, "triage")
    old = rooted_loads(project, v1, START - timedelta(minutes=30), count=60)
    new = rooted_loads(project, v2, START + timedelta(minutes=30), count=60, failed=9)
    seed_ch_spans([*old, *new], client=live_service, version_from_created_at=True)
    query = attribution_query(hub_skill, event)
    alone = get(user, organization, workspace, query, "comparison")
    assert alone.status_code == 200, alone.data
    base = alone.data["result"]
    assert base["verdict"] == "worse" and base["trigger"] is not None
    assert base["attribution"]["before"]["multi_skill_traces"] == 0
    seed_ch_spans(
        [
            *co_loads(project, old, t1, range(40)),
            *co_loads(project, new, t2, range(45)),
        ],
        client=live_service,
        version_from_created_at=True,
    )
    shared = get(user, organization, workspace, query, "comparison")
    assert shared.status_code == 200, shared.data
    result = shared.data["result"]
    assert result["attribution"]["before"]["multi_skill_traces"] == 40
    assert result["attribution"]["after"]["multi_skill_traces"] == 45
    for key in ("verdict", "trigger", "same_agents", "by_agent"):
        assert json.dumps(result[key], sort_keys=True, default=str) == json.dumps(
            base[key], sort_keys=True, default=str
        )
    assert without_attribution(result) == without_attribution(base)


def test_attribution_never_names_foreign_archived_or_mismatched_skills(
    user,
    organization,
    workspace,
    hub_actor,
    hub_skill,
    hub_other_workspace,
    publish_skill,
    make_skill_files,
    project,
    live_service,
):
    from model_hub.models.skills_hub import HubSkill

    v1, v2, event = moved_skill(hub_skill, publish_skill, make_skill_files)
    args = (organization, workspace, hub_actor, publish_skill, make_skill_files)
    named, n1, _ = new_skill(*args, "triage")
    foreign, f1, _ = new_skill(*args, "foreign-skill")
    archived, a1, _ = new_skill(*args, "archived-skill")
    HubSkill._base_manager.filter(pk=foreign.pk).update(workspace=hub_other_workspace)
    HubSkill._base_manager.filter(pk=archived.pk).update(deleted=True)
    old = rooted_loads(project, v1, START - timedelta(minutes=30), count=40)
    new = rooted_loads(project, v2, START + timedelta(minutes=30), count=40)
    wrong_digest = co_loads(project, old, n1, range(8, 12))
    wrong_skill = co_loads(project, old, n1, range(12, 16))
    unknown_version = co_loads(project, old, n1, range(16, 20))
    for row in wrong_digest:
        row["span_attributes"]["fi.skill.digest"] = "sha256:" + "e" * 64
    for row in wrong_skill:
        row["span_attributes"]["fi.skill.id"] = str(foreign.pk)
    for row in unknown_version:
        row["span_attributes"]["fi.skill.version_id"] = str(uuid4())
    rows = [
        *old,
        *new,
        *co_loads(project, old, f1, range(0, 4)),
        *co_loads(project, old, a1, range(4, 8)),
        *wrong_digest,
        *wrong_skill,
        *unknown_version,
        *co_loads(project, old, n1, range(20, 25)),
    ]
    seed_ch_spans(rows, client=live_service, version_from_created_at=True)
    response = get(
        user,
        organization,
        workspace,
        attribution_query(hub_skill, event),
        "comparison",
    )
    assert response.status_code == 200, response.data
    attribution = response.data["result"]["attribution"]
    assert attribution["before"] == {"traces": 40, "multi_skill_traces": 25}
    assert attribution["after"] == {"traces": 40, "multi_skill_traces": 0}
    # Every unverifiable identity is only counted; each also ends "only this skill".
    assert attribution["unrecognized"] == {"before": 20, "after": 0}
    assert [row["skill_id"] for row in attribution["co_loaded"]] == [str(named.pk)]
    assert attribution["co_loaded"][0]["before_traces"] == 5
    traces = metric_row(attribution["only_this_skill"]["metrics"], "traces")
    assert (traces["before"], traces["after"]) == (15, 40)
    body = json.dumps(response.data, default=str)
    for hidden in (foreign, archived):
        assert hidden.name not in body and str(hidden.pk) not in body
    for version in (f1, a1):
        assert str(version.pk) not in body and version.digest not in body


def break_member_reads(monkeypatch, error):
    healthy = runtime_api.V2AnalyticsQueryService

    class Service(healthy):
        def execute_ch_query(self, sql, params, **kwargs):
            if "member_trace_ids" in params:
                raise error
            return super().execute_ch_query(sql, params, **kwargs)

    monkeypatch.setattr(runtime_api, "V2AnalyticsQueryService", Service)


@pytest.mark.parametrize("failure", ["deadline", "overflow"])
def test_attribution_fails_soft_on_deadline_or_sentinel(
    user,
    organization,
    workspace,
    hub_actor,
    hub_skill,
    publish_skill,
    make_skill_files,
    project,
    live_service,
    monkeypatch,
    failure,
):
    from tracer.services.clickhouse.read_budget import ReadDeadlineExceeded

    v1, v2, event = moved_skill(hub_skill, publish_skill, make_skill_files)
    args = (organization, workspace, hub_actor, publish_skill, make_skill_files)
    _, t1, t2 = new_skill(*args, "triage")
    old = rooted_loads(project, v1, START - timedelta(minutes=30), count=40)
    new = rooted_loads(project, v2, START + timedelta(minutes=30), count=40, failed=4)
    seed_ch_spans(
        [
            *old,
            *new,
            *co_loads(project, old, t1, range(10)),
            *co_loads(project, new, t2, range(10)),
        ],
        client=live_service,
        version_from_created_at=True,
    )
    query = attribution_query(hub_skill, event)
    healthy = get(user, organization, workspace, query, "comparison")
    assert healthy.status_code == 200, healthy.data
    assert healthy.data["result"]["attribution"]["available"] is True
    if failure == "deadline":
        break_member_reads(monkeypatch, ReadDeadlineExceeded("internal diagnostic"))
    else:
        monkeypatch.setattr(skill_runtime, "_MEMBER_LOAD_SENTINEL", 3)
        monkeypatch.setattr(runtime_api, "MEMBER_LOAD_LIMIT", 2)
    soft = get(user, organization, workspace, query, "comparison")
    assert soft.status_code == 200, soft.data
    result = soft.data["result"]
    assert result["attribution"] == {"available": False, "reason": failure}
    assert without_attribution(result) == without_attribution(healthy.data["result"])
    assert "internal diagnostic" not in str(soft.data)


def test_move_consequence_verdict_is_unchanged_by_co_loaded_skills(
    organization,
    workspace,
    hub_actor,
    hub_skill,
    publish_skill,
    make_skill_files,
    project,
    live_service,
):
    v1, v2, event = moved_skill(hub_skill, publish_skill, make_skill_files)
    event.refresh_from_db()
    args = (organization, workspace, hub_actor, publish_skill, make_skill_files)
    _, t1, t2 = new_skill(*args, "triage")
    old = rooted_loads(project, v1, START - timedelta(minutes=30), count=40)
    new = rooted_loads(project, v2, START + timedelta(minutes=30), count=40, failed=6)
    seed_ch_spans([*old, *new], client=live_service, version_from_created_at=True)
    scope = SkillScope(hub_skill.organization_id, hub_skill.workspace_id)

    def judge():
        return runtime_api.move_consequence_verdict(
            scope=scope,
            workspace=workspace,
            resource=hub_skill,
            event=event,
            now=START + timedelta(hours=2),
            window_hours=1,
        )

    alone = judge()
    assert alone["finished"] is True and alone["agents"] == 1
    seed_ch_spans(
        [
            *co_loads(project, old, t1, range(30)),
            *co_loads(project, new, t2, range(30)),
        ],
        client=live_service,
        version_from_created_at=True,
    )
    assert judge() == alone
