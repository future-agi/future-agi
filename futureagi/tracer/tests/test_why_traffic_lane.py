"""The Kinds of requests lane: new "want" topics as Topics found them."""

from datetime import UTC, datetime, timedelta

import pytest

from tracer.models.project import Project
from tracer.models.topics import TopicConfig
from tracer.services.why import events, lanes
from tracer.services.why.collectors import traffic
from tracer.tests._topics import live, topic

ENABLED = datetime(2026, 11, 10, tzinfo=UTC)
START = datetime(2026, 11, 18, tzinfo=UTC)
END = datetime(2026, 12, 2, tzinfo=UTC)
NEW_DAY = datetime(2026, 11, 25, tzinfo=UTC)


def collect(project):
    return traffic.collect(project, START, END, run=None)


@pytest.mark.django_db
def test_a_topic_new_in_the_window_is_a_change_in_the_kinds_of_requests(
    observe_project,
):
    live(observe_project, enabled_at=ENABLED)
    # Found by the first sort, before the window, and a new one inside it.
    topic(observe_project, "Refund status", first_seen_at=ENABLED)
    cancel = topic(observe_project, "Cancel subscription", first_seen_at=NEW_DAY)
    origin, found = collect(observe_project)
    assert origin == traffic.FROM_TOPICS
    assert len(found) == 1
    event = found[0]
    assert event["kind"] == "traffic"
    assert event["label"] == "Cancel subscription"
    assert event["at"] == NEW_DAY
    assert event["origin"] == "from Topics"
    assert event["ref"] == str(cancel.id)
    assert event["ramp"] is None
    # The page opens the topic from what the change names.
    assert event["diff"] == {
        "topic_id": str(cancel.id),
        "lens": "want",
        "name": "Cancel subscription",
        "new": True,
    }


@pytest.mark.django_db
def test_only_new_top_level_live_topics_of_what_users_want_count(
    observe_project,
):
    live(observe_project, enabled_at=ENABLED)
    parent = topic(observe_project, "Billing", first_seen_at=ENABLED)
    # A subtopic, another lens, a hidden topic, one after the window and one
    # found the day Topics was switched on are none of them new requests.
    topic(observe_project, "Double charge", parent=parent, first_seen_at=NEW_DAY)
    topic(observe_project, "Short answer", lens="short", first_seen_at=NEW_DAY)
    topic(observe_project, "Spam", status="hidden", first_seen_at=NEW_DAY)
    topic(observe_project, "Later", first_seen_at=END + timedelta(hours=1))
    topic(observe_project, "First sort", first_seen_at=ENABLED + timedelta(hours=6))
    # A candidate Topics is still checking is one.
    topic(observe_project, "Insurance check", status="candidate", first_seen_at=NEW_DAY)
    origin, found = collect(observe_project)
    assert origin == traffic.FROM_TOPICS
    assert [event["label"] for event in found] == ["Insurance check"]


def sessions(project, per_day):
    """Sessions sorted into the want lens: ``per_day`` maps a UTC day to
    ``[(topic or None, how many)]``. Sessions in no topic count in the
    day's total."""
    from tracer.models.topics import TopicAssignment, TopicSessionFact

    facts, assignments = [], []
    for day, groups in per_day.items():
        for found, n in groups:
            for i in range(n):
                at = day + timedelta(hours=1 + i % 20)
                fact = TopicSessionFact(
                    project=project,
                    unit="sessions",
                    unit_id=f"s-{day:%m%d}-{getattr(found, 'name', 'x')}-{i}",
                    started_at=at,
                )
                facts.append(fact)
                assignments.append(
                    TopicAssignment(
                        project=project,
                        lens="want",
                        fact=fact,
                        unit_id=fact.unit_id,
                        started_at=at,
                        topic=found,
                        assigned_by="centroid",
                        taxonomy_version=1,
                    )
                )
    TopicSessionFact.no_workspace_objects.bulk_create(facts)
    TopicAssignment.no_workspace_objects.bulk_create(assignments)


