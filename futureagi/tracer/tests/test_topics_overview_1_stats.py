"""Topics' small statistics (tracer/services/topics/stats.py): Fisher's
exact p, Benjamini–Hochberg q-values, the Wilson interval and the rule that
decides whether a rate moved enough to show as a change; and how many of a
request's reads run at once (analytics.prefetch)."""

from __future__ import annotations

import functools
import math
import types
from datetime import UTC, datetime, timedelta

import pytest
from scipy.stats import fisher_exact

from tracer.services.topics import stats


# ── fisher_p ─────────────────────────────────────────────────────────────────
@pytest.mark.parametrize(
    "k1,n1,k2,n2",
    [(61, 100, 92, 100), (3, 40, 9, 41), (0, 30, 0, 30), (30, 30, 1, 30)],
)
def test_fisher_p_matches_scipy(k1, n1, k2, n2):
    _, expected = fisher_exact([[k1, n1 - k1], [k2, n2 - k2]], alternative="two-sided")
    assert stats.fisher_p(k1, n1, k2, n2) == pytest.approx(expected)


def test_fisher_p_is_one_without_units():
    assert stats.fisher_p(0, 0, 4, 10) == 1.0
    assert stats.fisher_p(4, 10, 0, 0) == 1.0


def test_fisher_p_keeps_counts_inside_their_totals():
    # A count above its total is read as the total, never a negative cell.
    assert stats.fisher_p(12, 10, 5, 10) == pytest.approx(stats.fisher_p(10, 10, 5, 10))


# ── bh ───────────────────────────────────────────────────────────────────────
def test_bh_keeps_the_input_order_and_is_monotone():
    pvalues = [0.04, 0.001, 0.03, 0.5, 0.02]
    q = stats.bh(pvalues)
    assert len(q) == len(pvalues)
    # By hand: sorted p 0.001, 0.02, 0.03, 0.04, 0.5 → 0.005, 0.05, 0.05, 0.05, 0.5.
    assert q == pytest.approx([0.05, 0.005, 0.05, 0.5, 0.05])
    order = sorted(range(len(pvalues)), key=lambda i: pvalues[i])
    ranked = [q[i] for i in order]
    assert ranked == sorted(ranked)


def test_bh_caps_at_one_and_handles_empty_and_missing():
    assert stats.bh([]) == []
    assert stats.bh([0.9, 0.95]) == pytest.approx([0.95, 0.95])
    assert max(stats.bh([0.8, float("nan"), 0.99])) <= 1.0


# ── wilson ───────────────────────────────────────────────────────────────────
def test_wilson_bounds_hold_the_rate():
    lo, hi = stats.wilson(61, 100)
    assert 0.0 <= lo < 0.61 < hi <= 1.0
    assert lo == pytest.approx(0.5122, abs=1e-3)
    assert hi == pytest.approx(0.6998, abs=1e-3)


def test_wilson_edges():
    assert stats.wilson(0, 0) == (0.0, 1.0)
    lo, hi = stats.wilson(0, 20)
    assert lo == 0.0 and 0.0 < hi < 0.2
    lo, hi = stats.wilson(20, 20)
    assert hi == 1.0 and 0.8 < lo < 1.0
    narrow = stats.wilson(50, 100, z=1.0)
    wide = stats.wilson(50, 100, z=2.58)
    assert (narrow[1] - narrow[0]) < (wide[1] - wide[0])


# ── significant_rate_change ─────────────────────────────────────────────────
def test_a_big_change_on_enough_units_is_significant():
    assert stats.significant_rate_change(61, 100, 92, 100) is True


def test_too_few_units_on_either_side_is_not():
    assert stats.significant_rate_change(10, 29, 28, 29) is False
    assert stats.significant_rate_change(18, 30, 29, 30, min_n=30) is True
    assert stats.significant_rate_change(10, 30, 28, 29) is False


def test_a_change_under_min_points_is_not():
    # 4 points on a huge sample: tiny p, but under 5 points.
    assert stats.significant_rate_change(5600, 10000, 6000, 10000) is False
    assert stats.significant_rate_change(5500, 10000, 6000, 10000) is True
    assert (
        stats.significant_rate_change(5700, 10000, 6000, 10000, min_points=0.03) is True
    )


def test_a_given_q_replaces_the_p():
    assert stats.significant_rate_change(61, 100, 92, 100, q=0.2) is False
    assert stats.significant_rate_change(40, 100, 48, 100, q=0.05) is True
    assert not math.isnan(stats.fisher_p(40, 100, 48, 100))


