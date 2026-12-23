"""All projects' counts first (E21 ``part=counts``), and one read of a
filter's units however many requests ask for it at once.

Under a new filter the page asks for its counts beside the full read: every
row's numbers (its units, the week before, its bars, how its conversations
ended, its rate and change) without its topics, the shared topics or the
movers. The two requests read the filter's units once between them: a
request asking what another is reading waits for that answer
(``scope.matching_unit_ids``). The analytics are stand-ins, as in the page's
own tests; the facts are real rows.
"""

from __future__ import annotations

import threading
import time
import uuid
from datetime import timedelta
from typing import Any

import pytest
from django.core.cache import cache

from tracer.services import instant_eval_rows as rows_service
from tracer.services.topics import analytics, scope
from tracer.tests import test_topics_filters_org_filtered_read as filtered_tests
from tracer.tests import test_topics_filters_split_2_scope as scope_tests
from tracer.tests import test_topics_org_admin_1_org_overview as org_tests
from tracer.tests._topics import live

# The page's routes, fixtures and stand-ins, as its own tests use them.
urlpatterns = org_tests.urlpatterns
_keep_service_state = org_tests._keep_service_state
topics_on = org_tests.topics_on
fake = org_tests.fake
counted = filtered_tests.counted
reads = scope_tests.reads
END = org_tests.END
URL = org_tests.URL
_fact = org_tests._fact
_result = org_tests._result
_row = org_tests._row
_card = filtered_tests._card
_filtered = filtered_tests._filtered
query = org_tests.query
START_END = filtered_tests.START_END
PREVIOUS = filtered_tests.PREVIOUS
SPAN = filtered_tests.SPAN
MODEL = scope_tests.MODEL
WINDOW = scope_tests.WINDOW

# The numbers a row shows, the same in the counts and the full read.
NUMBERS = (
    "matched",
    "sessions",
    "sessions_all",
    "previous_sessions",
    "daily",
    "outcomes",
    "measure",
)


pytestmark = [pytest.mark.django_db, pytest.mark.urls(__name__)]


def _keeping(ids: set[str]):
    """The filter read, answering ``ids`` under any filter."""

    def matching(project_id, unit, filters, window, limit=None):
        return set(ids) if filters else None

    return matching


# ─── The counts ──────────────────────────────────────────────────────────────
def test_the_counts_are_the_full_rows_numbers_without_their_topics(
    auth_client, observe_project, counted, monkeypatch
):
    live(observe_project)
    for index in range(3):
        _fact(observe_project, f"s-{index}", END - timedelta(hours=1 + index))
    _fact(observe_project, "s-old", END - timedelta(days=8))
    project_id = str(observe_project.id)
    counted.card_sets[project_id] = _card()
    counted.rows[(project_id, "want")] = [
        _row(uuid.uuid4(), "Refund status", 400, chips=("new",))
    ]
    asked = []

    def matching(project_id, unit, filters, window, limit=None):
        asked.append(window)
        return {"s-0", "s-1", "s-old"} if filters else None

    monkeypatch.setattr(scope, "matching_unit_ids", matching)

    counts = _result(auth_client.get(URL, _filtered(part="counts")))

    # The window and the week before only: no topic, card or 14 days read.
    assert sorted(asked) == sorted([START_END, PREVIOUS])
    assert counted.cards_calls == 0
    assert counted.topic_rows_calls == []
    [row] = counts["projects"]
    assert (row["sessions"], row["sessions_all"]) == (2, 3)
    assert row["previous_sessions"] == 1
    assert row["matched"] is True
    assert row["worth_a_look"] is None
    assert row["new_topics"] is None
    assert row["suggested"] is None
    assert counts["total"] == {"sessions": 3, "matched_sessions": 2}
    assert counts["shared_topics"] == []
    assert counts["movers"] == []

    full = _result(auth_client.get(URL, _filtered()))

    [full_row] = full["projects"]
    painted = {name: row[name] for name in NUMBERS}
    assert {name: full_row[name] for name in NUMBERS} == painted
    assert full["total"] == counts["total"]
    assert full_row["worth_a_look"]["text"] == "Refund status dropped"
    assert full_row["new_topics"] == 1
    assert SPAN in asked


def test_a_project_the_filters_match_nothing_in_says_no_match_in_the_counts(
    auth_client, observe_project, counted, monkeypatch
):
    live(observe_project)
    _fact(observe_project, "s-0", END - timedelta(hours=1))
    monkeypatch.setattr(scope, "matching_unit_ids", _keeping(set()))

    [row] = _result(auth_client.get(URL, _filtered(part="counts")))["projects"]

    assert row["matched"] is False
    assert (row["sessions"], row["sessions_all"]) == (0, 1)


