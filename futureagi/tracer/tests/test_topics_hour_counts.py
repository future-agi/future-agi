"""Topics' hour counts (``tracer.services.topics.hour_counts``): a read is
the read of every unit whatever has been written, recounted or not.

- Every write of the assignments or the facts, however it is made, marks
  the hours it changed, and only those; a write that changes nothing counted
  marks none. No writer waits for another here.
- A read takes the marked hours from their units and the others from their
  counts: the same rows as reading every unit, before the recount, after it,
  and with some hours changed since.
- ``roll_up`` leaves the counts equal to the grouped read of the units, hour
  by hour, with writers at work beside it, and never answers a mark whose
  change it could not see.
- A recount waits for the writes of its own project alone, and only once no
  other project has hours that can be recounted; the first passes after an
  upgrade stop marking in time to recount.
- With a trigger that marks the changes missing or switched off, nothing is
  recounted and every read takes the units.
- A project that held units before the marks reads its units until its hours
  are marked; ``check`` finds a count that is not its units' and has it
  counted again.

The migration that installs the marks is tested in
``test_topics_hour_counts_migration``.
"""

from __future__ import annotations

import json
import random
import threading
import time
import uuid
from datetime import UTC, timedelta
from io import StringIO
from types import SimpleNamespace

import pytest
from django.core.cache import cache
from django.core.management import CommandError, call_command
from django.db import connection, connections, transaction
from django.db.models import Count, F, Q
from django.db.models.functions import Trunc, TruncDate

from tracer.models.project import Project
from tracer.models.topics import (
    NO_TOPIC,
    Topic,
    TopicAssignment,
    TopicHourCount,
    TopicHourCountState,
    TopicHourMark,
    TopicSessionFact,
)
from tracer.services.topics import (
    analytics,
    changes,
    hour_counts,
    measures,
    org_overview,
    pg_memory,
    store,
    topic_detail,
)
from tracer.tests import test_topics_overview_2_reads as reads
from tracer.tests._topics import live, topic
from tracer.tests.test_topics_overview_2_reads import NOW, WINDOW, at, fact

pytestmark = pytest.mark.django_db

# The Topics list's pinned world (every case the reads fold), as a fixture
# of this module too.
world = reads.world

MIDNIGHT = NOW.replace(hour=0, minute=0, second=0)
ON_THE_HOUR = NOW.replace(minute=0, second=0) + timedelta(hours=1)
WINDOWS = {
    "week": WINDOW,
    "week_before": (WINDOW[0] - timedelta(days=7), WINDOW[0]),
    "midnight": (MIDNIGHT - timedelta(days=7), MIDNIGHT),
    "on_the_hour": (ON_THE_HOUR - timedelta(days=7), ON_THE_HOUR),
    "hours": (NOW - timedelta(hours=6), NOW),
    "minutes": (NOW - timedelta(minutes=30), NOW),
    "two_days": (NOW - timedelta(days=2), NOW),
    "fourteen_days": (NOW - timedelta(days=14), NOW),
}
LENSES = ["want", "short", hour_counts.EVERY_UNIT]


# ── The counts against the units ────────────────────────────────────────────
def _more(prefix: str) -> dict:
    count_if = measures.count_if
    return {
        "model_read": count_if(~Q(**{f"{prefix}reading_mode": "basic"})),
        "erroring": count_if(
            Q(**{f"{prefix}failure_present": True})
            | Q(**{f"{prefix}metrics__error_count__gt": 0})
        ),
    }


def _raw_hours(project) -> dict:
    """The grouped reads of every live unit, by lens, hour, unit kind, topic
    and sub-topic."""
    out = {}
    assigned = (
        TopicAssignment.no_workspace_objects.filter(project=project)
        .order_by()
        .values(
            "lens",
            "fact__unit",
            "topic_id",
            "sub_topic_id",
            hour=Trunc("started_at", "hour", tzinfo=UTC),
        )
        .annotate(**analytics._annotations(None, with_users=False), **_more("fact__"))
    )
    for row in assigned:
        key = (
            row["lens"],
            row["hour"],
            row["fact__unit"],
            row["topic_id"] or NO_TOPIC,
            row["sub_topic_id"] or NO_TOPIC,
        )
        out[key] = {**row, "no_problem": 0}
    count_if = measures.count_if
    facts = (
        TopicSessionFact.no_workspace_objects.filter(project=project)
        .order_by()
        .values("unit", hour=Trunc("started_at", "hour", tzinfo=UTC))
        .annotate(
            n=Count("id"),
            no_problem=count_if(Q(lens_readings__short__answer="")),
            **analytics._rate_counts(""),
            **_more(""),
        )
    )
    for row in facts:
        out[("", row["hour"], row["unit"], NO_TOPIC, NO_TOPIC)] = row
    return out


def assert_counts_whole(project) -> None:
    """Every hour counted, none marked, and each count its units'."""
    assert not TopicHourMark.objects.filter(project=project).exists()
    raw = _raw_hours(project)
    kept = {
        (r["lens"], r["hour"], r["unit"], r["topic_id"], r["sub_topic_id"]): r
        for r in TopicHourCount.objects.filter(project=project).values()
    }
    assert set(kept) == set(raw)
    for key, row in raw.items():
        for field in (*hour_counts.COUNTS, *hour_counts.MORE):
            if field == "cost_sum" and field in row:
                assert kept[key][field] == pytest.approx(row[field] or 0.0), key
            elif field in row:
                assert kept[key][field] == row[field], (key, field)
            assert kept[key][field] >= 0
    assert hour_counts.check(project.id) == []


def _marks(project) -> dict[str, set]:
    out: dict[str, set] = {}
    for lens, hour in TopicHourMark.objects.filter(project=project).values_list(
        "lens", "hour"
    ):
        out.setdefault(lens, set()).add(hour)
    return out


def _hour(moment):
    return moment.replace(minute=0, second=0, microsecond=0)


def _raw_rows(project, lens, window, topic_ids=None) -> list[dict]:
    qs = store.assignments(project, lens, window=window, topic_ids=topic_ids)
    return list(
        qs.order_by()
        .values("topic_id")
        .annotate(**analytics._annotations(None, with_users=False))
    )


def _same(new: list[dict], old: list[dict], keys=("topic_id",)) -> None:
    olds = {tuple(r[k] for k in keys): r for r in old}
    assert {tuple(r[k] for k in keys) for r in new} == set(olds)
    assert len(new) == len(old)
    for row in new:
        before = olds[tuple(row[k] for k in keys)]
        assert set(row) == set(before)
        for field, value in row.items():
            if field == "cost_sum" and value is not None:
                assert value == pytest.approx(before[field])
            else:
                assert value == before[field], field


def _grouped(project, lens, window, topic_ids=None):
    return analytics.grouped_rows(
        project,
        lens,
        window=window,
        unit_ids=None,
        topic_ids=topic_ids,
        measure_id=None,
    )


