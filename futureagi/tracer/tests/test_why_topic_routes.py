"""The signed-in Why entry points enforce a scoped, bounded contract."""

from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from django.utils import timezone

from tracer.models.why import COMPLETED, ChangeMarker, WhyExplanation
from tracer.services.why import events, gate, lanes
from tracer.tests.test_why_markers import EDITOR, _member, _session

pytestmark = pytest.mark.django_db


@pytest.fixture
def editor(organization, workspace, monkeypatch, settings):
    from tfc.capabilities import service
    from tfc.capabilities.service import CapabilityDecision

    settings.TOPICS_TAB = settings.TOPICS_LIVE = True
    monkeypatch.setattr(service, "_configured", True)
    monkeypatch.setattr(
        service,
        "check",
        lambda feature_id, **_: CapabilityDecision(allowed=True, feature_id=feature_id),
    )
    monkeypatch.setattr(gate, "why_enabled", lambda request: True)
    return _session(_member(organization, workspace, **EDITOR), organization, workspace)


def test_marker_kinds_round_trip_without_changing_default_release_menu(
    editor, observe_project
):
    at = timezone.now() - timedelta(hours=2)
    path = "/tracer/why/markers/"
    body = {
        "project_id": str(observe_project.pk),
        "name": "New prompt",
        "kind": "prompt",
        "at": at.isoformat(),
        "metadata": {"url": "https://example.org/versions/2"},
    }
    created = editor.post(path, body, format="json")
    assert created.status_code == 201, created.content
    row = created.json()["result"]
    assert row["kind"] == "prompt" and row["metadata"] == body["metadata"]
    marked = events.marked_changes(
        observe_project, at - timedelta(hours=1), at + timedelta(hours=1)
    )
    assert len(marked) == 1 and marked[0]["kind"] == "prompt"
    assert marked[0]["ramp"] is None and not marked[0]["ref"]
    query = {"project_id": str(observe_project.pk)}
    assert editor.get(path, query).json()["result"]["markers"] == []
    assert editor.get(path, {**query, "kinds": "all"}).json()["result"]["markers"] == [
        row
    ]
    assert (
        editor.post(path, {**body, "kind": "expected"}, format="json").status_code
        == 400
    )
    # A change marked as expected is never sent, but charts read it as a
    # break when they ask for it by name. "all" stays what a person can
    # record, and remove, in Mark a change.
    expected = ChangeMarker.no_workspace_objects.create(
        project=observe_project,
        organization_id=observe_project.organization_id,
        workspace_id=observe_project.workspace_id,
        kind="expected",
        name="Tone v4",
        at=at,
        source="ui",
        metadata={"event_key": "k1", "display_name": "Tone v4"},
    )
    only = editor.get(path, {**query, "kinds": "expected"})
    assert only.status_code == 200, only.content
    assert [m["id"] for m in only.json()["result"]["markers"]] == [str(expected.id)]
    assert only.json()["result"]["markers"][0]["kind"] == "expected"
    listed = editor.get(path, {**query, "kinds": "all"}).json()["result"]["markers"]
    assert {m["kind"] for m in listed} == {"prompt"}
    both = editor.get(path, {**query, "kinds": "prompt,expected"})
    assert {m["kind"] for m in both.json()["result"]["markers"]} == {
        "prompt",
        "expected",
    }
    assert editor.get(path, {**query, "kinds": "nope"}).status_code == 400
    assert editor.delete(f"{path}{row['id']}/").status_code == 200


def test_why_refs_never_invent_a_topic_or_unavailable_change(
    editor, observe_project, monkeypatch
):
    now = timezone.now()
    window = {"start": (now - timedelta(days=7)).isoformat(), "end": now.isoformat()}
    pid = str(observe_project.pk)
    monkeypatch.setattr(
        events, "collect", lambda *_: {"events": [], "sources": lanes.source_states({})}
    )
    query = {
        "key": "x",
        "metric": {"type": "topic_measure", "id": "resolution_rate"},
        "topic_id": str(uuid4()),
        "lens": "want",
        **window,
    }
    lookup = "/tracer/why/lookup/"
    response = editor.post(
        lookup, {"project_id": pid, "queries": [query]}, format="json"
    )
    assert response.status_code == 200, response.content
    assert response.json()["result"]["results"]["x"]["clickable"] is False
    repeated = editor.post(
        lookup, {"project_id": pid, "queries": [query, query]}, format="json"
    )
    assert repeated.status_code == 400
    response = editor.get("/tracer/why/changes-summary/", {"project_id": pid, **window})
    assert response.status_code == 200, response.content
    assert response.json()["result"]["changes"] == 0