@pytest.mark.django_db
def test_a_topic_whose_share_stepped_is_a_change_in_the_kinds_of_requests(
    observe_project,
):
    live(observe_project, enabled_at=ENABLED)
    refund = topic(observe_project, "Refund status", first_seen_at=ENABLED)
    order = topic(observe_project, "Order status", first_seen_at=ENABLED)
    # Fifteen sessions a day from Nov 11: Refund status is 2 of them until
    # Nov 25, then 6; Order status holds at 5.
    per_day = {}
    for k in range(21):
        day = ENABLED + timedelta(days=1 + k)
        refunds = 6 if day >= NEW_DAY else 2
        per_day[day] = [(refund, refunds), (order, 5), (None, 10 - refunds)]
    sessions(observe_project, per_day)
    origin, found = collect(observe_project)
    assert origin == traffic.FROM_TOPICS
    assert len(found) == 1
    event = found[0]
    assert event["kind"] == "traffic"
    assert event["at"] == NEW_DAY
    assert event["label"] == "Refund status share 13% → 40%"
    assert event["ref"] == str(refund.id)
    # A topic asked before is not new: the users verdict never names it.
    assert event["diff"] == {
        "topic_id": str(refund.id),
        "lens": "want",
        "name": "Refund status",
        "new": False,
        "before": 13.3,
        "after": 40.0,
    }


@pytest.mark.django_db
def test_a_repeat_read_keeps_the_day_counts_and_reads_names_fresh(
    observe_project,
):
    from django.db import connection
    from django.test.utils import CaptureQueriesContext

    live(observe_project, enabled_at=ENABLED)
    refund = topic(observe_project, "Refund status", first_seen_at=ENABLED)
    per_day = {}
    for k in range(21):
        day = ENABLED + timedelta(days=1 + k)
        refunds = 6 if day >= NEW_DAY else 2
        per_day[day] = [(refund, refunds), (None, 15 - refunds)]
    sessions(observe_project, per_day)
    first = collect(observe_project)
    # A rename shows at once; the sessions' day counts, the lane's slowest
    # read, come from the first read. (When each stored topic was first seen is
    # one probe of its sessions' index, read with the names.)
    refund.name = "Refund timing"
    refund.save(update_fields=["name"])
    with CaptureQueriesContext(connection) as seen:
        again = collect(observe_project)
    read = [q["sql"] for q in seen.captured_queries if "topic_assignment" in q["sql"]]
    assert not [sql for sql in read if "COUNT(" in sql]
    assert [event["label"] for event in first[1]] == ["Refund status share 13% → 40%"]
    assert [event["label"] for event in again[1]] == ["Refund timing share 13% → 40%"]
    # Another window reads its own counts.
    with CaptureQueriesContext(connection) as seen:
        traffic.collect(observe_project, START, END + timedelta(hours=1), run=None)
    assert [q for q in seen.captured_queries if "topic_assignment" in q["sql"]]


def stepped(project, refunds_before, refunds_after, total):
    """``total`` sessions a day from Nov 11, Refund status ``refunds_before``
    of them until Nov 25 and ``refunds_after`` from then."""
    refund = topic(project, "Refund status", first_seen_at=ENABLED)
    per_day = {}
    for k in range(21):
        day = ENABLED + timedelta(days=1 + k)
        refunds = refunds_after if day >= NEW_DAY else refunds_before
        per_day[day] = [(refund, refunds), (None, total - refunds)]
    sessions(project, per_day)


def test_a_share_shift_beside_a_compared_cause_leaves_the_cause():
    from tracer.services.why import explain
    from tracer.tests.test_why_explain import change, compared, sources, states

    # Prompt v2.4 landed at 23:59 and was compared on the same days; Refund
    # status's share stepped at the next midnight, a minute later.
    onset = datetime(2026, 11, 25, tzinfo=UTC)
    prompt = lanes.event(
        "prompt", "v24", onset - timedelta(minutes=1), "Prompt v2.4", "from Prompts"
    )
    shift = {
        **lanes.event(
            "traffic", "share:r1", onset, "Refund status share 13% → 40%", "x", "r1"
        ),
        "diff": {"topic_id": "r1", "lens": "want", "name": "Refund status"},
    }
    result = explain.explain(
        change(),
        sources(),
        [prompt, shift],
        {prompt["id"]: compared(-35.0)},
        metric="resolution",
    )
    assert result["verdict"]["kind"] == explain.CAUSE
    assert result["cause_event_id"] == prompt["id"]
    # The shift is not read as landing together with the prompt: it stays a
    # lead not checked.
    assert states(result)["traffic"] == explain.NOT_TESTED
    assert states(result)["prompt"] == explain.CAUSE


@pytest.mark.django_db
def test_a_small_share_move_is_no_change(observe_project):
    live(observe_project, enabled_at=ENABLED)
    # 20% → 25%: 5 points, but not half as much again.
    stepped(observe_project, 4, 5, 20)
    assert collect(observe_project) == (traffic.FROM_TOPICS, [])


@pytest.mark.django_db
def test_a_share_move_on_too_few_sessions_is_no_change(observe_project):
    live(observe_project, enabled_at=ENABLED)
    # 25% → 75% of 4 sessions a day: under 30 sessions on each side.
    stepped(observe_project, 1, 3, 4)
    assert collect(observe_project) == (traffic.FROM_TOPICS, [])


