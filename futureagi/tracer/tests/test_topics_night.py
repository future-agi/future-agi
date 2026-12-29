"""A project's pages while its nightly run is under way (``night``).

- A page kept before the run is served all through it as it was, unmarked, and
  nothing is built for it; one nobody had kept is built once.
- The topics the run makes are nowhere until it ends, and then on every page.
- What a person does meanwhile is seen at once.
- A run that dies holds nothing for longer than its mark.

The pages are those of the pinned world of ``test_topics_overview_2_reads``;
how the run sorts into the topics it made is tested beside ``grow``.
"""

from __future__ import annotations

import threading
import time
import types
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta

import pytest
from django.core.cache import cache
from django.db import connection, transaction

from tracer.models.project import Project
from tracer.models.topics import (
    Topic,
    TopicAssignment,
    TopicConfig,
    TopicEdit,
    TopicReviewItem,
    TopicSessionFact,
    TopicStatus,
    TopicTaxonomyVersion,
)
from tracer.services.topics import (
    add_preview,
    analytics,
    changes,
    erasure,
    explore,
    freshness,
    map_read,
    night,
    org_overview,
    release_attribution,
    scope,
    store,
    topic_detail,
)
from tracer.services.topics.explore import hurt_snapshot
from tracer.tests import test_topics_map_1_read as maps
from tracer.tests import test_topics_overview_2_reads as reads
from tracer.tests._topics import live, switch_on, topic
from tracer.tests.test_instant_eval_insights_licensing import (
    _keep_service_state as _keep_service_state,
)
from tracer.tests.test_topics_map_1_read import live_project as live_project
from tracer.tests.test_topics_map_1_read import no_map_lobes as no_map_lobes
from tracer.tests.test_topics_overview_2_reads import NOW, WINDOW, at, by_name, fact

pytestmark = pytest.mark.django_db(transaction=True)

world = reads.world


class Clock:
    """The time, moved by the test; what the cache holds ends by it too. A run
    that began goes on, saying so as its steps do, until it ``dies``."""

    def __init__(self, monkeypatch):
        self.now, self.runs, begin = time.time(), set(), night.begin

        def begun(project):
            begin(project)
            self.runs.add(night._pid(project))

        monkeypatch.setattr(night, "begin", begun)
        monkeypatch.setattr(time, "time", lambda: self.now)

    def __call__(self, seconds):
        until = self.now + seconds
        while self.now < until:
            self.now = min(until, self.now + night.RENEW_S)
            for run in self.runs:
                night._say_going_on(run)

    def asked(self, seconds, read):
        """What a page answers at the end, open all the while."""
        answer = read()
        while seconds > 0:
            self(min(seconds, 300))
            seconds, answer = seconds - 300, read()
        return answer

    def dies(self, project):
        self.runs.discard(night._pid(project))


@pytest.fixture
def clock(monkeypatch):
    return Clock(monkeypatch)


@pytest.fixture
def rebuilds(monkeypatch):
    """The background rebuilds, held to run when the test says."""
    held: list = []

    def hold(lock, rebuild):
        held.append(rebuild)
        return True

    monkeypatch.setattr(analytics, "_rebuild_later", hold)
    return held


def _list(world, **asked):
    asked = {"window": WINDOW, "compare": "prev7", "unit_ids": None, **asked}
    return analytics.overview(
        world["project"],
        "want",
        measure_id="resolution_rate",
        sort=None,
        with_why=False,
        **asked,
    )


def _page(world, of="refunds", **asked):
    asked = {"compare": "prev7", "unit_ids": None, **asked}
    return topic_detail.detail(
        world["project"],
        world[of],
        window=WINDOW,
        measure_id="resolution_rate",
        **asked,
    )


def _cards(world, compare="prev7"):
    return changes.cards(
        world["project"],
        "want",
        window=WINDOW,
        compare=compare,
        measure_id="resolution_rate",
        unit_ids=None,
        filters=[],
    )


def _everywhere(world, compare="prev7"):
    return org_overview.overview([world["project"]], window=WINDOW, compare=compare)


PAGES = {"the list": _list, "the cards": _cards, "a topic": _page}


def _new_batch(world, minutes=5) -> None:
    made = fact(world["project"], world["refunds"], at(hours=4), user="u-new")
    TopicSessionFact.no_workspace_objects.filter(pk=made.pk).update(
        read_at=NOW + timedelta(minutes=minutes)
    )


def _add_a_topic(world, name="Shipping") -> tuple[Topic, int]:
    """What a step of the run writes: a version, a topic out of sight, and
    sessions of the week that were in none; how many."""
    project = world["project"]
    versions = TopicTaxonomyVersion.objects.filter(project=project, lens="want")
    TopicTaxonomyVersion.objects.create(
        project=project, lens="want", version=versions.count() + 7
    )
    made = topic(
        project,
        name,
        status=TopicStatus.HIDDEN,
        origin_ref=dict(night.OUT_OF_SIGHT),
        first_seen_at=at(days=1),
    )
    return made, _sort_into(world, made)


def _sort_into(world, goal, sub=None) -> int:
    """What a step writes for the sessions of the week that were in none and
    fit the topic ``goal``; how many."""
    project = world["project"]
    with transaction.atomic():
        store.lock_project(project)
        rows = TopicAssignment.no_workspace_objects.filter(
            project=project,
            lens="want",
            topic=None,
            started_at__gte=WINDOW[0],
            started_at__lt=WINDOW[1],
        ).exclude(sub_topic__origin_ref__has_key=night.KEY)
        topic_id, sub_id = night.place(project, "want", goal.pk, sub and sub.pk)
        moved = rows.update(topic_id=topic_id, sub_topic_id=sub_id)
    night.note_moved(project)
    return moved


def _waiting_at(place):
    """The rows of the sessions that wait to go to the topic."""
    return TopicAssignment.no_workspace_objects.filter(topic=None, sub_topic=place)


def _units_of(place) -> list[str]:
    return list(_waiting_at(place).values_list("unit_id", flat=True))


# ─── Through the run ─────────────────────────────────────────────────────────
@pytest.mark.parametrize("which", PAGES)
def test_a_page_stays_as_it_was_until_the_run_is_over(world, rebuilds, clock, which):
    read = PAGES[which]
    before = read(world)

    night.begin(world["project"].pk)
    # Setting the mark is no change of any page.
    assert read(world) == before
    for step in range(4):
        _add_a_topic(world, f"Topic {step}")
        _new_batch(world, minutes=5 + step)
        clock(10 * 60)
        assert read(world) == before, step
    # For a read ahead it is the page as it is, too.
    with freshness.fresh():
        assert read(world) == before
    assert rebuilds == []

    assert night.end(world["project"].pk) == 4
    # Then as after a new batch: the build before, while the next is made.
    assert read(world) == {**before, "refreshing": True}
    assert len(rebuilds) == 1
    rebuilds.pop()()
    after = read(world)
    assert "refreshing" not in after and rebuilds == []
    # The pinned week has no card, before or after.
    assert (after == before) is (which == "the cards")


def test_the_topics_of_the_run_appear_together_at_its_end(world, rebuilds):
    before = _list(world)
    night.begin(world["project"])
    first, moved = _add_a_topic(world)
    assert moved

    # Pages nobody had kept, built now: with the topics the others show.
    listed = _list(world, compare="none")
    assert set(by_name(listed)) == set(by_name(before))
    assert listed["other"]["sessions"] == before["other"]["sessions"]
    assert listed["totals"]["sessions"] == before["totals"]["sessions"]
    named = store.topics_for_units(world["project"], _units_of(first), ["want"])
    assert len(named) == moved
    assert {entry["topic_id"] for (entry,) in named.values()} == {None}

    second, _ = _add_a_topic(world, "Returns")
    assert night.end(world["project"]) == 2
    for made in (first, second):
        made.refresh_from_db()
        assert (made.status, made.origin_ref) == (TopicStatus.ACTIVE, {})
    shown = by_name(_list(world, compare="prev30"))
    assert shown["Shipping"]["sessions"] == moved
    # A second end has nothing left to do, and drops no page.
    stamp = analytics.lens_stamp(world["project"], "want")
    assert night.end(world["project"]) == 0
    assert analytics.lens_stamp(world["project"], "want") == stamp