def test_changes_summary_counts_the_numbers_that_moved_this_week(
    editor, observe_project, monkeypatch
):
    """``moved`` is What changed's "Moved your numbers" group: the window's
    completed explanations of a number that moved, not normal ups and downs
    and not one that read no number."""
    now = timezone.now()
    monkeypatch.setattr(
        events, "collect", lambda *_: {"events": [], "sources": lanes.source_states({})}
    )

    def saved(family, change, status=COMPLETED, measure="resolution_rate"):
        return WhyExplanation.no_workspace_objects.create(
            project=observe_project,
            organization_id=observe_project.organization_id,
            workspace_id=observe_project.workspace_id,
            status=status,
            request={
                "metric": {"type": "system_metric", "id": measure},
                "window": {"end": now.isoformat()},
            },
            result={"family": family, "change": change},
        )

    onset = {"t": (now - timedelta(days=2)).isoformat(), "delta": -31.0}
    moved = {"onset": onset, "segments": [{"mean": 92.0}, {"mean": 61.0}]}

    def started(days_ago):
        t = (now - timedelta(days=days_ago)).isoformat()
        return {**moved, "onset": {**onset, "t": t}}

    saved("agent", moved)
    # The same drop explained again: one number, counted once.
    saved("agent", moved)
    # Not sure yet: no cause, but the number moved.
    saved(None, moved, measure="error_rate")
    saved("noise", {**moved, "is_noise": True})
    # A topic with no readings in its filters.
    saved(None, None)
    # Moved before the two weeks the list's line names: saved history.
    saved("agent", started(16))
    saved("agent", moved, status="failed")
    # A run around a release shipped at 23:59 and one that found the break
    # at the next midnight read the same drop: one number.
    day = (now - timedelta(days=3)).replace(hour=0, minute=0, second=0, microsecond=0)
    for t in (day - timedelta(minutes=1), day):
        shipped = {**moved, "onset": {**onset, "t": t.isoformat()}}
        saved("agent", shipped, measure="latency_p95")
    # Nine days ago is inside the line's two weeks: it moved a number, as
    # the line and the list's Moved group count it.
    saved("agent", started(9), measure="cost")
    # One drop that one run found a day later than another is one move; the
    # same number moving again three days before is another.
    saved("agent", started(5), measure="span_count")
    saved("agent", started(4), measure="span_count")
    saved("agent", started(8), measure="span_count")
    window = {"start": (now - timedelta(days=14)).isoformat(), "end": now.isoformat()}
    response = editor.get(
        "/tracer/why/changes-summary/",
        {"project_id": str(observe_project.pk), **window},
    )
    assert response.status_code == 200, response.content
    result = response.json()["result"]
    assert result["moved"] == 6
    # Six numbers moved, and no change is named as what moved one.
    assert (result["changes"], result["new_since_last_visit"]) == (0, 0)
    assert result["tooltip"] == "0 changes moved a number · 0 detected"
    # A window that starts later counts only the moves inside it.
    week = {"start": (now - timedelta(days=7)).isoformat(), "end": now.isoformat()}
    response = editor.get(
        "/tracer/why/changes-summary/",
        {"project_id": str(observe_project.pk), **week},
    )
    assert response.json()["result"]["moved"] == 4


