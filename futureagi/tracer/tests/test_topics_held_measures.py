"""A measure stored under a key (an attribute, the thumbs-down votes, an eval's
result), which few sessions may hold.

Every page counts its units without the measure (``analytics.read_apart``),
finds the units that hold a reading once (``analytics.holders``), and reads the
measure from those alone (``analytics.holding``), grouped: not one topic,
sub-topic or side of a release at a time. These tests pin that each number is
the one a read of every unit gives, set against the readings added up here in
Python, and that the reads do not grow with the topics.
"""

from __future__ import annotations

from collections import defaultdict
from datetime import UTC, timedelta

import pytest
from django.core.cache import cache
from django.db import connection
from django.test.utils import CaptureQueriesContext

from tracer.models.topics import (
    Topic,
    TopicAssignment,
    TopicHourCount,
    TopicStatus,
)
from tracer.services.topics import (
    analytics,
    changes,
    freshness,
    hour_counts,
    measures,
    store,
    topic_detail,
)
from tracer.services.topics.explore import moved
from tracer.tests import test_topics_overview_2_reads as reads
from tracer.tests._topics import topic
from tracer.tests.test_topics_overview_2_reads import EVAL_ID, NOW, at, fact

pytestmark = pytest.mark.django_db

# The Topics list's pinned world (a merged topic, a hidden one, Other, a
# sub-topic), as a fixture of this module too.
world = reads.world

HOUR = NOW.replace(minute=0, second=0) + timedelta(hours=1)
WINDOW = (HOUR - timedelta(days=7), HOUR)
BEFORE = (WINDOW[0] - timedelta(days=7), WINDOW[0])
VOTES = "user.thumbs_down"
# A thumbs annotation's votes, as the annotate drawer stores them.
WORDS = "annotation.thumbs"
DOWN = {"down": 1, "up": 0}
MEASURES = ("thumbs_down_rate", "attr:seats", f"eval:{EVAL_ID}")


@pytest.fixture
def voted(world):
    """The world with a reading of each measure on some of its sessions, in
    every kind of topic it has and in both weeks: every second one voted,
    every third has seats, and a few ran the eval (one with a score and no
    pass or fail). One session is of a trace, which the pages leave out."""
    project = world["project"]
    also = fact(project, world["refunds"], at(days=9, hours=3), sub=world["partial"])
    traced = fact(project, world["billing"], at(days=5, hours=5))
    # In the order the world made them, whose starts tie.
    for index, row in enumerate(store.facts(project).order_by("created_at")):
        attrs: dict = {"plan": "thumbs up"}
        if index % 2 == 0 or row.pk == also.pk:
            attrs[VOTES] = index % 4 < 2
        if index % 3 == 0 or row.pk == also.pk:
            attrs["seats"] = index + 0.5
        if index % 4 == 3 or index == 1 or row.pk == also.pk:
            passed = None if index == 7 else index % 8 == 3
            row.evals = {EVAL_ID: {"passed": passed, "score": index / 10}}
        row.attrs = attrs
        row.save(update_fields=["attrs", "evals"])
    type(traced).no_workspace_objects.filter(pk=traced.pk).update(unit="traces")
    return world


def list_of(world, measure, **kwargs):
    kwargs.setdefault("daily_measure", True)
    return analytics.overview(
        world["project"],
        kwargs.pop("lens", "want"),
        window=WINDOW,
        compare=kwargs.pop("compare", "prev7"),
        measure_id=measure,
        unit_ids=kwargs.pop("unit_ids", None),
        sort=None,
        with_why=False,
        **kwargs,
    )


def cards_of(world, measure, lens="want"):
    return changes.cards(
        world["project"],
        lens,
        window=WINDOW,
        compare="prev7",
        measure_id=measure,
        unit_ids=None,
        filters=[],
    )


def page_of(world, measure, name="refunds", compare="prev7", unit_ids=None):
    return topic_detail.detail(
        world["project"],
        world[name],
        window=WINDOW,
        compare=compare,
        measure_id=measure,
        unit_ids=unit_ids,
    )


def moved_of(world, measure, name=None, compare="prev7", unit_ids=None):
    return moved.compute(
        world["project"],
        lens="want",
        window=WINDOW,
        compare=compare,
        measure_id=measure,
        unit_ids=unit_ids,
        topic_id=str(world[name].id) if name else None,
        params={},
        source="live",
    )


