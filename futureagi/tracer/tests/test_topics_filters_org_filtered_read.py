"""All projects under a hub filter that keeps many units (E21).

A broad filter (Model is claude-haiku-5-5 keeps 63,000 of 173,000 sessions a
week) narrows every read of the page to its units. The page reads the
filter's three spans at once, reads the hero card beside the rows, reads
Where it falls short without what the row never shows, and draws the
movers' sparklines from the series the card reads. The ids themselves are
checked, named and narrowed without a call an id. The analytics are
stand-ins here, as in the page's own tests; the reads beneath them are real.
"""

from __future__ import annotations

import json
import uuid
from datetime import timedelta
from types import SimpleNamespace

import pytest
from django.core.cache import cache

from tracer.services import instant_eval_rows as rows_service
from tracer.services.topics import analytics, org_overview, scope, store
from tracer.tests import test_topics_filters_split_2_scope as scope_tests
from tracer.tests import test_topics_org_admin_1_org_overview as org_tests
from tracer.tests._topics import live, topic

# The page's routes, fixtures and stand-ins, as its own tests use them.
urlpatterns = org_tests.urlpatterns
_keep_service_state = org_tests._keep_service_state
topics_on = org_tests.topics_on
fake = org_tests.fake
reads = scope_tests.reads
FakeOverview = org_tests.FakeOverview
END = org_tests.END
START = org_tests.START
URL = org_tests.URL
ERRORED = org_tests.ERRORED
_fact = org_tests._fact
_result = org_tests._result
_row = org_tests._row
query = org_tests.query

pytestmark = [pytest.mark.django_db, pytest.mark.urls(__name__)]

START_END = (START, END)
PREVIOUS = (START - (END - START), START)
SPAN = (END - timedelta(days=14), END)
STAMP = "stamp-want"


def _filtered(**extra) -> dict:
    return query(filters=json.dumps([ERRORED]), **extra)


class StampedOverview(FakeOverview):
    """The overview's analytics with the lens stamp, the window totals and
    the shared reads' keywords, as the real module has them."""

    def __init__(self):
        super().__init__()
        self.contexts: dict[str, dict] = {}
        self.totals: dict = {}
        self.totals_calls: list[tuple] = []
        self.stamped_daily: list[dict] = []
        self.open_ids: list[str] = []
        self.cards_before = None

    def data_stamp(self, read, version, topics):
        return STAMP

    def _latest_read(self, project):
        return None

    def _taxonomy_version(self, project, lens):
        return 1

    def topics_stamp(self, project, lens):
        return lens

    def resolved_measure(self, project, measure_id, window):
        return measure_id

    def window_totals(self, project, lens, unit, window, unit_ids, measure, **kw):
        self.totals_calls.append((window, unit_ids, kw.get("stamp")))
        return self.totals[window]

    def topic_rows(self, project, lens, *, _context=None, **kwargs):
        self.contexts[lens] = dict(_context or {})
        return super().topic_rows(project, lens, **kwargs)

    def cards(self, project, lens, *, _before_of=None, **kwargs):
        self.cards_before = _before_of
        return super().cards(project, lens, **kwargs)

    def _open_topics(self, project, lens):
        ids = list(self.open_ids)

        class Topics:
            def values_list(self, *fields, flat=False):
                return ids

        return Topics()

    def daily(
        self, project, lens, topic_ids, *, window, measure_id, unit_ids, _stamp=None
    ):
        if _stamp is not None:
            self.stamped_daily.append(
                {
                    "topics": list(topic_ids),
                    "window": window,
                    "unit_ids": unit_ids,
                    "stamp": _stamp,
                }
            )
        return super().daily(
            project,
            lens,
            topic_ids,
            window=window,
            measure_id=measure_id,
            unit_ids=unit_ids,
        )


def _stand_in(monkeypatch, overview):
    """``overview`` as the page's analytics, change cards, measures and stats."""
    modules = SimpleNamespace(
        analytics=overview, changes=overview, measures=overview, stats=overview
    )
    monkeypatch.setattr(org_overview, "_modules", lambda: modules)
    return overview


