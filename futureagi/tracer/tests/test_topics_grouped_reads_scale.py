"""The Topics grouped reads at volume: the same numbers, read cheaper.

- ``pg_memory.roomy`` gives a grouped read its own ``work_mem`` for one
  transaction and puts the caller's back.
- ``analytics.serve_last``: once a page was read, a new batch of reads
  serves its last build, never one older than STALE_MAX_S, while one read
  in the background builds the next; a topic change still reads again at
  once, and a page with a part that could not be read is never kept as the
  last build. Reads that find no last build wait for one build together,
  though the newest read moves while it runs, and for a builder that was
  killed only until its lock is no longer renewed. A last build says that a
  newer one is on its way, stays on show while the newer one comes back short
  of a part, and is not followed by another try without a pause.
- A read ahead, and the card on All projects, are never answered with a last
  build, and nothing is kept past STALE_MAX_S after the oldest read in it
  (``freshness``), nor more than briefly when it is short of a part another
  read may find.
- Sessions a job moved between topics are on every page at once.
- However many pages are read at once, and whichever way, their reader
  connections stay within the process's limit and all of them end.
- Which groups on a topic page reads its units once for the suggestions and
  the cards, and a scope over the split's limit reads exactly its newest
  units.

The hour counts those reads sum are tested in ``test_topics_hour_counts``.
"""

from __future__ import annotations

import functools
import os
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext, suppress
from datetime import timedelta
from types import SimpleNamespace

import pytest
from django.core.cache import cache
from django.db import connection, connections, transaction
from django.db.backends.signals import connection_created
from django.test import override_settings

from tracer.models.topics import (
    Topic,
    TopicAssignment,
    TopicConfig,
    TopicSessionFact,
    TopicStatus,
)
from tracer.services.topics import (
    analytics,
    changes,
    detail_warm,
    explore,
    freshness,
    hour_counts,
    measures,
    org_overview,
    pg_memory,
    scope,
    split,
    store,
    topic_detail,
)
from tracer.services.topics.explore import ahead, hurt
from tracer.tests import test_topics_overview_2_reads as reads
from tracer.tests.test_topics_overview_2_reads import (
    EVAL_ID,
    NOW,
    WINDOW,
    at,
    by_name,
    fact,
)
from tracer.views.topics._common import read_beside

pytestmark = pytest.mark.django_db

# The Topics list's pinned world (every case the reads fold), as a fixture
# of this module too.
world = reads.world


@pytest.fixture(autouse=True)
def rebuilt_for_every_batch(monkeypatch):
    """However new a page's last build is, a batch read since has it built
    again: the test that says how often sets that back."""
    monkeypatch.setattr(analytics, "REBUILD_EVERY_S", 0)


# ── roomy ───────────────────────────────────────────────────────────────────
def _work_mem() -> str:
    with connection.cursor() as cursor:
        cursor.execute("SHOW work_mem")
        return cursor.fetchone()[0]


def test_a_grouped_read_gets_its_own_work_mem_and_gives_it_back(settings):
    settings.TOPICS_READ_WORK_MEM = "96MB"
    before = _work_mem()
    with pg_memory.roomy():
        assert _work_mem() == "96MB"
    assert _work_mem() == before


@pytest.mark.django_db(transaction=True)
def test_outside_a_transaction_the_setting_ends_with_the_read(settings):
    settings.TOPICS_READ_WORK_MEM = "80MB"
    before = _work_mem()
    assert not connection.in_atomic_block
    with pg_memory.roomy():
        assert connection.in_atomic_block
        assert _work_mem() == "80MB"
    assert not connection.in_atomic_block
    assert _work_mem() == before


@pytest.mark.parametrize("value", ["", "0", "lots", "256 MB", "-1MB"])
def test_no_setting_or_a_bad_one_changes_nothing(settings, value):
    settings.TOPICS_READ_WORK_MEM = value
    before = _work_mem()
    with pg_memory.roomy():
        assert _work_mem() == before
    assert pg_memory.read_work_mem() == ""


def test_a_failed_read_inside_a_transaction_still_raises_its_own_error(settings):
    from django.db import DataError

    settings.TOPICS_READ_WORK_MEM = "64MB"
    before = _work_mem()
    with pytest.raises(DataError):
        with transaction.atomic():
            with pg_memory.roomy(), connection.cursor() as cursor:
                cursor.execute("SELECT 1 / 0")
    # The savepoint rolled back, the setting with it.
    assert _work_mem() == before


def test_the_list_reads_the_same_with_its_own_work_mem(world, settings):
    plain = _list(world)
    cache.clear()
    settings.TOPICS_READ_WORK_MEM = "64MB"
    assert _list(world) == plain


# ── serve_last: the pages ───────────────────────────────────────────────────
def _list(world, **kwargs):
    kwargs.setdefault("window", WINDOW)
    kwargs.setdefault("compare", "prev7")
    kwargs.setdefault("unit_ids", None)
    kwargs.setdefault("sort", None)
    kwargs.setdefault("with_why", False)
    kwargs.setdefault("measure_id", "resolution_rate")
    return analytics.overview(world["project"], "want", **kwargs)


def _new_batch(world, minutes: int = 5) -> None:
    """One more Refunds unit in the window, read after every other: the
    newest read moves, so every copy keyed on it is missed."""
    made = fact(world["project"], world["refunds"], at(hours=4), user="u-new")
    TopicSessionFact.no_workspace_objects.filter(pk=made.pk).update(
        read_at=NOW + timedelta(minutes=minutes)
    )


@pytest.fixture
def later(monkeypatch):
    """The background rebuilds, held to run when the test says."""
    held: list = []

    def hold(lock, rebuild):
        held.append(rebuild)
        return True

    monkeypatch.setattr(analytics, "_rebuild_later", hold)
    return held


@pytest.mark.django_db(transaction=True)
def test_a_new_batch_serves_the_last_build_while_the_next_is_read(world, later):
    first = _list(world)
    assert by_name(first)["Refunds"]["sessions"] == 6
    assert "refreshing" not in first
    _new_batch(world)

    # Told that a newer list is on its way, so it is asked for again.
    assert _list(world) == {**first, "refreshing": True}
    assert len(later) == 1

    later.pop()()
    rebuilt = _list(world)
    assert by_name(rebuilt)["Refunds"]["sessions"] == 7
    assert "refreshing" not in rebuilt
    assert later == []


@pytest.mark.django_db(transaction=True)
def test_a_page_whose_sessions_are_always_being_read_is_built_once_a_minute(
    world, later, monkeypatch
):
    """A page shown behind is asked for again every 5 s. With a batch read
    between each two, every one of those reads built it again."""
    monkeypatch.setattr(analytics, "REBUILD_EVERY_S", 60)
    now = time.time()
    monkeypatch.setattr(time, "time", lambda: now)
    first = _list(world)
    _new_batch(world)
    now += 61
    assert _list(world) == {**first, "refreshing": True}
    later.pop()()
    batches = 1
    for _ in range(11):
        now += 5
        batches += 1
        _new_batch(world, minutes=5 + batches)
        page = _list(world)
        # The page as it is: no newer one is on its way.
        assert by_name(page)["Refunds"]["sessions"] == 7
        assert "refreshing" not in page
    assert later == []
    now += 5
    assert _list(world)["refreshing"] is True
    assert len(later) == 1
    # A read ahead does not wait for the minute to be over.
    later.pop()()
    _new_batch(world, minutes=20)
    with freshness.fresh():
        page = _list(world)
    assert by_name(page)["Refunds"]["sessions"] == 6 + batches + 1
    assert later == []


@pytest.mark.django_db(transaction=True)
def test_a_build_past_its_age_is_not_served(world, later, monkeypatch):
    _list(world)
    _new_batch(world)
    real = time.time
    monkeypatch.setattr(
        analytics.time, "time", lambda: real() + analytics.STALE_MAX_S + 1
    )
    assert by_name(_list(world))["Refunds"]["sessions"] == 7
    assert later == []


@pytest.mark.django_db(transaction=True)
def test_a_topic_change_reads_again_at_once(world, later):
    _list(world)
    Topic.objects.filter(pk=world["refunds"].pk).update(name="Refund requests")
    _new_batch(world)

    rows = by_name(_list(world))
    assert rows["Refund requests"]["sessions"] == 7
    assert later == []


