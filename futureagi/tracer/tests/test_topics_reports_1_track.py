"""Tracking a topic from Reports and Ask, v2: /tracer/topics/track/.

POST adds `force`, `existing` (the topic that already counts the source) and
`near_duplicate` (an open topic whose name looks close), keeps the legacy
three keys for a source tracked before, and starts sorting once the new
topic is saved. GET lists the categories of one report already tracked, for
the report's "In Topics" marker.
"""

from __future__ import annotations

import uuid
from datetime import timedelta

import pytest
from django.utils import timezone
from rest_framework import status

from model_hub.models.evals_metric import EvalTemplate
from tracer.models.custom_eval_config import CustomEvalConfig
from tracer.models.eval_task import EvalTask, EvalTaskStatus, RunType
from tracer.models.insights import InsightConfig, InsightRun, InsightUnit
from tracer.models.instant_eval import InstantEvalAnswer, InstantEvalRow, InstantEvalRun
from tracer.models.topics import (
    Topic,
    TopicConfig,
    TopicEdit,
    TopicOrigin,
    TopicStatus,
)
from tracer.tests._topics import elsewhere, live, switch_on, topic, viewer
from tracer.tests.test_instant_eval_insights_licensing import (
    _keep_service_state as _keep_service_state,
)
from tracer.views.topics import track as track_views

pytestmark = pytest.mark.django_db

TRACK = "/tracer/topics/track/"


class _Rows:
    def __init__(self, count):
        self._count = count

    def count(self):
        return self._count


class _Store:
    """A stand-in for the Topics store: the topic each unit is sorted into,
    the units a topic got this week, and merges followed to their target."""

    def __init__(self):
        self.by_unit = {}
        self.week = 0
        self.asked = []

    def topics_for_units(self, project, unit_ids, lenses=None):
        self.asked.append((list(unit_ids), lenses))
        return {unit: self.by_unit[unit] for unit in unit_ids if unit in self.by_unit}

    def assignments(self, project, lens, **kwargs):
        return _Rows(self.week)

    def resolve_topic(self, found):
        while found.merged_into_id:
            found = Topic.objects.get(pk=found.merged_into_id)
        return found


class _Starts:
    def __init__(self):
        self.calls = []

    def __call__(self, *args):
        self.calls.append(args)
        return "topics-resort"


@pytest.fixture(autouse=True)
def topics_on(_keep_service_state, settings, monkeypatch):
    switch_on(settings, monkeypatch, "turing_models")
    return settings


@pytest.fixture(autouse=True)
def store(monkeypatch):
    stub = _Store()
    monkeypatch.setattr(track_views, "topic_store", stub)
    return stub


@pytest.fixture(autouse=True)
def started(monkeypatch):
    starts = _Starts()
    monkeypatch.setattr(track_views, "start_resort", starts)
    return starts


@pytest.fixture
def report(observe_project):
    config = InsightConfig.objects.create(
        project=observe_project,
        organization=observe_project.organization,
        workspace=observe_project.workspace,
        name="What do users want?",
        unit="sessions",
        lens="usage",
        question="What do users want?",
    )
    run = InsightRun.objects.create(
        config=config,
        project=observe_project,
        organization=observe_project.organization,
        workspace=observe_project.workspace,
        unit="sessions",
        status="completed",
        result={
            "categories": [
                {"id": "c1", "name": "Refunds", "level": 1},
                {"id": "c2", "name": "Orders", "level": 1},
            ]
        },
    )
    return config, run


@pytest.fixture
def question(observe_project):
    """An Ask question on the project, answered "Partly" once."""
    template = EvalTemplate.objects.create(
        name="Was it resolved?",
        organization=observe_project.organization,
        workspace=observe_project.workspace,
        config={"type": "category", "criteria": "Was it resolved"},
    )
    config = CustomEvalConfig.objects.create(
        name="Was it resolved?",
        project=observe_project,
        eval_template=template,
        config={},
        mapping={},
        filters={},
    )
    task = EvalTask.objects.create(
        project=observe_project,
        name="Instant eval · sessions",
        filters={},
        run_type=RunType.HISTORICAL,
        row_type="sessions",
        status=EvalTaskStatus.COMPLETED,
    )
    task.evals.add(config)
    InstantEvalRun.objects.create(
        eval_task=task,
        project=observe_project,
        organization=observe_project.organization,
        unit="sessions",
        row_type="sessions",
    )
    row = InstantEvalRow.objects.create(task_id=task.id, row_id="s1", unit="sessions")
    InstantEvalAnswer.objects.create(
        task_id=task.id, row=row, config_id=config.id, label="Partly"
    )
    return task, config


