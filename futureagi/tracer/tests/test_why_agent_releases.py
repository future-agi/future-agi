"""The Agent lane's releases from the spans' release column (service.version),
next to the release markers."""

from datetime import UTC, datetime, timedelta

import pytest

from tracer.models.why import ChangeMarker
from tracer.services.clickhouse.read_budget import ReadDeadlineExceeded
from tracer.services.clickhouse.v2.query_builders import why_events as sql
from tracer.services.why import events, lanes
from tracer.services.why.collectors import agent

START = datetime(2026, 11, 24, tzinfo=UTC)
END = datetime(2026, 11, 26, tzinfo=UTC)
HOUR = timedelta(hours=1)


def rows(*hours):
    """Spans per hour per release: ``(hour, {release: n})``, hours naive UTC
    as ClickHouse returns them."""
    out = []
    for hour, counts in hours:
        for release, n in counts.items():
            out.append({"hour": hour.replace(tzinfo=None), "release": release, "n": n})
    return out


# A day of the lookback on 1.8, then 1.9 rolling out from 10:00 on the 24th.
RAMP = rows(
    (START - 20 * HOUR, {"1.8": 40}),
    (START + 10 * HOUR, {"1.8": 30, "1.9": 10}),
    (START + 11 * HOUR, {"1.8": 10, "1.9": 30}),
)


def marker(project, name, at):
    return ChangeMarker.no_workspace_objects.create(
        project=project,
        organization_id=project.organization_id,
        workspace_id=project.workspace_id,
        name=name,
        at=at,
    )


@pytest.mark.django_db
def test_a_release_new_in_the_spans_is_a_change_with_its_rollout(observe_project):
    reads = []

    def run(query, params):
        reads.append((params["start"], params["end"]))
        assert "GROUP BY hour, release" in query
        return RAMP

    origin, found = agent.collect(observe_project, START, END, run)
    assert origin == agent.FROM_SPANS
    assert len(found) == 1
    release = found[0]
    assert release["kind"] == "agent"
    assert release["label"] == "1.9"
    assert release["ref"] == "1.9"
    assert release["origin"] == "from span attribute service.version"
    assert release["at"] == START + 10 * HOUR
    # Its share of each hour from the first one it ran in.
    assert [point["share"] for point in release["ramp"]] == [0.25, 0.75]
    # The read starts a lookback before the window, so 1.8 is not new.
    assert reads == [
        ((START - lanes.LOOKBACK).replace(tzinfo=None), END.replace(tzinfo=None))
    ]


@pytest.mark.django_db
def test_a_marker_of_the_same_name_close_by_is_that_release(observe_project):
    recorded = marker(observe_project, "1.9", START + 9 * HOUR)
    origin, found = agent.collect(observe_project, START, END, lambda *_: RAMP)
    assert origin == agent.FROM_MARKERS
    # One change: the marker's, rolled out as the spans show it.
    assert len(found) == 1
    assert found[0]["ref"] == str(recorded.id)
    assert found[0]["origin"] == agent.FROM_MARKERS
    assert [point["share"] for point in found[0]["ramp"]] == [0.25, 0.75]
    # The name the spans give it, which a comparison splits traces by.
    assert found[0][agent.SPAN_NAME] == "1.9"


@pytest.mark.django_db
def test_a_marker_far_from_the_spans_release_keeps_its_own_change(observe_project):
    marker(observe_project, "1.9", START + 20 * HOUR)
    found = agent.collect(observe_project, START, END, lambda *_: RAMP)[1]
    assert [(event["label"], event["origin"]) for event in found] == [
        ("1.9", agent.FROM_SPANS),
        ("1.9", agent.FROM_MARKERS),
    ]


@pytest.mark.django_db
def test_a_spans_read_that_cannot_answer_leaves_the_markers(observe_project):
    recorded = marker(observe_project, "2.0", START + HOUR)

    def busy(*_):
        raise ReadDeadlineExceeded("budget")

    origin, found = agent.collect(observe_project, START, END, busy)
    assert origin == agent.FROM_MARKERS
    assert [event["ref"] for event in found] == [str(recorded.id)]
    # With no marker either, the lane is not connected.
    recorded.delete()
    assert agent.collect(observe_project, START, END, busy) == ("", [])


@pytest.mark.django_db
def test_the_release_a_marked_one_replaced_is_not_new(observe_project):
    # The lookback ran another release only; 1.9 rolls out from 10:00 and
    # spans of 1.8, the release CI says 1.9 replaced, show up from noon.
    ChangeMarker.no_workspace_objects.create(
        project=observe_project,
        organization_id=observe_project.organization_id,
        workspace_id=observe_project.workspace_id,
        name="Agent 1.9",
        at=START + 10 * HOUR,
        metadata={"previous": "Agent 1.8", "current": "Agent 1.9"},
    )
    spans = rows(
        (START - 20 * HOUR, {"Agent 1.7": 40}),
        (START + 10 * HOUR, {"Agent 1.9": 30}),
        (START + 12 * HOUR, {"Agent 1.8": 10, "Agent 1.9": 30}),
    )
    origin, found = agent.collect(observe_project, START, END, lambda *_: spans)
    assert origin == agent.FROM_MARKERS
    # One release, the marked one, with its rollout; 1.8 is not a new one.
    assert [event["label"] for event in found] == ["Agent 1.9"]
    assert found[0]["ramp"]


@pytest.mark.django_db
def test_too_many_release_markers_read_unavailable_not_a_partial_list(
    observe_project,
):
    # One release more than a lane lists in its window: the strip says the
    # lane could not be read, never shows part of the list.
    for i in range(lanes.MAX_NEW_KEYS + 1):
        marker(observe_project, f"Agent 2.{i}", START + i * timedelta(minutes=10))
    with pytest.raises(lanes.TooManyKeys):
        agent.collect(observe_project, START, END, lambda *_: [])
    found = events.collect(
        observe_project, START, END, kinds=("agent",), run=lambda *_: []
    )
    states = {row["source"]: row["state"] for row in found["sources"]}
    assert states == {"agent": lanes.UNAVAILABLE}
    assert found["events"] == []


@pytest.mark.django_db
def test_spans_with_no_release_do_not_connect_the_lane(observe_project):
    unnamed = rows((START + HOUR, {"": 40}))
    found = agent.collect(observe_project, START, END, lambda *_: unnamed)
    assert found == ("", [])


def test_the_release_read_is_bounded_by_project_window_and_llm_spans():
    query, params = sql.release_ramp_query("p1", START, END)
    for bound in (
        "project_id = %(project_id)s",
        "< %(end)s",
        "observation_type = 'llm'",
        "max_bytes_to_read = %(read_bytes)s",
        "result_overflow_mode = 'throw'",
    ):
        assert bound in query
    # The release column, never the attribute maps.
    assert "attrs_string" not in query
    assert params["start"] == START.replace(tzinfo=None)
