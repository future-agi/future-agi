"""Explaining a change before and after a release: the explanation request's
``compare`` and ``marker_id`` fields, the release looked up in the caller's
project only, the window the server derives around it (each side as long as
the window asked for, at most 21 days, the after side ending at most a day
ahead), and the plain before and after baseline it falls back to, kept on
the request and in the explanation's sources. The change is read across the
release itself, from whole buckets inside each side, and the same question
asked again in the next hour joins the open run.

Signed-in callers sign in for real, as in test_why_markers.py.
"""

import statistics
import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from django.utils import timezone
from rest_framework import status

from tfc.temporal.why import client as why_client
from tracer.models.why import UNKNOWN, WhyExplanation
from tracer.services.why import change_points, events, explanations, lanes, series
from tracer.tests.test_why_markers import (
    _marker,
    _other_organization,
    _project_in,
    _session,
)
from tracer.views import why as why_views

pytestmark = pytest.mark.django_db

EXPLANATIONS = "/tracer/why/explanations/"
SIDE = timedelta(days=21)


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


@pytest.fixture
def explainer_on(settings):
    """A self-hosted install with the explainer switched on."""
    settings.CLOUD_DEPLOYMENT = ""
    settings.WHY_EXPLAINER = True


@pytest.fixture
def started(monkeypatch):
    """Explanation workflow starts, without Temporal."""
    calls: list[str] = []

    def start(explanation_id):
        calls.append(explanation_id)
        return why_client.workflow_id_for(explanation_id)

    monkeypatch.setattr(why_client, "start_why_explanation", start)
    return calls


def _days_back(days):
    """A whole second ``days`` ago."""
    return (timezone.now() - timedelta(days=days)).replace(microsecond=0)


def _hour(at):
    return at.replace(minute=0, second=0, microsecond=0)


def _question(project, days=7, **extra):
    """An error-rate question over the ``days`` before the current hour."""
    end = _hour(datetime.now(UTC))
    return {
        "project_id": str(project.id),
        "metric": {"type": "system_metric", "id": "error_rate"},
        "start": (end - timedelta(days=days)).isoformat(),
        "end": end.isoformat(),
        **extra,
    }


def _before(project, marker, days=7):
    return _question(project, days, compare="before_marker", marker_id=str(marker.id))


def _asked(response):
    assert response.status_code == status.HTTP_200_OK, response.content
    explanation_id = response.json()["result"]["id"]
    return WhyExplanation.no_workspace_objects.get(id=explanation_id)


def _window(explanation):
    window = explanation.request["window"]
    return (
        datetime.fromisoformat(window["start"]),
        datetime.fromisoformat(window["end"]),
    )


def _around(project, marker, days=7, latest=None):
    """An error-rate explanation around ``marker``, saved as the API saves
    it."""
    latest = latest or why_views._latest_end()
    compare = explanations.before_marker(marker, timedelta(days=days), latest)
    asked = explanations.request_for(
        {"type": "system_metric", "id": "error_rate"},
        "error rate",
        compare["before"]["start"],
        compare["after"]["end"],
        "hour",
        compare,
    )
    return WhyExplanation.no_workspace_objects.create(
        project=project,
        organization_id=project.organization_id,
        workspace_id=project.workspace_id,
        request=asked,
    )


def _read_at(level):
    """A series read with a point for each hour it reads, at ``level(t)``
    give or take half a point, and the windows it read."""
    reads: list[tuple[datetime, datetime]] = []

    def build(project, metric, start, end, bucket, run=None, now=None):
        reads.append((start, end))
        hours = int((end - start) / timedelta(hours=1))
        points = []
        for hour in range(hours):
            t = start + timedelta(hours=hour)
            value = level(t) + (0.5 if hour % 2 else -0.5)
            points.append({"t": t, "value": value, "n": 100})
        return {"points": points, "unit": "%"}

    return build, reads


def _kept_points(explanation):
    points = explanation.result["series"]["points"]
    return [{**p, "t": datetime.fromisoformat(p["t"])} for p in points]


