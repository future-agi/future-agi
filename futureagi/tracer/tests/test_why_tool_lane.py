"""The tool lane of change explanations: each step in a tool's slowest-1-in-20
latency or error rate becomes a tool event, noise and steps before the window
do not, the lane reads nothing while the explainer is off for the project's
organization, too many tool names make it unavailable, a project outside the
caller's workspaces is never read, and a tool change is ruled out only when
the sessions without the leading prompt or model change held across its
step."""

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import uuid4

import pytest
from clickhouse_driver.errors import ErrorCodes, ServerException
from rest_framework import status

from accounts.models.organization_membership import OrganizationMembership
from analytics.posthog_util import posthog_tracker
from conftest import (
    WorkspaceAwareAPIClient,
    _ch_test_apply_v2_schema,
    _ch_test_native_client,
    _ch_test_owned_database,
)
from model_hub.models.run_prompt import PromptTemplate, PromptVersion
from tracer.models.project import Project
from tracer.models.why import COMPLETED, WhyExplanation
from tracer.services.clickhouse.read_budget import ReadDeadlineExceeded
from tracer.services.clickhouse.v2.query_builders import why_events as sql
from tracer.services.why import events, explain, explanations, gate, lanes
from tracer.services.why.collectors import tool
from tracer.tests.test_why_markers import (
    EDITOR,
    _Client,
    _member,
    _other_organization,
    _other_workspace,
    _project_in,
)

EVENTS = "/tracer/why/events/"
EXPLANATIONS = "/tracer/why/explanations/"
HOUR = timedelta(hours=1)
DAY = timedelta(days=1)
START = datetime(2026, 11, 20, tzinfo=UTC)
END = START + 2 * DAY
STEP_AT = START + DAY
TOOL_READ = "observation_type = 'tool'"


def trow(hour, name, n, errors, p95_ms):
    """A row of the tool read: ClickHouse hands hours back without a zone."""
    return {
        "hour": hour.astimezone(UTC).replace(tzinfo=None),
        "tool": name,
        "n": n,
        "errors": errors,
        "p95_ms": p95_ms,
    }


def tool_rows(name="search", latency=None, errors=None, start=START, end=END):
    """Hourly rows of one tool over the lookback and the window. ``latency``
    and ``errors`` map an hour to its value; the latency wobbles by 20 ms."""
    rows = []
    hour = start - lanes.LOOKBACK
    index = 0
    while hour < end:
        p95 = (latency or (lambda _: 1200.0))(hour) + (20 if index % 2 else -20)
        failed = (errors or (lambda _: 0))(hour)
        rows.append(trow(hour, name, 20, failed, p95))
        hour += HOUR
        index += 1
    return rows


def step_up(at, before, after):
    return lambda hour: after if hour >= at else before


class Reads:
    """Answers the tool read with ``rows`` and every other read with none,
    and records the statements."""

    def __init__(self, rows):
        self.rows = rows
        self.seen: list[str] = []

    def __call__(self, query, _params):
        self.seen.append(query)
        return self.rows if TOOL_READ in query else []


@pytest.fixture
def tool_on(monkeypatch):
    """The explainer's switch on for every organization, so the collector can
    be read without a database."""
    monkeypatch.setattr(gate, "enabled_for", lambda organization, user=None: True)


@pytest.fixture
def explainer_on(settings):
    """A self-hosted install with the explainer switched on."""
    settings.CLOUD_DEPLOYMENT = ""
    settings.WHY_EXPLAINER = True


@pytest.fixture
def explainer_off(settings):
    settings.CLOUD_DEPLOYMENT = ""
    settings.WHY_EXPLAINER = False


@pytest.fixture
def licensed(monkeypatch):
    from tfc.capabilities import service
    from tfc.capabilities.service import CapabilityDecision

    allowed = {"insights"}
    monkeypatch.setattr(service, "_configured", True)
    monkeypatch.setattr(
        service,
        "check",
        lambda feature_id, **_: CapabilityDecision(
            allowed=feature_id in allowed, feature_id=feature_id
        ),
    )
    return allowed