@pytest.fixture
def stamped(monkeypatch, fake):
    return _stand_in(monkeypatch, StampedOverview())


def _totals(matched, resolved, **buckets) -> dict:
    counts = {
        "o_resolved": resolved,
        "o_partial": buckets.get("partial", 0),
        "o_escalated": buckets.get("escalated", 0),
        "o_unresolved": buckets.get("unresolved", 0),
        "o_unclear": buckets.get("unclear", 0),
    }
    return {
        "matched": matched,
        "measure": resolved / matched if matched else None,
        "counts": counts,
    }


# ─── The filter's three spans ────────────────────────────────────────────────
def test_a_filter_reads_its_window_compare_window_and_14_days_up_front(
    auth_client, observe_project, fake, monkeypatch
):
    live(observe_project)
    _fact(observe_project, "s-0", END - timedelta(hours=1))
    asked = []

    def matching(project_id, unit, filters, window, limit=None):
        asked.append(window)
        return {"s-0"} if filters else None

    monkeypatch.setattr(scope, "matching_unit_ids", matching)
    [row] = _result(auth_client.get(URL, _filtered()))["projects"]

    assert row["sessions"] == 1
    # The three spans first, before any read that needs them.
    assert asked[:3] == [(START, END), PREVIOUS, SPAN]


def test_a_compare_window_the_filters_cannot_read_answers_400_read_once(
    auth_client, observe_project, fake, monkeypatch
):
    live(observe_project)
    asked = []

    def matching(project_id, unit, filters, window, limit=None):
        asked.append(window)
        if window == PREVIOUS:
            raise scope.ScopeUnavailable(scope.TOO_SLOW)
        return {"s-0"}

    monkeypatch.setattr(scope, "matching_unit_ids", matching)
    response = auth_client.get(URL, _filtered())

    assert response.status_code == 400
    assert scope.TOO_SLOW in response.content.decode()
    assert asked.count(PREVIOUS) == 1


def test_14_days_the_filters_cannot_read_leave_the_row(
    auth_client, observe_project, fake, monkeypatch
):
    live(observe_project)
    _fact(observe_project, "s-0", END - timedelta(hours=1))

    def matching(project_id, unit, filters, window, limit=None):
        if window == SPAN:
            raise scope.ScopeUnavailable(scope.TOO_SLOW)
        return {"s-0"}

    monkeypatch.setattr(scope, "matching_unit_ids", matching)
    [row] = _result(auth_client.get(URL, _filtered()))["projects"]

    assert row["sessions"] == 1


# ─── The hero card beside the rows ───────────────────────────────────────────
class CardsRead(FakeOverview):
    def __init__(self):
        super().__init__()
        self.cards_calls = 0

    def cards(self, project, lens, **kwargs):
        self.cards_calls += 1
        return super().cards(project, lens, **kwargs)


@pytest.fixture
def counted(monkeypatch, fake):
    return _stand_in(monkeypatch, CardsRead())


def _card() -> dict:
    return {
        "hero_id": "c1",
        "cards": [
            {
                "id": "c1",
                "kind": "regression",
                "topic_id": str(uuid.uuid4()),
                "title": "Refund status dropped",
                "tooltip": "Fell 31 points",
                "value": {"delta": -0.31},
            }
        ],
    }