def test_the_badge_counts_the_changes_the_page_counts(
    editor, observe_project, monkeypatch
):
    """The badge counts the changes named as what moved a number, by the same
    runs as What changed's own count (whatChanged.test.js, "counts the
    changes the server's changes summary counts"): a cause, a part cause seen
    at another minute, and one of two that landed together. Not one ruled
    out, one left as an open lead, one no run names, or one another run named
    over other days. Every change detected is still listed."""
    at = {
        "prompt:v24:20261212T0900": datetime(2026, 12, 12, 9, tzinfo=UTC),
        "model:mini:20261212T1000": datetime(2026, 12, 12, 10, tzinfo=UTC),
        "kb:faq:20261212T1100": datetime(2026, 12, 12, 11, tzinfo=UTC),
        "eval:tone:20261212T1200": datetime(2026, 12, 12, 12, tzinfo=UTC),
        "tool:search:20261213T0100": datetime(2026, 12, 13, 1, tzinfo=UTC),
        "model:large:20261220T0000": datetime(2026, 12, 20, tzinfo=UTC),
        "agent:unasked:20261214T0000": datetime(2026, 12, 14, tzinfo=UTC),
    }
    detected = [
        {"id": key, "kind": key.split(":")[0], "label": key, "at": when}
        for key, when in at.items()
    ]
    monkeypatch.setattr(
        events,
        "collect",
        lambda *_: {"events": detected, "sources": lanes.source_states({})},
    )

    def run(measure, first, last, status=COMPLETED, **result):
        WhyExplanation.no_workspace_objects.create(
            project=observe_project,
            organization_id=observe_project.organization_id,
            workspace_id=observe_project.workspace_id,
            status=status,
            request={
                "metric": {"type": "system_metric", "id": measure},
                "window": {
                    "start": f"2026-12-{first}T00:00:00Z",
                    "end": f"2026-12-{last}T00:00:00Z",
                },
            },
            result={"family": "agent", **result},
        )

    run(
        "error_rate",
        "08",
        "15",
        cause_event_id="prompt:v24:20261212T0900",
        sources=[
            {
                "source": "model",
                "state": "partly",
                "event_id": "model:mini:20261212T0800",
            },
            {"source": "kb", "state": "not_it", "event_id": "kb:faq:20261212T1100"},
            {
                "source": "eval",
                "state": "not_tested",
                "event_id": "eval:tone:20261212T1200",
            },
        ],
    )
    together = ["tool:search:20261213T0100", "gateway:eu:20261213T0130"]
    joint = {"kind": "joint", "d": 300.0, "event_ids": together}
    run("latency_p95", "08", "15", sources=[], waterfall=[joint])
    run("cost", "01", "05", cause_event_id="model:large:20261202T0000")
    # A run that never finished names nothing.
    run("cost", "08", "21", "failed", cause_event_id="agent:unasked:20261214T0000")

    query = {
        "project_id": str(observe_project.pk),
        "start": "2026-12-08T00:00:00Z",
        "end": "2026-12-22T00:00:00Z",
    }
    path = "/tracer/why/changes-summary/"
    result = editor.get(path, query).json()["result"]
    assert (result["changes"], result["new_since_last_visit"]) == (3, 3)
    assert (result["text"], result["tooltip"]) == (
        "3 changes",
        "3 changes moved a number · 7 detected",
    )
    assert {event["id"] for event in result["events"]} == set(at)
    # New are the counted ones after the last visit: not the knowledge base,
    # the eval or the release, which landed after it too and moved nothing.
    seen = {**query, "seen_at": "2026-12-12T10:30:00Z"}
    assert editor.get(path, seen).json()["result"]["new_since_last_visit"] == 1