def test_a_page_nobody_had_kept_is_built_once(world, rebuilds, monkeypatch, clock):
    night.begin(world["project"])
    built = []
    body = analytics._overview_body

    def build(*args, **kwargs):
        built.append(1)
        return body(*args, **kwargs)

    monkeypatch.setattr(analytics, "_overview_body", build)
    first = _list(world)
    for _ in range(3):
        _add_a_topic(world, f"Topic {len(built)}{_}")
        _new_batch(world)
        clock(12 * 60)
        assert _list(world) == first
    assert built == [1] and rebuilds == []


def test_a_page_from_before_the_end_names_its_release_from_before_too(
    world, rebuilds, clock, monkeypatch
):
    """Which release the topic follows is read on every request, beside the
    kept page. Read anew for a page that is built again behind it, everybody
    waited for that with the page before it in hand."""
    marker = {"id": "m1", "name": "v2", "at": at(days=2), "kind": "release"}
    monkeypatch.setattr(release_attribution, "markers_in", lambda *asked: [marker])
    read = []

    def evaluate(*asked):
        read.append(asked)
        return [{**marker, "attributed": True, "rule": "rate_gap"}]

    monkeypatch.setattr(release_attribution, "_evaluate", evaluate)
    first = _page(world)
    assert first["markers"][0]["attributed"] and len(read) == 1

    night.begin(world["project"])
    _add_a_topic(world)
    for _ in range(2):
        clock(9 * 60)
        assert _page(world) == first
    night.end(world["project"])
    assert _page(world) == {**first, "refreshing": True}
    assert len(read) == 1

    rebuilds.pop()()
    assert "refreshing" not in _page(world)
    assert len(read) == 2


def test_a_run_that_changes_nothing_leaves_the_pages_alone(world, rebuilds):
    before = _list(world)
    stamps = {
        lens: analytics.lens_stamp(world["project"], lens) for lens in ("want", "short")
    }
    night.begin(world["project"])
    for lens, stamp in stamps.items():
        assert analytics.lens_stamp(world["project"], lens) == stamp
    assert night.end(world["project"]) == 0
    for lens, stamp in stamps.items():
        assert analytics.lens_stamp(world["project"], lens) == stamp
    assert _list(world) == before
    assert rebuilds == []


# ─── The sessions it puts into topics that were there ────────────────────────
def _counts(listed) -> dict:
    rows = {name: row["sessions"] for name, row in by_name(listed).items()}
    return {**rows, "Other": listed["other"]["sessions"]}


def test_every_page_of_the_run_shows_the_same_counts(world, rebuilds, clock):
    """The list was kept from before the run, and a topic page built in it: one
    said 1,000 sessions of the topic, the other 5,000, all through it."""
    project, refunds, partial = (world[of] for of in ("project", "refunds", "partial"))
    before = _list(world)
    counts = _counts(before)
    night.begin(project)
    units = TopicAssignment.no_workspace_objects.filter(topic=None, lens="want")
    waiting = [str(unit) for unit in units.values_list("unit_id", flat=True)]
    moved = _sort_into(world, refunds, partial)
    assert moved and _list(world) == before

    def fresh_counts(sessions, other):
        """On pages nobody had kept, whatever each reads them from."""
        for compare in ("none", "prev30"):
            listed = _list(world, compare=compare)
            assert _counts(listed)["Refunds"] == sessions
            assert _counts(listed)["Other"] == other
            assert set(by_name(listed)) == set(counts) - {"Other"}
            assert _page(world, compare=compare)["topic"]["sessions"] == sessions
        rows = analytics.topic_rows(
            project,
            "want",
            window=WINDOW,
            compare="prev7",
            measure_id="resolution_rate",
            unit_ids=None,
        )
        assert {row["name"]: row["sessions"] for row in rows}["Refunds"] == sessions
        found = store.assignments(project, "want", topic_ids=[str(refunds.pk)])
        week = found.filter(started_at__gte=WINDOW[0], started_at__lt=WINDOW[1])
        assert week.count() == sessions

    fresh_counts(counts["Refunds"], counts["Other"])
    named = store.topics_for_units(project, waiting, ["want"])
    assert {entry["name"] for (entry,) in named.values()} == {"Other"}

    assert night.settle(project)
    assert night.end(project) == 0
    cache.clear()
    fresh_counts(counts["Refunds"] + moved, counts["Other"] - moved)
    # In its subtopic, and nothing is left of where they waited.
    rows = TopicAssignment.no_workspace_objects.filter(unit_id__in=waiting, lens="want")
    assert rows.filter(topic=refunds, sub_topic=partial).count() == moved
    assert not Topic.no_workspace_objects.filter(origin_ref__has_key="into").exists()


def test_a_page_held_through_the_run_shows_what_it_sorted_after_it(world, rebuilds):
    before = _list(world)
    night.begin(world["project"])
    moved = _sort_into(world, world["refunds"])
    assert night.settle(world["project"])
    assert night.end(world["project"]) == 0
    after = _counts(_behind(world, rebuilds, before))
    assert after["Refunds"] == _counts(before)["Refunds"] + moved


@pytest.mark.parametrize("ahead", [False, True], ids=["a read", "a read ahead"])
def test_the_map_shows_what_the_run_sorted_after_it(
    live_project, no_map_lobes, monkeypatch, clock, ahead
):
    """Its topics are the ones there were, so nothing else says that the build
    from before is behind."""
    refunds, started = topic(live_project, "Refund status"), []
    maps.layout(live_project, "want")
    maps.group(live_project, "want", refunds, 6, prefix="r")
    maps.group(live_project, "want", None, 4, prefix="o", centre=(5.0, 5.0))

    def start(work):
        started.append(work)
        return True

    monkeypatch.setattr(map_read, "_start_rebuild", start)

    def seen():
        found = maps.model_for(live_project)
        sizes = {one["id"]: one["size"] for one in found["clusters"]}
        return sizes[str(refunds.pk)], found["meta"]["refreshing"]

    def read_ahead():
        map_read.warm_project(live_project, live_project.topic_config, maps.NOW)

    read_ahead()
    assert seen() == (6, False)
    night.begin(live_project)
    with transaction.atomic():
        store.lock_project(live_project)
        place, sub = night.place(live_project, "want", refunds.pk)
        TopicAssignment.no_workspace_objects.filter(
            project=live_project, lens="want", topic=None
        ).update(topic_id=place, sub_topic_id=sub)
    night.note_moved(live_project)
    clock(60)
    assert seen() == (6, False)
    assert night.settle(live_project)
    assert night.end(live_project) == 0
    clock(1)
    if ahead:
        read_ahead()
    else:
        assert seen() == (6, True)
        started.pop()()
    assert seen() == (10, False) and started == []


def test_who_is_hit_hardest_is_read_ahead_again_after_the_run(world, clock):
    project = world["project"]

    def now():
        return datetime.fromtimestamp(time.time(), UTC)

    hit = {"topics": "d", "computed_at": now().isoformat()}

    def stands_for_now():
        return hurt_snapshot._fresh(hit, "d", now(), night.standing(project))

    clock(1)
    night.begin(project)
    _sort_into(world, world["refunds"])
    assert stands_for_now()
    assert night.settle(project)
    night.end(project)
    assert not stands_for_now()