# ─── The window around a release ─────────────────────────────────────────────
def test_each_side_of_a_release_is_the_window_asked_for_up_to_21_days(
    organization, workspace, user, observe_project, licensed, explainer_on, started
):
    assert why_views.MAX_SERIES_WINDOW == 2 * SIDE
    at = _days_back(25)
    marker = _marker(observe_project, name="v2.0.0", at=at)
    client = _session(user, organization, workspace)

    # A 30-day window asked for: each side is cut to 21 days, and the window
    # the client sent is not the one read.
    long = _asked(
        client.post(EXPLANATIONS, _before(observe_project, marker, 30), format="json")
    )
    assert _window(long) == (at - SIDE, at + SIDE)
    compare = long.request["compare"]
    assert compare == {
        "mode": "before_marker",
        "marker_id": str(marker.id),
        "name": "v2.0.0",
        "at": at.isoformat(),
        "before": {"start": (at - SIDE).isoformat(), "end": at.isoformat()},
        "after": {"start": at.isoformat(), "end": (at + SIDE).isoformat()},
        "baseline": explanations.BEFORE_AFTER,
    }

    # A shorter window sets the length of each side.
    short = _asked(
        client.post(EXPLANATIONS, _before(observe_project, marker, 3), format="json")
    )
    assert _window(short) == (at - timedelta(days=3), at + timedelta(days=3))
    assert short.id != long.id
    assert started == [str(long.id), str(short.id)]


def test_the_after_side_ends_at_most_a_day_ahead(
    organization, workspace, user, observe_project, licensed, explainer_on, started
):
    at = _days_back(0) - timedelta(hours=1)
    marker = _marker(observe_project, at=at)
    client = _session(user, organization, workspace)

    asked_from = datetime.now(UTC)
    explanation = _asked(
        client.post(EXPLANATIONS, _before(observe_project, marker, 14), format="json")
    )
    asked_to = datetime.now(UTC)
    start, end = _window(explanation)
    # The before side keeps its 14 days; the after side stops a day after the
    # hour the question was asked in.
    assert start == at - timedelta(days=14)
    assert end in {
        _hour(asked_from) + timedelta(days=1),
        _hour(asked_to) + timedelta(days=1),
    }
    assert end <= asked_to + timedelta(days=1)
    assert end - at < timedelta(days=14)
    after = explanation.request["compare"]["after"]
    assert after == {"start": at.isoformat(), "end": end.isoformat()}


def test_an_after_side_within_the_limit_keeps_its_own_end():
    """Only an after side that would run past the latest end is cut; one
    that ends at or before it keeps its own end."""
    at = datetime(2026, 11, 20, 10, 37, 12, tzinfo=UTC)
    marker = SimpleNamespace(id=uuid.uuid4(), name="v3.0.0", at=at)
    side = timedelta(days=2)
    natural = at + side
    second = timedelta(seconds=1)
    for latest, end in (
        (natural + second, natural),
        (natural, natural),
        (natural - second, natural - second),
    ):
        compare = explanations.before_marker(marker, side, latest)
        assert compare["after"] == {"start": at, "end": end}, latest
        assert compare["before"] == {"start": at - side, "end": at}


def test_the_same_release_asked_again_in_the_next_hour_joins_the_open_run(
    organization,
    workspace,
    user,
    observe_project,
    licensed,
    explainer_on,
    started,
    monkeypatch,
):
    """The after side's end is cut to a day after the hour asked in, so it
    moves when the hour turns; the retry still joins the run already open
    for the same release and side length. Another side length is another
    question."""
    at = _days_back(0) - timedelta(hours=1)
    marker = _marker(observe_project, at=at)
    client = _session(user, organization, workspace)
    hour = _hour(datetime.now(UTC))

    monkeypatch.setattr(why_views, "_latest_end", lambda: hour + timedelta(days=1))
    first = _asked(
        client.post(EXPLANATIONS, _before(observe_project, marker, 14), format="json")
    )
    later = hour + timedelta(days=1, hours=1)
    monkeypatch.setattr(why_views, "_latest_end", lambda: later)
    again = _asked(
        client.post(EXPLANATIONS, _before(observe_project, marker, 14), format="json")
    )
    assert again.id == first.id
    assert _window(first)[1] == hour + timedelta(days=1)
    assert started == [str(first.id)]

    shorter = _asked(
        client.post(EXPLANATIONS, _before(observe_project, marker, 7), format="json")
    )
    assert shorter.id != first.id
    assert started == [str(first.id), str(shorter.id)]