# ─── The collector ──────────────────────────────────────────────────────────
def test_a_tool_latency_step_becomes_a_tool_event_at_its_onset(tool_on):
    rows = tool_rows(latency=step_up(STEP_AT, 1200.0, 3100.0))
    origin, found = tool.collect(Project(), START, END, Reads(rows))
    assert origin == tool.FROM_SPANS
    assert len(found) == 1
    event = found[0]
    assert event["kind"] == "tool"
    assert event["at"] == STEP_AT
    assert event["label"] == "search slower"
    assert (event["origin"], event["ref"]) == (tool.FROM_SPANS, "search")
    assert event["ramp"] is None
    diff = event["diff"]
    assert (diff["tool"], diff["metric"]) == ("search", tool.LATENCY)
    assert diff["before"]["p95_ms"] == pytest.approx(1200.0)
    assert diff["after"]["p95_ms"] == pytest.approx(3100.0)
    assert diff["before"]["error_rate"] == diff["after"]["error_rate"] == 0.0
    # The hourly series covers the days either side of the step, as text times.
    series = diff["series"]
    assert series[0]["t"] == (STEP_AT - tool.SERIES_SPAN).isoformat()
    assert series[-1]["t"] == (END - HOUR).isoformat()
    assert set(series[0]) == {"t", "n", "errors", "p95_ms"}


def test_a_tool_error_step_becomes_an_errors_up_event(tool_on):
    rows = tool_rows(errors=step_up(STEP_AT, 0, 4))
    _, found = tool.collect(Project(), START, END, Reads(rows))
    assert [(e["label"], e["at"]) for e in found] == [("search errors up", STEP_AT)]
    diff = found[0]["diff"]
    assert diff["metric"] == tool.ERRORS
    assert (diff["before"]["error_rate"], diff["after"]["error_rate"]) == (0.0, 0.2)


def test_noise_a_step_before_the_window_and_a_faster_tool_give_no_event(tool_on):
    def wobble(hour):
        return 1000.0 + (200.0 if hour.hour % 3 == 0 else -150.0)

    cases = [
        tool_rows(latency=wobble),
        tool_rows(latency=step_up(START - 2 * DAY, 1200.0, 3100.0)),
        tool_rows(latency=step_up(STEP_AT, 3100.0, 1200.0)),
    ]
    for rows in cases:
        origin, found = tool.collect(Project(), START, END, Reads(rows))
        # The lane still read tool spans, so it is connected.
        assert origin == tool.FROM_SPANS
        assert found == []


def test_a_step_seen_only_in_hours_with_few_calls_is_not_read(tool_on):
    after = STEP_AT.replace(tzinfo=None)
    # Three days after the step, so the readable hours after it hold the
    # calls a side needs (MIN_SIDE_CALLS).
    end = START + 4 * DAY

    def slower(calls):
        """A well-sampled tool that gets slower, with ``calls`` an hour after."""
        rows = tool_rows(latency=step_up(STEP_AT, 1200.0, 3100.0), end=end)
        return [{**row, "n": calls} if row["hour"] >= after else row for row in rows]

    _, found = tool.collect(Project(), START, end, Reads(slower(tool.MIN_CALLS - 1)))
    assert found == []
    # The same hours with enough calls show the step.
    _, found = tool.collect(Project(), START, end, Reads(slower(tool.MIN_CALLS)))
    assert [(e["label"], e["at"]) for e in found] == [("search slower", STEP_AT)]


def test_a_step_with_too_few_calls_on_one_side_is_not_an_event(tool_on):
    # A tool first seen seven hours before a step, 5 calls an hour failing
    # none, then 20 an hour failing a fifth: 35 calls before the step, too
    # few to tell it from the tool's usual errors.
    rows = []
    for i in range(-7, 24):
        hour = STEP_AT + i * HOUR
        calls, failed = (tool.MIN_CALLS, 0) if i < 0 else (20, 4)
        rows.append(trow(hour, "search", calls, failed, 1200.0))
    _, found = tool.collect(Project(), START, END, Reads(rows))
    assert found == []
    # A step at the end of the data is held to the same: 30 calls after it.
    late = END - 6 * HOUR
    rows = []
    for row in tool_rows():
        if row["hour"] >= late.replace(tzinfo=None):
            row = {**row, "n": tool.MIN_CALLS, "errors": 2}
        rows.append(row)
    _, found = tool.collect(Project(), START, END, Reads(rows))
    assert found == []
    # With enough calls on both sides the same step is read.
    _, found = tool.collect(
        Project(), START, END, Reads(tool_rows(errors=step_up(STEP_AT, 0, 4)))
    )
    assert [e["label"] for e in found] == ["search errors up"]
    sides = found[0]["diff"]["before"]["n"], found[0]["diff"]["after"]["n"]
    assert min(sides) >= tool.MIN_SIDE_CALLS