@pytest.mark.parametrize("minutes", [1, 15], ids=["its own copy", "its last build"])
@pytest.mark.parametrize("which", PAGES)
def test_the_pages_say_while_the_run_ends_that_the_next_is_on_its_way(
    world, rebuilds, clock, which, minutes
):
    """Its sessions are moved some at a time: a page built meanwhile has part
    of them, and one kept from before none."""
    read = PAGES[which]
    before = read(world)
    night.begin(world["project"])
    assert clock.asked(minutes * 60, lambda: read(world)) == before
    # A run that has nothing to show ends without a word.
    with night.ending(world["project"]):
        assert read(world) == before
    _sort_into(world, world["refunds"])
    with night.ending(world["project"]):
        assert read(world) == {**before, "refreshing": True}
        assert read(world, compare="none")["refreshing"]
        assert rebuilds == []
        # For as long as the step takes.
        clock(night.SIGN_S)
        night._say_going_on(world["project"], night.ENDING)
        assert read(world)["refreshing"]


def test_the_sessions_are_moved_some_at_a_time(world, monkeypatch, clock):
    """Nobody waits for the project meanwhile, a step that is tried again goes
    on, and the sweep does it for part of its pass."""
    from tfc.temporal.topics import drain

    project, pid = world["project"], str(world["project"].pk)
    monkeypatch.setattr(night, "SETTLED_AT_ONCE", 1)
    night.begin(project)
    moved = _sort_into(world, world["refunds"])
    assert moved > 1
    (place,) = night.waiting_for(project, "want", world["refunds"].pk)
    waits = _waiting_at(place)
    asked, lock = [], store.lock_project

    def locking(held):
        asked.append(waits.count())
        lock(held)

    monkeypatch.setattr(store, "lock_project", locking)
    assert not night.settle(project, 0) and waits.count() == moved
    assert night.settle(project)
    # The last time finds none.
    assert asked == [*range(moved, 0, -1), 0]
    night.end(project)

    clock(1)
    night.begin(project)
    TopicAssignment.no_workspace_objects.filter(
        topic=world["refunds"], started_at__gte=at(days=1, hours=3)
    ).update(topic=None)
    assert _sort_into(world, world["billing"])
    clock.dies(project)
    clock(night.SIGN_S)
    monkeypatch.setattr(drain, "END_NIGHTS_S", 0)
    drain._end_dead_nights([pid])
    assert night.left_behind([pid]) == [pid]
    monkeypatch.setattr(drain, "END_NIGHTS_S", 30)
    drain._end_dead_nights([pid])
    assert night.left_behind([pid]) == []
    assert not night.waiting_for(project, "want", world["billing"].pk)


def test_a_topic_of_the_run_is_in_sight_before_its_sessions_come(world, monkeypatch):
    """No session is ever in a topic nobody can see, and what a person does
    with the topic once they see it stays."""
    project = world["project"]
    monkeypatch.setattr(night, "SETTLED_AT_ONCE", 1)
    night.begin(project)
    made, moved = _add_a_topic(world)
    part = topic(
        project,
        "Late parcels",
        parent=made,
        status=TopicStatus.HIDDEN,
        origin_ref=dict(night.OUT_OF_SIGHT),
    )
    late = _waiting_at(made).order_by("unit_id").first()
    fact = late.fact
    store.assign(
        project,
        "want",
        fact,
        str(made.pk),
        sub_topic_id=str(part.pk),
        assigned_by="centroid",
        taxonomy_version=1,
    )
    rows = TopicAssignment.no_workspace_objects.filter(project=project, lens="want")
    assert not rows.filter(topic=made).exists()
    seen, lock = [], store.lock_project

    def locking(held):
        made.refresh_from_db()
        seen.append((made.status, rows.filter(topic=made).count()))
        lock(held)

    monkeypatch.setattr(store, "lock_project", locking)
    assert night.settle(project)
    assert seen[0] == (TopicStatus.HIDDEN, 0)
    assert {status for status, _ in seen[1:]} == {TopicStatus.ACTIVE}
    assert seen[-1][1] == moved
    made.refresh_from_db()
    assert set(rows.filter(topic=made).values_list("sub_topic_id", flat=True)) == {
        None,
        part.pk,
    }
    # Not over yet: what the pages are kept under has not moved.
    assert night.is_tonights(made)
    made.status = TopicStatus.HIDDEN
    made.save(update_fields=["status", "updated_at"])
    assert night.end(project) == 2
    made.refresh_from_db()
    assert (made.status, made.origin_ref) == (TopicStatus.HIDDEN, {})


def _merge(world):
    world["refunds"].status = TopicStatus.MERGED
    world["refunds"].merged_into = world["billing"]
    world["refunds"].save(update_fields=["status", "merged_into", "updated_at"])
    _edit(world, "merge")


def _split(world):
    world["refunds"].origin_ref = {"split_into": [str(world["new"].pk)]}
    world["refunds"].save(update_fields=["origin_ref", "updated_at"])
    _edit(world, "split")


@pytest.mark.parametrize(
    ("change", "home"),
    [("nothing", "refunds"), ("merge", "refunds"), ("hide", None), ("split", None)],
)
def test_the_sessions_go_where_their_topic_is_by_then(world, change, home):
    """A person may have merged, hidden or split it since. In no topic, they
    are sorted again the next night."""
    before = _counts(_list(world))
    project = world["project"]
    night.begin(project)
    _sort_into(world, world["refunds"], world["partial"])
    (place,) = night.waiting_for(project, "want", world["refunds"].pk)
    units = _units_of(place)
    {"nothing": id, "merge": _merge, "hide": _hide, "split": _split}[change](world)
    assert night.settle(project)
    night.end(project)
    rows = TopicAssignment.no_workspace_objects.filter(unit_id__in=units, lens="want")
    goal = world[home].pk if home else None
    sub = world["partial"].pk if home == "refunds" else None
    assert set(rows.values_list("topic_id", "sub_topic_id")) == {(goal, sub)}
    if change != "merge":
        return
    # Counted in the topic it went into, they come back with it.
    merged = _counts(_list(world, compare="none"))
    sessions = before["Refunds"] + len(units)
    assert merged["Billing"] == before["Billing"] + sessions
    world["refunds"].status = TopicStatus.ACTIVE
    world["refunds"].merged_into = None
    world["refunds"].save(update_fields=["status", "merged_into", "updated_at"])
    _edit(world, "undo")
    undone = _counts(_list(world, compare="none"))
    assert undone["Billing"] == before["Billing"] and undone["Refunds"] == sessions


@pytest.mark.parametrize("found", ["a topic there was", "a topic of the run"])
def test_undoing_an_added_topic_gives_the_sessions_of_the_run_back(world, found):
    """It notes where each session it took was: where the run had it go, not
    where it waited, which is gone once the run is over."""
    project = world["project"]
    night.begin(project)
    if found == "a topic there was":
        home, sub = world["refunds"], world["partial"]
        _sort_into(world, home, sub)
        (place,) = night.waiting_for(project, "want", home.pk)
    else:
        (home, _), sub = _add_a_topic(world), None
        place = home.pk
    rows = _waiting_at(place)
    first, second = rows.order_by("unit_id")[:2]
    note = store.note_took({}, store.placed_now([first, second]), NOW)[store.TOOK]
    added = topic(project, "Added", origin="user")
    rows.update(topic=added, sub_topic=None)

    # One given back while the run is under way, the other after it.
    one = {**note, "from": [{**note["from"][0], "units": [first.unit_id]}]}
    assert store.give_back(project, "want", added.pk, one, 0, NOW) == 1
    named = TopicAssignment.no_workspace_objects.exclude(topic=None)
    assert not named.filter(topic__origin_ref__has_key=night.KEY).exists()
    night.settle(project)
    night.end(project)
    assert store.give_back(project, "want", added.pk, note, 0, NOW) == 1
    for row in (first, second):
        row.refresh_from_db()
        assert (row.topic_id, row.sub_topic_id) == (home.pk, sub and sub.pk)