def assert_reads_exact(project) -> None:
    for lens in ("want", "short"):
        for window in WINDOWS.values():
            _same(_grouped(project, lens, window), _raw_rows(project, lens, window))


@pytest.fixture
def rolled(world):
    """The world, every hour of it counted."""
    assert hour_counts.roll_up(world["project"].id)["left"] is None
    assert_counts_whole(world["project"])
    return world


# ── Reading ─────────────────────────────────────────────────────────────────
@pytest.mark.parametrize("window", sorted(WINDOWS))
@pytest.mark.parametrize("lens", ["want", "short"])
def test_a_grouped_read_of_hour_counts_is_the_read_of_every_unit(rolled, lens, window):
    project = rolled["project"]
    _same(
        _grouped(project, lens, WINDOWS[window]),
        _raw_rows(project, lens, WINDOWS[window]),
    )


def test_counted_hours_are_not_read_from_their_units(rolled, monkeypatch):
    """What the counts say is what a read of whole counted hours answers."""
    project = rolled["project"]
    window = WINDOWS["on_the_hour"]
    found = hour_counts.reading(project, "want", window)
    assert found.marked == () and found.stretches == ()
    TopicHourCount.objects.filter(project=project, lens="want").update(n=1000)
    assert all(
        row["n"] % 1000 == 0 and row["n"] for row in _grouped(project, "want", window)
    )
    # Until the check finds them, and they are read from their units again.
    assert hour_counts.check(project.id)
    assert_reads_exact(project)


def test_before_and_between_recounts_the_reads_are_the_same(world):
    project = world["project"]
    assert _marks(project)
    assert_reads_exact(project)
    hour_counts.roll_up(project.id)
    assert_reads_exact(project)
    made = fact(project, world["refunds"], at(hours=4), user="u-new")
    fact(project, world["billing"], at(days=6, hours=2), outcome="escalated")
    found = hour_counts.reading(project, "want", WINDOWS["on_the_hour"])
    assert len(found.marked) == 2 and len(found.stretches) == 2
    assert_reads_exact(project)
    store.tombstone_units(str(project.id), [made.unit_id])
    assert_reads_exact(project)


def test_a_filters_units_are_looked_up_and_every_unit_is_summed(rolled, monkeypatch):
    """Without a hub filter the hours are summed from their counts. Under one,
    which they can't tell apart, the units it keeps are read, each fact looked
    up (but for the days that count units alone): the same rows, for a filter
    that keeps every unit."""
    project = rolled["project"]
    refunds = str(rolled["refunds"].id)
    looked, summed = [], []
    by_lookup, reading = pg_memory.by_lookup, hour_counts.reading
    monkeypatch.setattr(
        pg_memory, "by_lookup", lambda alias: looked.append(alias) or by_lookup(alias)
    )
    monkeypatch.setattr(
        hour_counts, "reading", lambda *args: summed.append(args) or reading(*args)
    )

    def read(unit_ids) -> list:
        """The week by topic, then a topic's days with its rate and without;
        to nine places, as costs add up in another order."""
        looked.clear()
        summed.clear()
        found = [
            analytics.topic_aggregates(
                project,
                "want",
                window=WINDOW,
                unit_ids=unit_ids,
                measure_id="resolution_rate",
                with_users=False,
            ),
            *(
                analytics.daily(
                    project,
                    "want",
                    [refunds],
                    window=WINDOW,
                    measure_id="resolution_rate",
                    unit_ids=unit_ids,
                    with_measure=with_measure,
                )
                for with_measure in (True, False)
            ),
        ]
        rounded: list = json.loads(
            json.dumps(found, default=str), parse_float=lambda n: round(float(n), 9)
        )
        return rounded

    every = read(None)
    assert (len(looked), len(summed)) == (0, 3)
    units = store.facts(project, unit="sessions").values_list("unit_id", flat=True)
    assert read(set(units)) == every
    assert (len(looked), len(summed)) == (2, 0)


def test_a_grouped_read_of_some_topics_keeps_their_merged_ones(rolled):
    project = rolled["project"]
    ids = [str(rolled["billing"].id), str(rolled["partial"].id)]
    for window in WINDOWS.values():
        _same(
            _grouped(project, "want", window, ids),
            _raw_rows(project, "want", window, ids),
        )


def _with_errors(world) -> dict:
    """Refunds' units with each way an error is stored, or is not: ``{unit's
    pk: whether it hit one}``, three of them two days ago, in one hour."""
    shapes = (
        # (metrics, a failure seen, hit an error)
        ({"error_count": 2}, False, True),
        ({"error_count": 0}, True, False),
        ({}, True, True),
        ({"error_count": None}, True, True),
        ({}, False, False),
    )
    out = {}
    for index, (metrics, failed, hit) in enumerate(shapes):
        day = 2 if index < 3 else 8
        started = at(days=day, hours=6, minutes=index)
        made = fact(world["project"], world["refunds"], started, metrics=metrics)
        TopicSessionFact.no_workspace_objects.filter(pk=made.pk).update(
            failure_present=failed
        )
        out[made.pk] = hit
    return out


def test_an_error_is_counted_as_the_measure_counts_it(world):
    """Hit an error, which a project read without a model opens on: an error
    logged, or a failure where no error count is stored."""
    project = world["project"]
    hits = _with_errors(world)
    for pk, hit in hits.items():
        one = TopicSessionFact.no_workspace_objects.filter(pk=pk)
        assert measures.value("error_share", one) == float(hit)
    hour_counts.roll_up(project.id)
    assert_counts_whole(project)
    hour = _hour(at(days=2, hours=6))
    counts = TopicHourCount.objects.filter(project=project, hour=hour)
    for lens in ("want", hour_counts.EVERY_UNIT):
        row = counts.get(lens=lens)
        assert (row.n, row.hit_error, row.errored) == (3, 2, 1)
    # The error count gone, the failure counts: a change of the hour.
    pk = next(pk for pk, hit in hits.items() if not hit)
    TopicSessionFact.no_workspace_objects.filter(pk=pk).update(metrics={})
    assert hour in _marks(project)["want"]
    assert_reads_exact(project)
    hour_counts.roll_up(project.id)
    assert counts.get(lens="want").hit_error == 3


@pytest.mark.parametrize("page", ["list", "cards", "topic"])
def test_a_page_on_errors_reads_no_unit_of_a_counted_hour(rolled, monkeypatch, page):
    """What the counts say is what a page on Hit an error shows."""
    project = rolled["project"]
    counted = TopicHourCount.objects.filter(project=project)
    counted.update(hit_error=F("n"))
    args = {
        "window": WINDOWS["on_the_hour"],
        "compare": "prev7",
        "measure_id": "error_share",
        "unit_ids": None,
    }
    cache.clear()
    if page == "list":
        found = analytics.overview(
            project, "want", sort=None, with_why=False, daily_measure=True, **args
        )
        assert found["totals"]["measure"]["value"] == 1.0
        assert found["totals"]["measure"]["previous"] == 1.0
        for row in found["topics"]:
            assert row["measure"]["value"] == 1.0
            shown = [day["value"] for day in row["measure_daily"]]
            assert set(shown) <= {1.0, None} and 1.0 in shown
    elif page == "topic":
        found = topic_detail.detail(project, rolled["refunds"], **args)
        assert found["topic"]["measure"]["value"] == 1.0
        assert [s["measure"]["value"] for s in found["subtopics"]] == [1.0]
    else:
        # The cards' own rows, off the same grouped reads.
        seen: list = []
        real = analytics.topic_rows
        monkeypatch.setattr(
            analytics,
            "topic_rows",
            lambda *a, **kw: seen.extend(rows := real(*a, **kw)) or rows,
        )
        changes.cards(project, "want", filters=[], **args)
        assert seen and all(row["measure"]["value"] == 1.0 for row in seen)