def pages(world, measure, unit_ids=None) -> dict:
    """Every page the measure can be picked on, whole, each read afresh."""
    calls = {
        "list": lambda: list_of(world, measure, unit_ids=unit_ids),
        "list alone": lambda: list_of(world, measure, compare="none"),
        "short": lambda: list_of(world, measure, lens="short"),
        "cards": lambda: cards_of(world, measure),
        "topic": lambda: page_of(world, measure, unit_ids=unit_ids),
        "topic alone": lambda: page_of(world, measure, compare="none"),
        "merged into": lambda: page_of(world, measure, "billing"),
        "sub-topic": lambda: page_of(world, measure, "partial"),
        "moved": lambda: moved_of(world, measure, unit_ids=unit_ids),
        "moved alone": lambda: moved_of(world, measure, compare="none"),
        "moved in a topic": lambda: moved_of(world, measure, "refunds"),
    }
    out = {}
    for name, call in calls.items():
        cache.clear()
        out[name] = rounded(call())
    return out


def rounded(value):
    """To nine places: a mean adds up in another order."""
    if isinstance(value, float):
        return round(value, 9)
    if isinstance(value, dict):
        return {key: rounded(item) for key, item in value.items()}
    if isinstance(value, list | tuple):
        return [rounded(item) for item in value]
    return value


def from_every_unit(monkeypatch):
    """The reads as they are without any of it: no hour counts, and each
    measure over every unit of its scope."""
    monkeypatch.setattr(hour_counts, "reading", lambda *args: None)
    monkeypatch.setattr(analytics, "read_apart", lambda *args: False)
    monkeypatch.setattr(analytics, "holding", lambda qs, *args: qs)


@pytest.mark.parametrize("few", [True, False], ids=["few hold it", "many hold it"])
@pytest.mark.parametrize("counted", [True, False], ids=["counted", "not counted"])
@pytest.mark.parametrize("measure", MEASURES)
def test_every_page_is_what_a_read_of_every_unit_gives(
    voted, monkeypatch, measure, counted, few
):
    project = voted["project"]
    if counted:
        hour_counts.roll_up(project.id)
        # And one hour changed since.
        late = fact(project, voted["refunds"], at(hours=4), sub=voted["partial"])
        late.attrs, late.evals = {VOTES: True, "seats": 2}, {EVAL_ID: {"passed": True}}
        late.save(update_fields=["attrs", "evals"])
    if not few:
        monkeypatch.setattr(analytics, "HOLDERS_MAX_UNITS", 1)
    found = pages(voted, measure)
    with monkeypatch.context() as patched:
        from_every_unit(patched)
        plain = pages(voted, measure)
    for name, page in plain.items():
        assert found[name] == page, name
    # Something was read: no page is the same for want of any number.
    rows = {row["name"]: row["measure"] for row in plain["list"]["topics"]}
    assert rows["Refunds"]["value"] is not None
    assert rows["Refunds"]["previous"] is not None
    assert plain["topic"]["subtopics"][0]["measure"]["value"] is not None
    assert plain["moved"]["extra"]["mode"] == "compare"


@pytest.mark.parametrize("few", [True, False], ids=["few hold it", "many hold it"])
def test_a_filters_units_are_read_alone(voted, monkeypatch, few):
    """Under a hub filter: the measure of the units it keeps."""
    project = voted["project"]
    hour_counts.roll_up(project.id)
    if not few:
        monkeypatch.setattr(analytics, "HOLDERS_MAX_UNITS", 1)
    kept = {
        row.unit_id for row in store.facts(project) if row.attrs.get(VOTES) is not False
    }
    found = pages(voted, "thumbs_down_rate", unit_ids=kept)
    with monkeypatch.context() as patched:
        from_every_unit(patched)
        plain = pages(voted, "thumbs_down_rate", unit_ids=kept)
    assert found == plain
    # Every vote against was left out, and only those.
    assert found["list"]["totals"]["measure"]["value"] == 1.0


