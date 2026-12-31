"""All projects' 14 days under a hub filter, joined from its two weeks (E21).

A filter that one span meets on its own keeps a session through a span that
started in the window. The 14 days' ids are then exactly the week's and the
week before's together, so the page joins them rather than reading the spans a
third time (the longest of its reads, 125,000 ids on the demo), and its rows'
reads start once the two weeks are in. Anything that can't be shown to tile
is read as before.
"""

from __future__ import annotations

import time
import uuid
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from django.core.cache import cache
from django.db import connection
from django.test.utils import CaptureQueriesContext

from tracer.services import instant_eval_rows as rows_service
from tracer.services.topics import analytics, changes, freshness, org_overview, scope
from tracer.tests import test_topics_filters_split_2_scope as scope_tests
from tracer.tests import test_topics_org_admin_1_org_overview as org_tests
from tracer.tests._tdb_seed import seed_spans
from tracer.tests._topics import live

reads = scope_tests.reads
MODEL = scope_tests.MODEL
PLAN = scope_tests.PLAN
item = scope_tests.item

END = datetime(2026, 12, 21, tzinfo=UTC)
WEEK = (END - timedelta(days=7), END)
BEFORE = (END - timedelta(days=14), END - timedelta(days=7))
SPAN = (END - timedelta(days=14), END)
PROJECT = SimpleNamespace(id="p1")
real_matching = scope.matching_unit_ids

# Met by a session through spans of different weeks, or by the whole window.
NOT_TILING = {
    "two filters": [MODEL, PLAN],
    "no span has it": [item("model", "not_in", ["gpt-5.1-mini"])],
    "a span without it": [item("model", "is_null", None)],
    "a total": [item("total_cost", "greater_than", 1)],
    "a count of traces": [item("traces_count", "equals", 1)],
    "the last message": [item("last_message", "contains", "bye")],
}


@pytest.fixture(autouse=True)
def fresh_cache():
    cache.clear()
    yield
    cache.clear()


def tiled(ids, cls=scope.UnitIds, **kwargs):
    found = cls(ids, **kwargs)
    found.tiles = True
    return found


# ─── Which reads tile ────────────────────────────────────────────────────────
@pytest.mark.parametrize(
    "narrowing",
    [
        MODEL,
        PLAN,
        item("name", "contains", "checkout"),
        item("status", "equals", "ERROR"),
        item("provider", "starts_with", "open"),
    ],
)
def test_a_filter_that_one_span_meets_tiles(narrowing):
    assert scope._tiles([narrowing]) is True


@pytest.mark.parametrize("case", sorted(NOT_TILING))
def test_a_filter_of_more_than_one_span_does_not_tile(reads, case):
    filters = NOT_TILING[case]
    assert scope._tiles(filters) is False
    assert scope.reads_tile("p1", "sessions", filters, SPAN) is False
    found = real_matching("p1", "sessions", filters, WEEK)
    assert found == {"row-1"}
    assert found.tiles is False


def test_a_read_that_tiles_is_marked_so_and_kept_so(reads):
    reads["ids"] = ["r-0", "r-1"]
    found = real_matching("p1", "sessions", [MODEL], WEEK)
    again = real_matching("p1", "sessions", [MODEL], WEEK)

    assert found == again == {"r-0", "r-1"}
    assert found.tiles is True and again.tiles is True
    assert len(reads["picks"]) == 1


def test_reads_tile_is_told_without_reading(reads):
    assert scope.reads_tile("p1", "sessions", [MODEL], SPAN) is True
    assert scope.reads_tile("p1", "traces", [MODEL], SPAN) is False
    assert scope.reads_tile("p1", "sessions", [], SPAN) is False
    assert reads["picks"] == []