def test_a_tool_called_too_rarely_to_read_by_the_hour_is_read_by_day(tool_on):
    end = START + 4 * DAY
    slower = tool_rows(latency=step_up(STEP_AT, 1200.0, 3100.0), end=end)
    # Three calls an hour: no hour can be read, every day can, and the three
    # days after the step hold the calls a side needs.
    rows = [{**row, "n": 3} for row in slower]
    _, found = tool.collect(Project(), START, end, Reads(rows))
    assert [(e["label"], e["at"]) for e in found] == [("search slower", STEP_AT)]
    diff = found[0]["diff"]
    assert diff["bucket"] == tool.BY_DAY
    assert diff["before"]["p95_ms"] == pytest.approx(1200.0, abs=25)
    assert diff["after"]["p95_ms"] == pytest.approx(3100.0, abs=25)
    assert {point["n"] for point in diff["series"]} == {72}
    # A tool read by the hour says so.
    _, hourly = tool.collect(Project(), START, end, Reads(slower))
    assert hourly[0]["diff"]["bucket"] == tool.BY_HOUR


def test_a_day_reads_the_calls_weighted_median_of_its_hours():
    hours = [
        {"t": STEP_AT + HOUR * i, "n": n, "errors": 1, "p95_ms": p95}
        for i, (n, p95) in enumerate(((1, 9000.0), (3, 1000.0), (2, 1100.0)))
    ]
    assert tool.by_day(hours)
    # Half the calls sit at or under 1,000 ms; the one slow call does not move it.
    assert tool.days_of(hours) == [
        {"t": STEP_AT, "n": 6, "errors": 3, "p95_ms": 1000.0}
    ]


def test_every_step_of_one_tool_becomes_its_own_event(tool_on):
    again = STEP_AT + 12 * HOUR

    def latency(hour):
        return 4500.0 if hour >= again else 2500.0 if hour >= STEP_AT else 1200.0

    _, found = tool.collect(Project(), START, END, Reads(tool_rows(latency=latency)))
    assert [(e["label"], e["at"]) for e in found] == [
        ("search slower", STEP_AT),
        ("search slower", again),
    ]
    assert len({e["id"] for e in found}) == 2
    second = found[1]["diff"]
    assert second["before"]["p95_ms"] == pytest.approx(2500.0)
    assert second["after"]["p95_ms"] == pytest.approx(4500.0)


def test_an_errors_up_event_shows_the_rates_its_step_was_found_on(tool_on):
    # Before the step every other hour is busy and failing a fifth of its
    # calls, and the quiet hours between fail none: 10% an hour, but 19% of
    # all calls. After it every hour is busy and fails 17%.
    rows = []
    hour, index = START - lanes.LOOKBACK, 0
    while hour < END:
        if hour >= STEP_AT:
            calls, failed = 100, 17
        else:
            calls, failed = (100, 20) if index % 2 else (tool.MIN_CALLS, 0)
        rows.append(trow(hour, "search", calls, failed, 1200.0))
        hour, index = hour + HOUR, index + 1
    _, found = tool.collect(Project(), START, END, Reads(rows))
    assert [e["label"] for e in found] == ["search errors up"]
    diff = found[0]["diff"]
    before, after = diff["before"]["error_rate"], diff["after"]["error_rate"]
    assert after - before >= tool.MIN_ERROR_STEP
    assert before == pytest.approx(0.1, abs=0.002)
    assert after == pytest.approx(0.17, abs=0.002)


def test_without_earlier_hours_a_step_is_read_against_the_hours_before_it(tool_on):
    # A new tool: twelve hours at 1 s, then thirty-six at 1.6 s. Most of its
    # hours are after the step, and they do not set the bar for it.
    step = START + 12 * HOUR
    rows = [
        row
        for row in tool_rows(latency=step_up(step, 1000.0, 1600.0))
        if row["hour"] >= START.replace(tzinfo=None)
    ]
    _, found = tool.collect(Project(), START, END, Reads(rows))
    assert [(e["label"], e["at"]) for e in found] == [("search slower", step)]
    assert found[0]["diff"]["before"]["p95_ms"] == pytest.approx(1000.0)


def test_reads_start_a_lookback_before_the_window(tool_on):
    params = []

    def run(query, read):
        params.append(read)
        return []

    assert tool.collect(Project(), START, END, run) == ("", [])
    assert [(p["start"], p["end"]) for p in params] == [
        ((START - lanes.LOOKBACK).replace(tzinfo=None), END.replace(tzinfo=None))
    ]