def test_a_hidden_topics_page_read_first_leaves_the_list_its_counts(world):
    """Hidden from its own page, which stays open and is read again at once,
    before the list is: no topic asked for there is open, and what that read
    kept was found as every topic's."""
    refunds = world["refunds"]
    before = by_name(_list(world))
    refunds.status = TopicStatus.HIDDEN
    refunds.save(update_fields=["status"])
    page = _page(world)["topic"]
    assert (page["hidden"], page["sessions"]) == (True, 6)

    listed = _list(world)
    rows = by_name(listed)
    assert set(rows) == {"Billing", "New thing"}
    for name, row in rows.items():
        for part in ("sessions", "users", "measure", "outcomes"):
            assert row[part] == before[name][part]
    assert (rows["Billing"]["sessions"], rows["Billing"]["users"]) == (5, 3)
    # Its sessions are Other's now, with the hidden and unsorted ones.
    assert listed["other"]["sessions"] == 6 + 4


def test_inside_a_transaction_a_page_is_built_at_once(world, later):
    _list(world)
    _new_batch(world)
    assert by_name(_list(world))["Refunds"]["sessions"] == 7
    assert later == []


@pytest.mark.django_db(transaction=True)
def test_the_background_rebuild_reads_in_a_thread_of_its_own(world):
    _list(world)
    _new_batch(world)
    assert by_name(_list(world))["Refunds"]["sessions"] == 6
    for thread in threading.enumerate():
        if thread.name == "topics-rebuild":
            thread.join(60)
    assert by_name(_list(world))["Refunds"]["sessions"] == 7


@pytest.mark.django_db(transaction=True)
def test_with_no_reader_threads_the_page_is_built_at_once(world, monkeypatch):
    monkeypatch.setattr(analytics, "reader_limit", lambda: 0)
    # Sized once a process: not from this test's limit, for the ones after it.
    monkeypatch.setattr(analytics, "_readers", lambda: analytics._Slots(0))
    _list(world)
    _new_batch(world)
    assert by_name(_list(world))["Refunds"]["sessions"] == 7


@pytest.mark.django_db(transaction=True)
def test_with_no_reader_threads_a_read_beside_the_build_is_told_of_it(
    world, monkeypatch
):
    """Two people open the list after a batch: the first read builds it, the
    second gets the build before it at once, and is told to ask again."""
    monkeypatch.setattr(analytics, "reader_limit", lambda: 0)
    monkeypatch.setattr(analytics, "_readers", lambda: analytics._Slots(0))
    before = _list(world)
    _new_batch(world)
    building, go, built = threading.Event(), threading.Event(), []
    body = analytics._overview_body

    def slow(*args, **kwargs):
        building.set()
        assert go.wait(60)
        return body(*args, **kwargs)

    monkeypatch.setattr(analytics, "_overview_body", slow)

    def first():
        try:
            built.append(_list(world))
        finally:
            connections.close_all()

    thread = threading.Thread(target=first)
    thread.start()
    try:
        assert building.wait(60)
        assert _list(world) == {**before, "refreshing": True}
        assert built == []
    finally:
        go.set()
        thread.join(60)
    (page,) = built
    assert by_name(page)["Refunds"]["sessions"] == 7 and "refreshing" not in page
    assert _list(world) == page


@pytest.mark.django_db(transaction=True)
def test_with_every_reader_busy_the_last_build_is_served(world, monkeypatch):
    """The readers are taken now, not switched off: nobody waits for a page
    that has a good last build."""
    _list(world)
    _new_batch(world)
    with monkeypatch.context() as busy:
        busy.setattr(analytics, "_readers", lambda: analytics._Slots(0))
        assert by_name(_list(world))["Refunds"]["sessions"] == 6
    # The page's next read, with a reader free, starts the rebuild.
    started: list = []
    monkeypatch.setattr(
        analytics, "_rebuild_later", lambda lock, build: started.append(lock) or True
    )
    _list(world)
    assert len(started) == 1 and cache.get(started[0]) is None


@pytest.mark.django_db(transaction=True)
def test_the_change_cards_serve_their_last_build(world, later):
    def read():
        return changes.cards(
            world["project"],
            "want",
            window=WINDOW,
            compare="prev7",
            measure_id="resolution_rate",
            unit_ids=None,
            filters=[],
        )

    first = read()
    _new_batch(world)
    assert read() == {**first, "refreshing": True}
    assert len(later) == 1
    later.pop()()
    assert later == []
    assert "refreshing" not in read()


def _page(world, **kwargs):
    args = {
        "window": WINDOW,
        "compare": "prev7",
        "measure_id": "resolution_rate",
        "unit_ids": None,
        **kwargs,
    }
    return topic_detail.detail(world["project"], world["refunds"], **args)


@pytest.mark.django_db(transaction=True)
def test_a_topic_page_serves_its_last_build(world, later):
    assert _page(world)["topic"]["sessions"] == 6
    _new_batch(world)
    served = _page(world)
    assert (served["topic"]["sessions"], served["refreshing"]) == (6, True)
    assert len(later) == 1
    later.pop()()
    rebuilt = _page(world)
    assert rebuilt["topic"]["sessions"] == 7 and "refreshing" not in rebuilt


@pytest.mark.django_db(transaction=True)
def test_a_page_missing_a_part_is_never_the_last_build(world, monkeypatch, later):
    def cross_lens(ctx):
        raise RuntimeError("down")

    monkeypatch.setattr(topic_detail, "_cross_lens", cross_lens)
    _page(world)
    ctx = topic_detail._Context(
        world["project"],
        world["refunds"],
        window=WINDOW,
        compare="prev7",
        measure_id="resolution_rate",
        unit_ids=None,
    )
    assert cache.get(topic_detail._detail_last_key(ctx)) is None


@pytest.mark.django_db(transaction=True)
def test_a_topic_page_with_a_part_down_is_built_once_a_minute(
    world, later, monkeypatch
):
    """Its release marks time out. Asked for again every 5 s, the page was
    built again each time, on up to sixteen connections, while the database was
    already short of time."""
    monkeypatch.setattr(analytics, "REBUILD_EVERY_S", 60)
    now = time.time()
    monkeypatch.setattr(time, "time", lambda: now)
    built, down = [], ["marks"]
    body = topic_detail._detail_body
    monkeypatch.setattr(
        topic_detail, "_detail_body", lambda ctx: built.append(1) or body(ctx)
    )
    assert _page(world)["topic"]["sessions"] == 6
    marks = _failing("marks", topic_detail._markers, down)
    monkeypatch.setattr(topic_detail, "_markers", marks)
    _new_batch(world)

    def poll(times: int) -> None:
        nonlocal now
        for _ in range(times):
            now += 5
            page = _page(world)
            assert (page["topic"]["sessions"], page["refreshing"]) == (6, True)
            while later:
                later.pop()()

    now += 60
    poll(12)
    assert len(built) == 2
    poll(1)
    assert len(built) == 3
    # Read again: the next try, a minute on, is the page.
    down.clear()
    now += 55
    poll(1)
    page = _page(world)
    assert page["topic"]["sessions"] == 7 and "refreshing" not in page
    assert len(built) == 4 and later == []


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("name", ["list", "cards", "topic page", "all projects"])
def test_a_rebuild_short_of_a_part_leaves_the_whole_page_on_show(
    world, later, monkeypatch, name
):
    """The rebuild behind the page on screen misses a part another read may
    find. Kept as the page's own copy, it was the next answer: "Nothing new"
    in the place of the drop shown a moment before, with nothing to say that
    it would be asked for again."""
    project = world["project"]
    key = org_overview._cache_key([project], WINDOW, "prev7", [])
    module, body, read = {
        "list": (analytics, "_overview_body", lambda: _list(world)),
        "cards": (changes, "_cards_body", lambda: _cards(world, window=WINDOW)),
        "topic page": (topic_detail, "_detail_body", lambda: _page(world)),
        "all projects": (
            org_overview,
            "_compute",
            lambda: org_overview.overview([project], window=WINDOW, compare="prev7"),
        ),
    }[name]
    real, short = getattr(module, body), []

    def build(*args, **kwargs):
        if short:
            freshness.mark_degraded("part")
        return real(*args, **kwargs)

    monkeypatch.setattr(module, body, build)
    whole = read()
    _new_batch(world)
    # All projects' copy is not named for the newest read: it lapses.
    cache.delete(key)
    behind = {**whole, "refreshing": True}
    assert read() == behind
    short.append(1)
    later.pop()()
    assert read() == behind
    short.clear()
    later.pop()()
    assert "refreshing" not in read()
    assert later == []