@pytest.mark.django_db
def test_two_weeks_joined_are_the_14_days_of_the_store(observe_project):
    """What ``_tiles`` says, on stored spans: a session is met in one week,
    in the other, in both, or in neither."""
    pid = str(observe_project.id)
    old, new, both, neither = (str(uuid.uuid4()) for _ in range(4))
    span_tests = [
        (old, BEFORE, "gpt-5.1-mini"),
        (old, WEEK, "other"),
        (new, WEEK, "gpt-5.1-mini"),
        (both, BEFORE, "gpt-5.1-mini"),
        (both, WEEK, "gpt-5.1-mini"),
        (neither, BEFORE, "other"),
    ]
    seed_spans(
        {
            "project_id": pid,
            "trace_id": f"{pid}-{index}",
            "id": f"{pid}-{index}",
            "observation_type": "llm",
            "name": "call",
            "trace_session_id": session,
            "model": model,
            "status": "OK",
            "start_time": window[0] + timedelta(days=2),
            "end_time": window[0] + timedelta(days=2, seconds=1),
        }
        for index, (session, window, model) in enumerate(span_tests)
    )

    weeks = [(week, real_matching(pid, "sessions", [MODEL], week)) for week in (BEFORE, WEEK)]
    assert [ids for _, ids in weeks] == [{old, both}, {new, both}]
    joined = scope.joined_unit_ids(pid, "sessions", [MODEL], SPAN, weeks)
    pinned, _, _ = rows_service._frozen_filters(
        [MODEL, scope._window_item(*SPAN)], "sessions"
    )
    assert joined == {old, new, both}
    assert joined == scope._every_match(rows_service, pid, "sessions", pinned)


# ─── Joining the two weeks ───────────────────────────────────────────────────
def test_two_weeks_that_tile_are_the_14_days_and_kept_as_their_read(reads):
    joined = scope.joined_unit_ids(
        "p1",
        "sessions",
        [MODEL],
        SPAN,
        [(BEFORE, tiled({"a", "both"})), (WEEK, tiled({"b", "both"}))],
    )

    assert joined == {"a", "b", "both"}
    assert joined.tiles is True
    assert not isinstance(joined, scope.AllUnits)
    # The 14 days' own read finds it: no read at all.
    again = real_matching("p1", "sessions", [MODEL], SPAN)
    assert again == joined
    assert reads["picks"] == []


def test_the_joined_days_are_as_old_as_the_older_week(reads):
    """Joined from weeks kept a while ago, the 14 days' ids are kept anew: a
    page they go in is as old as the older week was, not as their copy."""
    now = time.time()
    before = tiled({"a"})
    before.read_at = now - 250
    with freshness.building() as read:
        week = real_matching("p1", "sessions", [MODEL], WEEK)
    assert now <= read.since <= week.read_at
    scope.joined_unit_ids(
        "p1", "sessions", [MODEL], SPAN, [(BEFORE, before), (WEEK, week)]
    )

    with freshness.building() as page:
        kept = real_matching("p1", "sessions", [MODEL], SPAN)
    assert len(reads["picks"]) == 1
    assert kept.read_at == page.since == now - 250
    # A short list of ids does not say when it was read: as old as it can be.
    cache.set(scope._window_key("p1", "sessions", [MODEL], SPAN), ["a"], 60)
    with freshness.building() as page:
        real_matching("p1", "sessions", [MODEL], SPAN)
    assert page.since == pytest.approx(time.time() - scope.CACHE_SECONDS, abs=2)


@pytest.mark.django_db
@pytest.mark.parametrize(
    "error,short",
    [
        (TimeoutError(), True),
        (scope.ScopeUnavailable(scope.TOO_SLOW), True),
        # Refused again however often it is asked: a settled answer.
        (scope.ScopeUnavailable(scope.TOO_MANY), False),
        (scope.ScopeUnavailable(scope.CANT_READ), False),
    ],
)
def test_a_week_before_out_of_time_leaves_the_page_short_of_it(
    observe_project, monkeypatch, error, short
):
    live(observe_project)

    def out_of_time(*args, **kwargs):
        raise error

    monkeypatch.setattr(scope, "matching_unit_ids", out_of_time)
    with freshness.building() as page:
        assert analytics._prev_unit_ids(observe_project, None, [MODEL], WEEK) == set()
        assert changes._series_ids(observe_project, "sessions", [MODEL], SPAN) == set()
    assert len(page.degraded) == (2 if short else 0)