@pytest.mark.parametrize(
    ("kept", "cards_read", "shown"),
    [
        # Units Topics read: the card is read beside the rows and shown.
        ({"s-0"}, 1, True),
        # Units Topics never read: read beside, then dropped (no unit kept).
        ({"elsewhere"}, 1, False),
        # No unit at all: never read.
        (set(), 0, False),
    ],
)
def test_the_card_is_read_beside_the_rows_unless_no_unit_is_kept(
    auth_client, observe_project, counted, monkeypatch, kept, cards_read, shown
):
    live(observe_project)
    _fact(observe_project, "s-0", END - timedelta(hours=1))
    counted.card_sets[str(observe_project.id)] = _card()

    def matching(project_id, unit, filters, window, limit=None):
        return set(kept) if filters else None

    monkeypatch.setattr(scope, "matching_unit_ids", matching)
    [row] = _result(auth_client.get(URL, _filtered()))["projects"]

    assert counted.cards_calls == cards_read
    if shown:
        assert row["worth_a_look"]["text"] == "Refund status dropped"
    else:
        assert row["worth_a_look"] is None
        assert row["matched"] is False


# ─── Counts off the window totals ────────────────────────────────────────────
def test_outcome_buckets_come_off_the_totals_when_they_add_up():
    totals = _totals(5, 2, partial=1, unresolved=2)
    assert org_overview._totals_outcomes(totals, 5) == {
        "resolved": 2,
        "partial": 1,
        "escalated": 0,
        "unresolved": 2,
        "unclear": 0,
    }
    # Short of a unit, or without the counts: counted by themselves.
    assert org_overview._totals_outcomes(totals, 6) is None
    assert org_overview._totals_outcomes({"matched": 5}, 5) is None
    assert org_overview._totals_outcomes(None, 0) is None


def test_the_week_before_is_read_off_its_totals(
    auth_client, observe_project, stamped, monkeypatch
):
    live(observe_project)
    _fact(observe_project, "s-0", END - timedelta(hours=1))
    _fact(observe_project, "s-1", END - timedelta(hours=2))
    stamped.totals = {
        (START, END): _totals(2, 2),
        # No fact before: the numbers can only come from these totals.
        PREVIOUS: _totals(8, 2, partial=2, unresolved=4),
    }
    kept = {"s-0", "s-1"}

    def matching(project_id, unit, filters, window, limit=None):
        return set(kept) if filters else None

    monkeypatch.setattr(scope, "matching_unit_ids", matching)

    [row] = _result(auth_client.get(URL, _filtered()))["projects"]

    assert row["sessions"] == 2
    assert row["outcomes"]["resolved"] == 2
    assert row["previous_sessions"] == 8
    assert row["measure"]["previous"] == pytest.approx(0.25)
    assert (PREVIOUS, kept, STAMP) in stamped.totals_calls
    # So are both lists' growth, and the card's: none counts them again.
    for lens in ("want", "short"):
        assert stamped.contexts[lens]["before_of"]() == 8
    assert stamped.cards_before() == 8

    # Without filters the week before is counted on the window index.
    stamped.totals_calls.clear()
    [row] = _result(auth_client.get(URL, query()))["projects"]
    assert row["previous_sessions"] == 0
    assert [call[0] for call in stamped.totals_calls] == [START_END]
    assert "before_of" not in stamped.contexts["want"]
    assert stamped.cards_before is None


def test_the_rows_bars_come_off_the_totals_when_they_carry_them(
    auth_client, observe_project, stamped, monkeypatch
):
    live(observe_project)
    _fact(observe_project, "s-0", END - timedelta(hours=1))
    days = [0, 1, 0, 2, 0, 3, 4]
    stamped.totals = {
        (START, END): {**_totals(10, 5), "days": days},
        PREVIOUS: _totals(0, 0),
    }
    monkeypatch.setattr(scope, "matching_unit_ids", lambda *args, **kwargs: None)

    def no_second_pass(facts, end):
        raise AssertionError("the bars were read again")

    monkeypatch.setattr(org_overview, "_daily", no_second_pass)
    [row] = _result(auth_client.get(URL, query()))["projects"]
    assert row["daily"] == days

    # A copy kept before the totals carried them: read by themselves.
    assert org_overview._totals_days(_totals(1, 1)) is None
    assert org_overview._totals_days({"days": [1, 2]}) is None
    assert org_overview._totals_days(None) is None