@pytest.mark.parametrize(
    ("newer", "onset", "saved", "counted"),
    [
        ("names the model", "12", False, 1),
        # The page shows the run saved to the project's changes.
        ("names the model", "12", True, 2),
        # It shows the older one too when the newer could not tell.
        ("could not tell", "12", False, 2),
        # Another move of the number has a card of its own.
        ("names the model", "16", False, 3),
    ],
)
def test_the_badge_leaves_out_what_an_answer_the_page_no_longer_shows_named(
    observe_project, monkeypatch, newer, onset, saved, counted
):
    """Error rate was asked about twice. The first run named a prompt version
    and a knowledge base change; the second a model, and ruled the version
    out. Of one move only the run What changed shows says what moved the
    number (whyList.test.js, "counts only what the run its card shows
    named")."""
    from tracer.services.why import lookup

    at = {
        "prompt:v24:20261212T0900": datetime(2026, 12, 12, 9, tzinfo=UTC),
        "model:mini:20261212T1000": datetime(2026, 12, 12, 10, tzinfo=UTC),
        "kb:faq:20261212T1100": datetime(2026, 12, 12, 11, tzinfo=UTC),
    }
    prompt, model, kb = at
    detected = [
        {"id": key, "kind": key.split(":")[0], "label": key, "at": when}
        for key, when in at.items()
    ]
    monkeypatch.setattr(
        events,
        "collect",
        lambda *_: {"events": detected, "sources": lanes.source_states({})},
    )

    def run(day, saved_at=None, **result):
        change = {
            "onset": {"t": f"2026-12-{day}T00:00:00+00:00", "delta": -31.0},
            "segments": [{"mean": 92.0}, {"mean": 61.0}],
        }
        WhyExplanation.no_workspace_objects.create(
            project=observe_project,
            organization_id=observe_project.organization_id,
            workspace_id=observe_project.workspace_id,
            status=COMPLETED,
            saved_at=saved_at,
            request={
                "metric": {"type": "system_metric", "id": "error_rate"},
                "window": {
                    "start": "2026-12-08T00:00:00Z",
                    "end": "2026-12-20T00:00:00Z",
                },
            },
            result={"change": change, **result},
        )

    def lane(state, event_id):
        kind = event_id.split(":")[0]
        return {"source": kind, "state": state, "event_id": event_id}

    run(
        "12",
        timezone.now() if saved else None,
        family="agent",
        cause_event_id=prompt,
        sources=[lane("cause", prompt), lane("partly", kb)],
    )
    if newer == "names the model":
        run(
            onset,
            family="agent",
            cause_event_id=model,
            sources=[lane("not_it", prompt), lane("cause", model)],
        )
    else:
        run(onset, family=None, sources=[lane("not_tested", prompt)])

    window = (datetime(2026, 12, 8, tzinfo=UTC), datetime(2026, 12, 22, tzinfo=UTC))
    summary = lookup.changes_summary(observe_project, *window)
    assert summary["changes"] == counted
    assert summary["moved"] == (2 if onset == "16" else 1)


@pytest.mark.parametrize(
    ("finished", "new"),
    [
        # Named by the time of the visit, whoever names it again since.
        ([12], 0),
        ([12, 40], 0),
        # Landed before the visit, and named as the cause only after it.
        ([40], 1),
    ],
)
def test_a_change_is_new_until_a_visit_could_show_it(
    observe_project, monkeypatch, finished, new
):
    """A prompt version landed at 09:00 and the page was opened at 16:00. It
    counts once an explanation names it, so it is new when that came after."""
    from tracer.services.why import lookup

    day = datetime(2026, 12, 12, tzinfo=UTC)
    prompt = "prompt:v24:20261212T0900"
    landed = {"id": prompt, "kind": "prompt", "label": "v2.4"}
    landed["at"] = day + timedelta(hours=9)
    monkeypatch.setattr(
        events,
        "collect",
        lambda *_: {"events": [landed], "sources": lanes.source_states({})},
    )
    for hour in finished:
        WhyExplanation.no_workspace_objects.create(
            project=observe_project,
            organization_id=observe_project.organization_id,
            workspace_id=observe_project.workspace_id,
            status=COMPLETED,
            snapshot_at=day + timedelta(hours=hour),
            request={
                "metric": {"type": "system_metric", "id": "error_rate"},
                "window": {"start": day.isoformat(), "end": "2026-12-20T00:00:00Z"},
            },
            result={"family": "agent", "cause_event_id": prompt},
        )
    window = (day - timedelta(days=4), day + timedelta(days=10))
    visit = day + timedelta(hours=16)
    summary = lookup.changes_summary(observe_project, *window, seen_at=visit)
    assert (summary["changes"], summary["new_since_last_visit"]) == (1, new)