def _changer(client, project):
    """Makes a change as a person does; which one it was."""

    def change(**given):
        body = {"project_id": str(project.pk), "lens": "want", **given}
        found = client.post("/tracer/topics/edits/", body, format="json")
        assert found.status_code == 200, found.content
        return found.json()["result"]["edit_id"]

    return change


def test_two_sessions_of_the_run_can_be_moved_and_put_back_one_by_one(
    world, auth_client, _keep_service_state, settings, monkeypatch
):
    """Both were in Other, as far as anybody could see: the first move's undo
    was refused, as if its topic had changed since."""
    project = world["project"]
    switch_on(settings, monkeypatch)
    night.begin(project)
    _sort_into(world, world["refunds"])
    (place,) = night.waiting_for(project, "want", world["refunds"].pk)
    change = _changer(auth_client, project)

    units = sorted(_units_of(place))
    moves = [
        change(op="move_session", unit_ids=[unit], into=str(world[into].pk))
        for unit, into in zip(units, ("billing", "new"), strict=False)
    ]
    for made in moves:
        payload = TopicEdit.no_workspace_objects.get(pk=made).payload
        assert set(payload["from"].values()) == {None}
        change(op="undo", edit_id=made)


def test_a_move_into_a_topic_the_run_has_just_shown_can_be_put_back(
    world, auth_client, _keep_service_state, settings, monkeypatch
):
    """A session moved there waits for the topic until the run is over: its undo
    moved nothing, and the run's end put it in the topic after all."""
    project = world["project"]
    switch_on(settings, monkeypatch)
    night.begin(project)
    made, _ = _add_a_topic(world)
    night._show(project)
    change = _changer(auth_client, project)
    unit = _one_of_refunds(world)
    rows = TopicAssignment.no_workspace_objects.filter(unit_id=unit, lens="want")
    place = rows.values_list("topic_id", "sub_topic_id", "assigned_by", "distance")
    before = place.get()

    moved = change(op="move_session", unit_ids=[unit], into=str(made.pk))
    assert place.get() == (None, made.pk, "human", None)
    change(op="undo", edit_id=moved)
    assert place.get() == before
    assert night.settle(project)
    night.end(project)
    assert place.get() == before


# ─── What a person does ──────────────────────────────────────────────────────
def _rename(world):
    world["refunds"].name = "Refund requests"
    world["refunds"].save(update_fields=["name", "updated_at"])
    _edit(world, "rename")


def _hide(world):
    world["refunds"].status = TopicStatus.HIDDEN
    world["refunds"].save(update_fields=["status", "updated_at"])
    _edit(world, "hide")


def _move(world):
    row = TopicAssignment.no_workspace_objects.filter(
        topic=world["refunds"], started_at__gte=WINDOW[0], started_at__lt=WINDOW[1]
    ).first()
    row.topic = world["billing"]
    row.save(update_fields=["topic"])
    _edit(world, "move_session")


def _edit(world, op):
    TopicEdit.no_workspace_objects.create(
        project=world["project"], lens="want", op=op, payload={}
    )


@pytest.mark.parametrize(
    ("change", "refunds", "name"),
    [
        (_rename, 6, "Refund requests"),
        (_hide, None, "Refunds"),
        (_move, 5, "Refunds"),
    ],
)
def test_an_edit_during_the_run_is_seen_at_once(world, rebuilds, change, refunds, name):
    before = set(by_name(_list(world)))
    night.begin(world["project"])
    _add_a_topic(world)
    assert "Refunds" in by_name(_list(world))

    change(world)

    listed = _list(world)
    rows = by_name(listed)
    assert "refreshing" not in listed and rebuilds == []
    assert (rows[name]["sessions"] if name in rows else None) == refunds
    # With the topics everybody else sees: the run is not over.
    assert set(rows) - {name} == before - {"Refunds"}


# ─── A session that is removed ───────────────────────────────────────────────
def _one_of_refunds(world) -> str:
    rows = TopicAssignment.no_workspace_objects.filter(
        topic=world["refunds"], started_at=at(days=2)
    )
    return str(rows.get().unit_id)


@pytest.mark.parametrize("remove", [store.tombstone_units, store.erase_units])
@pytest.mark.parametrize("which", PAGES)
def test_a_session_removed_in_the_run_goes_as_on_any_other_day(
    world, rebuilds, clock, monkeypatch, which, remove
):
    """It was shown until the run was over, unmarked, and while the next page
    was built: for up to an hour."""
    read = PAGES[which]
    before = read(world)
    night.begin(world["project"])
    assert clock.asked(20 * 60, lambda: read(world)) == before

    assert remove(str(world["project"].pk), [_one_of_refunds(world)]) == 1
    clock(night.REMOVED_EVERY_S)
    assert read(world) == {**before, "refreshing": True}
    rebuilds.pop()()
    after = read(world)
    assert "refreshing" not in after
    # The pinned week has no card, before or after.
    assert (after == before) is (which == "the cards")
    # The page without it is the one the run holds from then on, for as long as
    # one it began with, also when nobody asks for it meanwhile. Some part of a
    # topic page may be of before the removal still: then the one after it is.
    clock(10 * 60)
    read(world)
    while rebuilds:
        rebuilds.pop()()
    clock(13 * 60)
    monkeypatch.setattr(analytics, "_build_now", None)
    assert read(world) == after and rebuilds == []


def test_a_removed_session_is_shown_for_no_longer_than_on_any_other_day(
    world, rebuilds, clock
):
    before = _list(world)
    night.begin(world["project"])
    assert clock.asked(10 * 60, lambda: _list(world)) == before
    store.tombstone_units(str(world["project"].pk), [_one_of_refunds(world)])
    # Nobody asked for the page meanwhile.
    clock(freshness.MAX_AGE_S - 1)
    assert _list(world) == {**before, "refreshing": True}
    clock(2)
    listed = _list(world)
    assert "refreshing" not in listed
    assert listed["totals"]["sessions"] == before["totals"]["sessions"] - 1


@pytest.mark.parametrize("run", [False, True], ids=["any day", "after a run"])
def test_a_map_from_before_a_removal_is_shown_for_no_longer_than_a_page(
    live_project, no_map_lobes, monkeypatch, clock, run
):
    """A map past its time is served while the next is built, for an hour: the
    first who asked got the removed session, whenever that was."""
    refunds = topic(live_project, "Refund status")
    maps.layout(live_project, "want")
    maps.group(live_project, "want", refunds, 6, prefix="r")
    # No thread is free for the next, so it is asked for again and again.
    monkeypatch.setattr(map_read, "_start_rebuild", lambda work: False)

    def seen():
        found = maps.model_for(live_project)
        sizes = {one["id"]: one["size"] for one in found["clusters"]}
        return sizes[str(refunds.pk)], found["meta"]["refreshing"]

    if run:
        night.begin(live_project)
    assert seen() == (6, False)
    clock(60)
    assert store.tombstone_units(str(live_project.pk), ["r-000"]) == 1
    if run:
        topic(
            live_project,
            "Shipping",
            status=TopicStatus.HIDDEN,
            origin_ref=dict(night.OUT_OF_SIGHT),
        )
        night.end(live_project)
    clock(freshness.MAX_AGE_S - 1)
    assert seen() == (6, True)
    clock(2)
    assert seen() == (5, False)