# The agent lane reads release markers from Postgres, so lane-wide reads need
# the database even for a project that has no rows.
@pytest.mark.django_db
def test_too_many_tool_names_are_over_the_lane_budget(tool_on, monkeypatch):
    monkeypatch.setattr(lanes, "MAX_KEYS", 2)
    rows = [trow(START, name, 20, 0, 100.0) for name in ("a", "b", "c")]
    with pytest.raises(lanes.TooManyKeys):
        tool.collect(Project(), START, END, Reads(rows))
    # The other lanes still answer.
    result = events.collect(Project(), START, END, run=Reads(rows))
    states = {row["source"]: row["state"] for row in result["sources"]}
    assert states["tool"] == lanes.UNAVAILABLE
    assert result["events"] == []


def test_too_many_tool_changes_are_over_the_lane_budget(tool_on, monkeypatch):
    monkeypatch.setattr(lanes, "MAX_NEW_KEYS", 1)
    rows = tool_rows(latency=step_up(STEP_AT, 1200.0, 3100.0))
    rows += tool_rows(name="fetch", latency=step_up(STEP_AT, 1200.0, 3100.0))
    with pytest.raises(lanes.TooManyKeys):
        tool.collect(Project(), START, END, Reads(rows))


@pytest.mark.django_db
def test_on_long_windows_the_row_cap_binds_before_the_name_cap(tool_on):
    # One row per tool per hour: over the longest window and the lookback,
    # fewer tools than MAX_KEYS that run every hour fill the read's row cap.
    hours = (31 * DAY + lanes.LOOKBACK) // HOUR
    assert sql.MAX_RESULT_ROWS // hours < lanes.MAX_KEYS

    def run(query, _params):
        if TOOL_READ in query:
            raise ServerException("too many rows", code=ErrorCodes.TOO_MANY_ROWS)
        return []

    # ClickHouse refuses the read, and the lane reads unavailable.
    result = events.collect(Project(), START, END, run=run)
    states = {row["source"]: row["state"] for row in result["sources"]}
    assert states["tool"] == lanes.UNAVAILABLE


def test_tool_spans_without_a_name_leave_the_lane_not_connected(tool_on):
    rows = [trow(START, "", 20, 0, 100.0)]
    assert tool.collect(Project(), START, END, Reads(rows)) == ("", [])


# ─── The switch ─────────────────────────────────────────────────────────────
@pytest.mark.django_db
def test_with_the_explainer_off_the_collector_reads_nothing(
    observe_project, explainer_off
):
    run = Reads(tool_rows(latency=step_up(STEP_AT, 1200.0, 3100.0)))
    with pytest.raises(lanes.SwitchedOff):
        tool.collect(observe_project, START, END, run)
    # A project with no organization is off too.
    with pytest.raises(lanes.SwitchedOff):
        tool.collect(Project(), START, END, run)
    assert run.seen == []
    result = events.collect(observe_project, START, END, run=run)
    states = {row["source"]: row["state"] for row in result["sources"]}
    assert states["tool"] == lanes.NOT_CONNECTED
    assert not [query for query in run.seen if TOOL_READ in query]
    assert [event for event in result["events"] if event["kind"] == "tool"] == []


@pytest.mark.django_db
def test_with_the_explainer_on_the_lane_is_connected_with_its_events(
    observe_project, explainer_on
):
    run = Reads(tool_rows(latency=step_up(STEP_AT, 1200.0, 3100.0)))
    result = events.collect(observe_project, START, END, run=run)
    row = tool_row(result)
    assert (row["state"], row["origin"]) == (lanes.CONNECTED, tool.FROM_SPANS)
    assert [e["label"] for e in result["events"] if e["kind"] == "tool"] == [
        "search slower"
    ]
    # With no tool spans it is not connected.
    quiet = events.collect(observe_project, START, END, run=Reads([]))
    states = {row["source"]: row["state"] for row in quiet["sources"]}
    assert states["tool"] == lanes.NOT_CONNECTED


@pytest.mark.django_db
def test_a_switched_off_lane_does_not_hide_a_budget_error(
    observe_project, explainer_off
):
    def too_big(*_):
        raise ReadDeadlineExceeded("budget")

    with pytest.raises(ReadDeadlineExceeded):
        events.collect(observe_project, START, END, run=too_big)


@pytest.mark.django_db
def test_a_tool_read_over_budget_is_unavailable_and_the_others_answer(
    observe_project, explainer_on
):
    def run(query, _params):
        if TOOL_READ in query:
            raise ReadDeadlineExceeded("budget")
        return []

    result = events.collect(observe_project, START, END, run=run)
    states = {row["source"]: row["state"] for row in result["sources"]}
    assert states["tool"] == lanes.UNAVAILABLE