class SharedStamped(filtered_tests.StampedOverview):
    """The stamped analytics with the real shared reads, kept in the cache
    as the page's reads keep them."""

    shared_read = staticmethod(analytics.shared_read)


def test_a_session_landing_between_the_counts_and_the_full_read_moves_no_number(
    auth_client, observe_project, fake, monkeypatch
):
    overview = filtered_tests._stand_in(monkeypatch, SharedStamped())
    live(observe_project)
    for index in range(3):
        _fact(observe_project, f"s-{index}", END - timedelta(hours=1 + index))
    overview.totals = {
        START_END: filtered_tests._totals(2, 1),
        PREVIOUS: filtered_tests._totals(1, 1),
    }
    monkeypatch.setattr(scope, "matching_unit_ids", _keeping({"s-0", "s-1"}))

    counts = _result(auth_client.get(URL, _filtered(part="counts")))
    # Live ingest: a session lands before the full read.
    _fact(observe_project, "s-late", END - timedelta(minutes=30))
    full = _result(auth_client.get(URL, _filtered()))

    # The week's units before any filter are counted once, under the lens's
    # stamp, as the matched units are: the header says the same "2 of 3".
    [painted], [row] = counts["projects"], full["projects"]
    assert (painted["sessions"], painted["sessions_all"]) == (2, 3)
    assert {name: row[name] for name in NUMBERS} == {
        name: painted[name] for name in NUMBERS
    }
    assert full["total"] == counts["total"] == {"sessions": 3, "matched_sessions": 2}


def test_a_full_answer_kept_answers_the_counts_and_never_the_reverse(
    auth_client, observe_project, counted, monkeypatch
):
    live(observe_project)
    _fact(observe_project, "s-0", END - timedelta(hours=1))
    counted.card_sets[str(observe_project.id)] = _card()
    monkeypatch.setattr(scope, "matching_unit_ids", _keeping({"s-0"}))

    # The counts first: kept as counts, never as the page.
    counts = _result(auth_client.get(URL, _filtered(part="counts")))
    assert counts["projects"][0]["worth_a_look"] is None
    full = _result(auth_client.get(URL, _filtered()))
    assert full["projects"][0]["worth_a_look"]["text"] == "Refund status dropped"
    assert counted.cards_calls == 1

    # The page kept (the read ahead keeps it too) answers the counts at once.
    cache.clear()
    full = _result(auth_client.get(URL, _filtered()))
    again = _result(auth_client.get(URL, _filtered(part="counts")))
    assert again == full
    assert counted.cards_calls == 2


def test_an_unknown_part_is_refused(auth_client, observe_project, fake):
    live(observe_project)
    response = auth_client.get(URL, query(part="topics"))
    assert response.status_code == 400


# ─── One read of a filter's units at a time ──────────────────────────────────
def _key() -> str:
    """The cache key of the question the threads below ask."""
    start = scope._floor_minute(WINDOW[0])
    end = scope._ceil_minute(WINDOW[1])
    return scope._cache_key("p1", "traces", [MODEL], start, end, None)


def _in_thread(answers: dict, name: str) -> threading.Thread:
    def run() -> None:
        try:
            answers[name] = scope.matching_unit_ids("p1", "traces", [MODEL], WINDOW)
        except Exception as exc:  # noqa: BLE001 - checked by the test
            answers[name] = exc

    thread = threading.Thread(target=run)
    thread.start()
    return thread


@pytest.fixture
def held(reads, monkeypatch):
    """The Observe read held open until the test lets it go, and each
    request that waits for another's read."""
    state: dict[str, Any] = {
        "started": threading.Event(),
        "release": threading.Event(),
        "waits": [],
        "fail": None,
    }
    fake_pick = rows_service.pick_rows

    def pick(*args, **kwargs):
        state["started"].set()
        assert state["release"].wait(5)
        if state["fail"] is not None:
            raise state["fail"]
        return fake_pick(*args, **kwargs)

    real_wait = scope._wait_for

    def wait_for(key, deadline):
        state["waits"].append(key)
        return real_wait(key, deadline)

    monkeypatch.setattr(rows_service, "pick_rows", pick)
    monkeypatch.setattr(scope, "_wait_for", wait_for)
    monkeypatch.setattr(scope, "READ_POLL_S", 0.01)
    return state


def _second_waits(held) -> None:
    deadline = time.monotonic() + 5
    while not held["waits"] and time.monotonic() < deadline:
        time.sleep(0.01)
    assert held["waits"], "the second request read for itself"