@pytest.mark.parametrize("counted", [True, False])
@pytest.mark.parametrize(
    "measure_id",
    ["resolution_rate", "error_share", "cost_per_session", "latency_p95"],
)
def test_the_daily_series_reads_the_same_days(world, measure_id, counted):
    project = world["project"]
    _with_errors(world)
    if counted:
        hour_counts.roll_up(project.id)
        fact(project, world["refunds"], at(days=2, hours=5), user="u-late")
    for end in (NOW, ON_THE_HOUR):
        _same_daily_rows(project, measure_id, end)


def _same_daily_rows(project, measure_id, end) -> None:
    span = (end - timedelta(days=analytics.DAILY_DAYS), end)
    measure = analytics.resolved_measure(project, measure_id, span)
    annotations: dict = {"n": Count("id")}
    derived = bool(analytics.derived_parts(measure))
    if derived:
        annotations.update(analytics._rate_counts("fact__"))
    else:
        annotations.update(measures.aggregates(measure, "fact__"))
    for kept in (annotations, {"n": Count("id")}):
        rows = analytics.daily_rows(
            project,
            "want",
            span=span,
            unit_ids=None,
            topic_ids=None,
            annotations=kept,
            rate_counts=derived and kept is annotations,
        )
        raw = list(
            store.assignments(project, "want", window=span)
            .order_by()
            .values("topic_id", day=TruncDate("started_at", tzinfo=UTC))
            .annotate(**kept)
        )
        _same(rows, raw, keys=("topic_id", "day"))


def test_a_topics_groups_are_the_reads_of_its_units_facts(rolled):
    project = rolled["project"]
    # A trace's unit in the same topic, and a changed hour beside the counted.
    fact(project, rolled["refunds"], at(days=2, hours=7), sub=rolled["partial"])
    odd_kind = fact(project, rolled["refunds"], at(days=3, hours=7))
    TopicSessionFact.no_workspace_objects.filter(pk=odd_kind.pk).update(unit="traces")
    kept = [None, [str(rolled["refunds"].id)], [str(rolled["partial"].id)]]
    for ids, other in [*((ids, False) for ids in kept), (None, True)]:
        found = analytics.topic_groups(
            project,
            "want",
            window=WINDOWS["on_the_hour"],
            topic_ids=ids,
            include_other=other,
        )
        assert any(row["topic_id"] is None for row in found) is other
        raw = list(
            store.with_fact_scope(
                store.assignments(
                    project,
                    "want",
                    window=WINDOWS["on_the_hour"],
                    topic_ids=ids,
                    include_other=other,
                ),
                project,
                WINDOWS["on_the_hour"],
            )
            .order_by()
            .values("fact__unit", "topic_id", "sub_topic_id")
            .annotate(
                **analytics._annotations(None, with_users=False), **_more("fact__")
            )
        )
        for row in raw:
            row["unit"] = row.pop("fact__unit")
        assert any(row["unit"] == "traces" for row in raw) or ids is not None
        _same(found, raw, keys=hour_counts.GROUP_KEYS)


def test_a_unit_whose_fact_moved_away_is_read_by_the_page_itself(rolled):
    """The page scopes its units by their facts' own start; the counts by
    the assignments'. Where the two part, the page reads the units."""
    project = rolled["project"]
    unit = next(iter(store.facts(project, window=WINDOWS["on_the_hour"])))
    TopicSessionFact.no_workspace_objects.filter(pk=unit.pk).update(
        started_at=at(days=40)
    )
    hour_counts.roll_up(project.id)
    assert TopicHourCount.objects.filter(project=project, odd__gt=0).exists()
    window = WINDOWS["on_the_hour"]
    assert analytics.topic_groups(project, "want", window=window) is None
    assert_reads_exact(project)


def _rounded(value):
    if isinstance(value, float):
        return round(value, 9)
    if isinstance(value, dict):
        return {key: _rounded(item) for key, item in value.items()}
    if isinstance(value, list | tuple):
        return [_rounded(item) for item in value]
    return value


def _pages(world) -> dict:
    """Every page the hour counts serve, whole."""
    project, window = world["project"], WINDOWS["on_the_hour"]
    cache.clear()
    args = {"window": window, "compare": "prev7", "unit_ids": None}
    pages = {
        f"list {lens} {measure}": analytics.overview(
            project,
            lens,
            measure_id=measure,
            sort=None,
            with_why=False,
            daily_measure=daily,
            **args,
        )
        for lens, measure, daily in (
            ("want", "resolution_rate", False),
            ("want", "cost_per_session", True),
            ("want", "signal_reasked", True),
            ("want", "error_share", True),
            ("short", "ended_badly", False),
        )
    }
    for lens, measure in (
        ("want", "resolution_rate"),
        ("want", "error_share"),
        ("short", "ended_badly"),
    ):
        pages[f"cards {lens} {measure}"] = changes.cards(
            project, lens, measure_id=measure, filters=[], **args
        )
    for name in ("refunds", "billing", "partial", "new", "tool"):
        measure = "ended_badly" if name == "tool" else "resolution_rate"
        for compare in ("prev7", "none"):
            pages[f"topic {name} {compare}"] = topic_detail.detail(
                project,
                world[name],
                measure_id=measure,
                **{**args, "compare": compare},
            )
    for measure in ("cost_per_session", "error_share"):
        pages[f"topic {measure}"] = topic_detail.detail(
            project, world["refunds"], measure_id=measure, **args
        )
    pages["all projects"] = org_overview.overview(
        [project], window=window, compare="prev7"
    )
    return _rounded(pages)