def test_the_same_release_asked_again_opens_its_finished_answer(
    organization,
    workspace,
    user,
    observe_project,
    licensed,
    explainer_on,
    started,
    monkeypatch,
):
    """A second click on a chart's release label asks the same question: a
    run around that release that finished within the window is opened
    again, not asked anew. Once it is older than that, a new one starts."""
    at = _days_back(0) - timedelta(hours=1)
    marker = _marker(observe_project, at=at)
    client = _session(user, organization, workspace)
    hour = _hour(datetime.now(UTC))
    monkeypatch.setattr(why_views, "_latest_end", lambda: hour + timedelta(days=1))
    body = _before(observe_project, marker, 14)
    first = _asked(client.post(EXPLANATIONS, body, format="json"))
    WhyExplanation.no_workspace_objects.filter(id=first.id).update(status="completed")
    again = _asked(client.post(EXPLANATIONS, body, format="json"))
    assert again.id == first.id
    assert started == [str(first.id)]

    old = datetime.now(UTC) - explanations.ACTIVE_RUN_WINDOW - timedelta(minutes=1)
    WhyExplanation.no_workspace_objects.filter(id=first.id).update(created_at=old)
    fresh = _asked(client.post(EXPLANATIONS, body, format="json"))
    assert fresh.id != first.id
    assert started == [str(first.id), str(fresh.id)]


# ─── The release is looked up in the caller's project ────────────────────────
def test_a_release_of_another_project_answers_404(
    organization, workspace, user, observe_project, licensed, explainer_on, started
):
    neighbour = _project_in(organization, workspace, "Another project")
    _, theirs = _other_organization()
    client = _session(user, organization, workspace)
    for project in (neighbour, theirs):
        other = _marker(project)
        response = client.post(
            EXPLANATIONS, _before(observe_project, other), format="json"
        )
        assert response.status_code == status.HTTP_404_NOT_FOUND, project.name
    # Their project is not the caller's either.
    theirs_marker = _marker(theirs, name="v9")
    response = client.post(EXPLANATIONS, _before(theirs, theirs_marker), format="json")
    assert response.status_code == status.HTTP_404_NOT_FOUND
    unknown = _question(
        observe_project, compare="before_marker", marker_id=str(uuid.uuid4())
    )
    response = client.post(EXPLANATIONS, unknown, format="json")
    assert response.status_code == status.HTTP_404_NOT_FOUND
    assert not WhyExplanation.no_workspace_objects.exists()
    assert started == []


def test_a_removed_release_answers_404(
    organization, workspace, user, observe_project, licensed, explainer_on, started
):
    marker = _marker(observe_project)
    marker.delete()
    client = _session(user, organization, workspace)

    body = _before(observe_project, marker)
    response = client.post(EXPLANATIONS, body, format="json")
    assert response.status_code == status.HTTP_404_NOT_FOUND
    assert not WhyExplanation.no_workspace_objects.exists()
    assert started == []


# ─── compare and marker_id go together ───────────────────────────────────────
def test_compare_before_a_release_and_marker_id_come_together(
    organization, workspace, user, observe_project, licensed, explainer_on, started
):
    marker = _marker(observe_project)
    client = _session(user, organization, workspace)
    plain = _question(observe_project)
    for bad in (
        {**plain, "compare": "before_marker"},
        {**plain, "marker_id": str(marker.id)},
        {**plain, "compare": "auto", "marker_id": str(marker.id)},
        {**plain, "compare": "before_marker", "marker_id": "not-a-uuid"},
        {**plain, "compare": "prev7"},
    ):
        response = client.post(EXPLANATIONS, bad, format="json")
        assert response.status_code == status.HTTP_400_BAD_REQUEST, bad
    assert not WhyExplanation.no_workspace_objects.exists()
    assert started == []

    # Without either, the window asked for is read, as before.
    asked = _asked(client.post(EXPLANATIONS, plain, format="json"))
    assert "compare" not in asked.request
    assert _window(asked) == (
        datetime.fromisoformat(plain["start"]),
        datetime.fromisoformat(plain["end"]),
    )
    again = _asked(
        client.post(EXPLANATIONS, {**plain, "compare": "auto"}, format="json")
    )
    assert again.id == asked.id