@pytest.mark.parametrize("fails", [False, True], ids=["it is kept", "it fails"])
def test_one_read_builds_the_map_after_a_removal_while_the_others_wait(
    live_project, no_map_lobes, monkeypatch, clock, fails
):
    """Each built the whole map, all at once. When the build they wait for
    fails, one of them builds the next and the last waits for that."""
    refunds = topic(live_project, "Refund status")
    maps.layout(live_project, "want")
    maps.group(live_project, "want", refunds, 6, prefix="r")
    maps.model_for(live_project)
    clock(60)
    assert store.tombstone_units(str(live_project.pk), ["r-000"]) == 1
    clock(freshness.MAX_AGE_S + 1)
    waits, builds, both_wait = [], [], threading.Event()
    build, wait = map_read._build, analytics._await_release

    def building(*args, **kwargs):
        builds.append(threading.get_ident())
        both_wait.wait(10)
        if fails and len(builds) == 1:
            raise RuntimeError("no such map")
        return build(*args, **kwargs)

    def waiting(lock, deadline):
        waits.append(threading.get_ident())
        if len(set(waits)) == 2:
            both_wait.set()
        wait(lock, deadline)

    monkeypatch.setattr(map_read, "_build", building)
    monkeypatch.setattr(analytics, "_await_release", waiting)

    def read(_):
        try:
            found = maps.model_for(live_project)
        except RuntimeError:
            return None
        finally:
            connection.close()
        sizes = {one["id"]: one["size"] for one in found["clusters"]}
        return sizes[str(refunds.pk)], found["meta"]["refreshing"]

    with ThreadPoolExecutor(max_workers=3) as pool:
        seen = list(pool.map(read, range(3)))
    assert seen.count((5, False)) == (2 if fails else 3)
    assert len(builds) == (2 if fails else 1)


def test_no_copy_from_before_a_removal_is_kept_on(world, clock):
    project = world["project"]
    end = WINDOW[1]
    ids = scope.UnitIds({"a", "b"})
    ids.read_at = time.time()
    scope._keep("ids", ids)
    with freshness.building() as made_of:
        assert explore.keep("answer", {"state": "ok", "extra": {}}, made_of)
        release_attribution._keep("release", [{"id": "m1"}], made_of)
    built = {"clusters": [], map_read.BUILT_TO: end.isoformat()}
    cache.set("map", {**built, map_read.BUILT_AT: time.time()}, map_read.KEPT_S)
    hit = {"topics": "d", "computed_at": datetime.now(UTC).isoformat()}
    reads: list = []

    def read():
        reads.append(1)
        return len(reads)

    def held():
        stands = night.standing(project)
        later = datetime.now(UTC) + timedelta(minutes=20)
        return [
            scope._kept("ids", stands) is not None,
            explore.kept("answer", project) is not None,
            release_attribution._kept("release", project) is not None,
            map_read._held_build(stands, "map", end) is not None,
            hurt_snapshot._fresh(hit, "d", later, stands),
            analytics.shared_read("test", project, "want", {}, read, stamp="s") == 1,
        ]

    held()
    night.begin(project)
    for minutes in (0, 4, 8, 8):
        clock(minutes * 60)
        assert held() == [True] * 6
    # A pass that finds nothing to remove lets nothing go.
    assert store.tombstone_units(str(project.pk), ["nobody"]) == 0
    assert held() == [True] * 6

    with transaction.atomic():
        store.tombstone_units(str(project.pk), [_one_of_refunds(world)])
        # Nobody can see yet that it is gone.
        assert night.standing(project).removed == ()
    assert held() == [False] * 6
    # What is read from then on is held as before.
    clock(night.REMOVED_EVERY_S)
    analytics.shared_read("test", project, "want", {"n": 2}, read, stamp="s")
    clock(20 * 60)
    kept = analytics.shared_read("test", project, "want", {"n": 2}, read, stamp="s")
    assert kept == len(reads) == 3


def test_removals_one_after_the_other_are_noted_a_minute_apart(world, clock):
    """Retention takes thousands of sessions, a batch at a time."""
    project = world["project"]
    for _ in range(30):
        night.note_removed(project)
        clock(10)
    began = time.time() - 300
    removed = night.standing(project).removed
    assert [round(one - began) for one in removed] == [0, 60, 120, 180, 240]
    stands = night.standing(project)
    assert stands.removal_after(began + 100) == pytest.approx(began + 100)
    assert stands.removal_after(began - 9) == pytest.approx(began)
    assert stands.removal_after(time.time() + 1) is None
    clock(night.REMOVED_KEPT_S)
    night.note_removed(project)
    assert len(night.standing(project).removed) == 1


# ─── All projects ────────────────────────────────────────────────────────────
@pytest.fixture
def org(world, rebuilds, clock, organization, workspace):
    """The page of the world's project, a busy one and one whose Topics is
    off. ``next()`` is the page once its copy has gone, built behind the one
    before it as on any other day."""

    def project(name):
        return Project.objects.create(
            name=name,
            organization=organization,
            workspace=workspace,
            model_type=world["project"].model_type,
            trace_type="observe",
        )

    busy, off = project("Busy"), project("Off")
    live(busy)
    returns = topic(busy, "Returns", first_seen_at=at(days=30))
    fact(busy, returns, at(days=1))
    projects = [world["project"], busy, off]

    def page():
        return org_overview.overview(projects, window=WINDOW, compare="prev7")

    def rows(found):
        by_id = {row["project_id"]: row for row in found["projects"]}
        return [by_id[str(one.pk)] for one in projects]

    def following():
        clock(org_overview.CACHE_SECONDS + 1)
        return built()

    def built():
        assert page()["refreshing"]
        rebuilds.pop()()
        found = page()
        assert "refreshing" not in found and rebuilds == []
        return found

    org = types.SimpleNamespace(busy=busy, off=off, topic=returns)
    org.page, org.rows, org.next, org.built = page, rows, following, built
    return org


def test_all_projects_holds_only_the_row_of_the_project_in_its_run(world, org):
    """The page was held for the run of any one of its projects: Topics turned
    on for another read as off, and its first sort stood still."""
    before = org.rows(org.page())
    assert before[2]["status"] == "off"
    night.begin(world["project"])
    _add_a_topic(world)
    _new_batch(world)
    TopicReviewItem.no_workspace_objects.create(
        project=world["project"], lens="want", proposed_name="Refund by phone"
    )
    read = fact(org.busy, org.topic, at(days=2))
    TopicSessionFact.no_workspace_objects.filter(pk=read.pk).update(read_at=NOW)
    org.busy.name = "Renamed"
    org.busy.save()
    config = live(org.off)
    first_sort = TopicConfig.objects.filter(pk=config.pk)
    first_sort.update(status="backfilling", backfill_progress={"done": 1, "total": 4})

    mine, busy, off = org.rows(org.next())
    assert mine == before[0]
    assert busy["sessions"] == before[1]["sessions"] + 1
    assert busy["name"] == "Renamed"
    assert (off["status"], off["sorting_pct"]) == ("backfilling", 0.25)
    first_sort.update(backfill_progress={"done": 3, "total": 4})
    mine, _, off = org.rows(org.next())
    assert mine == before[0] and off["sorting_pct"] == 0.75

    assert night.end(world["project"]) == 1
    # At once, however new the page is.
    mine, _, _ = org.rows(org.built())
    assert mine["sessions"] == before[0]["sessions"] + 1
    assert (before[0]["suggested"], mine["suggested"]) == (0, 1)


def test_a_project_erased_during_anothers_run_leaves_all_projects(world, org):
    """Its row, its counts and its topics' names stayed until that was over."""
    found = org.page()
    assert org.rows(found)[1]["sessions"] == 1
    night.begin(world["project"])
    TopicConfig.objects.filter(project=org.busy).update(enabled=False, status="off")
    assert erasure.erase_project(org.busy.pk, accept_loss=True)
    assert night.standing(org.busy).removed
    found = org.next()
    row = org.rows(found)[1]
    assert (row["status"], row["sessions"]) == ("off", None)
    assert "Returns" not in str(found)