@pytest.mark.parametrize("state", ["counted", "changed since", "not counted"])
def test_every_page_is_what_it_was_without_the_counts(world, monkeypatch, state):
    project = world["project"]
    # A signal is stored as 1, true or "1": each counts, whichever read the
    # page took.
    for days, held in ((1, {"reasked": True}), (2, {"left_mid": "1"}), (8, {})):
        signals = {**held, "corrected": days == 1}
        fact(project, world["refunds"], at(days=days, hours=6), signals=signals)
    _with_errors(world)
    if state != "not counted":
        hour_counts.roll_up(project.id)
    if state == "changed since":
        fact(project, world["refunds"], at(hours=4), user="u1", sub=world["partial"])
        fact(project, world["billing"], at(days=9, hours=4), outcome="unresolved")
    counted = _pages(world)
    with monkeypatch.context() as patched:
        patched.setattr(hour_counts, "reading", lambda *args: None)
        plain = _pages(world)
    for name, page in plain.items():
        assert counted[name] == page, name
    page = plain["topic refunds prev7"]
    of_all = {"reasked": 2, "left_mid": 1, "corrected": 1, "asked_human": 0}
    for signal, count in of_all.items():
        rate = count / page["topic"]["sessions"]
        assert page["signals"][signal]["rate"] == pytest.approx(rate, abs=1e-4)


def test_a_window_reads_whole_hours_and_the_rest_from_its_units(rolled):
    project = rolled["project"]
    first = _hour(WINDOW[0]) + timedelta(hours=1)
    found = hour_counts.reading(project, "want", WINDOW)
    assert (found.first, found.end) == (first, _hour(NOW))
    assert found.stretches == ((WINDOW[0], first), (_hour(NOW), NOW))
    hours = WINDOWS["on_the_hour"]
    assert hour_counts.reading(project, "want", hours).stretches == ()
    assert hour_counts.reading(project, "want", WINDOWS["minutes"]) is None
    # Adjoining hours are read as one stretch, with the edge they touch.
    for hour in (_hour(NOW) - timedelta(hours=1), first, first + timedelta(hours=1)):
        hour_counts._mark(str(project.id), "want", [hour])
    found = hour_counts.reading(project, "want", WINDOW)
    assert found.stretches == (
        (WINDOW[0], first + timedelta(hours=2)),
        (_hour(NOW) - timedelta(hours=1), NOW),
    )


def test_a_window_with_most_hours_changed_is_read_from_its_units(rolled):
    project = rolled["project"]
    window = (ON_THE_HOUR - timedelta(hours=10), ON_THE_HOUR)
    hours = [window[0] + timedelta(hours=n) for n in range(10)]
    hour_counts._mark(str(project.id), "want", hours[:5])
    assert hour_counts.reading(project, "want", window) is not None
    hour_counts._mark(str(project.id), "want", hours[5:6])
    assert hour_counts.reading(project, "want", window) is None
    # And one with more stretches apart than a read of ranges is worth.
    week = WINDOWS["on_the_hour"]
    apart = [week[0] + timedelta(hours=3 * n) for n in range(50)]
    hour_counts._mark(str(project.id), "want", apart)
    assert hour_counts.reading(project, "want", week) is None


# ── Marking ─────────────────────────────────────────────────────────────────
def test_each_write_marks_the_hours_it_changed_and_no_other(rolled):
    project = rolled["project"]
    started = at(days=2, hours=9)

    def marks_of(work) -> dict:
        TopicHourMark.objects.filter(project=project).delete()
        work()
        return _marks(project)

    made: list = []
    here = {_hour(started)}
    marked = marks_of(lambda: made.append(fact(project, rolled["refunds"], started)))
    assert marked == {"": here, "want": here}
    unit = made[0]

    def reread(**fields):
        return lambda: store.upsert_fact(project, "sessions", unit.unit_id, **fields)

    # What the counts hold of a unit, each on its own.
    for fields in (
        {"outcome": "escalated"},
        {"feeling": "frustrated"},
        {"no_tool": True},
        {"silent_failure": True},
        {"failure_present": True},
        {"reading_mode": "basic"},
        {"signals": {"reasked": 1}},
        {"metrics": {"cost_usd": 0.5}},
        {"metrics": {"cost_usd": 0.5, "error_count": 3}},
    ):
        assert marks_of(reread(**fields)) == {"": here, "want": here}, fields
    # What they do not.
    for fields in (
        {"summary": "Another", "user_id": "someone", "attrs": {"plan": "pro"}},
        {"metrics": {"cost_usd": 0.5, "error_count": 3, "latency_ms": 9}},
        {"lens_readings": {"want": {"answer": "x"}}, "embed_model": "m"},
        {"outcome": "escalated"},
    ):
        assert marks_of(reread(**fields)) == {}, fields
    # The falls-short lens found no problem in it: every unit's count alone
    # holds that, but a fact's change marks its assignments too.
    clean = {"short": {"answer": "", "label": ""}}
    assert "" in marks_of(reread(lens_readings=clean))
    # A re-read that finds it began in another hour moves its places there
    # with it: both hours, of every unit and of the lens.
    earlier = started - timedelta(hours=3)
    for before, start in ((started, earlier), (earlier, started)):
        both = {_hour(before), _hour(start)}
        assert marks_of(reread(started_at=start)) == {"": both, "want": both}

    def place(topic, by="centroid", version=2):
        return lambda: store.assign(
            project,
            "want",
            unit,
            str(topic.id),
            assigned_by=by,
            taxonomy_version=version,
        )

    assert marks_of(place(rolled["billing"])) == {"want": here}
    # The same place again, by another version of the sorting.
    assert marks_of(place(rolled["billing"], version=3)) == {}
    # A unit that starts earlier leaves its hour for another.
    later = started - timedelta(hours=5)
    unit.started_at = later
    assert marks_of(place(rolled["billing"])) == {"want": here | {_hour(later)}}
    marked = marks_of(lambda: store.erase_units(str(project.id), [unit.unit_id]))
    assert marked == {"": here, "want": {_hour(later)}}
    # Hidden rows are in no count.
    hidden = fact(project, rolled["refunds"], started)
    store.tombstone_units(str(project.id), [hidden.unit_id])
    assert marks_of(lambda: store.erase_units(str(project.id), [hidden.unit_id])) == {}