# ─── The baseline ────────────────────────────────────────────────────────────
def test_a_short_before_side_reads_against_plain_before_and_after(
    organization,
    workspace,
    user,
    observe_project,
    licensed,
    explainer_on,
    started,
    monkeypatch,
):
    """Under four weeks before the release, the normal band is not the same
    weekday's: it is every point before the change, and the explanation's
    sources say so."""
    at = _days_back(25)
    marker = _marker(observe_project, name="v2.0.0", at=at)
    client = _session(user, organization, workspace)
    explanation = _asked(
        client.post(EXPLANATIONS, _before(observe_project, marker, 30), format="json")
    )
    assert explanation.request["compare"]["baseline"] == explanations.BEFORE_AFTER

    def build(project, metric, start, end, bucket, run=None, now=None):
        """An hourly error rate that steps up at the release."""
        hours = int((end - start) / timedelta(hours=1))
        points = []
        for hour in range(hours):
            t = start + timedelta(hours=hour)
            level = 10.0 if t < at else 30.0
            points.append({"t": t, "value": level + (0.5 if hour % 2 else -0.5)})
        return {"points": [{**p, "n": 100} for p in points], "unit": "%"}

    monkeypatch.setattr(series, "build", build)
    explanations.read_series(str(explanation.id))
    explanations.decide(str(explanation.id))
    explanation.refresh_from_db()

    # The same points would have a same-weekday band without the fallback.
    start, end = _window(explanation)
    points = build(observe_project, None, start, end, "hour")["points"]
    assert change_points.detect(points)["normal_band"]["method"] == "same_weekday_4w"

    result = explanation.result
    assert result["change"]["onset"]["t"] == at.isoformat()
    band = result["change"]["normal_band"]
    assert band["method"] == "before_change"
    # The band is read from the points before the release, and only those.
    before = [p["value"] for p in _kept_points(explanation) if p["t"] < at]
    assert len(before) >= change_points.MIN_SEGMENT
    assert max(before) < 11.0
    mean, sd = statistics.mean(before), statistics.stdev(before)
    assert band["lo"] == pytest.approx(mean - 2 * sd)
    assert band["hi"] == pytest.approx(mean + 2 * sd)
    baseline = [row for row in result["sources"] if row["source"] == "baseline"]
    assert len(baseline) == 1
    word = baseline[0].pop("word")
    assert baseline[0] == {
        "source": "baseline",
        "state": explanations.BEFORE_AFTER,
        "origin": "",
        "event_id": None,
    }
    assert word.startswith("Before and after v2.0.0;")
    assert "no same-weekday baseline" in word
    # Every lane's row is still there, in order.
    shown = [row["source"] for row in result["sources"] if row["source"] != "baseline"]
    assert shown == list(lanes.LANES)


# ─── The change across the release ───────────────────────────────────────────
def test_the_change_is_read_across_the_release_not_at_the_strongest_break(
    observe_project, monkeypatch
):
    """The error rate jumps from 10 to 30 three days before the release and
    edges up to 31 at it. A search over the window finds the jump; the
    explanation compares the release's two sides, split at the release, and
    the split by service reads the same two sides."""
    at = _hour(datetime.now(UTC)) - timedelta(days=10)
    jump = at - timedelta(days=3)
    marker = _marker(observe_project, name="v2.0.0", at=at)
    explanation = _around(observe_project, marker, days=7)

    def level(t):
        if t < jump:
            return 10.0
        return 30.0 if t < at else 31.0

    build, reads = _read_at(level)
    monkeypatch.setattr(series, "build", build)
    splits: list[tuple] = []

    def split(project, metric, before, after, segment_key, top=4, run=None):
        splits.append((before, after))

    module = SimpleNamespace(
        why_decompose=SimpleNamespace(SPAN_VALUES={"error_rate": "100 or 0"}),
        TooManySegments=type("TooManySegments", (ValueError,), {}),
        build=split,
    )
    monkeypatch.setattr(explanations, "_decompose", lambda: module)
    explanations.read_series(str(explanation.id))
    explanations.split_change(str(explanation.id))
    explanations.decide(str(explanation.id))
    explanation.refresh_from_db()
    result = explanation.result

    assert reads == [(at - timedelta(days=7), at + timedelta(days=7))]
    points = _kept_points(explanation)
    before = [p["value"] for p in points if p["t"] < at]
    after = [p["value"] for p in points if p["t"] >= at]
    assert len(before) == len(after) == 7 * 24
    assert change_points.detect(points)["onset"]["t"] == jump

    onset = result["change"]["onset"]
    assert onset["t"] == at.isoformat()
    assert onset["direction"] == "up"
    before_mean, after_mean = statistics.mean(before), statistics.mean(after)
    assert before_mean == pytest.approx((4 * 10.0 + 3 * 30.0) / 7)
    assert after_mean == pytest.approx(31.0)
    assert onset["delta"] == pytest.approx(after_mean - before_mean)
    assert result["change"]["sides"]["before"]["n"] == 7 * 24
    assert result["change"]["sides"]["after"]["n"] == 7 * 24
    # The band is every point before the release, the jump included.
    band = result["change"]["normal_band"]
    sd = statistics.stdev(before)
    assert band["lo"] == pytest.approx(before_mean - 2 * sd)
    assert band["hi"] == pytest.approx(before_mean + 2 * sd)
    waterfall = result["waterfall"]
    assert waterfall[0]["value"] == pytest.approx(before_mean)
    assert waterfall[-1]["value"] == pytest.approx(after_mean)
    assert splits == [
        ((at - timedelta(days=7), at), (at, at + timedelta(days=7))),
    ]