def from_report(report, category_id="c1", run=None):
    config, first = report
    return {
        "kind": "insights",
        "config_id": str(config.id),
        "run_id": str((run or first).id),
        "category_id": category_id,
    }


def post(client, project, source, *, lens="want", name="Refunds", force=None):
    body = {
        "project_id": str(project.id),
        "lens": lens,
        "name": name,
        "description": "Users asking for their money back.",
        "from": source,
    }
    if force is not None:
        body["force"] = force
    return client.post(TRACK, body, format="json")


def get(client, project, config_id):
    return client.get(
        TRACK, {"project_id": str(project.id), "config_id": str(config_id)}
    )


def aged(found, minutes):
    """Sets when the topic was made, so "newest" and "older" don't hang on
    two inserts landing in the same microsecond."""
    at = timezone.now() - timedelta(minutes=minutes)
    Topic.objects.filter(pk=found.pk).update(created_at=at)
    found.refresh_from_db()
    return found


def sorted_into(store, units, found, lens="want"):
    for unit in units:
        store.by_unit[unit] = [
            {
                "lens": lens,
                "topic_id": str(found.id),
                "name": found.name,
                "status": found.status,
                "sorting": False,
            }
        ]


def units_of(report, count, category_id="c1"):
    """``count`` sessions of the category in the report's run, stored with
    upper-case ids; Topics keys them in lower case."""
    _, run = report
    ids = [str(uuid.uuid4()) for _ in range(count)]
    for unit_id in ids:
        InsightUnit.objects.create(
            run=run,
            unit_id=unit_id.upper(),
            status="done",
            included=True,
            category_id=category_id,
        )
    return ids


def test_created_track_returns_v2_shape_and_starts_resort_on_commit(
    auth_client, observe_project, report, started, django_capture_on_commit_callbacks
):
    live(observe_project)

    with django_capture_on_commit_callbacks(execute=True):
        response = post(auth_client, observe_project, from_report(report))

    assert response.status_code == status.HTTP_200_OK, response.content
    result = response.json()["result"]
    assert result["status"] == "sorting"
    assert result["already_exists"] is False
    assert result["existing"] is None
    assert result["near_duplicate"] is None
    tracked = Topic.objects.get(id=result["topic_id"])
    assert tracked.status == TopicStatus.CANDIDATE
    assert tracked.origin_ref == from_report(report)
    edit = TopicEdit.objects.get(project=observe_project)
    assert started.calls == [
        (
            str(observe_project.id),
            str(observe_project.organization_id),
            "want",
            [str(tracked.id)],
            str(edit.id),
        )
    ]
    assert tracked.sort_progress["started_at"]
    assert tracked.sort_progress["finished_at"] is None


def test_same_category_from_a_later_run_is_the_same_source(
    auth_client, observe_project, report
):
    live(observe_project)
    config, run = report
    first = post(auth_client, observe_project, from_report(report))
    topic_id = first.json()["result"]["topic_id"]
    later = InsightRun.objects.create(
        config=config,
        project=observe_project,
        organization=observe_project.organization,
        workspace=observe_project.workspace,
        unit="sessions",
        status="completed",
        result=run.result,
    )

    again = post(
        auth_client,
        observe_project,
        from_report(report, run=later),
        name="Refunds again",
        force=True,
    )

    assert again.status_code == status.HTTP_200_OK, again.content
    # The legacy shape, exactly: no `existing`, no `near_duplicate`.
    assert again.json()["result"] == {
        "topic_id": topic_id,
        "status": "sorting",
        "already_exists": True,
    }
    assert Topic.objects.count() == 1
    assert TopicEdit.objects.count() == 1


def test_dominant_assignment_match_returns_existing_without_creating(
    auth_client, observe_project, report, store, started
):
    live(observe_project)
    refunds = topic(observe_project, "Refund status")
    orders = topic(observe_project, "Orders placed")
    units = units_of(report, 20)
    sorted_into(store, units[:15], refunds)
    sorted_into(store, units[15:], orders)
    store.week = 980

    response = post(auth_client, observe_project, from_report(report))

    assert response.status_code == status.HTTP_200_OK, response.content
    result = response.json()["result"]
    assert result["already_exists"] is True
    assert result["topic_id"] == str(refunds.id)
    assert result["existing"] == {
        "topic_id": str(refunds.id),
        "name": "Refund status",
        "lens": "want",
        "sessions_week": 980,
        "reason": "matches",
    }
    assert result["near_duplicate"] is None
    assert Topic.objects.count() == 2
    assert started.calls == []
    # The report's ids, read in the case Topics keys them, for this lens.
    asked_ids, lenses = store.asked[0]
    assert set(asked_ids) == set(units)
    assert lenses == ["want"]

    # Nine sorted units are too few to say Topics counts it already.
    store.by_unit.clear()
    sorted_into(store, units[:9], refunds)
    response = post(auth_client, observe_project, from_report(report))
    assert response.json()["result"]["already_exists"] is False
    assert Topic.objects.count() == 3