def test_the_window_totals_count_the_days_as_the_rows_bars_do(observe_project):
    live(observe_project)
    for index, hours in enumerate((1, 2, 30, 50, 100, 170)):
        _fact(observe_project, f"s-{index}", END - timedelta(hours=hours))
    facts = store.facts(observe_project, unit="sessions", window=(START, END))

    totals = analytics.window_totals(
        observe_project, "want", "sessions", (START, END), None, None
    )

    assert totals["days"] == org_overview._daily(facts, END)
    assert sum(totals["days"]) == totals["matched"] == 5


def test_outcomes_are_counted_when_the_totals_do_not_add_up(
    auth_client, observe_project, stamped, monkeypatch
):
    live(observe_project)
    _fact(observe_project, "s-0", END - timedelta(hours=1), outcome="escalated")
    stamped.totals = {(START, END): _totals(1, 0), PREVIOUS: _totals(0, 0)}
    monkeypatch.setattr(scope, "matching_unit_ids", lambda *args, **kwargs: None)

    [row] = _result(auth_client.get(URL, query()))["projects"]

    assert row["outcomes"]["escalated"] == 1


# ─── What the rows read under a filter ───────────────────────────────────────
# What users want was read in full: its users and its daily series, which
# neither the row nor the hero card shows (the card's series is read by
# itself), so both lists are read lean, under a filter or not.
@pytest.mark.parametrize("filtered", [True, False])
def test_both_lists_are_read_lean(
    auth_client, observe_project, stamped, monkeypatch, filtered
):
    live(observe_project)
    _fact(observe_project, "s-0", END - timedelta(hours=1))
    stamped.totals = {(START, END): _totals(1, 1), PREVIOUS: _totals(0, 0)}

    def matching(project_id, unit, filters, window, limit=None):
        return {"s-0"} if filters else None

    monkeypatch.setattr(scope, "matching_unit_ids", matching)

    _result(auth_client.get(URL, _filtered() if filtered else query()))
    assert stamped.contexts["short"].get("lean") is True
    assert stamped.contexts["want"].get("lean") is True


def test_the_cards_series_is_read_beside_the_rows_and_draws_the_sparklines(
    auth_client, observe_project, stamped, monkeypatch
):
    live(observe_project)
    _fact(observe_project, "s-0", END - timedelta(hours=1))
    stamped.totals = {(START, END): _totals(1, 1), PREVIOUS: _totals(0, 0)}
    rows = [
        _row(uuid.uuid4(), "Refund status", 400, value=0.6, previous=0.8),
        _row(uuid.uuid4(), "Steady", 400, value=0.8, previous=0.8),
    ]
    stamped.rows[(str(observe_project.id), "want")] = rows
    stamped.open_ids = [row["id"] for row in rows]
    span_ids = {"s-0", "s-old"}

    def matching(project_id, unit, filters, window, limit=None):
        if not filters:
            return None
        return span_ids if window == SPAN else {"s-0"}

    monkeypatch.setattr(scope, "matching_unit_ids", matching)

    result = _result(auth_client.get(URL, _filtered()))

    [mover] = result["movers"]
    assert mover["name"] == "Refund status"
    assert len(mover["sparkline"]) == 14
    # Ahead of the card, and again for the sparklines: one request, so one
    # read under the stamp (``analytics.shared_read``).
    assert len(stamped.stamped_daily) == 2
    for call in stamped.stamped_daily:
        assert sorted(call["topics"]) == sorted(stamped.open_ids)
        assert call["unit_ids"] == span_ids
        assert call["stamp"] == STAMP
        assert call["window"][1] == END
    assert stamped.daily_calls == [
        (str(observe_project.id), tuple(call["topics"]), call["window"])
        for call in stamped.stamped_daily
    ]