@pytest.mark.django_db(transaction=True)
def test_all_projects_serves_its_last_build_once_its_copy_expires(world, later):
    project = world["project"]

    def read():
        return org_overview.overview([project], window=WINDOW, compare="prev7")

    first = read()
    cache.delete(org_overview._cache_key([project], WINDOW, "prev7", []))
    served = {**first, "refreshing": True}
    assert read() == served
    assert len(later) == 1
    # A project's first sort, or a new grouping's, writes its progress to the
    # settings batch by batch: the page of all of them is not lost each time.
    config = TopicConfig.objects.get(project=project)
    config.backfill_progress = {"done": 50, "total": 900}
    config.save(update_fields=["backfill_progress", "updated_at"])
    assert read() == served
    assert len(later) == 2
    later.pop()()
    assert read() == first


@pytest.mark.django_db(transaction=True)
def test_all_projects_short_of_one_is_read_again_soon(world, later, monkeypatch):
    """A project whose topics failed to read leaves its row without them; the
    page is not shown so for as long as a whole one, unless they still fail
    once it is read again."""
    project = world["project"]
    key = org_overview._cache_key([project], WINDOW, "prev7", [])
    last = analytics.last_key("org", "all", {"key": key})
    missed = f"{freshness.MISSED_PREFIX}:project:{project.id}"
    lives: list = []
    keep = org_overview._cache_set

    def seen(key, value, timeout=org_overview.CACHE_SECONDS):
        lives.append(timeout)
        keep(key, value, timeout)

    def read():
        return org_overview.overview([project], window=WINDOW, compare="prev7")

    monkeypatch.setattr(org_overview, "_cache_set", seen)
    with monkeypatch.context() as down:

        def unread(*args, **kwargs):
            raise RuntimeError("down")

        down.setattr(analytics, "topic_rows", unread)
        assert read()["projects"][0]["new_topics"] == 0
        assert lives == [freshness.DEGRADED_CACHE_S]
        assert cache.get(last) is None

        # Its copy gone, they fail again: that is how the page is now.
        cache.delete(key)
        cache.set(missed, cache.get(missed) - freshness.DEGRADED_CACHE_S - 1, 60)
        assert read()["projects"][0]["new_topics"] == 0
        assert lives[1:] == [org_overview.CACHE_SECONDS]
        assert cache.get(last) is not None

    cache.delete_many([key, last, missed])
    assert read()["projects"][0]["new_topics"] == 1
    assert lives[2:] == [org_overview.CACHE_SECONDS]
    assert cache.get(last) is not None and later == []


def _failing(name: str, real, down: list):
    """``real``, which fails while ``name`` is in ``down``."""

    @functools.wraps(real)
    def call(*args, **kwargs):
        if name in down:
            raise RuntimeError("down")
        return real(*args, **kwargs)

    return call


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("filtered", [False, True], ids=["every session", "filtered"])
@pytest.mark.parametrize("part", ["card", "lines"])
def test_a_part_read_since_it_was_missed_is_missed_anew(
    world, later, monkeypatch, part, filtered
):
    """A project's card, or a mover's line, fails once, is read for some
    minutes, and fails once more: that page is not kept as a whole one, nor in
    the place of the last whole one. A part still missed after it is."""
    monkeypatch.setattr(org_overview, "MOVER_MIN_UNITS", 1)
    project, down = world["project"], []
    filters: list = []
    if filtered:
        filters = [{"column_id": "model", "filter_config": {"filter_value": "m"}}]
        units = set(store.facts(project).values_list("unit_id", flat=True))
        monkeypatch.setattr(scope, "matching_unit_ids", lambda *args, **kw: set(units))
    key = org_overview._cache_key([project], WINDOW, "prev7", filters)
    last = analytics.last_key("org", "all", {"key": key})
    monkeypatch.setattr(changes, "cards", _failing("card", changes.cards, down))
    lines, daily = org_overview._sparklines, analytics.daily

    def sparklines(movers, **kwargs):
        # The page's last read of the days, once every other is done.
        assert movers
        with monkeypatch.context() as patched:
            patched.setattr(analytics, "daily", _failing("lines", daily, down))
            lines(movers, **kwargs)

    monkeypatch.setattr(org_overview, "_sparklines", sparklines)
    now = time.time()
    monkeypatch.setattr(time, "time", lambda: now)

    def read(*missing) -> tuple[bool, dict]:
        """The page read ahead without those parts: whether it is short of
        them, so not kept while there is a whole one, and its last build."""
        down[:] = missing
        with monkeypatch.context() as patched:
            lives: list = []
            patched.setattr(
                org_overview, "_cache_set", lambda key, value, life: lives.append(life)
            )
            org_overview._read_ahead(
                [project], window=WINDOW, compare="prev7", filters=filters
            )
        assert all(life > freshness.DEGRADED_CACHE_S for life in lives)
        assert len(lives) <= 1
        return not lives, cache.get(last)["value"]

    short, good = read()
    assert not short
    assert read(part) == (True, good)
    # Whole again a minute later; the part is missed again eight minutes on.
    now += 60
    assert read() == (False, good)
    now += 480
    assert read(part) == (True, good)
    # Still missed once that page has gone: that is how the page is now.
    now += freshness.DEGRADED_CACHE_S + 1
    short, page = read(part)
    assert not short and page != good


@pytest.mark.django_db(transaction=True)
def test_a_part_that_always_fails_beside_one_that_does_not_settles(
    world, later, monkeypatch
):
    """Where it falls short never reads, What users want always does: its
    being read is no sign that the other one's miss was a passing one."""
    project = world["project"]
    real = analytics.topic_rows

    @functools.wraps(real)
    def rows(project, lens, **kwargs):
        if lens == "short":
            raise RuntimeError("down")
        return real(project, lens, **kwargs)

    monkeypatch.setattr(analytics, "topic_rows", rows)
    now = time.time()
    monkeypatch.setattr(time, "time", lambda: now)
    short: list = []
    for _ in range(3):
        with freshness.building() as page:
            org_overview._compute([project], window=WINDOW, compare="prev7", filters=[])
        short.append(bool(page.degraded))
        now += freshness.DEGRADED_CACHE_S + 1
    assert short == [True, False, False]


@pytest.mark.django_db(transaction=True)
def test_a_list_whose_releases_were_not_read_is_read_again_soon(
    world, later, monkeypatch
):
    """Its rows name no release only until the next read can say: it is no
    whole answer, nor the list's last build, unless they still fail then."""
    from tracer.services.topics import release_attribution

    release = {"id": "m1", "name": "Prompt v2.4", "at": at(days=3)}
    refunds = str(world["refunds"].id)
    down = [True]

    def attribute_many(project, lens, ids, **kwargs):
        if down[0]:
            raise RuntimeError("canceling statement due to statement timeout")
        return {refunds: [{**release, "attributed": True, "rule": "rate_gap"}]}

    monkeypatch.setattr(release_attribution, "attribute_many", attribute_many)
    lives: list = []
    lasts: list = []
    life, call = freshness.life, analytics._cache_call

    def cache_call(method, *args):
        if method == "set" and args[0].startswith(analytics.STALE_PREFIX):
            lasts.append(not args[0].endswith(":handed"))
        return call(method, *args)

    monkeypatch.setattr(
        freshness, "life", lambda *a: lives.append(life(*a)) or lives[-1]
    )
    monkeypatch.setattr(analytics, "_cache_call", cache_call)

    def named() -> str | None:
        row = by_name(_list(world, daily_measure=True))["Refunds"]
        return (row["release"] or {}).get("name")

    assert named() is None
    assert (lives, lasts) == ([freshness.DEGRADED_CACHE_S], [False])
    # The next batch's list reads them, and is a whole one.
    what = f"releases:{world['project'].id}:want:resolution_rate"
    missed = f"{freshness.MISSED_PREFIX}:{what}"
    cache.set(missed, cache.get(missed) - freshness.DEGRADED_CACHE_S - 1, 60)
    down[0] = False
    _new_batch(world)
    assert named() == "Prompt v2.4"
    assert lives[1] > freshness.DEGRADED_CACHE_S and lasts[1:] == [True]
    # Missed once more after it: the list before is not lost to it.
    down[0] = True
    _new_batch(world, minutes=6)
    assert named() == "Prompt v2.4"
    later.pop()()
    assert (lives[2:], lasts[2:]) == ([], [False])
    assert named() == "Prompt v2.4"


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("counted", [False, True], ids=["units", "hour counts"])
def test_sessions_a_job_moved_are_on_every_page_at_once(
    world, later, monkeypatch, counted
):
    """A merge or a re-sort moves sessions without touching a topic, an edit
    or a read, and says so (``analytics.note_moved``): no page then answers
    with its copy or its last build, nor from the counts before the move."""
    project, refunds, billing = world["project"], world["refunds"], world["billing"]
    built: list = []

    def noted(name, real):
        return lambda *args, **kwargs: built.append(name) or real(*args, **kwargs)

    for module, name in (
        (analytics, "_overview_body"),
        (changes, "_cards_body"),
        (topic_detail, "_detail_body"),
        (org_overview, "_compute"),
    ):
        monkeypatch.setattr(module, name, noted(name, getattr(module, name)))

    def read():
        """Refunds' and Billing's sessions on the list, Refunds' on its page;
        the cards (All projects' too) and All projects are read as well."""
        rows = by_name(_list(world))
        _cards(world, window=WINDOW)
        org_overview.overview([project], window=WINDOW, compare="prev7")
        page = _page(world)["topic"]["sessions"]
        return rows["Refunds"]["sessions"], rows["Billing"]["sessions"], page

    if counted:
        assert hour_counts.roll_up(project.id)["left"] is None
    assert read() == (6, 5, 6)
    assert len(set(built)) == len(built) == 4
    assert read() == (6, 5, 6)
    assert len(built) == 4

    moved = store.assignments(
        project, "want", window=WINDOW, topic_ids=[str(refunds.id)]
    ).order_by("-started_at")[:2]
    TopicAssignment.no_workspace_objects.filter(
        pk__in=[assignment.pk for assignment in moved]
    ).update(topic=billing)
    # Written, not said: the copies stand.
    assert read() == (6, 5, 6)
    assert len(built) == 4
    analytics.note_moved(project)
    assert read() == (4, 7, 4)
    assert len(built) == 8 and later == []