def test_every_kind_of_write_leaves_the_counts_its_units(rolled):
    project = rolled["project"]
    refunds, billing, partial = rolled["refunds"], rolled["billing"], rolled["partial"]
    other = Topic.objects.create(project=project, lens="want", name="Shipping")

    def recounted() -> None:
        assert_reads_exact(project)
        assert hour_counts.roll_up(project.id)["left"] is None
        assert_counts_whole(project)
        assert_reads_exact(project)

    # Odd values the read counts as it counts them: strings, booleans, 1.0.
    odd = [
        fact(
            project,
            refunds,
            at(hours=7),
            metrics={"error_count": "3", "cost_usd": "0.5"},
        ),
        fact(
            project,
            billing,
            at(days=1, hours=9),
            metrics={"error_count": 0, "cost_usd": 2},
        ),
        fact(
            project,
            None,
            at(days=3, hours=1),
            signals={"reasked": True, "corrected": "1"},
        ),
        fact(project, other, at(days=5), signals={"reasked": 1.0, "left_mid": "yes"}),
        fact(project, other, at(days=9), sub=partial, signals={"asked_human": False}),
    ]
    recounted()

    # A re-read changes what the units count as.
    store.upsert_fact(
        project,
        "sessions",
        odd[0].unit_id,
        outcome="escalated",
        feeling="frustrated",
        no_tool=True,
        metrics={"cost_usd": 0.25},
        signals={"reasked": 1},
    )
    recounted()

    # Or finds that it began in another hour, or on another day.
    for unit, began in ((odd[1], timedelta(hours=2)), (odd[3], timedelta(days=2))):
        store.upsert_fact(
            project, "sessions", unit.unit_id, started_at=unit.started_at - began
        )
    recounted()

    # Moves: many at once, by a person, back again, and a raw update.
    store.assign_many(
        project,
        "want",
        odd[:3],
        str(other.id),
        assigned_by="centroid",
        taxonomy_version=2,
    )
    store.assign(
        project,
        "want",
        odd[3],
        str(billing.id),
        assigned_by="human",
        taxonomy_version=2,
    )
    TopicAssignment.no_workspace_objects.filter(
        project=project, lens="want", topic=billing
    ).update(sub_topic_id=partial.id)
    recounted()

    # A topic merged away, then one deleted outright: its units go to Other
    # (SET_NULL).
    Topic.objects.filter(pk=billing.pk).update(
        status="merged", merged_into_id=refunds.pk
    )
    assert_reads_exact(project)
    Topic._base_manager.filter(pk=other.pk).delete()
    assert TopicAssignment.no_workspace_objects.filter(
        project=project, topic__isnull=True, unit_id=odd[0].unit_id
    ).exists()
    recounted()

    # Retention, then erasure (facts first, then their assignments).
    store.tombstone_units(str(project.id), [odd[1].unit_id])
    store.erase_units(str(project.id), [odd[2].unit_id, odd[4].unit_id])
    recounted()

    # An assignment written before its fact, in one transaction.
    fact_id = uuid.uuid4()
    started = at(days=2, hours=5)
    TopicAssignment.no_workspace_objects.create(
        project=project,
        lens="want",
        fact_id=fact_id,
        unit_id="late-unit",
        started_at=started,
        topic=refunds,
    )
    TopicSessionFact.no_workspace_objects.create(
        id=fact_id,
        project=project,
        unit="sessions",
        unit_id="late-unit",
        started_at=started,
        outcome="resolved",
        signals={"corrected": 1},
    )
    recounted()


# ── Recounting beside writers ───────────────────────────────────────────────
class _Held:
    """``work()`` in a transaction on a connection of its own, held open
    until ``commit``."""

    def __init__(self, work):
        self.errors: list = []
        self._written, self._release = threading.Event(), threading.Event()
        self._thread = threading.Thread(target=self._run, args=(work,))
        self._thread.start()
        assert self._written.wait(30)
        assert not self.errors, self.errors

    def _run(self, work):
        try:
            with transaction.atomic():
                with connection.cursor() as cursor:
                    # A wait for another writer fails instead of hanging.
                    cursor.execute("SET LOCAL lock_timeout = '3s'")
                work()
                self._written.set()
                self._release.wait(60)
        except Exception as exc:  # noqa: BLE001 - raised by ``commit``
            self.errors.append(exc)
            self._written.set()
        finally:
            connections.close_all()

    def commit(self):
        self._release.set()
        self._thread.join(60)
        if self.errors:
            raise self.errors[0]


@pytest.mark.django_db(transaction=True)
def test_writers_of_one_topic_and_hour_never_wait_for_each_other(rolled):
    project = rolled["project"]
    hour = at(days=1, hours=3)
    held = [
        _Held(lambda: fact(project, rolled["refunds"], hour, user="a")),
        _Held(lambda: fact(project, rolled["refunds"], hour, user="b")),
        _Held(lambda: fact(project, rolled["refunds"], hour, user="c")),
    ]
    # Nor for a recount, which counts what is committed.
    fact(project, rolled["refunds"], at(days=2, hours=3))
    for writer in reversed(held):
        writer.commit()
    assert_reads_exact(project)
    hour_counts.roll_up(project.id)
    assert_counts_whole(project)


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("fact_first", [True, False])
def test_a_fact_write_and_a_move_at_once_are_both_counted(rolled, fact_first):
    """A re-read of a unit and a move of the same unit, in overlapping
    transactions, whichever ends first."""
    project, billing = rolled["project"], rolled["billing"]
    unit = next(
        f for f in store.facts(project, window=WINDOW) if f.outcome == "resolved"
    )

    def reread():
        TopicSessionFact.no_workspace_objects.filter(pk=unit.pk).update(
            outcome="escalated", signals={"reasked": 1}
        )

    def move():
        TopicAssignment.no_workspace_objects.filter(
            fact_id=unit.pk, lens="want"
        ).update(topic_id=billing.id, sub_topic_id=None)

    writers = [_Held(reread), _Held(move)]
    for writer in writers if fact_first else reversed(writers):
        writer.commit()
        assert_reads_exact(project)
    hour_counts.roll_up(project.id)
    assert_counts_whole(project)


@pytest.mark.django_db(transaction=True)
def test_a_recount_waits_for_a_fact_write_that_missed_a_new_assignment(
    rolled, monkeypatch
):
    """A transaction re-reads a unit another is just placing: it marks the
    assignments it sees, not the new one. The new one's own mark is not
    answered before the re-read's values can be counted."""
    project = rolled["project"]
    unit = fact(project, None, at(days=1, hours=5))
    TopicAssignment.no_workspace_objects.filter(fact_id=unit.pk).delete()
    hour_counts.roll_up(project.id)

    reread = _Held(
        lambda: TopicSessionFact.no_workspace_objects.filter(pk=unit.pk).update(
            outcome="escalated"
        )
    )
    # Started in another hour than the fact says, so nothing marks it but
    # its own transaction.
    TopicAssignment.no_workspace_objects.create(
        project=project,
        lens="want",
        fact=unit,
        unit_id=unit.unit_id,
        started_at=at(days=4, hours=5),
        topic=rolled["refunds"],
    )
    monkeypatch.setattr(hour_counts, "WRITERS_WAIT_S", 0.5)
    assert set(hour_counts._writing([str(project.id)])[str(project.id)]) != set()
    assert hour_counts.roll_up(project.id) == {"hours": 0, "left": "writers"}
    assert _marks(project)["want"] == {_hour(at(days=4, hours=5))}
    reread.commit()
    assert hour_counts._writing([str(project.id)]) == {str(project.id): set()}
    assert_reads_exact(project)
    assert hour_counts.roll_up(project.id)["left"] is None
    assert_counts_whole(project)
    counted = TopicHourCount.objects.get(
        project=project, lens="want", hour=_hour(at(days=4, hours=5))
    )
    assert (counted.n, counted.o_escalated, counted.odd) == (1, 1, 1)


def another_project(project, name) -> Project:
    """A project beside ``project``, without a unit."""
    made: Project = Project.objects.create(
        name=name,
        organization=project.organization,
        workspace=project.workspace,
        model_type=project.model_type,
        trace_type=project.trace_type,
    )
    return made