def test_a_table_tested_again_is_the_same_p():
    first = stats.fisher_p(17, 120, 40, 130)
    assert stats.fisher_p(17, 120, 40, 130) == first
    _, expected = fisher_exact([[17, 103], [40, 90]], alternative="two-sided")
    assert first == pytest.approx(expected)


# ── Reads at once ────────────────────────────────────────────────────────────
def _readers_alive() -> int:
    import threading

    return sum(1 for thread in threading.enumerate() if thread.name == "topics-reader")


def test_nested_reads_at_once_share_one_budget(monkeypatch):
    """However deep reads at once nest, one request's reader threads stay
    within the budget (the request's own thread reads beside them): a
    nested read that finds none left reads its parts one after another,
    and every part still runs."""
    import threading
    import time

    from tracer.services.topics import analytics

    monkeypatch.setattr(analytics, "PREFETCH_BUDGET", 3)
    readers = analytics._Slots(100)
    monkeypatch.setattr(analytics, "_readers", lambda: readers)
    lock = threading.Lock()
    seen = {"running": 0, "most": 0, "done": 0, "readers": 0}

    def part():
        with lock:
            seen["running"] += 1
            seen["most"] = max(seen["most"], seen["running"])
            seen["readers"] = max(seen["readers"], _readers_alive())
        time.sleep(0.05)
        with lock:
            seen["running"] -= 1
            seen["done"] += 1

    def parent():
        analytics.prefetch([part, part, part])

    analytics.prefetch([parent, parent, parent])

    assert seen["done"] == 9
    assert seen["readers"] <= 3
    assert seen["most"] <= 3 + 1
    # The budget is the request's: none of it is left held.
    assert analytics._prefetch_slots.get() is None
    assert readers.free == 100


def test_reads_at_once_read_in_turn_when_the_process_has_no_reader_left(
    monkeypatch,
):
    """Taking a reader never waits: with every reader of the process taken
    (or a limit of 0), a read reads its parts in the caller's thread, one
    after another, and starts no thread."""
    import threading

    from tracer.services.topics import analytics

    readers = analytics._Slots(0)
    monkeypatch.setattr(analytics, "_readers", lambda: readers)
    seen = []

    def part():
        seen.append((threading.get_ident(), _readers_alive()))

    analytics.prefetch([part, part, part, part])

    assert seen == [(threading.get_ident(), 0)] * 4


def test_a_read_in_turn_takes_a_reader_that_comes_free(monkeypatch):
    """A read that started with no reader free starts one as soon as one
    comes free, rather than reading all its other parts in turn."""
    import threading
    import time

    from tracer.services.topics import analytics

    readers = analytics._Slots(1)
    monkeypatch.setattr(analytics, "_readers", lambda: readers)
    # Another request holds the process's only reader...
    assert readers.take(1) == 1
    ran: list = []

    def first():
        ran.append(threading.current_thread().name)
        # ... and is done with it.
        readers.give(1)

    def later():
        ran.append(threading.current_thread().name)
        time.sleep(0.05)

    analytics.prefetch([first, later, later, later])

    assert ran[0] == threading.current_thread().name
    assert len(ran) == 4
    assert "topics-reader" in ran
    assert readers.free == 1


def test_a_read_at_once_waits_for_a_late_reader_only_so_long(monkeypatch):
    """A reader still reading past PREFETCH_WAIT_S is left to finish: the
    caller goes on (and reads what it has not got by itself), and the late
    reader keeps its place in the process's limit until it is done."""
    import threading
    import time

    from tracer.services.topics import analytics

    monkeypatch.setattr(analytics, "PREFETCH_WAIT_S", 0.2)
    readers = analytics._Slots(2)
    monkeypatch.setattr(analytics, "_readers", lambda: readers)
    caller = threading.get_ident()
    taken = threading.Event()
    release = threading.Event()

    def part():
        if threading.get_ident() == caller:
            # Let the reader take the other part first.
            taken.wait(2)
        else:
            taken.set()
            release.wait(10)

    started = time.monotonic()
    analytics.prefetch([part, part])
    waited = time.monotonic() - started

    try:
        assert taken.is_set()
        assert waited < 2
        assert readers.free == 1
    finally:
        release.set()
    deadline = time.monotonic() + 5
    while readers.free != 2 and time.monotonic() < deadline:
        time.sleep(0.01)
    assert readers.free == 2


@pytest.fixture
def beside_readers(monkeypatch):
    """``analytics.beside`` with two of the process's readers free, and an
    event its calls may wait on (set at the end)."""
    import threading

    from tracer.services.topics import analytics

    state = types.SimpleNamespace(
        readers=analytics._Slots(2), release=threading.Event(), analytics=analytics
    )
    monkeypatch.setattr(analytics, "_readers", lambda: state.readers)
    yield state
    state.release.set()