def test_filters_that_go_on_running_out_of_time_are_a_settled_answer(
    reads, monkeypatch
):
    """The page short of them is read again soon the first time; when they
    still can't be read then, it is kept as a whole one is."""

    def slow(*args, **kwargs):
        raise TimeoutError

    monkeypatch.setattr(rows_service, "view_rows", slow)

    def short_of(window) -> bool:
        with freshness.building() as page:
            with pytest.raises(scope.ScopeUnavailable) as refused:
                real_matching("p1", "sessions", [MODEL], window)
            freshness.note_unread(refused.value)
        return bool(page.degraded)

    # New, and still so for the same page's next read of them.
    assert short_of(WEEK) and short_of(WEEK)
    key = scope._window_key("p1", "sessions", [MODEL], WEEK)
    missed = f"{freshness.MISSED_PREFIX}:{key}"
    cache.set(missed, cache.get(missed) - freshness.DEGRADED_CACHE_S - 1, 60)
    assert not short_of(WEEK)
    # Another window's miss is its own.
    assert short_of(BEFORE)


@pytest.mark.parametrize("joined", [False, True], ids=["read whole", "in weeks"])
def test_filters_read_since_they_ran_out_of_time_are_missed_anew(
    reads, monkeypatch, joined
):
    """They run out of time once, are read, and run out of time again some
    minutes later: a new miss, not one that never ended."""
    window = SPAN if joined else WEEK
    down = [True]
    real = rows_service.view_rows

    def read(*args, **kwargs):
        if down[0]:
            raise TimeoutError
        return real(*args, **kwargs)

    monkeypatch.setattr(rows_service, "view_rows", read)

    def short_of() -> bool:
        with freshness.building() as page:
            try:
                real_matching("p1", "sessions", [MODEL], window)
            except scope.ScopeUnavailable as exc:
                freshness.note_unread(exc)
        return bool(page.degraded)

    key = scope._window_key("p1", "sessions", [MODEL], window)
    missed = f"{freshness.MISSED_PREFIX}:{key}"
    assert short_of()
    cache.set(missed, cache.get(missed) - freshness.DEGRADED_CACHE_S - 1, 60)
    down[0] = False
    assert not short_of()
    # Its ids have gone from the cache.
    for part in (window, WEEK, BEFORE):
        cache.delete(scope._window_key("p1", "sessions", [MODEL], part))
    down[0] = True
    assert short_of()


def test_every_unit_of_both_weeks_is_every_unit_of_the_14_days():
    every = scope.joined_unit_ids(
        "p1",
        "sessions",
        [MODEL],
        SPAN,
        [
            (BEFORE, tiled({"a"}, scope.AllUnits, window=BEFORE)),
            (WEEK, tiled({"b"}, scope.AllUnits, window=WEEK)),
        ],
    )
    assert isinstance(every, scope.AllUnits)
    assert every.window == SPAN
    some = scope.joined_unit_ids(
        "p1",
        "sessions",
        [MODEL],
        SPAN,
        [(BEFORE, tiled({"a"}, scope.AllUnits, window=BEFORE)), (WEEK, tiled({"b"}))],
    )
    assert some == {"a", "b"}
    assert not isinstance(some, scope.AllUnits)