@pytest.mark.django_db(transaction=True)
def test_a_filtered_topic_page_is_rebuilt_as_it_was_built(world, later, monkeypatch):
    """The rebuild reads the page with a context of its own, which picks the
    topic's units out of the filters' first, as the page's did."""
    monkeypatch.setattr(topic_detail, "OWN_IDS_MIN", 0)
    contexts: list = []
    body = topic_detail._detail_body
    monkeypatch.setattr(
        topic_detail, "_detail_body", lambda ctx: contexts.append(ctx) or body(ctx)
    )
    units = store.facts(world["project"], unit="sessions")
    unit_ids = scope.UnitIds(units.values_list("unit_id", flat=True))
    assert _page(world, unit_ids=unit_ids)["topic"]["sessions"] == 6
    _new_batch(world)
    assert _page(world, unit_ids=unit_ids)["topic"]["sessions"] == 6

    def rebuild():
        try:
            later.pop()()
        finally:
            connections.close_all()

    thread = threading.Thread(target=rebuild)
    thread.start()
    thread.join(60)
    first, second = contexts
    assert first is not second
    assert first.picks_own and second.picks_own
    assert first.own_ids == second.own_ids < unit_ids


# ── The reads ahead leave the page as it is now ─────────────────────────────
(HOUR_WINDOW,) = org_overview.hour_windows(NOW)


def _cards(world, window=HOUR_WINDOW):
    return changes.cards(
        world["project"],
        "want",
        window=window,
        compare="prev7",
        measure_id="resolution_rate",
        unit_ids=None,
        filters=[],
    )


@pytest.mark.django_db(transaction=True)
def test_a_topic_page_read_ahead_after_a_new_batch_is_the_new_page(world, later):
    project = world["project"]
    detail_warm.note_read(
        project,
        world["refunds"],
        window=HOUR_WINDOW,
        compare="prev7",
        measure_id="resolution_rate",
        unit_ids=None,
    )
    before = _page(world, window=HOUR_WINDOW)["topic"]["sessions"]
    _new_batch(world)
    # A person's read meanwhile is answered with the build before.
    assert _page(world, window=HOUR_WINDOW)["topic"]["sessions"] == before
    assert len(later) == 1

    assert detail_warm.warm(project, NOW) > 0

    assert _page(world, window=HOUR_WINDOW)["topic"]["sessions"] == before + 1
    # Its own copy: neither read had to ask for another build.
    assert len(later) == 1


@pytest.mark.django_db(transaction=True)
def test_the_landing_read_ahead_after_a_new_batch_is_the_new_one(
    world, later, monkeypatch
):
    project = world["project"]
    monkeypatch.setattr(ahead, "VIEWS", ())
    monkeypatch.setattr(ahead, "lenses", lambda config: ["want"])
    monkeypatch.setattr(ahead, "slow_measures", lambda *args: [])
    config = TopicConfig.objects.get(project=project)
    before = by_name(_list(world, window=HOUR_WINDOW))["Refunds"]["sessions"]
    _cards(world)
    _new_batch(world)
    built: list = []
    real = changes._cards_body
    monkeypatch.setattr(
        changes, "_cards_body", lambda *a, **k: built.append(1) or real(*a, **k)
    )

    ahead.warm(project, config, NOW, deadline=time.monotonic() + 600)

    assert built == [1]
    rows = by_name(_list(world, window=HOUR_WINDOW))
    assert rows["Refunds"]["sessions"] == before + 1
    _cards(world)
    assert built == [1] and later == []


@pytest.mark.django_db(transaction=True)
def test_all_projects_read_ahead_is_its_copy_and_its_last_build(world, later):
    project = world["project"]

    def read():
        return org_overview.overview([project], window=HOUR_WINDOW, compare="prev7")

    before = read()["projects"][0]["sessions"]
    _new_batch(world)
    # Its copy is not named for the newest read: the read ahead replaces it.
    assert read()["projects"][0]["sessions"] == before
    assert org_overview.warm(project.organization_id, NOW) == 1
    assert read()["projects"][0]["sessions"] == before + 1
    cache.delete(org_overview._cache_key([project], HOUR_WINDOW, "prev7", []))
    assert read()["projects"][0]["sessions"] == before + 1
    assert len(later) == 1


def _many(world, count: int, started_at, outcome: str) -> None:
    for index in range(count):
        when = started_at - timedelta(minutes=index)
        fact(world["project"], world["billing"], when, outcome=outcome)


@pytest.mark.django_db(transaction=True)
def test_all_projects_card_agrees_with_its_row_after_a_rebuild(
    world, later, monkeypatch
):
    """The card is of the grouped reads the row is of, not the project's last
    cards from before the new batch."""
    monkeypatch.setattr(org_overview, "MOVER_MIN_UNITS", 30)
    project, billing = world["project"], str(world["billing"].id)
    _many(world, 40, at(days=9), "resolved")
    _many(world, 40, at(days=2), "resolved")
    key = org_overview._cache_key([project], HOUR_WINDOW, "prev7", [])

    def read():
        return org_overview.overview([project], window=HOUR_WINDOW, compare="prev7")

    first = read()
    assert (first["projects"][0]["worth_a_look"] or {}).get("kind") != "regression"
    # The project's Topics read its cards too: they have a last build.
    _cards(world)

    _many(world, 60, at(hours=4), "unresolved")
    _new_batch(world)
    cache.delete(key)
    assert read() == {**first, "refreshing": True}
    (rebuild,) = later
    del later[:]
    rebuild()

    page = read()
    worth = page["projects"][0]["worth_a_look"]
    (mover,) = (m for m in page["movers"] if m["topic_id"] == billing)
    assert (worth["kind"], worth["topic_id"]) == ("regression", billing)
    assert worth["delta"] == pytest.approx(mover["delta"])
    assert mover["delta"] < -0.4
    assert later == []


@pytest.mark.django_db(transaction=True)
def test_all_projects_card_is_read_under_its_rows_stamp(world, monkeypatch):
    """A batch that lands between the row's reads and the card's is in
    neither."""
    project = world["project"]
    stamp = analytics.data_stamp(
        analytics._latest_read(project),
        analytics._taxonomy_version(project, "want"),
        analytics.topics_stamp(project, "want"),
    )
    asked: list = []
    built: list = []
    real, body = changes.cards, changes._cards_body

    def cards(project, lens, *, _stamp=None, **kwargs):
        asked.append(_stamp)
        _new_batch(world)
        return real(project, lens, _stamp=_stamp, **kwargs)

    def cards_body(*args, stamp=None, **kwargs):
        built.append(stamp)
        return body(*args, stamp=stamp, **kwargs)

    monkeypatch.setattr(changes, "cards", cards)
    monkeypatch.setattr(changes, "_cards_body", cards_body)
    org_overview.overview([project], window=HOUR_WINDOW, compare="prev7")
    assert asked == built == [stamp]


