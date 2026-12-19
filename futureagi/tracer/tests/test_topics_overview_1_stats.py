"""Topics' small statistics (tracer/services/topics/stats.py): Fisher's
exact p, Benjamini–Hochberg q-values, the Wilson interval and the rule that
decides whether a rate moved enough to show as a change; and how many of a
request's reads run at once (analytics.prefetch)."""

from __future__ import annotations

import math
import types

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
    monkeypatch.setattr(analytics, "_READERS", analytics._Slots(100))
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
    assert analytics._READERS.free == 100


def test_reads_at_once_read_in_turn_when_the_process_has_no_reader_left(
    monkeypatch,
):
    """Taking a reader never waits: with every reader of the process taken
    (or a limit of 0), a read reads its parts in the caller's thread, one
    after another, and starts no thread."""
    import threading

    from tracer.services.topics import analytics

    monkeypatch.setattr(analytics, "_READERS", analytics._Slots(0))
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

    monkeypatch.setattr(analytics, "_READERS", analytics._Slots(1))
    # Another request holds the process's only reader...
    assert analytics._READERS.take(1) == 1
    ran: list = []

    def first():
        ran.append(threading.current_thread().name)
        # ... and is done with it.
        analytics._READERS.give(1)

    def later():
        ran.append(threading.current_thread().name)
        time.sleep(0.05)

    analytics.prefetch([first, later, later, later])

    assert ran[0] == threading.current_thread().name
    assert len(ran) == 4
    assert "topics-reader" in ran
    assert analytics._READERS.free == 1


def test_a_read_at_once_waits_for_a_late_reader_only_so_long(monkeypatch):
    """A reader still reading past PREFETCH_WAIT_S is left to finish: the
    caller goes on (and reads what it has not got by itself), and the late
    reader keeps its place in the process's limit until it is done."""
    import threading
    import time

    from tracer.services.topics import analytics

    monkeypatch.setattr(analytics, "PREFETCH_WAIT_S", 0.2)
    monkeypatch.setattr(analytics, "_READERS", analytics._Slots(2))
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
        assert analytics._READERS.free == 1
    finally:
        release.set()
    deadline = time.monotonic() + 5
    while analytics._READERS.free != 2 and time.monotonic() < deadline:
        time.sleep(0.01)
    assert analytics._READERS.free == 2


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
    monkeypatch.setattr(analytics, "_READERS", analytics._Slots(limit))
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
    assert analytics._READERS.free == limit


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


def test_a_part_short_of_shared_memory_is_read_once_more(monkeypatch):
    """A page part or a project's topics that met the database short of
    shared memory are read once more; any other failure empties them at
    once, and a second shortage too."""
    from tracer.services.topics import org_overview, topic_detail

    monkeypatch.setattr(topic_detail, "RETRY_PAUSE_S", 0)
    monkeypatch.setattr(org_overview, "RETRY_PAUSE_S", 0)
    calls: list = []

    def once_short():
        calls.append(1)
        if len(calls) == 1:
            raise _short_of_shared_memory()
        return "read"

    def always_short():
        calls.append(1)
        raise _short_of_shared_memory()

    def broken():
        calls.append(1)
        raise ValueError("bad")

    assert topic_detail._safe("part", "empty", once_short) == "read"
    assert len(calls) == 2
    for fn in (always_short, broken):
        calls.clear()
        assert topic_detail._safe("part", "empty", fn) == "empty"
        assert len(calls) == (2 if fn is always_short else 1)

    project = types.SimpleNamespace(id="p1")
    calls.clear()
    assert org_overview._guarded(project, once_short)() == "read"
    assert len(calls) == 2
    calls.clear()
    assert org_overview._guarded(project, broken)() is org_overview._UNREAD
    assert len(calls) == 1


def test_the_process_reader_limit_comes_from_settings(settings, monkeypatch):
    from tracer.services.topics import analytics

    settings.TOPICS_READER_CONNECTIONS = 7
    monkeypatch.setattr(analytics, "_READERS", None)
    assert analytics.reader_limit() == 7
    assert analytics._readers().free == 7

    settings.TOPICS_READER_CONNECTIONS = 0
    assert analytics.reader_limit() == 0


@pytest.mark.parametrize(
    "environ,expected",
    [
        ({}, 32),
        ({"GRANIAN_WORKERS": "2"}, 16),
        ({"GRANIAN_WORKERS": "4"}, 8),
        ({"GRANIAN_WORKERS": "64"}, 2),
        ({"GRANIAN_WORKERS": "two"}, 32),
        ({"GRANIAN_WORKERS": "2", "TOPICS_READER_CONNECTIONS": "5"}, 5),
        ({"TOPICS_READER_CONNECTIONS": "0"}, 0),
    ],
)
def test_the_web_workers_share_the_default_reader_limit(environ, expected):
    from tfc.settings.settings import _topics_reader_connections

    assert _topics_reader_connections(environ) == expected