def test_parts_that_do_not_tile_are_not_joined():
    # One week read by a filter that does not tile.
    assert (
        scope.joined_unit_ids(
            "p1",
            "sessions",
            [MODEL],
            SPAN,
            [(BEFORE, tiled({"a"})), (WEEK, scope.UnitIds({"b"}))],
        )
        is None
    )
    # A gap, or parts short of the window.
    gap = (BEFORE[0], BEFORE[1] - timedelta(hours=1))
    assert (
        scope.joined_unit_ids(
            "p1",
            "sessions",
            [MODEL],
            SPAN,
            [(gap, tiled({"a"})), (WEEK, tiled({"b"}))],
        )
        is None
    )
    assert (
        scope.joined_unit_ids("p1", "sessions", [MODEL], SPAN, [(WEEK, tiled({"b"}))])
        is None
    )
    # Nothing narrows.
    assert (
        scope.joined_unit_ids(
            "p1", "sessions", [], SPAN, [(BEFORE, tiled({"a"})), (WEEK, tiled({"b"}))]
        )
        is None
    )


def test_parts_that_overlap_still_join():
    # A window off the whole minute: the week before, rounded up, runs a
    # minute into the week, rounded down. A session kept in both is one.
    end = END + timedelta(seconds=20)
    week = (end - timedelta(days=7), end)
    before = (end - timedelta(days=14), end - timedelta(days=7))
    joined = scope.joined_unit_ids(
        "p1",
        "sessions",
        [MODEL],
        (end - timedelta(days=14), end),
        [(before, tiled({"a", "both"})), (week, tiled({"b", "both"}))],
    )
    assert joined == {"a", "b", "both"}


def test_too_many_joined_are_left_to_the_14_days_own_read(monkeypatch):
    monkeypatch.setattr(scope, "MAX_MATCHED", 2)
    assert (
        scope.joined_unit_ids(
            "p1",
            "sessions",
            [MODEL],
            SPAN,
            [(BEFORE, tiled({"a", "b"})), (WEEK, tiled({"c"}))],
        )
        is None
    )


# ─── Two weeks read as their weeks ───────────────────────────────────────────
@pytest.fixture
def frozen_windows(monkeypatch):
    """The filters handed to the view as they are asked, the window last."""
    monkeypatch.setattr(
        rows_service, "_frozen_filters", lambda filters, _: (filters, None, None)
    )


def week_reads(monkeypatch, ids, *, fail=None):
    """The view answering ``ids(window)`` for the window it is read over, an
    id a batch; the windows read, in order."""
    asked = []

    def view(project_id, row_type, filters):
        dates = filters[-1]["filter_config"]["filter_value"]
        window = tuple(datetime.fromisoformat(value) for value in dates)

        def id_batches(*, deadline):
            asked.append(window)
            if fail is not None:
                raise fail
            for one in sorted(ids(window)):
                yield [one]

        return SimpleNamespace(id_batches=id_batches)

    monkeypatch.setattr(rows_service, "view_rows", view)
    return asked


def by_week(window):
    return {WEEK: {"a", "both"}, BEFORE: {"b", "both"}}[window]


# The topic page read its 14 days in one statement (3.8 s on ten times the
# demo), and the Topics list read its week, then the week before beside the
# 14 days: 7 s of ClickHouse before the first number.
def test_the_14_days_are_read_as_their_two_weeks(reads, frozen_windows, monkeypatch):
    asked = week_reads(monkeypatch, by_week)
    found = real_matching("p1", "sessions", [MODEL], SPAN)
    assert found == {"a", "b", "both"} and found.tiles is True
    assert sorted(asked) == [BEFORE, WEEK]
    # The page's week and the week before are those reads, kept; so is the
    # 14 days' own answer.
    assert real_matching("p1", "sessions", [MODEL], WEEK) == {"a", "both"}
    assert real_matching("p1", "sessions", [MODEL], BEFORE) == {"b", "both"}
    assert real_matching("p1", "sessions", [MODEL], SPAN) == found
    assert len(asked) == 2