# ── The votes added up here ─────────────────────────────────────────────────
def _readings(world, kinds, under=VOTES):
    """``(topic, sub-topic, when, vote)`` of every live session with a vote,
    each under the topic that counts it: a merged topic's under the one it
    went into, a hidden topic's under none. The list's rows count a trace too
    (``kinds``), as they count its units."""
    folds = {
        str(row.id): (
            str(row.merged_into_id)
            if row.status == TopicStatus.MERGED
            else None
            if row.status == TopicStatus.HIDDEN
            else str(row.id)
        )
        for row in Topic.objects.filter(project=world["project"])
    }
    rows = TopicAssignment.no_workspace_objects.filter(
        project=world["project"], lens="want", fact__unit__in=kinds
    ).select_related("fact")
    for row in rows:
        vote = row.fact.attrs.get(under)
        if vote is not None:
            topic_id = folds.get(str(row.topic_id)) if row.topic_id else None
            yield topic_id, str(row.sub_topic_id), row.started_at, vote


def _rates(world, window, key, kinds=("sessions",), under=VOTES, down=None) -> dict:
    """The share of votes down per group; ``down`` maps a stored vote to 1
    (down) or 0 (up) where it is not a yes/no whose true is down."""
    votes = defaultdict(list)
    for topic_id, sub_id, when, vote in _readings(world, kinds, under):
        if window[0] <= when < window[1]:
            votes[key(topic_id, sub_id, when)].append(down[vote] if down else vote)
    return {group: sum(held) / len(held) for group, held in votes.items()}


@pytest.mark.parametrize("counted", [True, False], ids=["counted", "not counted"])
def test_the_thumbs_down_rates_are_the_votes_added_up(voted, counted):
    project = voted["project"]
    if counted:
        hour_counts.roll_up(project.id)
    both = ("sessions", "traces")
    now, before = (
        _rates(voted, window, lambda topic_id, sub_id, when: topic_id, both)
        for window in (WINDOW, BEFORE)
    )
    assert len(now) >= 3 and before
    listed = list_of(voted, "thumbs_down_rate")
    days = _rates(
        voted,
        (HOUR - timedelta(days=14), HOUR),
        lambda topic_id, sub_id, when: (topic_id, when.astimezone(UTC).date()),
        both,
    )
    for row in listed["topics"]:
        assert row["measure"]["value"] == pytest.approx(now.get(row["id"]))
        assert row["measure"]["previous"] == pytest.approx(before.get(row["id"]))
        drawn = {point["date"]: point["value"] for point in row["measure_daily"]}
        for day, value in drawn.items():
            wanted = days.get((row["id"], day_of(day)))
            assert value == pytest.approx(wanted), (row["name"], day)
    everyone = _rates(voted, WINDOW, lambda *group: "all")
    assert listed["totals"]["measure"]["value"] == pytest.approx(everyone["all"])

    page = page_of(voted, "thumbs_down_rate")
    refunds = str(voted["refunds"].id)
    assert reads.cell(page, "measure")["value"] == pytest.approx(now[refunds], abs=1e-4)
    subs = [
        _rates(voted, window, lambda topic_id, sub_id, when: sub_id)
        for window in (WINDOW, BEFORE)
    ]
    [part] = page["subtopics"]
    value, prior = (rates[part["id"]] for rates in subs)
    assert part["measure"]["value"] == pytest.approx(value, abs=1e-4)
    assert part["measure"]["delta"] == pytest.approx(value - prior, abs=1e-4)
    assert page["measure_average"] == pytest.approx(everyone["all"], abs=1e-4)


@pytest.fixture
def worded(voted):
    """The voted world with every vote a thumbs annotation's word instead."""
    for row in store.facts(voted["project"]):
        if VOTES in row.attrs:
            attrs = dict(row.attrs)
            attrs[WORDS] = "down" if attrs.pop(VOTES) else "up"
            row.attrs = attrs
            row.save(update_fields=["attrs"])
    return voted


def test_annotation_word_votes_read_the_same_on_every_page(worded, monkeypatch):
    found = pages(worded, "thumbs_down_rate")
    with monkeypatch.context() as patched:
        from_every_unit(patched)
        plain = pages(worded, "thumbs_down_rate")
    for name, page in plain.items():
        assert found[name] == page, name
    assert analytics.window_votes(worded["project"], WINDOW) == f"thumbs:{WORDS}"

    both = ("sessions", "traces")
    now = _rates(
        worded, WINDOW, lambda topic_id, sub_id, when: topic_id, both, WORDS, DOWN
    )
    assert len(now) >= 3
    cache.clear()
    listed = list_of(worded, "thumbs_down_rate")
    for row in listed["topics"]:
        assert row["measure"]["value"] == pytest.approx(now.get(row["id"]))
    page = page_of(worded, "thumbs_down_rate")
    refunds = str(worded["refunds"].id)
    assert reads.cell(page, "measure")["value"] == pytest.approx(now[refunds], abs=1e-4)