# ── How old a page may be ───────────────────────────────────────────────────
def test_what_a_build_keeps_goes_with_the_oldest_of_it():
    now = time.time()
    with freshness.building() as page:
        assert freshness.life(600) == pytest.approx(600, abs=2)
        with freshness.building() as part:
            freshness.note(now - 500)
        with freshness.building():
            freshness.note(now - 100)
        with freshness.apart():
            freshness.note(now - 800)
    assert part.since == page.since == now - 500
    assert freshness.left(page.since) == pytest.approx(400, abs=2)
    # A copy goes before the last build does, which is there meanwhile; one no
    # last build follows is kept for all that is left.
    assert page.life(600) == pytest.approx(266, abs=2)
    assert page.life(600, part=1) == pytest.approx(400, abs=2)
    with freshness.building() as old:
        freshness.note(now - 1000)
    assert old.life(600) == freshness.left(now - 1000) == 0
    # One that does not say when it was read is as old as it can be.
    with freshness.building() as page:
        freshness.note_kept({"value": 1}, 600)
    assert page.since == pytest.approx(now - 600, abs=2)


@pytest.mark.parametrize(
    "age,short,kept_for",
    [
        # Whole and new; whole and old; short of a part; both, where what is
        # left of the oldest of it is less than an answer short of a part gets.
        (0, False, 600),
        (700, False, 133),
        (0, True, freshness.DEGRADED_CACHE_S),
        (870, True, 20),
    ],
)
def test_a_shared_copy_lives_for_the_shorter_of_its_limits(
    world, monkeypatch, age, short, kept_for
):
    lives: list = []
    call = analytics._cache_call

    def seen(method, *args):
        if method == "set":
            lives.append(args[-1])
        return call(method, *args)

    monkeypatch.setattr(analytics, "_cache_call", seen)
    began = time.time()

    def compute():
        freshness.note(began - age)
        if short:
            freshness.mark_degraded("part")
        return 1

    def read(kind, body):
        return analytics.shared_read(
            kind, world["project"], "want", {}, body, stamp="s"
        )

    assert read("inner", compute) == 1
    assert lives == [pytest.approx(kept_for, abs=2)]
    # The copy says both to whatever is kept from it: no longer than itself.
    with freshness.building() as page:
        assert read("outer", lambda: read("inner", compute)) == 1
    assert page.since == pytest.approx(began - age, abs=0.01 if age else 2)
    assert page.degraded == (["part"] if short else [])
    assert lives[1:] == [pytest.approx(kept_for, abs=2)]


@pytest.mark.django_db(transaction=True)
def test_a_builds_reader_threads_note_into_it():
    seen: list = []

    def read():
        seen.append(threading.current_thread().name)
        time.sleep(0.05)
        freshness.note(time.time() - 300 - len(seen))

    with freshness.building() as page:
        analytics.prefetch([read] * 4)
    assert len(set(seen)) > 1
    assert page.since < time.time() - 302


@pytest.mark.django_db(transaction=True)
def test_a_page_is_as_old_as_the_oldest_copy_it_is_built_from(world, monkeypatch):
    """A new measure reads the same grouped reads from their copies: its page
    is kept for what those have left, not from when it was built."""
    kept: dict = {}
    lives: list = []
    call, life = analytics._cache_call, freshness.life

    def aged(method, *args):
        if method == "set":
            kept[args[0]] = args[1:]
        found = call(method, *args)
        if method == "get" and args[0].startswith(analytics.SHARED_CACHE_PREFIX):
            return found and {**found, "at": found["at"] - 500}
        return found

    monkeypatch.setattr(analytics, "_cache_call", aged)
    monkeypatch.setattr(
        freshness, "life", lambda *args: lives.append(life(*args)) or lives[-1]
    )
    _list(world)
    kept.clear()
    began = time.time()
    _list(world, measure_id="signal_reasked")

    (last,) = (key for key in kept if key.startswith(analytics.STALE_PREFIX))
    made, seconds = kept[last]
    assert made["at"] <= began - 499
    assert seconds <= 401
    assert lives[-1] <= 268


def test_every_rate_on_votes_is_as_old_as_the_attribute_it_reads(world, monkeypatch):
    """A page looks for its thumbs-down attribute once; each copy a rate goes
    in is no newer than that, also those the look was not made for."""
    looked = time.time() - 300

    def window_votes(project, window):
        freshness.note(looked)
        return "attr:thumbs_down"

    monkeypatch.setattr(analytics, "window_votes", window_votes)
    ages: list = []

    @measures.one_votes_measure
    def read(project, *, window, measure_id):
        for _ in range(3):
            with freshness.building() as copy:
                assert measures.shared_votes() == "attr:thumbs_down"
            ages.append(copy.since)

    read(world["project"], window=WINDOW, measure_id="thumbs_down_rate")
    assert ages == [looked] * 3


@pytest.mark.django_db(transaction=True)
def test_a_card_says_when_it_was_read_to_the_page_it_goes_on(world):
    _cards(world)
    time.sleep(0.01)
    began = time.time()
    with freshness.building() as page:
        _cards(world)
    assert page.since < began


# ── serve_last: one build for every read waiting ────────────────────────────
class _Page:
    """A page whose own copy is keyed by the newest read, which moves."""

    def __init__(self):
        self.last = f"{analytics.STALE_PREFIX}:test:{uuid.uuid4().hex}"
        self.newest = 0
        self.builds = 0
        self.keep = True
        self.short = False
        self.fail = 0
        self.go = threading.Event()
        self.building = threading.Event()
        # What each read's page was told it is short of.
        self.told: list = []

    def _build(self):
        self.builds += 1
        built = self.builds
        self.building.set()
        assert self.go.wait(30)
        if built <= self.fail:
            raise RuntimeError("down")
        if self.short:
            freshness.mark_degraded("part")
        return {"build": built}, self.keep

    def read(self):
        """One request, its copy keyed by the newest read it found."""
        key = f"{self.last}:{self.newest}"

        def build():
            value, keep = self._build()
            if keep:
                cache.set(key, value, 60)
            return value, keep

        return analytics.serve_last(self.last, lambda: cache.get(key), build)

    def together(self, count: int, moving: bool = True) -> list:
        """``count`` reads at once, the newest read moving between each."""
        out: list = [None] * count

        def run(index):
            try:
                with freshness.building() as around:
                    out[index] = self.read()
                self.told.append(around.degraded)
            except RuntimeError as exc:
                out[index] = str(exc)
            finally:
                connections.close_all()

        threads = []
        for index in range(count):
            threads.append(threading.Thread(target=run, args=(index,)))
            threads[-1].start()
            assert self.building.wait(30)
            time.sleep(0.05)
            self.newest += int(moving)
        time.sleep(2 * analytics.FIRST_BUILD_POLL_S)
        self.go.set()
        for thread in threads:
            thread.join(30)
        return out


@pytest.mark.django_db(transaction=True)
def test_reads_wait_for_one_build_though_the_newest_read_moves():
    page = _Page()
    assert page.together(6) == [{"build": 1}] * 6
    assert page.builds == 1
    assert cache.get(f"{page.last}:building") is None


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("short", [False, True], ids=["not to be kept", "short"])
def test_reads_that_waited_for_a_page_missing_a_part_get_it_too(short):
    page = _Page()
    page.keep, page.short = short, short
    assert page.together(5) == [{"build": 1}] * 5
    assert page.builds == 1
    # Each of them knows what it is short of, the one that built it and those
    # it was handed to.
    assert page.told == [["part"] if short else []] * 5
    # It is their answer only: the next read builds the page again.
    assert cache.get(page.last) is None
    cache.delete(f"{page.last}:handed")
    assert page.read() == {"build": 2}


@pytest.mark.django_db(transaction=True)
def test_a_build_short_of_a_part_never_takes_the_last_builds_place(later):
    """The whole build before it is served while a whole one is tried for
    again."""
    last = f"{analytics.STALE_PREFIX}:test:{uuid.uuid4().hex}"
    builds = iter(["whole", "short", "whole again"])

    def build():
        made = next(builds)
        if made == "short":
            freshness.mark_degraded("part")
        return made, True

    def read():
        return analytics.serve_last(last, lambda: None, build)

    assert read() == "whole"
    kept = cache.get(last)
    for _ in range(2):
        assert read() == "whole"
        assert cache.get(last) == kept
        later.pop()()
    assert cache.get(last)["value"] == "whole again"