def test_topic_rows_read_lean_leave_out_users_and_the_series(
    observe_project, monkeypatch
):
    live(observe_project)
    topic(observe_project, "Tool timed out", lens="short")
    aggregates, series, spans = [], [], []

    def fake_aggregates(project, lens, **kwargs):
        aggregates.append(kwargs)
        return {}

    def fake_daily(project, lens, topic_ids, **kwargs):
        series.append(kwargs)
        return {}

    def fake_prev(project, config, filters, window):
        spans.append(window)
        return set()

    monkeypatch.setattr(analytics, "topic_aggregates", fake_aggregates)
    monkeypatch.setattr(analytics, "daily", fake_daily)
    monkeypatch.setattr(analytics, "_prev_unit_ids", fake_prev)
    window = (START, END)

    def read(context):
        return analytics.topic_rows(
            observe_project,
            "short",
            window=window,
            compare="prev7",
            measure_id="resolution_rate",
            unit_ids={"s-0"},
            filters=[ERRORED],
            prev_unit_ids={"s-1"},
            _context=context,
        )

    [row] = read({"lean": True})
    assert aggregates[0]["with_users"] is False
    assert series == [] and spans == []
    assert row["users"] == 0 and row["sparkline"] == []

    aggregates.clear()
    read({})
    assert aggregates[0]["with_users"] is True
    assert spans == [(END - timedelta(days=analytics.DAILY_DAYS), END)]
    assert len(series) == 1


# ─── The ids, without a call an id ───────────────────────────────────────────
def test_canonical_ids_keep_a_set_of_canonical_uuids_as_they_are():
    ids = {str(uuid.uuid4()) for _ in range(5)}
    assert sorted(store._canonical_ids(ids)) == sorted(ids)
    upper = str(uuid.uuid4()).upper()
    mixed = {*ids, upper, " trace-1 "}
    assert sorted(store._canonical_ids(mixed)) == sorted(
        {*ids, upper.lower(), "trace-1"}
    )
    assert store._canonical_ids(set()) == []
    assert store._canonical_ids([upper, upper.lower()]) == [upper.lower()]


# A topic page narrows some twenty reads to one filter's 157,000 ids: each
# checked them and joined them again.
def test_a_filters_ids_are_joined_once_for_every_read(monkeypatch):
    monkeypatch.setattr(store, "ID_ARRAY_MIN", 2)
    asked = []
    real = store._canonical_ids

    def canonical(ids):
        asked.append(len(ids))
        return real(ids)

    monkeypatch.setattr(store, "_canonical_ids", canonical)
    ids = scope.UnitIds(str(uuid.uuid4()) for _ in range(3))
    bound = store._bound_ids(ids)
    assert isinstance(bound, str) and set(bound.split("\n")) == ids
    assert store._bound_ids(ids) is bound
    assert asked == [3]
    # Joined again once the set has changed; a plain set, every time.
    ids.add(str(uuid.uuid4()))
    assert set(store._bound_ids(ids).split("\n")) == ids
    assert asked == [3, 4]
    plain = set(ids)
    assert store._bound_ids(plain) and store._bound_ids(plain)
    assert asked == [3, 4, 4, 4]
    # A few ids, and ids a joined text can't tell apart, stay a list.
    assert store._bound_ids({"a"}) == ["a"]
    assert sorted(store._bound_ids({"a\nb", "c", "d"})) == ["a\nb", "c", "d"]


def test_a_filters_facts_are_looked_up_unless_it_keeps_most_of_them(monkeypatch):
    looked_up = []
    monkeypatch.setattr(
        analytics.pg_memory, "by_lookup", lambda alias: looked_up.append(alias)
    )
    monkeypatch.setattr(analytics, "LOOKUP_MAX_UNITS", 2)
    qs = SimpleNamespace(db="default")
    analytics._facts_of(qs, {"a", "b"})
    assert looked_up == ["default"]
    for unit_ids, joined in (
        # No filter, or one that keeps every unit; more units than it pays
        # for; a read of the assignments alone.
        (None, True),
        (scope.AllUnits({"a"}, START_END), True),
        ({"a", "b", "c"}, True),
        ({"a", "b"}, False),
    ):
        with analytics._facts_of(qs, unit_ids, joined=joined):
            pass
    assert looked_up == ["default"]