@pytest.mark.parametrize("name", [None, "refunds"], ids=["topics", "sub-topics"])
@pytest.mark.parametrize("counted", [True, False], ids=["counted", "not counted"])
@pytest.mark.parametrize(
    "measure", [*MEASURES, "ended_badly", "cost_per_session", "sentiment_avg"]
)
def test_what_moved_reads_each_topic_as_it_would_alone(voted, measure, counted, name):
    """One grouped read, or the hour counts, for them all; merged topics, whose
    mean is no mean of theirs, under the one they went into."""
    project = voted["project"]
    for index, row in enumerate(store.facts(project)):
        row.sentiment = 1 + index % 5
        row.save(update_fields=["sentiment"])
    if counted:
        hour_counts.roll_up(project.id)
    topic_id = str(voted[name].id) if name else None
    config = moved.load_config(project)
    rows = moved.gather_rows(
        project, config, "want", WINDOW, None, measure, topic_id=topic_id
    )
    field = "sub_topic_id" if name else "topic_id"
    asked = {"topic_ids": [topic_id], "include_other": False} if name else {}
    everyone = store.assignments(project, "want", window=WINDOW, **asked)
    folds = store.merge_map(project, "want")
    keys = {str(k) if k else None for k in everyone.values_list(field, flat=True)}
    assert {row["key"] for row in rows} == {folds.get(key, key) for key in keys}
    assert name or {None, str(voted["billing"].id)} <= {row["key"] for row in rows}
    values = []
    for row in rows:
        raws = [key for key in keys if folds.get(key, key) == row["key"]]
        mine = everyone.filter(
            **{f"{field}__isnull": True} if raws == [None] else {f"{field}__in": raws}
        )
        assert row["n"] == mine.count()
        facts = store.facts(project, unit="sessions", window=WINDOW)
        alone = measures.value(measure, facts.filter(id__in=mine.values("fact_id")))
        assert row["v"] == pytest.approx(alone), row["name"]
        values.append(alone)
    assert any(value is not None for value in values)


def day_of(text: str):
    return next(day for day in analytics._days(HOUR) if day.isoformat() == text)


# ── How often a page reads ──────────────────────────────────────────────────
def _fact_reads(call) -> int:
    cache.clear()
    with CaptureQueriesContext(connection) as queries:
        call()
    return sum("tracer_topic_session_fact" in query["sql"] for query in queries)


@pytest.mark.parametrize(
    ("page", "measure"),
    [
        *(
            (page, measure)
            for page in ("list", "topic", "moved", "moved in a topic")
            for measure in (*MEASURES, "resolution_rate")
        ),
        # What moved draws no percentile.
        ("list", "latency_p50"),
        ("topic", "latency_p50"),
    ],
)
def test_more_topics_are_no_more_reads(voted, monkeypatch, page, measure):
    """The measure is read once for every topic or sub-topic."""
    project = voted["project"]
    monkeypatch.setattr(analytics, "why_refs", lambda *args: {})
    call = {
        "list": lambda: list_of(voted, measure),
        "topic": lambda: page_of(voted, measure),
        "moved": lambda: moved_of(voted, measure),
        "moved in a topic": lambda: moved_of(voted, measure, "refunds"),
    }[page]
    hour_counts.roll_up(project.id)
    few = _fact_reads(call)
    for n in range(4):
        extra = topic(project, f"Extra {n}", first_seen_at=at(days=30))
        part = topic(project, f"Part {n}", parent=voted["refunds"])
        for days in (1, 8):
            for owner, sub in ((extra, None), (voted["refunds"], part)):
                row = fact(project, owner, at(days=days, hours=n), sub=sub)
                row.attrs = {VOTES: bool(n % 2), "seats": n}
                row.evals = {EVAL_ID: {"passed": True, "score": 1}}
                row.save(update_fields=["attrs", "evals"])
    hour_counts.roll_up(project.id)
    assert _fact_reads(call) == few