def _behind(page: str) -> str:
    return f"{page}, behind"


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("how", ["fails", "is not to be kept", "is short"])
def test_a_page_whose_rebuild_came_to_nothing_is_tried_again_a_minute_on(
    later, monkeypatch, how
):
    """Its reads meanwhile get the last build, and are told to ask again: one
    of them builds the page once the minute is over."""
    monkeypatch.setattr(analytics, "REBUILD_EVERY_S", 60)
    now = time.time()
    monkeypatch.setattr(time, "time", lambda: now)
    last = f"{analytics.STALE_PREFIX}:test:{uuid.uuid4().hex}"
    builds: list = []

    def build():
        builds.append(1)
        if len(builds) != 2:
            return f"whole {len(builds)}", True
        if how == "fails":
            raise RuntimeError("down")
        if how == "is short":
            freshness.mark_degraded("part")
        return "short", how != "is not to be kept"

    def poll() -> str:
        page = analytics.serve_last(last, lambda: None, build, _behind)
        while later:
            with suppress(RuntimeError):
                later.pop()()
        return page

    assert poll() == "whole 1"
    now += 61
    for _ in range(12):
        assert poll() == "whole 1, behind"
        now += 5
    assert len(builds) == 2
    assert poll() == "whole 1, behind"
    # The one built then is the page, however lately the one before failed.
    assert len(builds) == 3 and poll() == "whole 3"


def test_a_build_nobody_needs_any_more_did_not_fail(monkeypatch):
    """A read ahead that ends with the page it was started beside
    (``analytics.beside``) says nothing of the next build of its own page."""
    monkeypatch.setattr(analytics, "REBUILD_EVERY_S", 60)
    last = f"{analytics.STALE_PREFIX}:test:{uuid.uuid4().hex}"

    def build(error):
        raise error

    with pytest.raises(analytics.ReadNotNeeded):
        analytics.build_and_keep(last, lambda: build(analytics.ReadNotNeeded()))
    assert not analytics.tried_lately(last)
    with pytest.raises(RuntimeError):
        analytics.build_and_keep(last, lambda: build(RuntimeError("down")))
    assert analytics.tried_lately(last)


@pytest.mark.django_db(transaction=True)
def test_with_no_reader_threads_a_short_build_is_not_shown_for_a_whole_one(
    monkeypatch,
):
    """The read that built it answers as the ones after it do."""
    monkeypatch.setattr(analytics, "reader_limit", lambda: 0)
    last = f"{analytics.STALE_PREFIX}:test:{uuid.uuid4().hex}"
    builds = iter(["whole", "short", "whole again"])

    def build():
        made = next(builds)
        if made == "short":
            freshness.mark_degraded("part")
        return made, True

    def read():
        return analytics.serve_last(last, lambda: None, build, _behind)

    assert [read(), read(), read()] == ["whole", "whole, behind", "whole again"]


@pytest.mark.django_db(transaction=True)
def test_a_page_built_after_one_that_failed_is_not_said_to_be_behind():
    """The first builds of a page, with no last build to show: the failed one
    is no sign that the whole one after it is not the newest."""
    last = f"{analytics.STALE_PREFIX}:test:{uuid.uuid4().hex}"
    builds: list = []

    def build():
        builds.append(1)
        if len(builds) == 1:
            raise RuntimeError("down")
        return "whole", True

    def read():
        return analytics.serve_last(last, lambda: None, build, _behind)

    with pytest.MonkeyPatch.context() as minute:
        minute.setattr(analytics, "REBUILD_EVERY_S", 60)
        with pytest.raises(RuntimeError):
            read()
        assert [read(), read()] == ["whole", "whole"]
    assert len(builds) == 2


@pytest.mark.django_db(transaction=True)
def test_a_rebuild_outlives_the_read_it_was_started_in():
    """Started by a read beside a page (``analytics.beside``), it goes on once
    the page is over, with readers of its own, and is no part of the page."""
    lock = f"{analytics.STALE_PREFIX}:test:{uuid.uuid4().hex}:building"
    go, ran = threading.Event(), []

    def rebuild():
        assert go.wait(30)
        freshness.note(0)
        freshness.mark_degraded("part")
        analytics.prefetch([lambda: ran.append(1)] * 3)
        analytics.still_needed()
        ran.append("whole")

    began = time.time()
    with freshness.building() as page:
        with analytics.beside(
            lambda: ran.append(analytics._rebuild_later(lock, rebuild))
        ) as ahead:
            ahead.wait()
    go.set()
    for thread in threading.enumerate():
        if thread.name == "topics-rebuild":
            thread.join(30)
    assert ran == [True, 1, 1, 1, "whole"]
    assert cache.get(lock) is None
    assert page.since >= began and page.degraded == []


@pytest.mark.django_db(transaction=True)
def test_reads_that_waited_for_a_failed_build_build_one_at_a_time():
    page = _Page()
    page.fail = 1
    found = page.together(5)
    assert found[0] == "down"
    assert found[1:] == [{"build": 2}] * 4
    assert page.builds == 2


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("moved", [True, False])
def test_a_read_ahead_waits_for_a_build_then_leaves_its_own_copy(moved):
    """The build under way is of the read before: this one's is still to
    make, unless it is of the same copy."""
    page = _Page()
    page.newest = 3
    found: dict = {}

    def run(name, fresh):
        try:
            if fresh:
                with freshness.fresh():
                    found[name] = page.read()
            else:
                found[name] = page.read()
        finally:
            connections.close_all()

    first = threading.Thread(target=run, args=("first", False))
    first.start()
    assert page.building.wait(30)
    page.newest += int(moved)
    warm = threading.Thread(target=run, args=("warm", True))
    warm.start()
    time.sleep(3 * analytics.FIRST_BUILD_POLL_S)
    assert page.builds == 1
    page.go.set()
    first.join(30)
    warm.join(30)

    assert found["first"] == {"build": 1}
    assert found["warm"] == {"build": 1 + int(moved)}
    assert cache.get(f"{page.last}:{page.newest}") == found["warm"]
    assert cache.get(page.last)["value"] == found["warm"]
    # And with that last build there, a new batch is read again all the same.
    page.newest += 1
    with freshness.fresh():
        assert page.read() == {"build": 2 + int(moved)}


@pytest.fixture(params=["the tests' cache", "Redis"])
def lock_cache(request):
    """The tests' own cache, and one on Redis as a deployment has, where a
    lock is let go in one step."""
    if request.param != "Redis":
        yield
        return
    import redis

    base = os.environ.get("REDIS_URL", "redis://localhost:16379/0")
    url = base.rsplit("/", 1)[0] + "/13"
    client = redis.Redis.from_url(url, socket_timeout=5)
    try:
        client.ping()
    except Exception as exc:  # noqa: BLE001 - no Redis here to test on
        pytest.skip(f"test Redis unavailable: {exc!r}")
    finally:
        client.close()
    options = {
        "CLIENT_CLASS": "django_redis.client.DefaultClient",
        "SERIALIZER": "tfc.utils.redis_serializer.SignedSafeCacheSerializer",
    }
    on_redis = {
        "BACKEND": "django_redis.cache.RedisCache",
        "LOCATION": url,
        "KEY_PREFIX": uuid.uuid4().hex,
        "OPTIONS": options,
    }
    with override_settings(CACHES={"default": on_redis}):
        assert hasattr(cache.client, "get_client")
        yield


def _taken_by_another(lock: str) -> None:
    """The lock ran out while its owner went on, and another read has it."""
    cache.set(lock, "another", 60)


@pytest.mark.django_db(transaction=True)
@pytest.mark.usefixtures("lock_cache")
def test_a_build_past_its_lock_lets_no_other_reads_lock_go():
    page = _Page()
    page.go.set()
    lock = f"{page.last}:building"
    build = page._build

    def outlived():
        assert cache.get(lock) not in (None, "another")
        _taken_by_another(lock)
        return build()

    page._build = outlived
    assert page.read() == {"build": 1}
    assert cache.get(lock) == "another"


@pytest.mark.django_db(transaction=True)
@pytest.mark.usefixtures("lock_cache")
def test_a_background_rebuild_past_its_lock_lets_no_other_reads_lock_go():
    lock = f"{analytics.STALE_PREFIX}:test:{uuid.uuid4().hex}:building"
    assert analytics._rebuild_later(lock, lambda: _taken_by_another(lock))
    for thread in threading.enumerate():
        if thread.name == "topics-rebuild":
            thread.join(60)
    assert cache.get(lock) == "another"