def test_a_filters_ids_are_named_once_and_again_when_they_change(monkeypatch):
    ids = scope.UnitIds(str(uuid.uuid4()) for _ in range(50))
    first = analytics.ids_digest(ids)
    assert first == analytics.ids_digest(set(ids))
    sorts = []
    real_sorted = sorted

    def counting(values, *args, **kwargs):
        sorts.append(1)
        return real_sorted(values, *args, **kwargs)

    monkeypatch.setattr(analytics, "sorted", counting, raising=False)
    assert analytics.ids_digest(ids) == first
    assert sorts == []
    ids.add("one-more")
    changed = analytics.ids_digest(ids)
    assert changed != first
    assert changed == analytics.ids_digest(set(ids))
    # Any other collection is named each time, as before.
    assert analytics.ids_digest({"a", "b"}) == analytics.ids_digest(["b", "a"])


def test_the_ids_a_filter_keeps_come_named_from_the_read_and_the_cache(
    reads, monkeypatch
):
    monkeypatch.setattr(scope, "CACHE_MAX_IDS", 2)
    reads["ids"] = [str(uuid.uuid4()) for _ in range(5)]
    found = scope.matching_unit_ids("p1", "traces", [scope_tests.MODEL], START_END)
    again = scope.matching_unit_ids("p1", "traces", [scope_tests.MODEL], START_END)

    assert isinstance(found, scope.UnitIds) and isinstance(again, scope.UnitIds)
    assert again == found and again is not found
    named = analytics.ids_digest(set(found))
    assert found.digest == (5, named)
    # Kept compressed, the cache's copy comes named too.
    assert again.digest == (5, named)
    assert analytics.ids_digest(again) == named


# ─── Filters keeping fewer units than Topics read ────────────────────────────
def test_fewer_matches_than_topics_read_skip_the_count_of_every_session(
    reads, monkeypatch
):
    monkeypatch.setattr(scope, "CACHE_MAX_IDS", 2)
    reads["ids"] = [f"r-{i}" for i in range(3)]
    counted = []

    def count(*args, **kwargs):
        counted.append(args)
        return SimpleNamespace(count=3)

    monkeypatch.setattr(rows_service, "count_population", count)
    monkeypatch.setattr(scope, "_read_more_than", lambda *a: True)
    found = scope.matching_unit_ids(
        "p1", "sessions", [scope_tests.MODEL], scope_tests.WINDOW
    )

    assert found == {"r-0", "r-1", "r-2"}
    assert not isinstance(found, scope.AllUnits)
    assert counted == []

    # Unless Topics read no more than that: then the count tells.
    cache.clear()
    monkeypatch.setattr(scope, "_read_more_than", lambda *a: False)
    every = scope.matching_unit_ids(
        "p1", "sessions", [scope_tests.MODEL], scope_tests.WINDOW
    )
    assert isinstance(every, scope.AllUnits)
    assert len(counted) == 1


def test_topics_reading_more_units_is_read_off_the_window_count(
    observe_project, monkeypatch
):
    live(observe_project)
    for index in range(3):
        _fact(observe_project, f"s-{index}", END - timedelta(hours=1 + index))
    window = (START, END)
    pid = str(observe_project.id)

    assert scope._read_more_than(pid, "sessions", window, 2) is True
    assert scope._read_more_than(pid, "sessions", window, 3) is False

    def broken(*args, **kwargs):
        raise RuntimeError("database away")

    monkeypatch.setattr(store, "facts", broken)
    assert scope._read_more_than(pid, "sessions", window, 0) is False


def test_session_ids_already_canonical_are_kept_and_others_written_so():
    canonical = str(uuid.uuid4())
    assert scope._canonical("sessions", canonical) is canonical
    assert scope._canonical("sessions", canonical.upper()) == canonical
    assert scope._canonical("traces", canonical.upper()) == canonical.upper()
