"""The Kinds of requests lane: new "want" topics as Topics found them."""

from datetime import UTC, datetime, timedelta

import pytest

from tracer.models.project import Project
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


@pytest.mark.django_db
def test_a_window_inside_the_first_sort_has_no_new_requests(observe_project):
    live(observe_project, enabled_at=START)
    topic(observe_project, "Cancel subscription", first_seen_at=START)
    assert collect(observe_project) == (traffic.FROM_TOPICS, [])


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