def _until(held, seconds=5):
    import time

    deadline = time.monotonic() + seconds
    while not held() and time.monotonic() < deadline:
        time.sleep(0.01)
    return held()


def test_a_page_is_read_once_whatever_the_read_beside_it_does(beside_readers):
    """A page read beside its release marks ran in either thread, and once
    more when the marks' reader was late. It runs once, in the request's own
    thread, and does not wait for the marks to end."""
    import threading
    import time

    from tracer.views.topics._common import read_beside

    started = threading.Event()
    ran = []

    def marks():
        ran.append(("marks", threading.current_thread().name))
        started.set()
        beside_readers.release.wait(10)

    def page():
        assert started.wait(5)
        ran.append(("page", threading.get_ident()))
        return "page"

    begun = time.monotonic()
    assert read_beside(page, marks) == "page"
    assert time.monotonic() - begun < 5
    assert ran == [("marks", "topics-reader"), ("page", threading.get_ident())]
    # The late reader keeps its place in the limit until it is done.
    assert beside_readers.readers.free == 1
    beside_readers.release.set()
    assert _until(lambda: beside_readers.readers.free == 2)
    assert beside_readers.analytics._prefetch_slots.get() is None


def test_a_refused_filter_answers_without_the_read_beside_it(beside_readers):
    """A refused filter waited for the read started beside it, and ran it
    after the refusal when no reader was free."""
    import threading

    from tracer.services.topics import scope
    from tracer.views.topics._common import read_beside

    analytics = beside_readers.analytics
    started = threading.Event()
    ran = []

    def first():
        ran.append("first")
        started.set()
        beside_readers.release.wait(10)

    def ahead():
        # The reader has none left to share these with: one after another.
        analytics.prefetch([first, lambda: ran.append("second")])
        ran.append("after them")

    def refused():
        assert started.wait(5)
        raise scope.ScopeUnavailable(scope.TOO_MANY)

    beside_readers.readers.take(1)
    with pytest.raises(scope.ScopeUnavailable):
        read_beside(refused, ahead)
    assert ran == ["first"]
    # What was under way ends; what had not begun is not started for it.
    beside_readers.release.set()
    assert _until(lambda: beside_readers.readers.free == 1)
    assert ran == ["first"]

    # No reader free: the read beside does not run at all.
    beside_readers.readers.take(1)
    ran.clear()
    started.set()
    with pytest.raises(scope.ScopeUnavailable):
        read_beside(refused, ahead)
    assert ran == []


# ``prefetch`` left the calls it had not started out, and the release reads
# then ran each of those themselves, in turn: up to ten releases of a large
# topic, for a page that had already been refused.
@pytest.mark.parametrize("readers", [1, 2])
@pytest.mark.parametrize("releases", [1, 10])
def test_a_refused_filter_leaves_the_release_reads_out(
    beside_readers, monkeypatch, readers, releases
):
    import threading

    from tracer.services.topics import release_attribution, scope
    from tracer.views.topics._common import read_beside

    analytics = beside_readers.analytics
    beside_readers.readers.take(2 - readers)
    refused_at = threading.Event()
    ran, kept = [], []

    def sides(index):
        ran.append(index)
        beside_readers.release.wait(10)

    def marks():
        # The filter is refused while these are being told apart.
        refused_at.wait(5) if releases == 1 else None
        kept.append(
            release_attribution._at_once(
                {i: (lambda i=i: sides(i)) for i in range(releases)}
            )
        )

    def refused():
        assert releases == 1 or _until(lambda: len(ran) >= 1)
        raise scope.ScopeUnavailable(scope.TOO_MANY)

    with pytest.raises(scope.ScopeUnavailable):
        read_beside(refused, marks)
    refused_at.set()
    under_way = len(ran)
    beside_readers.release.set()
    assert _until(lambda: beside_readers.readers.free == readers)
    # Those under way end, no other is started, and nothing is answered (nor
    # kept) from the few that ran.
    assert under_way <= readers
    assert len(ran) <= readers and (releases > 1 or ran == [])
    assert kept == []
    assert analytics._prefetch_slots.get() is None