@pytest.mark.django_db
def test_a_new_topic_is_named_once_as_new_not_as_a_share_shift(observe_project):
    live(observe_project, enabled_at=ENABLED)
    cancel = topic(observe_project, "Cancel subscription", first_seen_at=NEW_DAY)
    per_day = {}
    for k in range(21):
        day = ENABLED + timedelta(days=1 + k)
        per_day[day] = [(cancel, 6 if day >= NEW_DAY else 0), (None, 10)]
    sessions(observe_project, per_day)
    found = collect(observe_project)[1]
    assert [(event["label"], event["diff"]["new"]) for event in found] == [
        ("Cancel subscription", True)
    ]


@pytest.mark.django_db
def test_a_window_inside_the_first_sort_has_no_new_requests(observe_project):
    live(observe_project, enabled_at=START)
    topic(observe_project, "Cancel subscription", first_seen_at=START)
    assert collect(observe_project) == (traffic.FROM_TOPICS, [])


@pytest.mark.django_db
def test_a_first_sort_that_has_not_ended_counts_from_when_it_began(observe_project):
    """The settings may be much older: Topics turned on again after what it
    made was erased."""
    config = live(observe_project, backfill_progress={"started_at": START.isoformat()})
    TopicConfig.objects.filter(pk=config.pk).update(created_at=ENABLED)
    topic(observe_project, "Refund status", first_seen_at=START + timedelta(hours=1))
    topic(observe_project, "Cancel subscription", first_seen_at=NEW_DAY)

    _, found = collect(observe_project)

    assert [event["label"] for event in found] == ["Cancel subscription"]


@pytest.mark.django_db
def test_the_lane_is_not_connected_while_topics_is_off(observe_project):
    assert collect(observe_project) == ("", [])
    # A project not saved has no Topics either.
    assert collect(Project()) == ("", [])


@pytest.mark.django_db
def test_too_many_new_topics_is_over_the_lanes_budget(observe_project, monkeypatch):
    monkeypatch.setattr(lanes, "MAX_NEW_KEYS", 1)
    live(observe_project, enabled_at=ENABLED)
    topic(observe_project, "One", first_seen_at=NEW_DAY)
    topic(observe_project, "Two", first_seen_at=NEW_DAY + timedelta(hours=1))
    with pytest.raises(lanes.TooManyKeys):
        collect(observe_project)


@pytest.fixture
def licensed(monkeypatch):
    from tfc.capabilities import service
    from tfc.capabilities.service import CapabilityDecision

    monkeypatch.setattr(service, "_configured", True)
    monkeypatch.setattr(
        service,
        "check",
        lambda feature_id, **_: CapabilityDecision(
            allowed=feature_id == "insights", feature_id=feature_id
        ),
    )


@pytest.mark.django_db
def test_the_events_api_answers_a_new_request_with_its_topic(
    auth_client, observe_project, licensed, monkeypatch
):
    monkeypatch.setattr(events, "clickhouse_rows", lambda *_: [])
    end = datetime.now(UTC).replace(minute=0, second=0, microsecond=0)
    start = end - timedelta(days=14)
    live(observe_project, enabled_at=start - timedelta(days=30))
    cancel = topic(
        observe_project,
        "Cancel subscription",
        first_seen_at=end - timedelta(days=2),
    )
    read = auth_client.get(
        "/tracer/why/events/",
        {
            "project_id": str(observe_project.id),
            "start": start.isoformat(),
            "end": end.isoformat(),
        },
    )
    assert read.status_code == 200, read.content
    result = read.json()["result"]
    states = {row["source"]: row for row in result["sources"]}
    assert states["traffic"]["state"] == lanes.CONNECTED
    [found] = [event for event in result["events"] if event["kind"] == "traffic"]
    assert found["label"] == "Cancel subscription"
    assert found["origin"] == "from Topics"
    assert found["diff"] == {
        "topic_id": str(cancel.id),
        "lens": "want",
        "name": "Cancel subscription",
        "new": True,
    }


@pytest.mark.django_db
def test_events_read_the_lane_from_postgres_with_the_others(observe_project):
    live(observe_project, enabled_at=ENABLED)
    topic(observe_project, "Cancel subscription", first_seen_at=NEW_DAY)
    result = events.collect(observe_project, START, END, run=lambda *_: [])
    states = {row["source"]: row for row in result["sources"]}
    assert states["traffic"]["state"] == lanes.CONNECTED
    assert states["traffic"]["origin"] == "from Topics"
    assert [event["label"] for event in result["events"]] == ["Cancel subscription"]