@pytest.mark.django_db
def test_events_api_with_a_licence_and_the_explainer_off_reads_no_tool_spans(
    auth_client, observe_project, licensed, explainer_off, monkeypatch
):
    start = datetime.now(UTC).replace(minute=0, second=0, microsecond=0) - DAY
    end = start + DAY
    run = Reads(tool_rows(start=start, end=end))
    monkeypatch.setattr(events, "clickhouse_rows", run)
    query = {
        "project_id": str(observe_project.id),
        "start": start.isoformat(),
        "end": end.isoformat(),
    }
    response = auth_client.get(EVENTS, query)
    assert response.status_code == status.HTTP_200_OK, response.content
    states = {
        row["source"]: row["state"] for row in response.json()["result"]["sources"]
    }
    assert states["tool"] == lanes.NOT_CONNECTED
    assert not [statement for statement in run.seen if TOOL_READ in statement]


def _window_query(project):
    start = datetime.now(UTC).replace(minute=0, second=0, microsecond=0) - DAY
    return {
        "project_id": str(project.id),
        "start": start.isoformat(),
        "end": (start + DAY).isoformat(),
        "kinds": "tool",
    }


def _tool_state(response):
    assert response.status_code == status.HTTP_200_OK, response.content
    sources = response.json()["result"]["sources"]
    return next(row["state"] for row in sources if row["source"] == "tool")


@pytest.mark.django_db
def test_hosted_the_tool_read_runs_only_for_the_flagged_organization_and_project(
    auth_client, observe_project, licensed, settings, monkeypatch
):
    # Hosted, the setting does not matter: only the flag does.
    settings.CLOUD_DEPLOYMENT = "DEV"
    settings.WHY_EXPLAINER = True
    other, theirs = _other_organization()
    owner = OrganizationMembership.no_workspace_objects.get(organization=other).user
    enabled = {gate.ORGANIZATION_GROUP: str(other.id)}

    def flag(name, distinct_id, groups=None, **_):
        # Only the other organization's group has the explainer.
        return name == gate.FLAG and groups == enabled

    monkeypatch.setattr(posthog_tracker, "is_feature_enabled", flag)
    reads: list[dict] = []

    def run(query, params):
        if TOOL_READ not in query:
            return []
        reads.append(params)
        return [trow(START, "search", 20, 0, 100.0)]

    monkeypatch.setattr(events, "clickhouse_rows", run)

    mine = auth_client.get(EVENTS, _window_query(observe_project))
    assert _tool_state(mine) == lanes.NOT_CONNECTED
    assert reads == []

    client = _Client()
    client.force_authenticate(user=owner)
    answered = client.get(EVENTS, _window_query(theirs))
    assert _tool_state(answered) == lanes.CONNECTED
    assert [read["project_id"] for read in reads] == [str(theirs.id)]


@pytest.mark.django_db
def test_a_member_outside_the_projects_workspace_gets_no_tool_read(
    organization, user, licensed, explainer_on, monkeypatch
):
    """Only a caller who can open the project's own workspace reads it. With no
    workspace on the request, that takes access to every workspace of the
    organization, as a comparison does."""
    hidden = _project_in(organization, _other_workspace(organization, user))
    run = Reads([])
    monkeypatch.setattr(events, "clickhouse_rows", run)

    outsider = _Client()
    outsider.force_authenticate(user=_member(organization, None, **EDITOR))
    refused = outsider.get(EVENTS, _window_query(hidden))
    assert refused.status_code == status.HTTP_404_NOT_FOUND, refused.content
    assert run.seen == []

    # A member of that workspace reads it once the request selects it.
    member = _member(organization, hidden.workspace, **EDITOR)
    unselected = _Client()
    unselected.force_authenticate(user=member)
    refused = unselected.get(EVENTS, _window_query(hidden))
    assert refused.status_code == status.HTTP_404_NOT_FOUND, refused.content
    assert run.seen == []
    insider = WorkspaceAwareAPIClient()
    insider.force_authenticate(user=member)
    insider.set_workspace(hidden.workspace)
    assert _tool_state(insider.get(EVENTS, _window_query(hidden))) == (
        lanes.NOT_CONNECTED
    )
    assert [query for query in run.seen if TOOL_READ in query]