class Kept:
    """Stands in for the app cache: keeps each entry and how long it was
    asked to be kept."""

    def __init__(self):
        self.entries: dict = {}
        self.seconds: dict = {}

    def get(self, key):
        return self.entries.get(key)

    def set(self, key, value, seconds):
        self.entries[key], self.seconds[key] = value, seconds

    def kept_for(self, prefix):
        """How long each entry under ``prefix`` was asked to be kept."""
        return [s for key, s in self.seconds.items() if key.startswith(prefix)]

    def forget(self, prefix):
        """Every entry under ``prefix`` lapses."""
        for key in [key for key in self.entries if key.startswith(prefix)]:
            del self.entries[key], self.seconds[key]


def summary_reads(monkeypatch, unchecked=()):
    """The summary's cache and the reads it makes, over one tool change."""
    from tracer.services.why import lookup

    now = datetime(2026, 12, 22, tzinfo=UTC)
    change = {"id": "tool:a", "kind": "tool", "label": "a slower", "origin": "spans"}
    change["at"] = now - timedelta(days=2)
    reads: list[str] = []

    def collect(*_):
        reads.append("events")
        sources = lanes.source_states({"tool": "spans"})
        found = {"events": [change], "sources": sources}
        return {**found, "unchecked": list(unchecked)}

    def moved(_project, _start, _end, ids, _now):
        reads.append("moved")
        return dict.fromkeys(ids)

    kept = Kept()
    monkeypatch.setattr(events, "collect", collect)
    monkeypatch.setattr(lookup, "_moved", moved)
    monkeypatch.setattr(lookup, "cache", kept)
    return kept, reads, (now - timedelta(days=14), now)


def test_changes_summary_reads_which_changes_moved_only_when_they_are_listed(
    observe_project, monkeypatch
):
    from tracer.services.why import lookup

    _, reads, window = summary_reads(monkeypatch)
    # The pill's count comes with every change detected, from the same read,
    # and not with what each moved.
    counted = lookup.changes_summary(observe_project, *window)
    assert (len(counted["events"]), reads) == (1, ["events"])
    # Nobody explained a number, so the change detected moved none.
    assert counted["changes"] == 0
    [named] = counted["events"]
    assert (named["id"], named["label"]) == ("tool:a", "a slower")
    assert named["replaces"] == ""
    assert "moved" not in named
    # The list takes the kept events and reads what they moved, once.
    for _ in range(2):
        listed = lookup.changes_summary(observe_project, *window, include_events=True)
        assert [(e["id"], e["moved"]) for e in listed["events"]] == [("tool:a", True)]
    assert reads == ["events", "moved"]


@pytest.mark.parametrize("unchecked", [(), ("speech",)])
def test_changes_summary_keeps_an_unchecked_read_only_briefly(
    observe_project, monkeypatch, unchecked
):
    from tracer.services.why import lookup

    kept, _, window = summary_reads(monkeypatch, unchecked)
    assert len(lookup.changes_summary(observe_project, *window)["events"]) == 1
    # A part of a lane left unchecked may hold more changes: it is tried
    # again soon.
    expected = lookup.UNCHECKED_CACHE_S if unchecked else lookup.SUMMARY_CACHE_S
    assert kept.kept_for("why-changes:") == [expected]
    assert lookup.UNCHECKED_CACHE_S < lookup.SUMMARY_CACHE_S


def test_a_summary_never_whole_is_not_read_again_every_minute(
    observe_project, monkeypatch
):
    """A project whose voice spans are past the read's size cap is left
    unchecked every time: the first miss is tried again soon, a later one is
    kept as long as a whole answer, and the summary says what it left out."""
    from tracer.services.why import lookup

    kept, reads, window = summary_reads(monkeypatch, ("speech",))
    first = window[1]
    ttls = []
    for seconds in (0, 10, 61, 400):
        now = first + timedelta(seconds=seconds)
        kept.forget("why-changes:")
        found = lookup.changes_summary(observe_project, *window, now=now)
        ttls += kept.kept_for("why-changes:")
        assert found["unchecked"] == ["speech"]
        assert found["tooltip"].endswith(" · speech changes not checked")
    # Two misses at once are one miss: only a later one says it is always so.
    assert ttls == [
        lookup.UNCHECKED_CACHE_S,
        lookup.UNCHECKED_CACHE_S,
        lookup.SUMMARY_CACHE_S,
        lookup.SUMMARY_CACHE_S,
    ]
    assert reads == ["events"] * 4
    # The miss is forgotten in time, so a project that shrank is found out.
    assert kept.kept_for("why-unchecked:") == [lookup.UNCHECKED_SEEN_S]