def test_a_refused_filter_leaves_the_other_weeks_out(beside_readers, monkeypatch):
    """The Topics list starts its compare week and its 14 days beside the
    week's own read; the 14 days are read as two weeks."""
    from tracer.services.topics import scope
    from tracer.views.topics._common import read_beside

    end = datetime(2026, 12, 8, 9, tzinfo=UTC)
    window = (end - timedelta(days=14), end)
    ran = []

    def week(project_id, unit, filters, part, **kwargs):
        ran.append(part)
        beside_readers.release.wait(10)
        return scope.UnitIds()

    monkeypatch.setattr(scope, "reads_tile", lambda *args: True)
    monkeypatch.setattr(scope, "matching_unit_ids", week)

    def refused():
        assert _until(lambda: len(ran) >= 1)
        raise scope.ScopeUnavailable(scope.TOO_MANY)

    def ahead():
        scope._read_in_weeks("p", "sessions", [{}], window)

    beside_readers.readers.take(1)
    with pytest.raises(scope.ScopeUnavailable):
        read_beside(refused, ahead)
    beside_readers.release.set()
    assert _until(lambda: beside_readers.readers.free == 1)
    assert ran == [(end - timedelta(days=7), end)]


def test_a_body_may_start_reads_later_and_wait_for_them(beside_readers):
    analytics = beside_readers.analytics
    ran = []

    def slow():
        beside_readers.release.wait(0.05)
        ran.append("slow")

    def broken():
        raise ValueError("bad")

    with analytics.beside() as ahead:
        assert beside_readers.readers.free == 2
        # A third finds no reader left: it is not run.
        ahead.start(slow, broken, lambda: ran.append("third"))
        ahead.wait()
        assert ran == ["slow"]
    assert _until(lambda: beside_readers.readers.free == 2)


@pytest.mark.django_db
def test_nothing_is_read_beside_a_page_inside_a_transaction(beside_readers):
    # Another connection could not see the transaction's rows.
    from tracer.views.topics._common import read_beside

    ran = []
    assert read_beside(lambda: "page", lambda: ran.append("marks")) == "page"
    assert ran == [] and beside_readers.readers.free == 2


@pytest.mark.django_db
def test_many_requests_reading_at_once_stay_within_the_process_limit(monkeypatch):
    """Twelve requests read at once, each reading its parts at once two deep
    as a busy page does, every part a database read. The connections their
    readers open together never pass the process's limit (the rest read in
    turn), every part still reads, and every connection a reader opened is
    closed by the time the read that started it returns."""
    import threading

    from django.db import connections
    from django.db.backends.signals import connection_created

    from tracer.services.topics import analytics

    limit = 4
    readers = analytics._Slots(limit)
    monkeypatch.setattr(analytics, "_readers", lambda: readers)
    lock = threading.Lock()
    opened: list = []
    seen = {"most": 0, "parts": 0, "requests": 0}
    errors: list = []

    def on_open(sender, connection, **kwargs):
        if threading.current_thread().name != "topics-reader":
            return
        with lock:
            opened.append(connection)
            open_now = sum(1 for wrapper in opened if wrapper.connection is not None)
            seen["most"] = max(seen["most"], open_now)

    def leaf():
        with connections["default"].cursor() as cursor:
            cursor.execute("SELECT pg_sleep(0.02)")
        with lock:
            seen["parts"] += 1

    def part():
        analytics.prefetch([leaf, leaf, leaf])

    def request():
        try:
            analytics.prefetch([part, part, part, part])
            with lock:
                seen["requests"] += 1
        except Exception as exc:  # noqa: BLE001 - reported below
            errors.append(exc)
        finally:
            # As Django does when a request ends.
            connections.close_all()

    connection_created.connect(on_open, weak=False)
    try:
        requests = [threading.Thread(target=request) for _ in range(12)]
        for thread in requests:
            thread.start()
        for thread in requests:
            thread.join(60)
    finally:
        connection_created.disconnect(on_open)

    assert errors == []
    assert seen["requests"] == 12
    assert seen["parts"] == 12 * 4 * 3
    assert opened, "no reader opened a connection"
    assert seen["most"] <= limit
    assert [wrapper for wrapper in opened if wrapper.connection is not None] == []
    assert readers.free == limit


def test_scipy_is_imported_once_in_a_thread_of_its_own(monkeypatch):
    """A Topics read starts scipy's import beside it, once per process, so
    the first test of a table does not wait for it."""
    import threading

    monkeypatch.setattr(stats, "_WARM", {"started": False})
    imported: list = []
    done = threading.Event()

    def fake_import():
        imported.append(threading.current_thread().name)
        done.set()

    monkeypatch.setattr(stats, "_import_scipy", fake_import)
    stats.warm()
    stats.warm()
    assert done.wait(5)
    assert imported == ["topics-scipy"]


def test_the_fisher_test_reads_scipy_once_imported():
    assert stats._fisher_exact() is fisher_exact
    assert stats._fisher_exact() is fisher_exact