@pytest.mark.usefixtures("lock_cache")
def test_a_shared_read_past_its_lock_lets_no_other_reads_lock_go(monkeypatch):
    project = uuid.uuid4()
    locks: list = []
    real = analytics._take

    def take(lock, seconds):
        locks.append(lock)
        return real(lock, seconds)

    monkeypatch.setattr(analytics, "_take", take)

    def read(lens, compute):
        return analytics.shared_read("rows", project, lens, {}, compute, stamp="s")

    assert read("want", lambda: _taken_by_another(locks[0]) or 5) == 5
    assert cache.get(locks[0]) == "another"
    # One that is still its reader's goes with the read.
    assert read("short", lambda: cache.get(locks[1])) is not None
    assert cache.get(locks[1]) is None


@pytest.mark.usefixtures("lock_cache")
def test_the_same_shared_read_never_runs_twice_at_once():
    """Those that find it running wait for its copy, however long it takes. One
    that fails leaves its turn to one of them, not to all: on a database that
    was behind, thirty people waiting for a page read the same rows at once."""
    project = uuid.uuid4()
    running, most, begun = [], [], []

    def compute():
        running.append(1)
        begun.append(1)
        most.append(len(running))
        try:
            time.sleep(0.5)
            if len(begun) == 1:
                raise ValueError("short of memory")
            return len(begun)
        finally:
            running.pop()

    def read(_):
        try:
            return analytics.shared_read("rows", project, "want", {}, compute, stamp="")
        except ValueError:
            return "failed"

    with ThreadPoolExecutor(max_workers=6) as pool:
        found = list(pool.map(read, range(6)))

    assert sorted(found, key=str) == [2] * 5 + ["failed"]
    assert most == [1, 1]
    assert analytics.SHARED_WAIT_S >= analytics.SHARED_LOCK_S


@pytest.fixture
def quick_locks(monkeypatch):
    """A lock that is not renewed goes in two seconds, not LOCK_LIFE_S; renewed
    by a thread of the test's own, not one that sleeps LOCK_RENEW_S already.
    Ten times a life, so a short stall loses none."""
    monkeypatch.setattr(analytics, "LOCK_LIFE_S", 2)
    monkeypatch.setattr(analytics, "LOCK_RENEW_S", 0.2)
    monkeypatch.setattr(analytics, "_keeper", analytics._Keeper())


@pytest.mark.django_db(transaction=True)
@pytest.mark.usefixtures("lock_cache", "quick_locks")
@pytest.mark.parametrize("fresh", [False, True], ids=["a read", "a read ahead"])
def test_a_page_whose_builder_was_killed_is_built_again_at_once(monkeypatch, fresh):
    """Its process takes the lock and is gone: nothing renews it."""
    page = _Page()
    page.go.set()
    with monkeypatch.context() as killed:

        def gone(*args):
            raise SystemExit

        # Neither the read nor the end of its lock is reached.
        killed.setattr(analytics, "_held", gone)
        with pytest.raises(SystemExit):
            page.read()
    assert cache.get(f"{page.last}:building") is not None

    began = time.monotonic()
    with freshness.fresh() if fresh else nullcontext():
        assert page.read() == {"build": 1}
    assert time.monotonic() - began < analytics.REBUILD_LOCK_S / 4


@pytest.mark.django_db(transaction=True)
@pytest.mark.usefixtures("lock_cache", "quick_locks")
@pytest.mark.parametrize("kind", ["page", "behind", "shared", "releases"])
def test_a_lock_is_kept_for_as_long_as_its_read_goes_on(kind):
    """Past the life of a lock that nobody renews, then let go."""
    from tracer.services.topics import release_attribution

    lock, held = f"{analytics.STALE_PREFIX}:test:{uuid.uuid4().hex}:building", []

    def body():
        for _ in range(7):
            time.sleep(0.5)
            held.append(cache.get(lock))
        return "read", True

    if kind == "page":
        last = lock.removesuffix(":building")
        assert analytics.serve_last(last, lambda: None, body) == "read"
    elif kind == "behind":
        assert analytics._rebuild_later(lock, body)
        for thread in threading.enumerate():
            if thread.name == "topics-rebuild":
                thread.join(60)
    elif kind == "releases":
        lock = f"{lock}:running"
        key = lock.removesuffix(":running")
        assert release_attribution._once(key, body) == ("read", True)
    else:
        with pytest.MonkeyPatch.context() as patched:
            taken = analytics._take

            def take(name, seconds):
                nonlocal lock
                lock = name
                return taken(name, seconds)

            patched.setattr(analytics, "_take", take)
            read = analytics.shared_read(
                "rows", uuid.uuid4(), "want", {}, body, stamp="s"
            )
        assert read == ("read", True)
    assert len(held) == 7 and None not in held and len(set(held)) == 1
    assert cache.get(lock) is None


@pytest.mark.usefixtures("lock_cache", "quick_locks")
def test_a_lock_is_not_renewed_for_ever(monkeypatch):
    """A read that hangs holds its page for as long as it may take at most,
    and another read's lock is not renewed for it."""
    lock = f"{analytics.STALE_PREFIX}:test:{uuid.uuid4().hex}:building"
    token, taken = analytics._take(lock, analytics.LOCK_LIFE_S)
    assert taken
    with analytics._held(lock, token, 1):
        ends = time.monotonic() + 20
        while cache.get(lock) is not None and time.monotonic() < ends:
            time.sleep(0.05)
        assert cache.get(lock) is None
        cache.set(lock, "another", 1)
        time.sleep(1.5)
        assert cache.get(lock) is None
    # The thread that renews them ends with the last of them.
    ends = time.monotonic() + 10
    while analytics._keeper.thread is not None and time.monotonic() < ends:
        time.sleep(0.05)
    assert analytics._keeper.thread is None and analytics._keeper.held == {}


def test_with_no_thread_to_renew_it_a_lock_is_taken_for_the_whole_read(monkeypatch):
    lock = f"{analytics.STALE_PREFIX}:test:{uuid.uuid4().hex}:building"
    monkeypatch.setattr(analytics, "_keeper", analytics._Keeper())
    monkeypatch.setattr(analytics, "LOCK_LIFE_S", 1)

    class NoneLeft:
        def __init__(self, **kwargs):
            pass

        def start(self):
            raise RuntimeError("can't start new thread")

    monkeypatch.setattr(analytics.threading, "Thread", NoneLeft)
    token, _ = analytics._take(lock, analytics.LOCK_LIFE_S)
    with analytics._held(lock, token, 30):
        time.sleep(1.5)
        assert cache.get(lock) == token
    assert cache.get(lock) is None


def test_a_build_whose_reader_died_holds_nobody_past_its_lock(monkeypatch):
    page = _Page()
    page.go.set()
    monkeypatch.setattr(analytics, "REBUILD_LOCK_S", 1)
    cache.set(f"{page.last}:building", 1, 60)
    # Outside a transaction, as a request is.
    monkeypatch.setattr(connection, "in_atomic_block", False)
    began = time.monotonic()
    assert page.read() == {"build": 1}
    assert 0.5 < time.monotonic() - began < 10
    # Its lock is not this read's to let go.
    assert cache.get(f"{page.last}:building") == 1


def test_one_rebuild_of_a_page_at_a_time_and_a_few_in_all(monkeypatch):
    started: list = []
    monkeypatch.setattr(
        analytics.threading, "Thread", lambda *a, **k: started.append(k) or _NoThread()
    )
    cache.add("topics-last:test:busy", 1, 60)
    # A rebuild of the page under way: the last build is served.
    assert analytics._rebuild_later("topics-last:test:busy", lambda: None)
    assert started == []
    # The process's rebuilds, or its readers, all taken: served, and read
    # again next time.
    none = analytics._Slots(0)
    for name, taken in (("_rebuilds", none), ("_readers", lambda: none)):
        with monkeypatch.context() as patched:
            patched.setattr(analytics, name, taken)
            free = analytics._rebuilds.free
            assert analytics._rebuild_later("topics-last:test:free", lambda: None)
            assert analytics._rebuilds.free == free
        assert started == []
        assert cache.get("topics-last:test:free") is None


class _NoThread:
    def start(self):
        pass


READERS = 3


@pytest.fixture
def few_readers(monkeypatch):
    """A process with READERS reader connections; how many of the threads the
    pages started held one at once, noted as each opens its own."""
    slots = analytics._Slots(READERS)
    monkeypatch.setattr(analytics, "reader_limit", lambda: READERS)
    monkeypatch.setattr(analytics, "_readers", lambda: slots)
    held: list = []
    at_once: list = []
    lock = threading.Lock()

    def opened(sender, connection, **kwargs):
        if threading.current_thread().name.startswith("topics-"):
            with lock:
                held.append((threading.get_ident(), connection))
                live = {ident for ident, c in held if c.connection is not None}
                at_once.append(len(live))

    connection_created.connect(opened)
    yield SimpleNamespace(slots=slots, at_once=at_once)
    connection_created.disconnect(opened)