@pytest.mark.parametrize("page", [list_of, moved_of])
def test_few_votes_are_read_from_the_sessions_that_hold_one(voted, page):
    """Beside the look for the votes and for who holds one, no read of the
    page passes over the sessions for them; and they are counted from the
    hour counts."""
    project = voted["project"]
    hour_counts.roll_up(project.id)
    TopicHourCount.objects.filter(project=project).update(n=1000)
    with CaptureQueriesContext(connection) as queries:
        found = page(voted, "thumbs_down_rate")
    sqls = [query["sql"] for query in queries if '"attrs"' in query["sql"]]
    alone = [sql for sql in sqls if "string_to_array" in sql]
    looks = [sql for sql in sqls if "LIMIT" in sql]
    assert alone and len(alone) + len(looks) == len(sqls)
    if page is list_of:
        assert found["totals"]["sessions"] % 1000 == 0
        assert {row["sessions"] % 1000 for row in found["topics"]} == {0}
    else:
        assert found["extra"]["sessions"] % 1000 == 0


def test_the_list_finds_the_units_of_its_releases_beside_its_reads(voted, monkeypatch):
    from tracer.services.topics import release_attribution

    asked: list = []
    monkeypatch.setattr(
        release_attribution,
        "warm_bases",
        lambda project, lens, *, window: asked.append(("units", window)),
    )
    monkeypatch.setattr(
        release_attribution,
        "attribute_many",
        lambda project, lens, ids, *, window, measure_id: (
            asked.append(("topics", window)) or {}
        ),
    )
    list_of(voted, "thumbs_down_rate")
    drawn = (HOUR - timedelta(days=14), HOUR)
    assert asked == [("units", drawn), ("topics", drawn)]
    # No release is drawn on a list without its days.
    asked.clear()
    list_of(voted, "thumbs_down_rate", daily_measure=False)
    assert asked == []


@pytest.fixture
def looked(monkeypatch):
    """The days each look for the holders of a measure passes over."""
    noted: list = []
    shared_read = analytics.shared_read

    def noting(kind, project, lens, payload, compute, *, stamp):
        def look():
            if kind == "holders":
                noted.append(payload["days"])
            return compute()

        return shared_read(kind, project, lens, payload, look, stamp=stamp)

    monkeypatch.setattr(analytics, "shared_read", noting)
    return noted


def test_a_page_looks_for_the_holders_once(voted, looked):
    for call in (list_of, cards_of, page_of, moved_of):
        cache.clear()
        looked.clear()
        call(voted, "thumbs_down_rate")
        fourteen = [analytics._iso(HOUR - timedelta(days=14)), analytics._iso(HOUR)]
        assert looked == [fourteen], call.__name__
    # And the pages of one window share it.
    list_of(voted, "thumbs_down_rate")
    page_of(voted, "thumbs_down_rate")
    assert len(looked) == 1
    # A project read since may hold another.
    fact(voted["project"], voted["new"], at(minutes=-1))
    page_of(voted, "thumbs_down_rate")
    assert len(looked) == 2


def test_the_days_a_page_reaches_over():
    week = (NOW - timedelta(days=7), NOW)
    day = (NOW - timedelta(days=1), NOW)
    month = (NOW - timedelta(days=30), NOW)

    def back(window, compare) -> float:
        start, end = analytics.days_of(window, compare)
        assert end == NOW
        return (NOW - start) / timedelta(days=1)

    assert [back(week, "prev7"), back(week, "prev30"), back(week, "none")] == [
        14,
        37,
        14,
    ]
    assert [back(day, "prev7"), back(day, None), back(month, "prev7")] == [14, 14, 60]


def test_a_window_past_the_pages_days_is_looked_for_by_itself(voted, looked):
    project = voted["project"]
    long_ago = (at(days=60), at(days=15))

    @measures.one_votes_measure
    def page(project, *, window, measure_id, compare):
        for part in (window, BEFORE, long_ago):
            analytics.holders(project, "attr:seats", part)

    page(project, window=WINDOW, measure_id="attr:seats", compare="prev7")
    assert looked == [
        [analytics._iso(BEFORE[0]), analytics._iso(WINDOW[1])],
        [analytics._iso(long_ago[0]), analytics._iso(long_ago[1])],
    ]
    # Outside a page, each window's.
    looked.clear()
    analytics.holders(project, "attr:seats", BEFORE)
    assert looked == [[analytics._iso(BEFORE[0]), analytics._iso(BEFORE[1])]]