def test_a_whole_summary_says_nothing_of_unchecked_changes(
    observe_project, monkeypatch
):
    from tracer.services.why import lookup

    _, _, window = summary_reads(monkeypatch)
    found = lookup.changes_summary(observe_project, *window)
    assert found["unchecked"] == []
    assert "not checked" not in found["tooltip"]


def test_the_moved_count_follows_the_lists_rules(observe_project):
    """The same runs the list's test groups (whyList.test.js, "counts the
    moves as the server's changes summary does"): ``moved`` counts the
    list's Moved cards. A run that named a cause counts though
    it read no move, placed at its onset; a run made just before the window
    whose days end inside it counts; a run with no time is a card of its
    own; a topic's runs under other filters of the same count share a card,
    as the page reads their scope."""
    from tracer.services.why import lookup

    now = timezone.now()
    since = (now - timedelta(days=10)).replace(
        hour=0, minute=0, second=0, microsecond=0
    )

    def at(days=0, hours=0):
        return (since + timedelta(days=days, hours=hours)).isoformat()

    moving = {"delta": -31.0}
    levels = [{"mean": 92.0}, {"mean": 61.0}]

    def saved(measure, result, window_end=None, scope=None, **metric):
        request = {"metric": {"type": "system_metric", "id": measure, **metric}}
        if window_end:
            request["window"] = {"end": window_end}
        if scope is not None:
            request["scope"] = scope
        return WhyExplanation.no_workspace_objects.create(
            project=observe_project,
            organization_id=observe_project.organization_id,
            workspace_id=observe_project.workspace_id,
            status=COMPLETED,
            request=request,
            result={"family": "agent", **result},
        )

    # Named a cause, read no move: at its onset, a day in, so it is not the
    # move found at the end of its days.
    saved(
        "error_rate",
        {"change": {"onset": {"t": at(1)}}, "cause_event_id": "prompt:a"},
        window_end=at(6),
    )
    saved(
        "error_rate",
        {"change": {"onset": {"t": at(6), **moving}, "segments": levels}},
        window_end=at(6),
    )
    # Made two hours before the window; its days end inside it.
    early = saved(
        "latency_p95",
        {"change": {"onset": {"t": at(0, 2)}}, "sources": [{"state": "cause"}]},
        window_end=at(0, 20),
    )
    WhyExplanation.no_workspace_objects.filter(pk=early.pk).update(
        created_at=since - timedelta(hours=2)
    )
    # No time at all.
    saved("cost", {"change": None, "cause_event_id": "prompt:b"})
    # One topic's number under two filters of the same count.
    for filters, hours in ((["f1", "f2"], 0), (["f3", "f4"], 2)):
        saved(
            "resolution_rate",
            {"change": {"onset": {"t": at(3, hours), **moving}, "segments": levels}},
            window_end=at(6),
            scope={"topic_filters": filters},
            topic_id="t1",
        )
    # Normal ups and downs, and a run that read no number.
    saved("span_count", {"family": "noise", "change": {"is_noise": True}})
    saved("span_count", {"family": None, "change": None}, window_end=at(6))
    assert lookup.moved_numbers(observe_project, now, since=since) == 5