def test_a_second_request_waits_for_the_read_under_way_not_reading_again(reads, held):
    reads["ids"] = ["t-1", "t-2"]
    answers: dict = {}
    first = _in_thread(answers, "first")
    assert held["started"].wait(5)
    second = _in_thread(answers, "second")
    _second_waits(held)
    held["release"].set()
    first.join(5)
    second.join(5)

    assert answers["first"] == answers["second"] == {"t-1", "t-2"}
    assert len(reads["picks"]) == 1
    # Nothing is left marked as under way.
    [key] = held["waits"]
    assert cache.get(f"{key}:running") is None


def test_a_refused_read_refuses_the_requests_waiting_for_it(reads, held):
    held["fail"] = TimeoutError()
    answers: dict = {}
    first = _in_thread(answers, "first")
    assert held["started"].wait(5)
    second = _in_thread(answers, "second")
    _second_waits(held)
    held["release"].set()
    first.join(5)
    second.join(5)

    for name in ("first", "second"):
        assert isinstance(answers[name], scope.ScopeUnavailable)
        assert str(answers[name]) == scope.TOO_SLOW
    assert reads["picks"] == []


def test_a_read_that_keeps_nothing_is_read_again_by_the_one_waiting(
    reads, held, monkeypatch
):
    # Too many to keep: the second request can only read them itself.
    monkeypatch.setattr(scope, "CACHE_MAX_BYTES", 16)
    reads["ids"] = [f"t-{i}" for i in range(scope.CACHE_MAX_IDS + 1)]
    # An earlier read's refusal, still kept: not this read's.
    cache.set(f"{_key()}:refused", scope.TOO_SLOW, 60)
    answers: dict = {}
    first = _in_thread(answers, "first")
    assert held["started"].wait(5)
    second = _in_thread(answers, "second")
    _second_waits(held)
    held["release"].set()
    first.join(5)
    second.join(5)

    assert answers["first"] == answers["second"] == set(reads["ids"])
    assert len(reads["picks"]) == 2


def test_a_filter_whose_reader_was_killed_is_read_once_by_those_waiting(
    reads, monkeypatch
):
    """Its process takes the mark and is gone: nothing renews it. Every request
    waited 30 s for it, then all of them read the filter at once."""
    # A mark nobody renews goes in two seconds, not LOCK_LIFE_S.
    monkeypatch.setattr(analytics, "LOCK_LIFE_S", 2)
    monkeypatch.setattr(analytics, "LOCK_RENEW_S", 0.2)
    monkeypatch.setattr(analytics, "_keeper", analytics._Keeper())
    with monkeypatch.context() as killed:

        def gone(*args):
            raise SystemExit

        # Neither the read nor the end of its mark is reached.
        killed.setattr(analytics, "_held", gone)
        with pytest.raises(SystemExit):
            scope.matching_unit_ids("p1", "traces", [MODEL], WINDOW)
    assert cache.get(f"{_key()}:running") is not None
    assert reads["picks"] == []
    fake_pick = rows_service.pick_rows

    def slow(*args, **kwargs):
        # Past the life of a mark that is not renewed.
        time.sleep(3)
        return fake_pick(*args, **kwargs)

    monkeypatch.setattr(rows_service, "pick_rows", slow)
    answers: dict = {}
    began = time.monotonic()
    threads = [_in_thread(answers, name) for name in ("a", "b", "c", "d")]
    for thread in threads:
        thread.join(60)
    assert time.monotonic() - began < scope.READ_WAIT_S / 2
    assert answers == dict.fromkeys(("a", "b", "c", "d"), {"row-1"})
    assert len(reads["picks"]) == 1
    assert cache.get(f"{_key()}:running") is None


def test_a_wait_that_runs_out_reads_for_itself(reads, monkeypatch):
    # Marked as under way by a request that never answers.
    monkeypatch.setattr(scope, "READ_WAIT_S", 0.05)
    monkeypatch.setattr(scope, "READ_POLL_S", 0.01)
    cache.set(f"{_key()}:running", 1, 60)

    found = scope.matching_unit_ids("p1", "traces", [MODEL], WINDOW)

    assert found == {"row-1"}
    assert len(reads["picks"]) == 1
    # That request's mark is not this one's to lift.
    assert cache.get(f"{_key()}:running") == 1


def test_a_cache_outage_reads_at_once(reads, monkeypatch):
    class Down:
        def __getattr__(self, name):
            def fail(*args, **kwargs):
                raise ConnectionError("cache down")

            return fail

    monkeypatch.setattr(scope, "cache", Down())

    assert scope.matching_unit_ids("p1", "traces", [MODEL], WINDOW) == {"row-1"}
    assert scope.matching_unit_ids("p1", "traces", [MODEL], WINDOW) == {"row-1"}
    assert len(reads["picks"]) == 2