@pytest.fixture
def neighbour(world):
    """Another project with one unit, its hours counted."""
    other = another_project(world["project"], "Neighbour")
    live(other)
    unit = fact(other, topic(other, "Theirs"), at(days=1, hours=5))
    assert hour_counts.roll_up(other.id)["left"] is None
    return {"project": other, "unit": unit}


@pytest.mark.django_db(transaction=True)
def test_a_long_write_in_one_project_holds_back_no_other(
    rolled, neighbour, monkeypatch
):
    """Its own project waits for it, and takes none of the pass from the
    others meanwhile."""
    project, other = rolled["project"], neighbour["project"]
    long_write = _Held(
        lambda: TopicSessionFact.no_workspace_objects.filter(
            pk=neighbour["unit"].pk
        ).update(outcome="escalated")
    )
    # Something to recount in both: the long write's own mark is not there
    # to see before it ends.
    fact(project, rolled["refunds"], at(days=1, hours=3))
    fact(other, None, at(days=2, hours=3))
    monkeypatch.setattr(hour_counts, "WRITERS_WAIT_S", 30.0)
    began = time.monotonic()
    assert hour_counts.roll_up(project.id) == {"hours": 2, "left": None}
    assert time.monotonic() - began < 20
    assert_counts_whole(project)

    fact(project, rolled["refunds"], at(days=1, hours=2))
    monkeypatch.setattr(hour_counts, "WRITERS_WAIT_S", 0.5)
    left: dict = {}
    monkeypatch.setattr(
        hour_counts, "_log", lambda began, done: left.update({p.pid: p for p in done})
    )
    assert hour_counts.roll_up_all(60) == {"projects": 2, "hours": 2, "left": 1}
    assert left[str(project.id)].left is None
    assert left[str(other.id)].left == "writers"
    assert_counts_whole(project)
    assert_reads_exact(other)

    long_write.commit()
    assert hour_counts.roll_up_all(60)["left"] == 0
    assert_counts_whole(other)


@pytest.mark.django_db(transaction=True)
def test_a_change_made_during_a_recount_keeps_its_hour_marked(rolled, monkeypatch):
    project = rolled["project"]
    started = at(days=1, hours=4)
    fact(project, rolled["refunds"], started)
    real = hour_counts._writing

    def then_another(pids):
        # Its mark is not among those this recount read.
        fact(project, rolled["refunds"], started, outcome="escalated")
        return real(pids)

    monkeypatch.setattr(hour_counts, "_writing", then_another)
    hour_counts.roll_up(project.id)
    assert _marks(project) == {"": {_hour(started)}, "want": {_hour(started)}}
    assert_reads_exact(project)
    monkeypatch.setattr(hour_counts, "_writing", real)
    hour_counts.roll_up(project.id)
    assert_counts_whole(project)


@pytest.mark.django_db(transaction=True)
def test_two_recounts_of_a_project_do_not_run_at_once(rolled):
    project = rolled["project"]
    fact(project, rolled["refunds"], at(days=1, hours=4))
    other = _Held(
        lambda: list(
            TopicHourCountState.objects.select_for_update().filter(project=project)
        )
    )
    assert hour_counts.roll_up(project.id) == {"hours": 0, "left": "busy"}
    assert_reads_exact(project)
    other.commit()
    assert hour_counts.roll_up(project.id)["hours"] == 2


@pytest.mark.django_db(transaction=True)
def test_the_counts_are_the_units_under_many_writers_at_once(rolled):
    """Placing, re-reading, moving, erasing and recounting one topic's hours
    from several connections, with a reader comparing the two reads in one
    snapshot throughout; and the recount at the end."""
    project = rolled["project"]
    topics = [rolled["refunds"], rolled["billing"], rolled["new"]]
    hours = [ON_THE_HOUR - timedelta(hours=n, minutes=30) for n in (1, 2, 3, 30)]
    stop = time.monotonic() + 8
    failures: list = []
    done: dict[str, int] = {}

    def keep(name, work):
        def run():
            rnd = random.Random(name)
            try:
                while time.monotonic() < stop:
                    try:
                        work(rnd)
                        done[name] = done.get(name, 0) + 1
                    except Exception as exc:  # noqa: BLE001
                        # Two of these writers can lock each other's rows in
                        # opposite orders, with the counts or without.
                        if "deadlock" not in str(exc):
                            raise
            except Exception as exc:  # noqa: BLE001 - raised below
                failures.append((name, repr(exc)))
            finally:
                connections.close_all()

        return threading.Thread(target=run)

    def place(rnd):
        with transaction.atomic():
            for _ in range(5):
                fact(
                    project,
                    rnd.choice(topics),
                    rnd.choice(hours),
                    outcome=rnd.choice(["resolved", "escalated", "unresolved"]),
                    metrics={
                        "cost_usd": rnd.random(),
                        "error_count": rnd.choice([0, 2]),
                    },
                )

    def some(rnd):
        found = list(
            TopicSessionFact.no_workspace_objects.filter(
                project=project, started_at__in=hours
            ).values_list("pk", "unit_id")[:200]
        )
        return rnd.sample(found, min(5, len(found)))

    def reread(rnd):
        for _, unit_id in some(rnd):
            store.upsert_fact(
                project,
                "sessions",
                unit_id,
                outcome=rnd.choice(["resolved", "abandoned"]),
                signals={"reasked": rnd.choice([0, 1])},
                metrics={"cost_usd": rnd.random()},
            )

    def move(rnd):
        TopicAssignment.no_workspace_objects.filter(
            project=project, fact_id__in=[pk for pk, _ in some(rnd)]
        ).update(topic_id=rnd.choice(topics).id)

    def erase(rnd):
        ids = [unit_id for _, unit_id in some(rnd)[:2]]
        remove = rnd.choice([store.erase_units, store.tombstone_units])
        remove(str(project.id), ids)
        time.sleep(0.05)

    def roll(rnd):
        hour_counts.roll_up(project.id, seconds=2)

    def read(rnd):
        with transaction.atomic():
            with connection.cursor() as cursor:
                cursor.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
            window = WINDOWS["on_the_hour"]
            _same(_grouped(project, "want", window), _raw_rows(project, "want", window))

    jobs = {"roll": roll, "read": read, "erase": erase, "move": move, "reread": reread}
    jobs.update({f"place{n}": place for n in range(3)})
    threads = [keep(name, work) for name, work in jobs.items()]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(90)

    assert failures == []
    assert set(done) == set(jobs)
    assert_reads_exact(project)
    assert hour_counts.roll_up(project.id)["left"] is None
    assert_counts_whole(project)