def test_a_group_found_inside_other_is_added_not_matched_to_other(
    auth_client, observe_project, report, store
):
    """Other counts what no topic holds yet: a report category most of
    whose units sit in it is a new topic, not "already a topic: Other"."""
    live(observe_project)
    other = topic(observe_project, "Other")
    units = units_of(report, 20)
    sorted_into(store, units, other)

    response = post(auth_client, observe_project, from_report(report))

    assert response.status_code == status.HTTP_200_OK, response.content
    result = response.json()["result"]
    assert result["already_exists"] is False
    assert result["existing"] is None
    assert result["topic_id"] != str(other.id)
    assert Topic.objects.filter(name="Refunds").count() == 1


def test_force_creates_despite_match_and_sets_near_duplicate(
    auth_client, observe_project, report, store
):
    live(observe_project)
    refunds = topic(observe_project, "Refund status")
    sorted_into(store, units_of(report, 12), refunds)

    matched = post(
        auth_client, observe_project, from_report(report), name="Refund status pending"
    )
    assert matched.json()["result"]["existing"]["reason"] == "matches"
    assert Topic.objects.count() == 1

    forced = post(
        auth_client,
        observe_project,
        from_report(report),
        name="Refund status pending",
        force=True,
    )

    assert forced.status_code == status.HTTP_200_OK, forced.content
    result = forced.json()["result"]
    assert result["already_exists"] is False
    assert result["existing"] is None
    assert result["near_duplicate"] == {
        "topic_id": str(refunds.id),
        "name": "Refund status",
    }
    assert Topic.objects.count() == 2


def test_same_name_match_only_for_active_topics(auth_client, observe_project, report):
    live(observe_project)
    topic(observe_project, "Refunds", status=TopicStatus.CANDIDATE)

    first = post(auth_client, observe_project, from_report(report), name="Refunds")
    assert first.json()["result"]["already_exists"] is False

    active = topic(observe_project, "Orders")
    second = post(
        auth_client, observe_project, from_report(report, "c2"), name="  ORDERS  "
    )
    result = second.json()["result"]
    assert result["already_exists"] is True
    assert result["existing"]["topic_id"] == str(active.id)
    assert result["existing"]["reason"] == "same_name"
    assert result["existing"]["sessions_week"] == 0
    assert Topic.objects.count() == 3


def test_the_guard_counts_the_topic_pages_window(observe_project, monkeypatch):
    # The 7 days to the next whole hour, as the topic page reads them, so
    # the guard's "N sessions this week" is the page's number. Read with
    # the real store, not this file's stand-in.
    from tracer.services.topics import store as real_store
    from tracer.tests.test_topics_topic_page_1_detail_service import add_facts

    monkeypatch.setattr(track_views, "topic_store", real_store)
    live(observe_project)
    orders = topic(observe_project, "Orders")
    now = timezone.now()
    hour = now.replace(minute=0, second=0, microsecond=0)
    end = hour + timedelta(hours=1) if now > hour else hour
    add_facts(observe_project, orders, 3)
    # Inside the last 7 days to now, but before the page's window starts.
    before = end - timedelta(days=7) - timedelta(minutes=1)
    add_facts(
        observe_project,
        orders,
        2,
        days_ago=(now - before).total_seconds() / 86400,
    )

    assert track_views._sessions_week(observe_project, "want", orders.id) == 3