def test_only_a_window_of_over_a_week_and_up_to_two_is_read_in_weeks(
    reads, frozen_windows, monkeypatch
):
    asked = week_reads(monkeypatch, lambda window: {"a"})
    month = (END - timedelta(days=30), END)
    for window in (WEEK, month):
        real_matching("p1", "sessions", [MODEL], window)
    assert asked == [WEEK, month]


def test_a_filter_that_does_not_tile_is_read_whole(reads, frozen_windows, monkeypatch):
    asked = week_reads(monkeypatch, lambda window: {"a"})
    assert real_matching("p1", "sessions", [MODEL, PLAN], SPAN) == {"a"}
    assert asked == [SPAN]


def test_weeks_that_keep_too_many_together_are_refused_as_the_14_days_are(
    reads, frozen_windows, monkeypatch
):
    monkeypatch.setattr(scope, "MAX_MATCHED", 2)
    asked = week_reads(monkeypatch, by_week)
    for _ in range(2):
        with pytest.raises(scope.ScopeUnavailable) as raised:
            real_matching("p1", "sessions", [MODEL], SPAN)
        assert str(raised.value) == scope.TOO_MANY
    assert sorted(asked) == [BEFORE, WEEK]


def test_a_week_that_cannot_be_read_refuses_the_14_days(
    reads, frozen_windows, monkeypatch
):
    asked = week_reads(monkeypatch, by_week, fail=TimeoutError("statement cap"))
    # No reader free: the weeks are read in turn.
    monkeypatch.setattr(analytics, "_readers", lambda: analytics._Slots(0))
    with pytest.raises(scope.ScopeUnavailable) as raised:
        real_matching("p1", "sessions", [MODEL], SPAN)
    assert str(raised.value) == scope.TOO_SLOW
    # The week before is not started once the week is refused.
    assert asked == [WEEK]


def test_whether_the_ids_are_kept_is_told_without_reading(
    reads, frozen_windows, monkeypatch
):
    asked = week_reads(monkeypatch, by_week)
    # Nothing narrows: nothing to read.
    assert scope.is_kept("p1", "sessions", [], WEEK) is True
    assert scope.is_kept("p1", "sessions", [MODEL], WEEK) is False
    assert asked == []
    real_matching("p1", "sessions", [MODEL], WEEK)
    assert scope.is_kept("p1", "sessions", [MODEL], WEEK) is True
    assert scope.is_kept("p1", "sessions", [MODEL], BEFORE) is False
    assert scope.is_refused("p1", "sessions", [MODEL], WEEK) is False


def test_filters_refused_for_keeping_too_many_are_known_without_reading(
    reads, frozen_windows, monkeypatch
):
    monkeypatch.setattr(scope, "MAX_MATCHED", 1)
    asked = week_reads(monkeypatch, by_week)
    assert scope.is_refused("p1", "sessions", [MODEL], WEEK) is False
    with pytest.raises(scope.ScopeUnavailable):
        real_matching("p1", "sessions", [MODEL], WEEK)
    # A page then starts nothing beside the refusal.
    assert scope.is_refused("p1", "sessions", [MODEL], WEEK) is True
    assert scope.is_kept("p1", "sessions", [MODEL], WEEK) is True
    assert scope.is_refused("p1", "sessions", [MODEL], BEFORE) is False
    assert scope.is_refused("p1", "sessions", [], WEEK) is False
    assert asked == [WEEK]


# ─── The page's spans ────────────────────────────────────────────────────────
def _beside_mods():
    """The analytics' reads at once, faked: what was asked of them, in order
    (``ran``)."""
    ran: list = []

    def prefetch(calls, *, workers=None):
        ran.append(("at once", len(calls)))
        for call in calls:
            call()

    @contextmanager
    def beside():
        yield SimpleNamespace(
            start=lambda *calls: ran.append(("beside", len(calls))),
            wait=lambda: ran.append("waited"),
        )
        ran.append("kept")

    faked = SimpleNamespace(prefetch=prefetch, beside=beside)
    return SimpleNamespace(analytics=faked), ran