def test_a_release_between_hours_reads_only_whole_hours_inside_each_side(
    observe_project, monkeypatch
):
    """A release at 37 minutes past the hour, through the real series read
    with only the cluster stubbed. The read starts at the first whole hour
    of the before side and stops at the last whole hour of the after side,
    and the hour the release landed in, which holds time from both sides,
    is not counted as either."""
    hour = _hour(datetime.now(UTC)) - timedelta(days=10)
    at = hour + timedelta(minutes=37, seconds=12)
    marker = _marker(observe_project, name="v2.0.1", at=at)
    explanation = _around(observe_project, marker, days=3)
    reads: list[dict] = []

    def run(_sql, params):
        reads.append(params)
        hours = int((params["end"] - params["start"]) / timedelta(hours=1))
        rows = []
        for index in range(hours):
            t = params["start"] + timedelta(hours=index)
            aware = t.replace(tzinfo=UTC)
            # The hour the release landed in reads far off either side.
            value = 1000.0 if aware == hour else 10.0 if aware < at else 30.0
            wiggle = 0.5 if index % 2 else -0.5
            rows.append({"t": t, "value": value + wiggle, "units": 100})
        return rows

    monkeypatch.setattr(events, "connected_rows", run)
    explanations.read_series(str(explanation.id))
    explanations.decide(str(explanation.id))
    explanation.refresh_from_db()
    result = explanation.result

    first = hour - timedelta(days=3) + timedelta(hours=1)
    last = hour + timedelta(days=3)
    assert len(reads) == 1
    assert reads[0]["start"] == first.replace(tzinfo=None)
    assert reads[0]["end"] == last.replace(tzinfo=None)
    points = _kept_points(explanation)
    assert hour not in {p["t"] for p in points}
    assert all(p["value"] < 100.0 for p in points)
    assert points[0]["t"] == first
    assert points[-1]["t"] == last - timedelta(hours=1)
    assert result["change"]["sides"] == {
        "before": {"start": first.isoformat(), "end": hour.isoformat(), "n": 71},
        "after": {
            "start": (hour + timedelta(hours=1)).isoformat(),
            "end": last.isoformat(),
            "n": 71,
        },
    }
    onset = result["change"]["onset"]
    assert onset["t"] == at.isoformat()
    before = [p["value"] for p in points if p["t"] < at]
    after = [p["value"] for p in points if p["t"] >= at]
    assert onset["delta"] == pytest.approx(
        statistics.mean(after) - statistics.mean(before)
    )
    baseline = [row for row in result["sources"] if row["source"] == "baseline"]
    assert "The hour it landed in holds time from both sides" in baseline[0]["word"]


@pytest.mark.parametrize("minutes", [37, 0])
def test_only_changes_before_the_end_of_the_release_hour_are_compared(minutes):
    """A release 37 minutes past 10:00, and one at 10:00 itself: a model first
    seen at 10:59 is compared as a possible cause, and one first seen at
    11:00, the end of the release's hour, came after it and is not."""
    hour = datetime(2026, 11, 20, 10, tzinfo=UTC)
    at = hour + timedelta(minutes=minutes)

    def model(name, seen):
        ramp = [{"t": seen, "share": 0.5}]
        return lanes.event("model", name, seen, name, "from spans", name, ramp=ramp)

    inside = model("openai/gpt-5", hour + timedelta(minutes=59))
    edge = model("openai/gpt-5.1", hour + timedelta(hours=1))
    picked = explanations.candidates([inside, edge], at, "hour")
    assert [event["id"] for event in picked] == [inside["id"]]