def test_near_duplicate_word_rule(observe_project):
    # Stop words and words of three letters or fewer are left out; one
    # ending "ed" or "s" is taken off.
    assert track_views._words("The users wanted refunds for this") == [
        "want",
        "refund",
    ]
    refunds = aged(topic(observe_project, "Refund status"), 10)
    topic(observe_project, "Order status")  # one shared word
    topic(observe_project, "The users with refunds")  # stop words leave one
    topic(observe_project, "Refund status", lens="short")  # another lens
    topic(observe_project, "Refund status", status=TopicStatus.HIDDEN)  # not open
    # A tie: the older one wins.
    newer = aged(topic(observe_project, "Status: refund"), 5)

    near = track_views._near_duplicate(
        observe_project, "want", "Refunds pending", extra="Status of refund"
    )
    assert near == {"topic_id": refunds.id, "name": "Refund status"}
    assert track_views._near_duplicate(
        observe_project,
        "want",
        "Refunds pending",
        extra="Status of refund",
        exclude=refunds.id,
    ) == {"topic_id": newer.id, "name": "Status: refund"}
    # One shared word is not close enough.
    assert track_views._near_duplicate(observe_project, "want", "Order pending") is None


def test_disabled_lens_is_refused(auth_client, observe_project, report):
    live(observe_project, lenses=[{"id": "want"}, {"id": "short", "enabled": False}])
    response = post(auth_client, observe_project, from_report(report), lens="short")
    assert response.status_code == status.HTTP_400_BAD_REQUEST
    assert not Topic.objects.exists()


def test_ask_answer_any_label_is_tracked(auth_client, observe_project, question):
    live(observe_project)
    task, config = question
    source = {
        "kind": "ask",
        "task_id": str(task.id),
        "config_id": str(config.id),
        "answer": "Partly",
    }

    response = post(auth_client, observe_project, source, name="Partly resolved")

    assert response.status_code == status.HTTP_200_OK, response.content
    result = response.json()["result"]
    assert result["already_exists"] is False
    tracked = Topic.objects.get(id=result["topic_id"])
    assert tracked.origin == TopicOrigin.ASK
    assert tracked.origin_ref == source


def test_start_resort_absent_is_ok(
    auth_client,
    observe_project,
    report,
    monkeypatch,
    django_capture_on_commit_callbacks,
):
    live(observe_project)
    monkeypatch.setattr(track_views, "start_resort", None)
    with django_capture_on_commit_callbacks(execute=True):
        response = post(auth_client, observe_project, from_report(report))
    assert response.status_code == status.HTTP_200_OK, response.content
    assert response.json()["result"]["already_exists"] is False
    assert Topic.objects.count() == 1


def test_get_tracked_lists_categories_follows_merge_skips_hidden(
    auth_client, observe_project, report
):
    live(observe_project)
    config, _ = report
    earlier = str(uuid.uuid4())
    insights = TopicOrigin.INSIGHTS
    target = aged(topic(observe_project, "Money back"), 60)
    aged(
        topic(
            observe_project,
            "Refunds",
            origin=insights,
            origin_ref=from_report(report, "c1"),
            status=TopicStatus.MERGED,
            merged_into=target,
        ),
        50,
    )
    aged(
        topic(
            observe_project,
            "Orders, first time",
            origin=insights,
            origin_ref={**from_report(report, "c2"), "run_id": earlier},
        ),
        40,
    )
    orders = topic(
        observe_project,
        "Orders",
        origin=insights,
        origin_ref=from_report(report, "c2"),
        status=TopicStatus.CANDIDATE,
        sort_progress={
            "done": 0,
            "total": 0,
            "started_at": "2026-12-09T00:00:00+00:00",
            "finished_at": None,
        },
    )
    topic(
        observe_project,
        "Billing",
        origin=insights,
        origin_ref=from_report(report, "c3"),
        status=TopicStatus.HIDDEN,
    )
    topic(
        observe_project,
        "Another report's",
        origin=insights,
        origin_ref={**from_report(report, "c4"), "config_id": str(uuid.uuid4())},
    )

    response = get(auth_client, observe_project, config.id)

    assert response.status_code == status.HTTP_200_OK, response.content
    assert response.json()["result"]["tracked"] == [
        {
            "category_id": "c2",
            "topic_id": str(orders.id),
            "lens": "want",
            "name": "Orders",
            "status": "candidate",
            "sorting": True,
        },
        {
            "category_id": "c1",
            "topic_id": str(target.id),
            "lens": "want",
            "name": "Money back",
            "status": "active",
            "sorting": False,
        },
    ]

    orders.sort_progress = {
        **orders.sort_progress,
        "finished_at": "2026-12-09T01:00:00+00:00",
    }
    orders.save()
    first = get(auth_client, observe_project, config.id).json()["result"]["tracked"][0]
    assert first["sorting"] is False