def test_the_holders_are_every_unit_with_the_key_up_to_a_limit(voted, monkeypatch):
    project = voted["project"]
    facts = store.facts(project, window=WINDOW)
    held = {str(row.id) for row in facts if "seats" in row.attrs}
    found = analytics.holders(project, "attr:seats", WINDOW)
    assert found is not None and set(found.split("\n")) == held
    assert analytics.holders(project, "resolution_rate", WINDOW) is None
    # None hold one: a read of no unit, not of every one.
    assert analytics.holders(project, "attr:nothing", WINDOW) == ""
    assert not analytics.holding(facts, project, "attr:nothing", WINDOW).exists()
    for limit, few in ((len(held), True), (len(held) - 1, False)):
        cache.clear()
        monkeypatch.setattr(analytics, "HOLDERS_MAX_UNITS", limit)
        assert (analytics.holders(project, "attr:seats", WINDOW) is not None) is few
        kept = analytics.holding(facts, project, "attr:seats", WINDOW)
        assert {str(row.id) for row in kept} == held
        on_topics = analytics.holding(
            store.assignments(project, "want", window=WINDOW),
            project,
            "attr:seats",
            WINDOW,
        )
        assert {str(row.fact_id) for row in on_topics} == held


def test_a_page_is_as_old_as_the_holders_it_reads(voted):
    analytics.holders(voted["project"], "attr:seats", WINDOW)
    with freshness.building() as page:
        began = page.since
        analytics.holders(voted["project"], "attr:seats", WINDOW)
    assert page.since < began


def test_a_read_done_between_two_looks_for_it_is_not_made_again(voted, monkeypatch):
    """The read under way keeps its copy, then lets its lock go: whoever
    finds the lock gone finds the copy."""
    project = voted["project"]
    raw = analytics.json.dumps(
        {"payload": {"c": 1}, "stamp": "s"}, sort_keys=True, default=str
    )
    digest = analytics.hashlib.sha1(raw.encode(), usedforsecurity=False).hexdigest()
    key = f"{analytics.SHARED_CACHE_PREFIX}:rows:{project.pk}:want:{digest}"
    lock = f"{key}:running"
    cache.add(lock, 1, 60)
    monkeypatch.setattr(analytics.time, "sleep", lambda seconds: None)
    cache_call = analytics._cache_call

    def done_meanwhile(method, *args):
        if (method, args) == ("get", (lock,)):
            cache.set(key, {"value": {"n": 2}}, 60)
            cache.delete(lock)
        return cache_call(method, *args)

    monkeypatch.setattr(analytics, "_cache_call", done_meanwhile)
    found = analytics.shared_read(
        "rows", project, "want", {"c": 1}, lambda: pytest.fail("read again"), stamp="s"
    )
    assert found == {"n": 2}


def test_the_marks_read_ahead_are_on_the_pages_own_attribute(voted, monkeypatch):
    """The marks are drawn over the 14 days, which can hold more votes under
    another key than the page's week: both reads of them are on the week's."""
    from tracer.services.topics import release_attribution

    for n in range(20):
        old = fact(voted["project"], voted["refunds"], at(days=11, minutes=n))
        old.attrs = {"thumbs_down": True}
        old.save(update_fields=["attrs"])
    fourteen = (HOUR - timedelta(days=14), HOUR)
    assert analytics.window_votes(voted["project"], fourteen) == "attr:thumbs_down"
    seen: list = []

    def attribute(project, lens, topic_id, *, window, measure_id):
        read = analytics.resolved_measure(project, measure_id, window)
        seen.append((window[1] - window[0], read))
        return []

    monkeypatch.setattr(release_attribution, "attribute", attribute)
    topic_detail.read_markers_ahead(
        voted["project"],
        voted["refunds"],
        window=WINDOW,
        measure_id="thumbs_down_rate",
    )
    page_of(voted, "thumbs_down_rate")
    assert set(seen) == {(timedelta(days=14), f"attr:{VOTES}")}