@pytest.mark.django_db
def test_a_member_outside_the_projects_workspace_cannot_open_its_explanation(
    organization, user, licensed
):
    """A saved explanation, with its events and tool changes, opens only for a
    caller who can open its project's own workspace. With no workspace on
    the request, that takes an admin of the organization."""
    hidden = _project_in(organization, _other_workspace(organization, user))
    asked = explanations.request_for(
        {"type": "system_metric", "id": "error_rate"}, "error rate", START, END, "hour"
    )
    saved = WhyExplanation.no_workspace_objects.create(
        project=hidden,
        organization_id=hidden.organization_id,
        workspace_id=hidden.workspace_id,
        request=asked,
        status=COMPLETED,
        snapshot_at=END,
    )
    detail = f"{EXPLANATIONS}{saved.id}/"

    outsider = _Client()
    outsider.force_authenticate(user=_member(organization, None, **EDITOR))
    refused = outsider.get(detail)
    assert refused.status_code == status.HTTP_404_NOT_FOUND, refused.content

    # A member of that workspace opens it once the request selects it.
    member = _member(organization, hidden.workspace, **EDITOR)
    unselected = _Client()
    unselected.force_authenticate(user=member)
    refused = unselected.get(detail)
    assert refused.status_code == status.HTTP_404_NOT_FOUND, refused.content
    insider = WorkspaceAwareAPIClient()
    insider.force_authenticate(user=member)
    insider.set_workspace(hidden.workspace)
    opened = insider.get(detail)
    assert opened.status_code == status.HTTP_200_OK, opened.content
    assert opened.json()["result"]["id"] == str(saved.id)


# ─── The read ───────────────────────────────────────────────────────────────
def test_the_tool_read_is_bounded_by_project_window_and_tool_spans():
    query, params = sql.tool_shift_query("p1", START, END)
    for bound in (
        # Only the immutable key bounds reach the latest-version read.
        "FROM spans FINAL",
        f"PREWHERE project_id = %(project_id)s AND {TOOL_READ}",
        "toStartOfHour(start_time) >= %(start)s",
        "toStartOfHour(start_time) < %(end)s",
        # Deleted and unnamed spans are dropped from the latest version.
        "WHERE tupleElement(latest, 5) = 0 AND tupleElement(latest, 2) != ''",
        "quantile(0.95)(tupleElement(latest, 4))",
        "countIf(tupleElement(latest, 3) = 'ERROR')",
        "GROUP BY hour, tool",
        "max_bytes_to_read = %(read_bytes)s",
        "max_result_rows = %(result_rows)s, result_overflow_mode = 'throw'",
        "max_rows_to_group_by = %(group_rows)s, group_by_overflow_mode = 'throw'",
    ):
        assert bound in query
    assert "attrs_" not in query
    assert params["project_id"] == "p1"
    assert (params["start"], params["end"]) == (
        START.replace(tzinfo=None),
        END.replace(tzinfo=None),
    )
    assert params["read_bytes"] == sql.MAX_READ_BYTES
    assert params["result_rows"] == params["group_rows"] == sql.MAX_RESULT_ROWS


# ─── Ruling a tool change out ───────────────────────────────────────────────
ONSET = datetime(2026, 11, 25, tzinfo=UTC)


def change(delta=-30.0, before=92.0, at=ONSET):
    return {
        "onset": {"t": at, "direction": "down", "delta": delta, "p": 1e-6},
        "segments": [
            {"start": at - 72 * HOUR, "end": at - HOUR, "mean": before},
            {"start": at, "end": at + 47 * HOUR, "mean": before + delta},
        ],
        "normal_band": {"lo": None, "hi": None, "method": "none"},
        "is_noise": False,
    }


def sources():
    claimed = dict.fromkeys(lanes.LANES, "from fixtures")
    return lanes.source_states(claimed)


def lane_event(kind, at, label):
    return lanes.event(kind, label, at, label, "from fixtures")


def tool_event(at, metric=tool.LATENCY):
    found = lanes.event("tool", f"search:{metric}", at, "search slower", "", "search")
    found["diff"] = {"metric": metric}
    return found


TOOL_AT = ONSET - 5 * HOUR


def cohort(before, after, at=TOOL_AT, hours=range(-12, 12)):
    """The without side's hourly points around a tool step at ``at``, with
    times as a saved comparison keeps them."""
    return [
        {
            "t": (at + k * HOUR).isoformat(),
            "value": after if k >= 0 else before,
            "n": 10,
        }
        for k in hours
    ]