def test_get_tracked_empty_when_topics_not_live_and_404_for_other_org(
    auth_client, observe_project, organization, user, report
):
    config, _ = report
    topic(
        observe_project,
        "Refunds",
        origin=TopicOrigin.INSIGHTS,
        origin_ref=from_report(report),
    )
    # No Topics settings yet, then settings that are not live.
    response = get(auth_client, observe_project, config.id)
    assert response.status_code == status.HTTP_200_OK, response.content
    assert response.json()["result"] == {"tracked": []}
    TopicConfig.objects.create(project=observe_project)
    assert get(auth_client, observe_project, config.id).json()["result"] == {
        "tracked": []
    }
    # A project the caller can't read, and one that doesn't exist.
    hidden = elsewhere(organization, user)
    live(hidden)
    assert get(auth_client, hidden, config.id).status_code == status.HTTP_404_NOT_FOUND
    missing = auth_client.get(
        TRACK, {"project_id": str(uuid.uuid4()), "config_id": str(config.id)}
    )
    assert missing.status_code == status.HTTP_404_NOT_FOUND


def test_viewer_can_get_tracked_but_cannot_post(
    organization, workspace, observe_project, report
):
    live(observe_project)
    config, _ = report
    topic(
        observe_project,
        "Refunds",
        origin=TopicOrigin.INSIGHTS,
        origin_ref=from_report(report),
        status=TopicStatus.CANDIDATE,
    )
    client = viewer(organization, workspace)

    response = get(client, observe_project, config.id)
    assert response.status_code == status.HTTP_200_OK, response.content
    assert [item["category_id"] for item in response.json()["result"]["tracked"]] == [
        "c1"
    ]

    refused = post(client, observe_project, from_report(report, "c2"))
    assert refused.status_code == status.HTTP_403_FORBIDDEN
    assert Topic.objects.count() == 1


def test_get_tracked_names_the_categories_a_topic_already_counts_by_name(
    auth_client, observe_project, report
):
    """With the lens the report's categories go to, the ones an active topic
    of that lens already counts under the same name come back, so the row
    reads "Open in Topics" before it is clicked. A candidate, another lens
    and a tracked category are left out; without a lens, only the tracked
    list, as before."""
    live(observe_project)
    config, _ = report
    orders = topic(observe_project, "ORDERS")
    topic(observe_project, "Refunds", status=TopicStatus.CANDIDATE)
    topic(observe_project, "Refunds", lens="short")
    query = {
        "project_id": str(observe_project.id),
        "config_id": str(config.id),
        "lens": "want",
    }

    response = auth_client.get(TRACK, query)

    assert response.status_code == status.HTTP_200_OK, response.content
    assert response.json()["result"]["matches"] == [
        {
            "category_id": "c2",
            "topic_id": str(orders.id),
            "name": "ORDERS",
            "lens": "want",
            "reason": "same_name",
        }
    ]
    plain = get(auth_client, observe_project, config.id).json()["result"]
    assert "matches" not in plain

    # Once tracked, the category is the tracked list's, not a match.
    topic(
        observe_project,
        "Orders again",
        origin=TopicOrigin.INSIGHTS,
        origin_ref=from_report(report, "c2"),
        status=TopicStatus.CANDIDATE,
    )
    again = auth_client.get(TRACK, query).json()["result"]
    assert [item["category_id"] for item in again["tracked"]] == ["c2"]
    assert again["matches"] == []


def test_get_tracked_matches_the_catch_all_when_topics_has_one(
    auth_client, observe_project, report
):
    """The report's "Other" reads "Open in Topics" up front when the lens
    already has an active "Other", since tracking it can only answer
    "Already a topic: Other"; with no such topic it is not a match."""
    live(observe_project)
    config, run = report
    run.result = {
        "categories": [
            *run.result["categories"],
            {"id": "c9", "name": "Other", "level": 1},
        ]
    }
    run.save(update_fields=["result"])
    query = {
        "project_id": str(observe_project.id),
        "config_id": str(config.id),
        "lens": "want",
    }

    assert auth_client.get(TRACK, query).json()["result"]["matches"] == []

    other = topic(observe_project, "Other")
    matches = auth_client.get(TRACK, query).json()["result"]["matches"]
    assert matches == [
        {
            "category_id": "c9",
            "topic_id": str(other.id),
            "name": "Other",
            "lens": "want",
            "reason": "same_name",
        }
    ]
    tracked = post(
        auth_client, observe_project, from_report(report, "c9"), name="Other"
    ).json()["result"]
    assert tracked["already_exists"] is True
    assert tracked["existing"]["topic_id"] == str(other.id)