def test_what_no_filter_narrows_is_read_beside_the_weeks(monkeypatch):
    _asking(monkeypatch, lambda window: tiled({"a"} if window == WEEK else {"b"}))
    monkeypatch.setattr(scope, "reads_tile", lambda *args: True)
    mods, ran = _beside_mods()
    into: dict = {}
    now, before = org_overview._scopes(
        mods,
        PROJECT,
        "sessions",
        [MODEL],
        WEEK,
        BEFORE,
        beside=[lambda: ran.append("units"), lambda: ran.append("releases")],
        into=into,
    )
    assert (now, before) == ({"a"}, {"b"})
    # The week, the one before and the 14 days take their readers first. The
    # two beside them end before the row's own reads start.
    assert ran == [("at once", 3), ("beside", 2), "waited", "kept"]
    assert into == {"span": {"a", "b"}}


# Every project's row waited for its unfiltered count and release lookup
# before it said the filters keep too many units.
def test_a_refused_row_does_not_wait_for_what_is_read_beside_it(monkeypatch):
    def refuse(window):
        raise scope.ScopeUnavailable(scope.TOO_MANY)

    _asking(monkeypatch, refuse)
    monkeypatch.setattr(scope, "reads_tile", lambda *args: True)
    mods, ran = _beside_mods()
    with pytest.raises(scope.ScopeUnavailable):
        org_overview._scopes(
            mods,
            PROJECT,
            "sessions",
            [MODEL],
            WEEK,
            BEFORE,
            beside=[lambda: ran.append("units")],
        )
    assert ran == [("at once", 3), ("beside", 1)]


def _asking(monkeypatch, answer):
    asked = []

    def matching(project_id, unit, filters, window, limit=None):
        asked.append(window)
        return answer(window)

    monkeypatch.setattr(scope, "matching_unit_ids", matching)
    return asked


def test_the_page_joins_the_14_days_from_the_two_weeks_when_they_tile(
    reads, monkeypatch
):
    asked = _asking(
        monkeypatch, lambda window: tiled({"a"} if window == WEEK else {"b"})
    )
    monkeypatch.setattr(scope, "reads_tile", lambda *args: True)

    now, before = org_overview._scopes(None, PROJECT, "sessions", [MODEL], WEEK, BEFORE)

    assert (now, before) == ({"a"}, {"b"})
    assert asked == [WEEK, BEFORE]
    # The series, the card and the sparklines find the 14 days kept.
    assert real_matching("p1", "sessions", [MODEL], SPAN) == {"a", "b"}
    assert reads["picks"] == []


def test_the_page_reads_the_14_days_beside_the_weeks_when_they_do_not_tile(
    monkeypatch,
):
    asked = _asking(monkeypatch, lambda window: tiled({"a"}))
    monkeypatch.setattr(scope, "reads_tile", lambda *args: False)
    org_overview._scopes(None, PROJECT, "sessions", [MODEL], WEEK, BEFORE)
    assert asked == [WEEK, BEFORE, SPAN]

    # A compare window that is not the week before is never joined.
    told = []
    monkeypatch.setattr(scope, "reads_tile", lambda *args: told.append(1) or True)
    asked.clear()
    month = (WEEK[0] - timedelta(days=30), WEEK[0])
    org_overview._scopes(None, PROJECT, "sessions", [MODEL], WEEK, month)
    assert asked == [WEEK, month, SPAN]
    assert told == []


def test_weeks_that_turn_out_not_to_tile_read_the_14_days_after_them(
    monkeypatch,
):
    # Kept from before, without the mark: the 14 days are read after all.
    asked = _asking(monkeypatch, lambda window: scope.UnitIds({"a"}))
    monkeypatch.setattr(scope, "reads_tile", lambda *args: True)
    org_overview._scopes(None, PROJECT, "sessions", [MODEL], WEEK, BEFORE)
    assert asked == [WEEK, BEFORE, SPAN]