def test_all_projects_follows_the_end_of_a_run_while_another_goes_on(world, org):
    org.page()
    night.begin(world["project"])
    night.begin(org.busy)
    org.next()
    _add_a_topic(world)
    night.end(world["project"])
    assert night.holds(org.busy)
    org.built()
    assert "refreshing" not in org.page()


def test_a_new_grouping_during_the_run_is_seen_at_once(world, rebuilds):
    _list(world)
    night.begin(world["project"])
    before = analytics.lens_stamp(world["project"], "want")
    config = TopicConfig.objects.get(project=world["project"])
    config.lenses = ["want", {"id": "tone", "name": "Tone", "question": "How?"}]
    config.save(update_fields=["lenses", "updated_at"])
    topic(world["project"], "Polite", lens="tone")
    assert analytics.lens_stamp(world["project"], "want") != before
    assert set(
        by_name(
            analytics.overview(
                world["project"],
                "tone",
                window=WINDOW,
                compare="none",
                measure_id="resolution_rate",
                unit_ids=None,
                sort=None,
                with_why=False,
            )
        )
    ) == {"Polite"}


def test_an_edit_just_after_the_run_is_not_answered_with_an_older_page(world, rebuilds):
    _list(world)
    night.begin(world["project"])
    _add_a_topic(world)
    night.end(world["project"])
    _rename(world)
    listed = _list(world)
    assert "refreshing" not in listed and rebuilds == []
    assert {"Refund requests", "Shipping"} <= set(by_name(listed))


# ─── The next runs, and one that dies ────────────────────────────────────────
def test_night_after_night_nobody_waits_for_a_page(world, rebuilds, clock):
    """The build of one night's end is the page the next one holds."""
    _list(world)
    for count in range(3):
        night.begin(world["project"])
        _add_a_topic(world, f"Topic {count}")
        clock(20 * 60)
        held = _list(world)
        assert "refreshing" not in held
        night.end(world["project"])
        assert _list(world) == {**held, "refreshing": True}
        rebuilds.pop()()
        assert f"Topic {count}" in by_name(_list(world))
        clock(60)
    assert rebuilds == []


def _behind(world, rebuilds, before) -> dict:
    """The page once nothing holds it: the one ``before``, and then the one
    built behind it, once and for nobody to wait for."""
    assert _list(world) == {**before, "refreshing": True}
    assert len(rebuilds) == 1
    rebuilds.pop()()
    after = _list(world)
    assert "refreshing" not in after and rebuilds == []
    return after


def test_a_run_that_dies_lets_the_pages_go_in_minutes(world, rebuilds, clock):
    from tfc.temporal.topics import drain

    # Not one of the run's: a person removed it.
    ref = {"removed": True}
    topic(world["project"], "Undone", status=TopicStatus.HIDDEN, origin_ref=ref)
    before = _list(world)
    pid = str(world["project"].pk)
    night.begin(pid)
    _add_a_topic(world)
    assert clock.asked(20 * 60, lambda: _list(world)) == before
    drain._end_dead_nights([pid])
    assert night.left_behind([pid]) == [] and _list(world) == before
    _new_batch(world)

    clock.dies(pid)
    clock(night.SIGN_S)
    # New sessions are seen again. What it found is not yet, on any page.
    after = _behind(world, rebuilds, before)
    assert after["totals"]["sessions"] == before["totals"]["sessions"] + 1
    assert set(by_name(after)) == set(by_name(before))

    assert night.left_behind([pid]) == [pid]
    drain._end_dead_nights([pid])
    assert night.left_behind([pid]) == [] and night.mark_of(pid) is None
    rows = by_name(_behind(world, rebuilds, after))
    assert "Shipping" in rows and "Undone" not in rows


def test_the_sweep_leaves_a_run_alone_that_goes_on_after_all(
    world, rebuilds, clock, monkeypatch
):
    """A step that had waited for its turn began while the sweep was ending the
    runs before it: the rest of that step ran with nothing held."""
    from tfc.temporal.topics import drain

    before = _list(world)
    pid = str(world["project"].pk)
    night.begin(pid)
    made, _ = _add_a_topic(world)
    clock.dies(pid)
    clock(night.SIGN_S)
    left_behind, came = night.left_behind, []

    def found(project_ids):
        dead = left_behind(project_ids)
        if not came:
            came.append(night.begin(pid))
        return dead

    monkeypatch.setattr(night, "left_behind", found)
    drain._end_dead_nights([pid])

    assert came and night.mark_of(pid) and night.holds(pid)
    made.refresh_from_db()
    assert made.status == TopicStatus.HIDDEN and _units_of(made)
    assert _list(world) == before and rebuilds == []
    assert night.end(pid) == 1


@pytest.mark.parametrize("trouble", ["fails", "is held"])
def test_a_run_that_cannot_be_ended_keeps_the_sweep_from_no_other(
    world, org, clock, monkeypatch, trouble
):
    """The runs that died after it stayed as they were, topics out of sight,
    and the reading of the page's projects waited for a project that was held."""
    from tfc.temporal.topics import drain

    first, second = world["project"], org.busy
    for project in (first, second):
        night.begin(project)
        topic(
            project,
            "Shipping",
            status=TopicStatus.HIDDEN,
            origin_ref=dict(night.OUT_OF_SIGHT),
        )
        clock.dies(project)
    clock(night.SIGN_S)
    over, taken = threading.Event(), threading.Event()

    def hold():
        with transaction.atomic():
            store.lock_project(first)
            taken.set()
            over.wait(20)
        connection.close()

    holder = threading.Thread(target=hold)
    if trouble == "is held":
        holder.start()
        assert taken.wait(10)
    else:
        lenses = night._lenses

        def failing(project):
            if night._pid(project) == str(first.pk):
                raise OSError("no")
            return lenses(project)

        monkeypatch.setattr(night, "_lenses", failing)
    pids = [str(first.pk), str(second.pk)]
    began = time.monotonic()
    try:
        drain._end_dead_nights(pids)
        assert time.monotonic() - began < 15
        assert night.left_behind(pids) == pids[:1]
    finally:
        over.set()
        if holder.ident:
            holder.join()


def test_a_long_run_lets_go_of_the_pages_once_every_so_long(world, rebuilds, clock):
    """All pages were cold at once in the middle of it, its topics came into
    sight one after the other, and each of its steps dropped the pages again."""
    project = world["project"]
    before = _list(world)
    night.begin(project)
    clock(1)
    for step in range(3):
        _add_a_topic(world, f"Topic {step}")
        _new_batch(world, minutes=10 * (step + 1))
        # Held as it is, whatever the run does and however fast sessions come.
        assert clock.asked(night.LASTS_S - 2, lambda: _list(world)) == before
        clock(2)
        assert night.holds(project) and night.left_behind([project.pk]) == []
        # Then it follows the sessions, once, and nothing of the run.
        after = _behind(world, rebuilds, before)
        sessions = before["totals"]["sessions"] + 1
        assert after["totals"]["sessions"] == sessions
        assert set(by_name(after)) == set(by_name(before))
        before = after

    assert night.end(project) == 3
    after = by_name(_behind(world, rebuilds, before))
    assert {"Topic 0", "Topic 1", "Topic 2"} <= set(after)


def test_a_long_run_lets_go_of_the_copies_with_the_pages(world, clock):
    project = world["project"]
    ids = scope.UnitIds({"a", "b"})
    ids.read_at = time.time()
    scope._keep("ids", ids)
    reads: list = []

    def read():
        reads.append(1)
        return len(reads)

    def copies():
        found = scope._kept("ids", night.standing(project))
        return found, analytics.shared_read("t", project, "want", {}, read, stamp="s")

    before = copies()
    night.begin(project)
    assert clock.asked(night.LASTS_S - 1, copies) == before == ({"a", "b"}, 1)
    clock(1)
    assert copies() == (None, 2)
    # What is read then is what every page has until it lets go again.
    newest = analytics._latest_read(project)
    _new_batch(world, minutes=30)
    assert clock.asked(night.LASTS_S - 1, copies) == (None, 2)
    assert analytics._latest_read(project) == newest
    clock(1)
    assert analytics._latest_read(project) > newest