def test_a_pass_out_of_time_leaves_the_rest_marked(world, monkeypatch):
    project = world["project"]
    monkeypatch.setattr(hour_counts, "HOURS_AT_ONCE", 1)
    clock = iter(range(0, 10_000))
    monkeypatch.setattr(hour_counts.time, "monotonic", lambda: next(clock))
    first = hour_counts.roll_up(project.id, seconds=12)
    monkeypatch.undo()
    assert first["left"] == "time" and first["hours"] > 0
    left = _marks(project)
    counted = TopicHourCount.objects.filter(project=project).values_list(
        "hour", flat=True
    )
    # The newest hours first.
    assert min(counted) >= max(hour for hours in left.values() for hour in hours)
    assert_reads_exact(project)
    hour_counts.roll_up(project.id)
    assert_counts_whole(project)


@pytest.mark.django_db(transaction=True)
def test_a_backlog_is_recounted_before_another_projects_writer_is_waited_for(
    rolled, neighbour, monkeypatch
):
    """One project has more hours marked than a pass looks up at once, and a
    transaction writing in another one does not end: the pass goes on
    looking up the first one's until none is left, and only then waits."""
    project, other = rolled["project"], neighbour["project"]
    long_write = _Held(
        lambda: TopicSessionFact.no_workspace_objects.filter(
            pk=neighbour["unit"].pk
        ).update(outcome="escalated")
    )
    monkeypatch.setattr(hour_counts, "MARKS_AT_ONCE", 3)
    hours = hour_counts._held_hours(str(project.id), "want")
    assert len(hours) > 3 * hour_counts.MARKS_AT_ONCE
    hour_counts._mark(str(project.id), "want", hours)
    fact(other, None, at(days=2, hours=3))
    waiting = set(hour_counts.waiting_projects())
    assert waiting == {str(project.id), str(other.id)}
    left_at_the_wait: list = []

    def wait(_seconds):
        left_at_the_wait.append(_marks(project))
        long_write.commit()

    monkeypatch.setattr(
        hour_counts, "time", SimpleNamespace(monotonic=time.monotonic, sleep=wait)
    )
    try:
        assert hour_counts.roll_up_all(60)["left"] == 0
    finally:
        long_write.commit()
    assert left_at_the_wait and left_at_the_wait[0] == {}
    assert_counts_whole(project)
    assert_counts_whole(other)


class _Paced:
    """Passes over projects that are only names, on a clock that nothing but
    their work and the waits for their writers moves: ``backlog`` is how
    many runs of hours each has marked, a second to recount each, and
    ``writing`` until when a transaction writes to it."""

    def __init__(self, monkeypatch, backlog: dict, writing: dict):
        self.now = 0.0
        self.backlog, self.writing = backlog, writing
        self.turns: list[str] = []
        self.waits = 0
        clock = SimpleNamespace(monotonic=lambda: self.now, sleep=self._sleep)
        for name, fake in {
            "time": clock,
            "waiting_projects": lambda: list(backlog),
            "_marked_already": lambda projects: set(backlog),
            "_marked": self._marked,
            "_recount": self._recount,
            "_writing": self._writing,
        }.items():
            monkeypatch.setattr(hour_counts, name, fake)

    def _sleep(self, seconds):
        self.waits += 1
        self.now += seconds

    def _marked(self, pid, before):
        return [("want", {before: [1]})] * min(self.backlog[pid], 3)

    def _recount(self, pid, lens, marks):
        if pid == "down":
            raise RuntimeError(pid)
        if pid == "busy":
            raise hour_counts.Busy(pid)
        self.turns.append(pid)
        self.backlog[pid] -= 1
        self.now += 1

    def _writing(self, pids):
        return {p: {"w"} if self.now < self.writing.get(p, 0) else set() for p in pids}


def test_a_pass_shares_its_time_among_the_projects_it_can_recount(monkeypatch):
    """An equal share each while it has hours to recount: weeks of them in
    one hold up no other's, one written to all along costs the others
    nothing, and one that fails stops nobody."""
    backlog = {"weeks": 1000, "few": 4, "down": 1, "busy": 1, "written": 2}
    paced = _Paced(monkeypatch, backlog, {"written": 1000})
    found = hour_counts.roll_up_all(60)
    assert found == {"projects": 5, "hours": 60, "left": 4}
    assert paced.turns == ["weeks", "few"] * 4 + ["weeks"] * 52
    assert paced.waits == 0


def test_a_project_is_recounted_as_soon_as_its_writers_are_done(monkeypatch):
    """Though another still has weeks of hours to recount."""
    paced = _Paced(monkeypatch, {"weeks": 1000, "written": 2}, {"written": 10})
    assert hour_counts.roll_up_all(60)["left"] == 1
    assert paced.turns[:13] == ["weeks"] * 10 + ["written"] * 2 + ["weeks"]
    assert paced.waits == 0


@pytest.mark.parametrize("until, left", [(5, 0), (1000, 1)])
def test_a_pass_waits_for_writers_when_nothing_else_is_left(monkeypatch, until, left):
    paced = _Paced(monkeypatch, {"few": 1, "written": 2}, {"written": until})
    assert hour_counts.roll_up_all(60)["left"] == left
    assert paced.turns == ["few"] + ["written"] * (0 if left else 2)
    assert paced.waits > 0
    waited = hour_counts.WRITERS_WAIT_S if left else 7
    assert paced.now == pytest.approx(waited, abs=0.3)


def test_the_first_passes_after_an_upgrade_stop_marking_in_time(monkeypatch):
    """Marking a project's whole history takes a while: past MARKING of the
    pass the next pass goes on with the others, and the ones marked have
    their newest hours recounted now."""
    clock = {"now": 0.0}
    names = [f"p{n}" for n in range(6)]
    begun: list = []
    counted: list = []
    monkeypatch.setattr(hour_counts, "waiting_projects", lambda: names)
    monkeypatch.setattr(hour_counts, "_marked_already", lambda projects: {"p5"})
    monkeypatch.setattr(hour_counts, "_writing", lambda pids: {p: set() for p in pids})
    monkeypatch.setattr(hour_counts.time, "monotonic", lambda: clock["now"])

    def begin(self):
        begun.append(self.pid)
        clock["now"] += 10

    def marked(pid, before):
        return [] if pid in counted else [("want", {before: [1]})]

    def recount(pid, lens, marks):
        counted.append(pid)
        clock["now"] += 1

    monkeypatch.setattr(hour_counts._Project, "begin", begin)
    monkeypatch.setattr(hour_counts, "_marked", marked)
    monkeypatch.setattr(hour_counts, "_recount", recount)

    assert hour_counts.roll_up_all(50) == {"projects": 6, "hours": 4, "left": 2}
    assert begun == ["p0", "p1", "p2"]
    assert sorted(counted) == ["p0", "p1", "p2", "p5"]
    assert clock["now"] < 50

    # Out of time altogether, nothing more is begun or looked at.
    del begun[:], counted[:]
    assert hour_counts.roll_up_all(0) == {"projects": 6, "hours": 0, "left": 6}
    assert begun == counted == []