# ── The releases a page on votes marks ──────────────────────────────────────
DAY, FORTNIGHT = (
    (HOUR - timedelta(days=1), HOUR),
    (HOUR - timedelta(days=14), HOUR),
)
RELEASED = {
    "id": "m1",
    "name": "Prompt v2.4",
    "at": at(days=5),
    "kind": "release",
    "version": "v2.4",
}


def _sides(world, days, key, down_on: int, down_off: int, words: bool = False):
    """35 of Refunds' sessions on the release and 35 off it, ``days`` ago, the
    first 30 of each with a vote under ``key``, that many of them down; as a
    thumbs annotation's words when ``words``."""
    for version, down in (("v2.4", down_on), ("v2.3", down_off)):
        for n in range(35):
            row = fact(world["project"], world["refunds"], at(days=days, minutes=n))
            row.attrs = {"prompt_version": version}
            if n < 30:
                is_down = n < down
                row.attrs[key] = ("down" if is_down else "up") if words else is_down
            row.save(update_fields=["attrs"])


@pytest.fixture
def released(world, monkeypatch):
    from tracer.services.topics import release_attribution

    monkeypatch.setattr(
        release_attribution, "markers_in", lambda *args: [dict(RELEASED)]
    )
    monkeypatch.setattr(analytics, "why_refs", lambda *args: {})
    return world


def marks(world, window) -> tuple[str | None, str | None]:
    """The release Refunds' page marks on the thumbs-down rate over the
    window, by its rule, and the one its row on the list names."""
    page = topic_detail.detail(
        world["project"],
        world["refunds"],
        window=window,
        compare="prev7",
        measure_id="thumbs_down_rate",
        unit_ids=None,
    )
    listed = analytics.overview(
        world["project"],
        "want",
        window=window,
        compare="prev7",
        measure_id="thumbs_down_rate",
        unit_ids=None,
        sort=None,
        with_why=False,
        daily_measure=True,
    )
    [mark] = page["markers"]
    [row] = [row for row in listed["topics"] if row["name"] == "Refunds"]
    return mark["rule"], (row["release"] or {}).get("name")


def test_a_page_with_no_vote_yet_marks_what_its_days_show(released):
    """A few sessions a week vote, none of them today. Today's page draws the
    14 days' votes, so it marks the release on them too, and leaves nothing
    behind that hides it from the week's page, which shares those days."""
    _sides(released, days=3, key=VOTES, down_on=8, down_off=1)
    assert analytics.window_votes(released["project"], DAY) is None
    found = "rate_gap", "Prompt v2.4"
    assert marks(released, DAY) == found
    assert marks(released, WINDOW) == found
    cache.clear()
    assert marks(released, WINDOW) == found


def test_a_page_marks_releases_on_annotation_word_votes(released):
    _sides(released, days=3, key=WORDS, down_on=8, down_off=1, words=True)
    assert analytics.window_votes(released["project"], DAY) is None
    found = "rate_gap", "Prompt v2.4"
    assert marks(released, DAY) == found
    assert marks(released, WINDOW) == found


def test_a_page_marks_releases_on_its_own_attribute(released):
    """Two weeks of one attribute's votes, then more of another's: the pages
    of the week and of the 14 days draw a rate each, over the same days, and
    neither is answered with the other's marks."""
    _sides(released, days=3, key=VOTES, down_on=8, down_off=1)
    _sides(released, days=10, key="thumbs_down", down_on=1, down_off=1)
    _sides(released, days=11, key="thumbs_down", down_on=1, down_off=1)
    alone = {}
    for window in (WINDOW, FORTNIGHT):
        cache.clear()
        alone[window] = marks(released, window)
    assert alone == {WINDOW: ("rate_gap", "Prompt v2.4"), FORTNIGHT: (None, None)}
    for order in ((WINDOW, FORTNIGHT), (FORTNIGHT, WINDOW)):
        cache.clear()
        assert {window: marks(released, window) for window in order} == alone


def test_days_with_no_vote_mark_no_release(released):
    from tracer.services.topics import release_attribution

    asked = {"window": FORTNIGHT, "measure_id": "thumbs_down_rate"}
    refunds = str(released["refunds"].id)
    unmarked = [{**RELEASED, "attributed": False, "rule": None}]
    project = released["project"]
    assert release_attribution.attribute(project, "want", refunds, **asked) == unmarked
    many = release_attribution.attribute_many(project, "want", [refunds], **asked)
    assert many == {refunds: unmarked}