def compared(effect, without=91.0, n_without=160, series=None):
    """A same-days comparison. Its without side holds flat at ``without``
    across the tool step unless ``series`` says otherwise."""
    return {
        "with": {"value": without + effect, "n": 840},
        "without": {
            "value": without,
            "n": n_without,
            "series": cohort(without, without) if series is None else series,
        },
        "effect": effect,
        "p": 1e-6,
        "balance": {"balanced": True},
    }


def tool_row(result):
    return next(row for row in result["sources"] if row["source"] == "tool")


PROMPT = lane_event("prompt", ONSET - 2 * HOUR, "Prompt v2.4")


def test_a_tool_change_is_not_it_when_earlier_versions_held():
    slower = tool_event(TOOL_AT)
    # 25 points of a 30-point drop, at 84% of sessions: 21 explained, 9 not.
    comparisons = {PROMPT["id"]: compared(-25.0)}
    result = explain.explain(change(), sources(), [slower, PROMPT], comparisons)
    assert result["cause_event_id"] == PROMPT["id"]
    row = tool_row(result)
    assert row["state"] == explain.NOT_IT
    assert row["event_id"] == slower["id"]
    assert row["reason"] == "Earlier versions held at 91 while the tool was slower"
    assert row["held_value"] == 91
    # The rest of the change no longer points at the tool as an open lead.
    rest = result["waterfall"][-2]
    assert rest["d"] == pytest.approx(-9.0)
    assert rest["leads"] is None


@pytest.mark.integration
@pytest.mark.django_db
def test_tool_proof_matches_the_saved_control_and_verdict(
    observe_project, user, explainer_on, monkeypatch
):
    fixture = (
        Path(__file__).resolve().parents[3]
        / "frontend/src/sections/topics/why/__tests__/toolControl.json"
    )
    proof = json.loads(fixture.read_text())
    step = ONSET - 2 * HOUR
    slower = lanes.event(
        "tool", "refund_lookup:latency", step, "refund_lookup slower", "from tool spans"
    )
    slower["diff"] = {"metric": tool.LATENCY}
    observed = lanes.source_states({"tool": slower["origin"], "prompt": "from spans"})
    project = observe_project
    template = PromptTemplate.objects.create(
        name="Support",
        organization=project.organization,
        workspace=project.workspace,
        created_by=user,
    )
    old, new = (
        PromptVersion.objects.create(original_template=template, template_version=v).id
        for v in ("2.3", "2.4")
    )
    prompt = lanes.event(
        "prompt",
        str(new),
        step,
        "Prompt v2.4",
        "from spans",
        str(new),
        ramp=[{"t": step, "share": 1.0}, {"t": step + HOUR, "share": 0.75}],
    )
    saved = WhyExplanation.no_workspace_objects.create(
        project=project,
        organization=project.organization,
        workspace=project.workspace,
        request=explanations.request_for(
            {"type": "system_metric", "id": "error_rate"},
            "error rate",
            step - HOUR,
            step + 2 * HOUR,
            "hour",
        ),
        result=explanations.plain(
            {
                "change": change(at=step, delta=-31),
                "events": [slower, prompt],
                "lanes": observed,
            }
        ),
    )
    spans = []
    for version, hour, n, errors in (
        (old, step - HOUR, 100, 95),
        (old, step + HOUR, 100, 91),
        (new, step, 100, 55),
        (new, step + HOUR, 300, 165),
    ):
        for i in range(n):
            trace = str(uuid4())
            status_word = "ERROR" if i < errors else "OK"
            spans.append((project.id, "llm", hour, trace, trace, version, status_word))

    with _ch_test_owned_database("test_tool_proof_") as database:
        _ch_test_apply_v2_schema(database)
        with _ch_test_native_client(database=database) as client:
            client.execute(
                "INSERT INTO spans (project_id, observation_type, start_time, "
                "trace_id, id, prompt_version_id, status) VALUES",
                spans,
            )

            def read(sql, params):
                rows, columns = client.execute(sql, params, with_column_types=True)
                names = [name for name, _ in columns]
                return [dict(zip(names, row, strict=True)) for row in rows]

            monkeypatch.setattr(events, "connected_rows", read)
            explanations.compare_candidates(str(saved.id))
    explanations.decide(str(saved.id))
    saved.refresh_from_db()
    control = saved.result["comparisons"][prompt["id"]]["without"]
    for key in ("n", "items", "value", "series"):
        assert control[key] == proof["without"][key]
    assert saved.result["cause_event_id"] == prompt["id"]
    assert tool_row(saved.result) == proof["source"]