def test_runs_of_one_number_are_one_move_by_day_or_by_cause():
    """As What changed shows one card a move: one number's runs a day apart,
    or naming the same cause, are one move."""
    from tracer.services.why import lookup

    dec16 = datetime(2026, 12, 16, tzinfo=UTC)
    dec13 = dec16 - timedelta(days=3)
    v24 = "prompt:v24:20261213T0000"
    next_day = [("a", dec13 + timedelta(days=1), None), ("a", dec13, None)]
    assert lookup.count_moves(next_day) == 1
    assert lookup.count_moves([("a", dec16, None), ("a", dec13, None)]) == 2
    # A run that joins one move by its day and another by its cause makes
    # them one: a "Not sure yet" at 23:59 and two runs naming Prompt v2.4.
    joined = [
        ("a", dec13 - timedelta(minutes=1), None),
        ("a", dec16, v24),
        ("a", dec13, v24),
    ]
    assert lookup.count_moves(joined) == 1
    # Another number never joins.
    assert lookup.count_moves([("a", dec16, v24), ("b", dec16, v24)]) == 2


def test_a_number_opens_its_strongest_saved_answer_not_its_newest():
    """A run that found only timing, started after one that named a cause,
    does not hide the cause: the entry points open the strongest answer,
    the newest of equals."""
    from tracer.services.why import explain, lookup

    now = timezone.now()
    window = {"start": (now - timedelta(days=7)).isoformat(), "end": now.isoformat()}
    metric = {"type": "system_metric", "id": "error_rate"}

    def saved(confidence):
        return WhyExplanation(
            id=uuid4(),
            status=COMPLETED,
            request={"metric": metric, "window": window, "scope": {}},
            result={"confidence": confidence, "verdict": {"kind": "cause"}},
        )

    timing, cause, older_cause = (
        saved(explain.TIMING_ONLY),
        saved(explain.LIKELY),
        saved(explain.LIKELY),
    )
    query = {
        "key": "x",
        "metric": metric,
        "start": now - timedelta(days=7),
        "end": now,
        "new_topic": False,
    }
    # Newest first, as the saved explanations are read.
    ref = lookup._from_saved(query, [timing, cause, older_cause], set())
    assert ref["explanation_id"] == str(cause.pk)
    ref = lookup._from_saved(query, [timing], set())
    assert ref["explanation_id"] == str(timing.pk)


def test_a_group_comparison_never_matches_a_topic_query():
    """A group comparison of a topic's number reads two groups over the same
    days: it times no move, so it never answers the topic's lookup."""
    from tracer.services.why import explain, lookup

    now = timezone.now()
    topic_id = str(uuid4())
    request = {
        "metric": {"type": "topic_measure", "id": "resolution_rate"},
        "window": {
            "start": (now - timedelta(days=7)).isoformat(),
            "end": now.isoformat(),
        },
        "scope": {"topic_id": topic_id},
    }
    result = {"family": explain.NOISE, "verdict": {"kind": explain.NOISE}}
    plain = WhyExplanation(id=uuid4(), status=COMPLETED, request=request, result=result)
    compared = WhyExplanation(
        id=uuid4(),
        status=COMPLETED,
        request={
            **request,
            "compare": {"mode": "groups"},
            "split": {"key": "attr:plan", "a": "free", "b": "pro"},
        },
        result=result,
    )
    query = {
        "key": "t",
        "metric": {"type": "topic_measure", "id": "resolution_rate"},
        "start": now - timedelta(days=7),
        "end": now,
        "new_topic": False,
    }
    assert lookup._matches(plain, query, {topic_id}) is True
    assert lookup._matches(compared, query, {topic_id}) is False


@pytest.mark.parametrize(
    "route,options",
    [
        ("replay", {"sample": 200}),
        ("actions/revert-eval", {"confirm": True}),
        ("actions/guard", {"max_sessions": 200}),
    ],
)
def test_no_side_effects_for_unavailable_replays_or_evidence(
    editor, observe_project, route, options
):
    path = f"/tracer/why/{route}/"
    assert (
        editor.post(
            path, {**options, "explanation_id": str(uuid4())}, format="json"
        ).status_code
        == 404
    )
    saved = WhyExplanation.no_workspace_objects.create(
        project=observe_project,
        organization_id=observe_project.organization_id,
        workspace_id=observe_project.workspace_id,
        status=COMPLETED,
        request={},
        result={},
    )
    refused = editor.post(
        path, {**options, "explanation_id": str(saved.pk)}, format="json"
    )
    assert refused.status_code == 409, refused.content