# ─── The lists and the card read lean ───────────────────────────────────────
def _reads_of(contexts, cards_read):
    def topic_rows(
        project,
        lens,
        *,
        window,
        compare,
        measure_id,
        unit_ids,
        filters=None,
        prev_unit_ids=None,
        _context=None,
    ):
        contexts[lens] = dict(_context or {})
        return []

    def cards(
        project,
        lens,
        *,
        window,
        compare,
        measure_id,
        unit_ids,
        filters,
    ):
        cards_read.append((unit_ids, filters))
        return {"hero_id": None, "cards": []}

    return SimpleNamespace(
        analytics=SimpleNamespace(topic_rows=topic_rows),
        changes=SimpleNamespace(cards=cards),
    )


@pytest.mark.parametrize(
    ("filters", "matching", "previous_ids"), [([MODEL], {"a"}, {"b"}), ([], None, None)]
)
def test_both_lists_and_the_card_read_lean(filters, matching, previous_ids):
    contexts, cards_read = {}, []
    mods = _reads_of(contexts, cards_read)

    calls, _ = org_overview._topic_reads(
        PROJECT,
        None,
        window=WEEK,
        compare="prev7",
        filters=filters,
        matching=matching,
        previous_ids=previous_ids,
        mods=mods,
        want_context={},
    )
    for name in ("want", "short", "card"):
        calls[name]()
    assert contexts["want"]["lean"] is True
    assert contexts["short"]["lean"] is True
    assert cards_read == [(matching, filters)]


@pytest.mark.django_db
def test_the_cards_read_their_list_lean(observe_project, monkeypatch):
    from tracer.services.topics import analytics, changes

    live(observe_project)
    contexts = []

    def topic_rows(project, lens, *, _context=None, **kwargs):
        contexts.append(dict(_context or {}))
        return []

    monkeypatch.setattr(analytics, "topic_rows", topic_rows)
    monkeypatch.setattr(
        analytics,
        "window_totals",
        lambda *args, **kwargs: {"matched": 1, "measure": 1.0, "counts": {}},
    )
    for unit_ids, filters in (({"s-0"}, [MODEL]), (None, [])):
        cache.clear()
        found = changes.cards(
            observe_project,
            "want",
            window=WEEK,
            compare="prev7",
            measure_id="resolution_rate",
            unit_ids=unit_ids,
            filters=filters,
        )
        assert found == {"hero_id": None, "cards": []}
    # Nothing filtered, the list is read ahead too (``_read_ahead``).
    assert [context.get("lean") for context in contexts] == [True] * 3


def test_a_rows_reads_all_start_at_once():
    seen = []

    def prefetch(calls, *, workers=None):
        seen.append((len(calls), workers))
        for call in calls:
            call()

    mods = SimpleNamespace(analytics=SimpleNamespace(prefetch=prefetch))
    calls = {name: (lambda name=name: name.upper()) for name in "abcdef"}

    assert org_overview._at_once(mods, calls) == {n: n.upper() for n in "abcdef"}
    assert seen == [(6, 6)]


# ─── Topics reading more units than the filter keeps ────────────────────────
@pytest.mark.django_db
def test_topics_reading_more_units_is_counted_only_past_the_matches(
    observe_project,
):
    live(observe_project)
    for index in range(4):
        org_tests._fact(observe_project, f"s-{index}", END - timedelta(hours=1 + index))
    pid = str(observe_project.id)

    with CaptureQueriesContext(connection) as queries:
        assert scope._read_more_than(pid, "sessions", WEEK, 2) is True
    [count] = [q["sql"] for q in queries.captured_queries if "COUNT(" in q["sql"]]
    assert "LIMIT 3" in count
    assert scope._read_more_than(pid, "sessions", WEEK, 4) is False