def test_a_window_average_alone_does_not_rule_out_the_tool():
    slower = tool_event(ONSET - 5 * HOUR)
    comparison = compared(-35)
    del comparison["without"]["series"]
    result = explain.explain(
        change(), sources(), [slower, PROMPT], {PROMPT["id"]: comparison}
    )
    assert tool_row(result)["state"] == explain.NOT_TESTED
    assert "reason" not in tool_row(result)


def test_a_model_lead_and_an_error_step_read_in_their_own_words():
    model = lane_event("model", ONSET - 3 * HOUR, "openai/gpt-5.1-mini")
    failing = tool_event(TOOL_AT, metric=tool.ERRORS)
    comparisons = {model["id"]: compared(-35.0)}
    result = explain.explain(change(), sources(), [failing, model], comparisons)
    assert tool_row(result)["reason"] == (
        "Other models held at 91 while the tool failed more"
    )


def test_a_tool_change_stays_open_when_the_sessions_without_moved_too():
    slower = tool_event(TOOL_AT)
    # Sessions without the new version dropped half the way too once the tool
    # got slower, though over the whole window they sit near the start.
    comparisons = {PROMPT["id"]: compared(-25.0, series=cohort(91.0, 75.0))}
    result = explain.explain(change(), sources(), [slower, PROMPT], comparisons)
    row = tool_row(result)
    assert row["state"] == explain.NOT_TESTED
    assert "reason" not in row
    # The same rest as when they held, now with the tool as its open lead.
    rest = result["waterfall"][-2]
    assert rest["d"] == pytest.approx(-9.0)
    assert rest["leads"] == {"state": explain.NOT_TESTED, "sources": ["tool"]}


def test_a_tool_change_stays_open_when_the_sessions_without_moved_the_other_way():
    slower = tool_event(TOOL_AT)
    # The metric fell while sessions without the new version rose.
    comparisons = {PROMPT["id"]: compared(-35.0, series=cohort(91.0, 130.0))}
    result = explain.explain(change(), sources(), [slower, PROMPT], comparisons)
    assert result["cause_event_id"] == PROMPT["id"]
    row = tool_row(result)
    assert row["state"] == explain.NOT_TESTED
    assert "reason" not in row


def test_a_whole_window_comparison_does_not_rule_a_tool_change_out():
    slower = tool_event(TOOL_AT)
    # No points over time: the without side's level says nothing about when.
    whole = {PROMPT["id"]: compared(-35.0, series=[])}
    result = explain.explain(change(), sources(), [slower, PROMPT], whole)
    assert tool_row(result)["state"] == explain.NOT_TESTED
    # A full cutover: no session without the new version after the step.
    cutover = cohort(91.0, 91.0, hours=range(-12, 0))
    cut = {PROMPT["id"]: compared(-35.0, series=cutover)}
    result = explain.explain(change(), sources(), [slower, PROMPT], cut)
    row = tool_row(result)
    assert row["state"] == explain.NOT_TESTED
    assert "reason" not in row


def test_only_a_prompt_or_model_lead_rules_a_tool_change_out():
    slower = tool_event(ONSET - 5 * HOUR)
    mix = lane_event("traffic", ONSET - HOUR, "Spanish calls")
    comparisons = {mix["id"]: compared(-35.0)}
    result = explain.explain(change(), sources(), [slower, mix], comparisons)
    assert tool_row(result)["state"] == explain.NOT_TESTED


def test_a_tool_change_after_the_onset_stays_after():
    later = tool_event(ONSET + DAY)
    comparisons = {PROMPT["id"]: compared(-35.0)}
    result = explain.explain(change(), sources(), [later, PROMPT], comparisons)
    row = tool_row(result)
    assert row["state"] == explain.AFTER
    assert "reason" not in row


def test_with_no_measured_lead_a_tool_change_fits_by_timing_only():
    slower = tool_event(ONSET - 5 * HOUR)
    result = explain.explain(change(), sources(), [slower])
    assert tool_row(result)["state"] == explain.NOT_TESTED
    assert result["confidence"] == explain.TIMING_ONLY


def test_tool_changes_are_never_compared():
    slower = tool_event(ONSET - 5 * HOUR)
    slower["ramp"] = [{"t": ONSET, "share": 1.0}]
    assert "tool" not in explanations.COMPARED_KINDS
    assert not explanations._comparable(slower)
    assert explanations.candidates([slower], ONSET, "hour") == []