def test_a_quiet_run_leaves_nobody_waiting_for_a_page(world, rebuilds, clock):
    """It has nothing to show, but the pages it held are older than any other
    when it ends."""
    before = _list(world)
    night.begin(world["project"])
    _new_batch(world)
    assert clock.asked(40 * 60, lambda: _list(world)) == before
    assert night.end(world["project"]) == 0
    after = _behind(world, rebuilds, before)
    assert after["totals"]["sessions"] == before["totals"]["sessions"] + 1


def test_a_step_says_that_the_run_is_under_way_for_as_long_as_it_runs(
    world, monkeypatch
):
    project = world["project"]
    monkeypatch.setattr(night, "SIGN_S", 0.6)
    monkeypatch.setattr(night, "RENEW_S", 0.1)
    with night.running(project):
        time.sleep(1)
        assert night.holds(project) and night.left_behind([project.pk]) == []
    time.sleep(0.8)
    assert not night.holds(project)
    assert night.left_behind([project.pk]) == [str(project.pk)]


def test_a_run_that_was_ended_stays_so(world, clock):
    """Whatever a step of it that was given up still says."""
    project = world["project"]
    night.begin(project)
    _add_a_topic(world)
    assert night.end(project) == 1
    clock(night.RENEW_S)
    night._say_going_on(project)
    assert night.mark_of(project) is None and not night.holds(project)
    # What it finds is seen at once then.
    before = analytics.lens_stamp(project, "want")
    night.note_moved(project)
    assert analytics.lens_stamp(project, "want") != before


def test_a_mark_nobody_takes_away_goes_by_itself(world, clock):
    """Of a run that died on a project whose Topics was turned off since,
    which the sweep passes over."""
    project = world["project"]
    night.begin(project)
    clock.dies(project)
    clock(night.MARKED_S - 1)
    assert night.mark_of(project)
    clock(1)
    assert night.mark_of(project) is None


def test_what_a_run_leaves_in_the_cache_needs_no_signature(world):
    """A worker writes it and every server reads it: signed by another key it
    would be nobody's, and the pages would go on changing."""
    from tfc.utils.redis_serializer import _is_pure_json

    project = world["project"]
    TopicTaxonomyVersion.objects.create(project=project, lens="want", version=3)
    night.begin(project)
    _add_a_topic(world)
    mark = cache.get(night._mark_key(project))
    assert mark["read"] and mark["versions"] == {"want": 3}
    stands = [night._sign_key, night._moved_key]
    assert all(_is_pure_json(cache.get(key(project))) for key in stands)
    assert _is_pure_json(mark)

    night.end(project)
    store.tombstone_units(str(project.pk), [_one_of_refunds(world)])
    left = [night._ended_key, night._over_key, night._removed_key]
    assert all(cache.get(key(project)) for key in left)
    assert all(_is_pure_json(cache.get(key(project))) for key in left)


def test_every_step_of_a_run_goes_on_with_its_mark(world, clock):
    night.begin(world["project"])
    mark = night.mark_of(world["project"])
    clock(60)
    night.begin(world["project"])
    assert night.mark_of(world["project"]) == mark


def test_a_run_that_only_marks_a_hand_over_is_shown_at_its_end(world, rebuilds):
    before = _list(world)
    refunds = world["refunds"]
    night.begin(world["project"])
    assert night.end(world["project"], [refunds.pk]) == 0
    refunds.refresh_from_db()
    assert refunds.expected_handoff
    _behind(world, rebuilds, before)
    # Marked already, it is no change.
    assert night.end(world["project"], [refunds.pk]) == 0
    assert "refreshing" not in _list(world)


# ─── The other reads that are kept ───────────────────────────────────────────
def test_all_projects_read_ahead_in_the_run_shows_the_project_as_it_was(
    world, monkeypatch
):
    project = world["project"]
    page = _everywhere(world)
    night.begin(project)
    _add_a_topic(world)
    _new_batch(world)
    asked = {"window": WINDOW, "compare": "prev7", "filters": []}
    org_overview._read_ahead([project], **asked)
    monkeypatch.setattr(org_overview, "_compute", None)
    assert _everywhere(world) == page


def test_the_units_a_filter_keeps_stay_the_same_through_the_run(world, clock):
    """Read again they would be others, and name another page."""
    project = str(world["project"].pk)
    key = scope._cache_key(project, "sessions", [{"column_id": "x"}], *WINDOW, None)
    scope._keep(key, scope.UnitIds({"a", "b"}))
    clock(200)
    assert not night.holds(project)
    night.begin(project)
    assert scope._kept(key, night.standing(project)) == {"a", "b"}
    clock(30 * 60)
    kept = scope._kept(key, night.standing(project))
    assert kept == {"a", "b"} and kept.read_at == time.time()


def test_an_answer_of_explore_is_kept_through_the_run_unless_it_is_short(world, clock):
    project = world["project"]
    out = {"state": "ok", "extra": {}}
    for key, short in (("whole", False), ("short", True)):
        with freshness.building() as made_of:
            if short:
                freshness.mark_degraded("part")
        assert explore.keep(key, out, made_of)
    night.begin(project)
    for key in ("whole", "short"):
        assert explore.kept(key, project) == out
    clock(20 * 60)
    assert explore.kept("whole", project) == out
    assert explore.kept("short", project) is None


BODIES = {
    "the list": (analytics, "_overview_body"),
    "the cards": (changes, "_cards_body"),
    "a topic": (topic_detail, "_detail_body"),
}


@pytest.mark.parametrize("which", PAGES)
def test_a_page_short_of_a_part_after_the_run_leaves_the_whole_one_before_it(
    world, rebuilds, clock, monkeypatch, which
):
    """The run had held that one for longer than a page is shown on any other
    day: it was taken for gone, and the one without the part was shown."""
    read = PAGES[which]
    before = read(world)
    night.begin(world["project"])
    assert clock.asked(40 * 60, lambda: read(world)) == before
    _add_a_topic(world)
    night.end(world["project"])
    assert read(world) == {**before, "refreshing": True}
    module, name = BODIES[which]
    body = getattr(module, name)

    def short(*args, **kwargs):
        freshness.mark_degraded("part")
        return body(*args, **kwargs)

    monkeypatch.setattr(module, name, short)
    rebuilds.pop()()
    assert read(world) == {**before, "refreshing": True}


@pytest.mark.parametrize("found", [True, False], ids=["topics", "nothing"])
def test_a_copy_the_run_kept_on_is_not_found_after_it(world, clock, found):
    """Whether the run found anything or not, a copy is kept no longer than
    any other once it is over, not for as long as it might have gone on."""
    project = world["project"]
    dated = scope.UnitIds({"a", "b"})
    dated.tiles, dated.read_at = True, time.time()
    scope._keep("dated", dated)
    # As few ids were kept before they said when they were read.
    cache.set("undated", ["c"], scope.CACHE_SECONDS)
    answer = {"state": "ok", "extra": {}}
    with freshness.building() as made_of:
        assert explore.keep("answer", answer, made_of)
    reads: list = []

    def read():
        reads.append(1)
        return len(reads)

    def copies():
        stands = night.standing(project)
        return [
            scope._kept("dated", stands),
            scope._kept("undated", stands),
            explore.kept("answer", project),
            analytics.shared_read("test", project, "want", {}, read, stamp="s"),
        ]

    before = [{"a", "b"}, {"c"}, answer, 1]
    assert copies() == before
    night.begin(project)
    if found:
        _add_a_topic(world)
    for _ in range(4):
        clock(4 * 60)
        assert copies() == before

    assert night.end(project) == int(found)
    assert copies() == [None, None, None, 2]
    # What takes their place is kept as ever.
    dated.read_at = time.time()
    scope._keep("dated", dated)
    clock(4 * 60)
    assert copies() == [{"a", "b"}, None, None, 2]