@pytest.mark.django_db(transaction=True)
def test_the_schedule_runs_the_recount(rolled):
    from tfc.temporal.schedules.tracer import TRACER_SCHEDULES
    from tracer.tasks.topic_hour_counts import roll_topic_hour_counts

    (schedule,) = (
        s for s in TRACER_SCHEDULES if s.schedule_id == "roll-topic-hour-counts"
    )
    assert schedule.activity_name == "roll_topic_hour_counts"
    fact(rolled["project"], rolled["refunds"], at(hours=2))
    assert roll_topic_hour_counts() == {"projects": 1, "hours": 2, "left": 0}
    assert_counts_whole(rolled["project"])


# ── A project from before the marks, and the check ──────────────────────────
def _from_before(project) -> None:
    """The project as the migration leaves one that already held units."""
    TopicHourCount.objects.filter(project=project).delete()
    TopicHourMark.objects.filter(project=project).delete()
    TopicHourCountState.objects.update_or_create(
        project=project, defaults={"marked_at": None}
    )


def test_a_project_from_before_the_marks_reads_its_units_until_counted(world):
    project = world["project"]
    _from_before(project)
    assert hour_counts.reading(project, "want", WINDOW) is None
    assert_reads_exact(project)
    # A unit written before the migration and removed after it: the count it
    # is in was never taken, so nothing is taken off one.
    store.tombstone_units(
        str(project.id), [f.unit_id for f in store.facts(project)][:3]
    )
    store.erase_units(str(project.id), [f.unit_id for f in store.facts(project)][:2])
    assert hour_counts.waiting_projects() == [str(project.id)]
    assert hour_counts.roll_up(project.id)["left"] is None
    assert_counts_whole(project)
    assert_reads_exact(project)
    assert hour_counts.waiting_projects() == []


@pytest.mark.django_db(transaction=True)
def test_no_count_is_used_once_a_change_could_go_unmarked(rolled, neighbour):
    """A trigger switched off (one that is gone: the migration's tests): the
    next pass finds it and has every project read from its units, one that
    has no state yet too, until the changes are all marked again."""
    project, other = rolled["project"], neighbour["project"]
    TopicHourCountState.objects.filter(project=other).delete()
    name = "topic_hour_mark_asg_upd"

    def switch(how):
        with connection.cursor() as cursor:
            cursor.execute(f"ALTER TABLE tracer_topic_assignment {how} TRIGGER {name}")

    switch("DISABLE")
    try:
        assert hour_counts.missing() == [name]
        TopicAssignment.no_workspace_objects.filter(
            project=project, topic=rolled["refunds"]
        ).update(topic_id=rolled["billing"].id)
        assert _marks(project) == {}
        assert hour_counts.waiting_projects() == []

        assert hour_counts.roll_up_all(60) == {"projects": 0, "hours": 0, "left": 0}

        assert hour_counts.reading(project, "want", WINDOW) is None
        assert_reads_exact(project)
        states = dict(TopicHourCountState.objects.values_list("project", "marked_at"))
        assert states == {project.pk: None, other.pk: None}
        # Nothing marks its hours and counts them meanwhile.
        halted = {"hours": 0, "left": "triggers"}
        assert hour_counts.roll_up(project.id) == halted
        hour_counts._mark_every_hour(str(project.id))
        # The command says what switches it on; putting triggers back is for
        # those that are gone, and leaves this one off.
        assert hour_counts.gone() == []
        for args in ([], ["--install-triggers"]):
            with pytest.raises(CommandError) as said:
                call_command("backfill_topic_hour_counts", *args, stdout=StringIO())
            line = f"ALTER TABLE tracer_topic_assignment ENABLE TRIGGER {name};"
            assert line in str(said.value)
            assert "--install-triggers" not in str(said.value)
        assert _marks(project) == {}
        assert hour_counts.reading(project, "want", WINDOW) is None
    finally:
        switch("ENABLE")
    assert hour_counts.missing() == []
    assert hour_counts.roll_up_all(60)["left"] == 0
    for whole in (project, other):
        assert_counts_whole(whole)
        assert_reads_exact(whole)


@pytest.mark.django_db(transaction=True)
def test_the_check_finds_what_was_written_with_a_trigger_off(rolled):
    """Off and on again between two passes: nothing saw it off, and only the
    check, which INSTALLATION.md asks for then, finds what it left out."""
    project = rolled["project"]
    table = "ALTER TABLE tracer_topic_session_fact"
    with connection.cursor() as cursor:
        cursor.execute(f"{table} DISABLE TRIGGER USER")
    try:
        store.facts(project).update(outcome="unresolved")
    finally:
        with connection.cursor() as cursor:
            cursor.execute(f"{table} ENABLE TRIGGER USER")
    assert hour_counts.missing() == [] and _marks(project) == {}
    assert hour_counts.roll_up(project.id)["hours"] == 0
    with pytest.raises(CommandError, match="counted again"):
        call_command("backfill_topic_hour_counts", "--check", stdout=StringIO())
    assert_counts_whole(project)
    assert_reads_exact(project)


def test_the_check_finds_a_wrong_count_and_has_it_counted_again(rolled):
    project = rolled["project"]
    assert hour_counts.check(project.id) == []
    row = TopicHourCount.objects.filter(project=project, lens="want").first()
    TopicHourCount.objects.filter(pk=row.pk).update(n=-1)
    lost = TopicHourCount.objects.filter(project=project, lens="").first()
    lost.delete()
    extra = _hour(at(days=11, hours=3))
    TopicHourCount.objects.create(
        project=project, lens="short", hour=extra, unit="sessions", n=4
    )

    found = {(lens, day) for lens, day, _ in hour_counts.check(project.id)}

    assert found == {
        ("want", row.hour.date()),
        ("", lost.hour.date()),
        ("short", extra.date()),
    }
    # Read from their units at once, and counted again on the next pass.
    assert_reads_exact(project)
    hour_counts.roll_up(project.id)
    assert_counts_whole(project)


def test_the_command_counts_every_waiting_project_and_checks_them(world):
    project = world["project"]
    _from_before(project)

    def run(*args) -> str:
        out = StringIO()
        call_command("backfill_topic_hour_counts", *args, stdout=out)
        return out.getvalue()

    said = run("--check")
    assert f"{project.id}: " in said and "hour(s) counted" in said
    assert "the counts are their units'" in said
    assert_counts_whole(project)
    assert "No project waits" in run("--quiet")

    TopicHourCount.objects.filter(project=project, lens="want").update(n=7)
    with pytest.raises(CommandError, match="counted again"):
        run("--check", "--project", str(project.id))
    assert_counts_whole(project)


@pytest.mark.django_db(transaction=True)
def test_deleting_a_project_leaves_none_of_its_counts(rolled):
    from tracer.services.project_deletion import soft_delete_projects

    project = rolled["project"]
    fact(project, rolled["refunds"], at(hours=2))
    soft_delete_projects(Project.all_objects.filter(pk=project.pk), "observe")

    for model in (TopicHourCount, TopicHourMark, TopicHourCountState):
        assert not model.objects.filter(project_id=project.pk).exists()
    assert not TopicAssignment.no_workspace_objects.filter(project=project).exists()
    assert hour_counts.waiting_projects() == []