def test_the_change_a_release_shipped_lands_at_the_release():
    """A release at 23:59 and the prompt version it shipped first seen at
    00:00, the next hour: asked before that release, the version is the
    change compared and fits by timing, not one that landed after the drop.
    Another change in the next hour still came after, and a question that
    is not around a release reads every change as it was timed."""
    marker_id = str(uuid.uuid4())
    at = datetime(2026, 12, 12, 23, 59, tzinfo=UTC)
    seen = datetime(2026, 12, 13, tzinfo=UTC)
    ramp = [{"t": seen, "share": 0.6}]
    release = lanes.event(
        "agent", f"Prompt v2.4:{marker_id[:8]}", at, "Prompt v2.4", "", marker_id
    )
    version = str(uuid.uuid4())
    shipped = {
        **lanes.event("prompt", version, seen, "Prompt v2.4", "", version, ramp=ramp),
        "release": {key: release[key] for key in ("kind", "id", "label", "at")},
    }
    other = lanes.event("model", "openai/gpt-5", seen, "openai/gpt-5", "", "m", ramp)
    asked = {
        "compare": {
            "mode": explanations.BEFORE_MARKER,
            "marker_id": marker_id,
            "at": at.isoformat(),
        }
    }
    read = explanations.landed_at_release(asked, [shipped, other])
    assert [event["at"] for event in read] == [at, seen]
    assert read[0]["id"] == shipped["id"]
    picked = explanations.candidates(read, at, "hour")
    assert [event["id"] for event in picked] == [shipped["id"]]
    # Its release on its own, after the release time, is that change too.
    late = {**release, "at": seen}
    assert explanations.landed_at_release(asked, [late])[0]["at"] == at
    # Another release, or no release asked about, keeps the time it had.
    elsewhere = {"compare": {**asked["compare"], "marker_id": str(uuid.uuid4())}}
    assert explanations.landed_at_release(elsewhere, [shipped]) == [shipped]
    assert explanations.landed_at_release({}, [shipped]) == [shipped]


@pytest.mark.parametrize("bucket", ["hour", "day"])
def test_a_version_shipped_by_the_release_is_compared_around_it(bucket):
    """A release marked at 23:59 whose prompt version the spans first show
    at 00:00, folded into one change: around that release the version is
    the change at the split, so it is compared, by a topic's sessions and a
    project's spans alike. Unfolded, the 00:00 version came after it."""
    at = datetime(2026, 12, 12, 23, 59, tzinfo=UTC)
    ref = str(uuid.uuid4())
    ramp = [{"t": at + timedelta(minutes=1), "share": 1.0}]
    version = lanes.event(
        "prompt", ref, at + timedelta(minutes=1), "Prompt v2.4", "x", ref, ramp=ramp
    )
    shipped = {
        **version,
        "release": {
            "kind": "agent",
            "id": "agent:Prompt v2.4:m1:20261212T2359",
            "label": "Prompt v2.4",
            "at": at.isoformat(),
        },
    }
    for pick in (explanations.topic_candidates, explanations.candidates):
        assert [event["id"] for event in pick([shipped], at, bucket)] == [version["id"]]
    assert explanations.topic_candidates([version], at, bucket) == []


@pytest.mark.parametrize("closed_after", [0, 2])
def test_a_release_with_too_few_points_after_it_says_so(
    observe_project, monkeypatch, closed_after
):
    """No closed hour after the release yet, or only two, is too few to
    compare: the answer says the sides cannot be compared yet, not that the
    metric held steady, and no truth is claimed for it."""
    at = _hour(datetime.now(UTC)) - timedelta(hours=2)
    marker = _marker(observe_project, name="v2.0.2", at=at)
    explanation = _around(
        observe_project, marker, days=3, latest=at + timedelta(days=1, hours=2)
    )
    build, _ = _read_at(lambda t: 10.0)
    monkeypatch.setattr(series, "build", build)
    now = at + timedelta(hours=closed_after, minutes=30)
    explanations.read_series(str(explanation.id), now=now)
    explanations.decide(str(explanation.id))
    explanations.save(str(explanation.id), now=now)
    explanation.refresh_from_db()
    result = explanation.result

    assert result["change"]["onset"] is None
    assert len(result["change"]["segments"]) == (2 if closed_after else 1)
    assert result["change"]["sides"]["before"]["n"] == 3 * 24
    assert result["change"]["sides"]["after"]["n"] == closed_after
    assert result["verdict"]["headline"] == "Too few points to compare yet"
    assert "after v2.0.2" in result["verdict"]["sentence"]
    assert result["family"] is None
    assert result["odds"] is None
    assert result["checks"][0]["state"] == "not_applicable"
    baseline = [row for row in result["sources"] if row["source"] == "baseline"]
    assert baseline[0]["word"].endswith("Too few points to compare the two sides yet")
    assert explanation.truth_status == UNKNOWN