@pytest.fixture
def picked(world, monkeypatch):
    """A filter whose units the test decides: those ``matching`` now, read at
    ``windows``. ``ask`` asks for them as every page does."""
    by_model = {"filter_type": "text", "filter_op": "in", "filter_value": ["gpt-4o"]}
    filters = [{"column_id": "model", "filter_config": by_model}]
    project = str(world["project"].pk)
    reads = types.SimpleNamespace(matching={"s1"}, windows=[], filters=filters)

    def read(project_id, unit, narrowing, window, limit, key, **more):
        reads.windows.append(window)
        ids = scope.UnitIds(reads.matching)
        ids.tiles, ids.read_at = reads.tile, time.time()
        scope._keep(key, ids)
        return ids

    def ask(window):
        return scope.matching_unit_ids(project, "sessions", filters, window)

    reads.tile, reads.ask = True, ask
    monkeypatch.setattr(scope, "reads_tile", lambda *asked: reads.tile)
    monkeypatch.setattr(scope, "_read_unit_ids", read)
    return reads


HOUR = NOW.replace(minute=0, second=0)
WEEK = (HOUR - timedelta(days=7), HOUR)
BEFORE = (HOUR - timedelta(days=14), HOUR - timedelta(days=7))
BOTH = (BEFORE[0], HOUR)


@pytest.mark.parametrize("found", [True, False], ids=["topics", "nothing"])
@pytest.mark.parametrize("tile", [True, False], ids=["counted", "listed"])
def test_the_units_of_a_filter_are_read_again_after_the_run(
    world, picked, clock, tile, found
):
    """Asked for in the run, they were found again until the latest it might
    have ended, without the sessions read since. Those of two weeks, joined of
    what the run held, counted as read when they were joined."""
    picked.tile = tile
    project = world["project"]
    windows = [WEEK, BEFORE, *([BOTH] if tile else [])]
    # Few ids or many: each copy says when it was read.
    picked.ask(WEEK)
    assert scope._unpacked(cache.get(_ids_key(project, picked, WEEK))).read_at

    night.begin(project)
    for minutes in (0, 4, 9, 9):
        clock(minutes * 60)
        for window in windows[: 3 if minutes == 9 else 2]:
            assert picked.ask(window) == {"s1"}
    assert picked.windows == [WEEK, BEFORE]
    if found:
        _add_a_topic(world)
    assert night.end(project) == int(found)

    for more, minutes in (("s2", 0), ("s3", 6), ("s4", 20)):
        clock(minutes * 60)
        picked.matching = {*picked.matching, more}
        for window in reversed(windows):
            assert picked.ask(window) == picked.matching, (more, window)


def _ids_key(project, picked, window) -> str:
    asked = str(project.pk), "sessions", picked.filters
    return scope._cache_key(*asked, *window, None)


def test_what_is_built_of_a_filter_late_in_the_run_is_kept(
    world, rebuilds, picked, monkeypatch, clock
):
    """Its units may have been read long before: a build is of the moment the
    run began, whenever it is made, and none is made twice."""
    from tracer.services.topics.explore import moved

    project = world["project"]
    facts = TopicSessionFact.no_workspace_objects.filter(project=project)
    picked.matching = {str(unit) for unit in facts.values_list("unit_id", flat=True)}
    built = []

    def counted(module, name):
        made = getattr(module, name)

        def build(*args, **kwargs):
            built.append(name)
            return made(*args, **kwargs)

        monkeypatch.setattr(module, name, build)

    counted(analytics, "_overview_body")
    counted(moved, "compute")
    asked = {
        "lens": "want",
        "window": WEEK,
        "compare": "prev7",
        "measure_id": "resolution_rate",
        "topic_id": None,
        "params": {"filters": picked.filters, "unit": "sessions"},
    }

    def card():
        key = explore.result_key("moved", project, **asked)
        live = {"source": explore.SOURCE_LIVE, "keep_as": key}
        return explore.kept(key, project) or explore.run(
            "moved", project, **asked, **live, unit_ids=picked.ask(WEEK)
        )

    picked.ask(WEEK)
    night.begin(project)
    for minutes in (4, 16, 1, 9):
        clock(minutes * 60)
        ids = picked.ask(WEEK)
        if minutes == 4:
            continue
        assert _list(world, window=WEEK, unit_ids=ids, filters=picked.filters)
        assert card()["state"] in explore.KEPT_STATES
    assert sorted(built) == ["_overview_body", "compute"] and rebuilds == []


def test_a_filtered_page_is_built_once_after_the_run(
    world, rebuilds, monkeypatch, clock
):
    """Its two weeks a day are drawn from the units of its week, asked for all
    through the run. Built on those the run had kept on, a quarter of an hour
    after they were read, it was too old to be kept, and was built again for
    everybody who asked for it."""
    project = world["project"]
    hour = NOW.replace(minute=0, second=0)
    week = (hour - timedelta(days=7), hour)
    facts = TopicSessionFact.no_workspace_objects.filter(project=project)
    every = {str(unit) for unit in facts.values_list("unit_id", flat=True)}
    picked = {"filter_type": "text", "filter_op": "in", "filter_value": ["gpt-4o"]}
    filters = [{"column_id": "model", "filter_config": picked}]

    def read(project_id, unit, narrowing, window, limit, key, **more):
        ids = scope.UnitIds(every)
        ids.tiles, ids.read_at = True, time.time()
        scope._keep(key, ids)
        return ids

    monkeypatch.setattr(scope, "reads_tile", lambda *asked: True)
    monkeypatch.setattr(scope, "_read_unit_ids", read)

    def page():
        ids = scope.matching_unit_ids(str(project.pk), "sessions", filters, week)
        return _list(world, window=week, unit_ids=ids, filters=filters)

    before = page()
    night.begin(project)
    for minutes in (0, 5, 6, 6):
        clock(minutes * 60)
        assert page() == before
    _add_a_topic(world)
    night.end(project)
    assert page() == {**before, "refreshing": True}

    built = []
    body = analytics._overview_body

    def build(*args, **kwargs):
        built.append(1)
        return body(*args, **kwargs)

    monkeypatch.setattr(analytics, "_overview_body", build)
    rebuilds.pop()()
    after = page()
    assert "Shipping" in by_name(after) and "refreshing" not in after
    for _ in range(3):
        clock(30)
        assert page() == after
    assert built == [1] and rebuilds == []


def test_the_map_is_told_of_the_runs_topics_and_suggestions_at_its_end(world):
    project = world["project"]
    before = map_read._edits(project, "want")
    night.begin(project)
    _add_a_topic(world)
    TopicReviewItem.no_workspace_objects.create(
        project=project, lens="want", proposed_name="Refund by phone"
    )
    assert map_read._edits(project, "want") == before
    assert list(map_read._open_items(project, "want")) == []
    _edit(world, "rename")
    edited = map_read._edits(project, "want")
    assert edited != before

    night.end(project)
    after = map_read._edits(project, "want")
    assert after not in (before, edited)
    assert night.shown_map(project, "want", after) == edited
    assert len(map_read._open_items(project, "want")) == 1
    _edit(world, "rename")
    now = map_read._edits(project, "want")
    assert night.shown_map(project, "want", now) is None


def test_a_preview_names_no_topic_of_the_run(world):
    made, moved = _add_a_topic(world)
    units = _units_of(made)
    assert len(units) == moved
    assert add_preview._current_topics(world["project"], "want", units) == {}
    # Its sessions stay where they are when a person has others sorted again.
    assert not add_preview.excluded(made)