def _short_of_shared_memory():
    """The error Django raises when Postgres has no shared memory left for a
    parallel query, as the live stack's reads met it."""
    import psycopg
    from django.db.utils import OperationalError

    try:
        try:
            raise psycopg.errors.DiskFull("could not resize shared memory segment")
        except psycopg.Error as exc:
            raise OperationalError(str(exc)) from exc
    except OperationalError as wrapped:
        return wrapped


def test_a_read_short_of_shared_memory_is_known_from_other_failures():
    from django.db.utils import OperationalError

    from tracer.services.topics import analytics

    assert analytics.short_of_memory(_short_of_shared_memory())
    assert not analytics.short_of_memory(OperationalError("connection closed"))
    assert not analytics.short_of_memory(ValueError("bad"))
    assert not analytics.short_of_memory(None)


def test_a_part_that_still_fails_is_left_out_at_once():
    """A query short of shared memory is read again where it failed, with
    parallel workers off (``pg_memory``, test_topics_pg_memory.py). A page
    part or a project's topics that still fail are left out at once, with
    no second read after a pause."""
    from tracer.services.topics import org_overview, topic_detail

    calls: list = []

    def short():
        calls.append(1)
        raise _short_of_shared_memory()

    def broken():
        calls.append(1)
        raise ValueError("bad")

    for fn in (short, broken):
        calls.clear()
        assert topic_detail._safe("part", "empty", fn) == "empty"
        assert len(calls) == 1

    project = types.SimpleNamespace(id="p1")
    for fn in (short, broken):
        calls.clear()
        assert org_overview._guarded(project, fn)() is org_overview._UNREAD
        assert len(calls) == 1


def test_the_process_reader_limit_comes_from_settings(settings, monkeypatch):
    from tracer.services.topics import analytics

    settings.TOPICS_READER_CONNECTIONS = 7
    # A process that has not sized its readers yet; the one before is kept.
    fresh = functools.cache(analytics._process_readers.__wrapped__)
    monkeypatch.setattr(analytics, "_process_readers", fresh)
    assert analytics.reader_limit() == 7
    assert analytics._readers().free == 7

    settings.TOPICS_READER_CONNECTIONS = 0
    assert analytics.reader_limit() == 0


# One cold filtered page took all twelve readers of a process that shares its
# connections with seven others: the next page read its parts in turn.
@pytest.mark.parametrize(
    "process, one", [(0, 0), (1, 1), (2, 2), (4, 3), (12, 8), (16, 11), (32, 16)]
)
def test_one_request_leaves_the_next_some_of_the_process_readers(
    settings, monkeypatch, process, one
):
    from tracer.services.topics import analytics

    settings.TOPICS_READER_CONNECTIONS = process
    readers = analytics._Slots(process)
    monkeypatch.setattr(analytics, "_readers", lambda: readers)
    assert analytics.request_limit() == one
    with analytics._request_budget() as first:
        assert first.take(process) == one
        # The same one for every read at once inside it.
        with analytics._request_budget() as nested:
            assert nested is first
    assert analytics._prefetch_slots.get() is None


@pytest.mark.parametrize(
    "environ,expected",
    [
        ({}, 32),
        ({"GRANIAN_WORKERS": "2"}, 16),
        # Four or eight web processes had 8 or 4 each: too few for a filtered
        # topic page or All projects to read within its 10 s.
        ({"GRANIAN_WORKERS": "4"}, 12),
        ({"GRANIAN_WORKERS": "8"}, 12),
        ({"GRANIAN_WORKERS": "16"}, 6),
        ({"GRANIAN_WORKERS": "64"}, 2),
        ({"GRANIAN_WORKERS": "two"}, 32),
        ({"GRANIAN_WORKERS": "2", "TOPICS_READER_CONNECTIONS": "5"}, 5),
        ({"GRANIAN_WORKERS": "16", "TOPICS_READER_CONNECTIONS": "24"}, 24),
        ({"TOPICS_READER_CONNECTIONS": "0"}, 0),
    ],
)
def test_the_web_workers_share_the_default_reader_limit(environ, expected):
    from tfc.settings.settings import _topics_reader_connections

    assert _topics_reader_connections(environ) == expected


def test_the_default_readers_of_one_container_stay_a_share_of_postgres():
    from tfc.settings.settings import _topics_reader_connections

    for workers in range(1, 49):
        each = _topics_reader_connections({"GRANIAN_WORKERS": str(workers)})
        # A third of the 300 connections the shipped Postgres allows.
        assert workers * each <= 96