@pytest.mark.django_db(transaction=True)
def test_every_way_to_read_a_page_at_once_ends_within_the_readers(
    world, monkeypatch, few_readers
):
    """Cold and filtered pages, each with a read beside it, pages read ahead
    while their rebuild is under way, All projects, whose rows hold cards read
    afresh, and the background rebuilds, all at once on fewer readers than one
    of them asks for: none waits for another for good, none reads other
    numbers, and never more connections than the limit are open."""
    project = world["project"]
    monkeypatch.setattr(topic_detail, "OWN_IDS_MIN", 0)

    def marks_ahead():
        topic_detail.read_markers_ahead(
            project, world["refunds"], window=WINDOW, measure_id="resolution_rate"
        )

    def every_unit():
        units = store.facts(project, unit="sessions")
        return scope.UnitIds(units.values_list("unit_id", flat=True))

    def filtered_page():
        ids = every_unit()
        return read_beside(lambda: _page(world, unit_ids=ids), marks_ahead)

    def ahead_of_time():
        with freshness.fresh():
            _list(world)
            return _page(world)

    def all_projects():
        return org_overview.overview([project], window=WINDOW, compare="prev7")

    kinds = [
        lambda: _list(world),
        lambda: _cards(world, window=WINDOW),
        lambda: _page(world),
        filtered_page,
        ahead_of_time,
        all_projects,
    ]
    failed: list = []

    def run(read):
        try:
            read()
        except Exception as exc:  # noqa: BLE001 - told by the test
            failed.append(repr(exc))
        finally:
            connections.close_all()

    def settle() -> None:
        for thread in threading.enumerate():
            if thread.name.startswith("topics-"):
                thread.join(60)
                assert not thread.is_alive(), thread.name

    for batch in range(3):
        # Each round but the first finds a last build of every page, and the
        # newest read moved on.
        threads = [threading.Thread(target=run, args=(read,)) for read in kinds * 2]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(120)
        assert not any(thread.is_alive() for thread in threads)
        settle()
        _new_batch(world, minutes=batch + 1)
        cache.delete(org_overview._cache_key([project], WINDOW, "prev7", []))
    assert failed == []
    assert few_readers.at_once and max(few_readers.at_once) <= READERS
    # Every reader and every rebuild gave its place back.
    assert few_readers.slots.free == READERS
    assert analytics._rebuilds.free == analytics.REBUILD_THREADS
    with freshness.fresh():
        assert by_name(_list(world))["Refunds"]["sessions"] == 9
        assert _page(world)["topic"]["sessions"] == 9
    assert _page(world, unit_ids=every_unit())["topic"]["sessions"] == 9


def test_a_cache_outage_builds_the_page(monkeypatch):
    monkeypatch.setattr(analytics, "_cache_call", lambda *args: None)
    monkeypatch.setattr(connection, "in_atomic_block", False)
    built = analytics.serve_last(
        "topics-last:test", lambda: None, lambda: ({"n": uuid.uuid4().hex}, True)
    )
    assert "n" in built


def test_an_eval_measure_still_reads_the_units(world):
    """A measure the hour counts do not hold reads every unit, as before."""
    rows = by_name(_list(world, measure_id=f"eval:{EVAL_ID}"))
    assert rows["Refunds"]["measure"]["value"] == pytest.approx(0.5)


# ── Explore ─────────────────────────────────────────────────────────────────
def _explore(world, view: str) -> dict:
    """One view as its page asks for it: the answer kept under the request
    and the data stamp, else drawn and kept."""
    request = {
        "lens": "want",
        "window": WINDOW,
        "compare": "prev7",
        "measure_id": "resolution_rate",
        "topic_id": None,
        "params": {"filters": [], "unit": "sessions"},
    }
    key = explore.result_key(view, world["project"], **request)
    return explore.kept(key) or explore.run(
        view,
        world["project"],
        **request,
        unit_ids=None,
        source=explore.SOURCE_LIVE,
        keep_as=key,
    )


def test_explore_shows_an_edit_and_a_batch_at_once(world):
    """Each card also keeps what it read, for two minutes. That copy was found
    again after an edit or a new batch, and kept as the new answer for as long
    as an answer lives."""

    def moved():
        """The topics named, and the rate the week ends on."""
        items = _explore(world, "moved")["items"]
        return {item["name"] for item in items}, items[-1]["value"]

    def silent():
        items = _explore(world, "silent")["items"]
        return {item["name"]: item["sessions"] for item in items}["Refunds"]

    names, end = moved()
    assert {"Refunds", "Billing"} <= names and end == pytest.approx(9 / 16, abs=0.001)
    assert silent() == 6
    billing = Topic.objects.filter(pk=world["billing"].pk)
    billing.update(status=TopicStatus.MERGED, merged_into=world["refunds"])
    names, _ = moved()
    assert "Refunds" in names and "Billing" not in names
    _new_batch(world)
    _, end = moved()
    assert end == pytest.approx(10 / 17, abs=0.001)
    assert silent() == 6 + 5 + 1


def test_who_is_hit_hardest_is_read_again_after_a_batch(world, monkeypatch):
    read: list = []

    def compute(project, **kwargs):
        read.append(1)
        return hurt.envelope(
            title=hurt.TITLE, state="ok", items=[{"name": "Refunds", "n": len(read)}]
        )

    monkeypatch.setattr(hurt, "_compute", compute)
    assert _explore(world, "hurt")["items"][0]["n"] == 1
    assert _explore(world, "hurt")["items"][0]["n"] == 1
    _new_batch(world)
    assert _explore(world, "hurt")["items"][0]["n"] == 2


# ── Which groups ────────────────────────────────────────────────────────────
def _with_attrs(world, count: int, started_at, **attrs) -> list:
    made = []
    for index in range(count):
        unit = fact(
            world["project"],
            world["refunds"],
            started_at - timedelta(seconds=index // 2),
            outcome="resolved" if attrs.get("plan") == "pro" else "unresolved",
        )
        TopicSessionFact.no_workspace_objects.filter(pk=unit.pk).update(attrs=attrs)
        made.append(unit)
    return made


@pytest.fixture
def grids(monkeypatch):
    """The properties each grouped read of the units read."""
    seen: list = []
    real = split._grouped_live

    def counted(*args, **kwargs):
        seen.append([key for read in kwargs["reads"] for key in read.keys])
        return real(*args, **kwargs)

    monkeypatch.setattr(split, "_grouped_live", counted)
    return seen


def test_a_page_reads_its_units_once_for_the_suggestions_and_the_cards(world, grids):
    _with_attrs(world, 40, at(hours=9), plan="pro", prompt_version="v2")
    _with_attrs(world, 40, at(hours=20), plan="free", prompt_version="v1", region="eu")
    cards = _page(world)["concentration"]
    assert {card["property"]["key"] for card in cards} >= {"plan", "prompt_version"}
    assert len(grids) == 1
    assert {"plan", "prompt_version", "region"} <= set(grids[0])
    # The same cards as a read of their own gives.
    cache.clear()
    alone = topic_detail._Context(
        world["project"],
        world["refunds"],
        window=WINDOW,
        compare="prev7",
        measure_id="resolution_rate",
        unit_ids=None,
    )
    props = [card["property"] for card in cards]
    batch = topic_detail._card_batch(alone, props)
    assert len(grids) == 2
    assert [
        topic_detail._measure_card(alone, prop, batch=batch) for prop in props
    ] == cards


@pytest.mark.parametrize("limit", [1, 7, 24, 79, 80, 81])
def test_a_scope_over_the_limit_reads_exactly_its_newest_units(world, limit):
    """Two units start at each moment: the ones past the limit are left out
    one by one, not moment by moment."""
    _with_attrs(world, 80, at(hours=9), plan="pro")
    window = (at(hours=10), at(hours=8))
    read = split._Read("attrs", ("plan",), "last_root_span")
    found = split._grouped_live(
        world["project"],
        lens="want",
        unit="sessions",
        window=window,
        unit_ids=None,
        topic_ids=[str(world["refunds"].id)],
        reads=[read],
        measure=split._measure("resolution_rate", split.LIVE),
        limit=limit,
    )
    scope = store.assignments(world["project"], "want", window=window)
    assert scope.count() == 80
    assert found.truncated is (limit < 80)
    assert split._size(found.by_read[split._read_id(read)]) == min(limit, 80)
