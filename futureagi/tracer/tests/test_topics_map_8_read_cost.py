"""What the map build reads at volume, and that it draws the same map.

- A group's links are exact: counted by one grouped read of the week's
  assignments in the grouping and its paired ones (``_pair_counts``), the
  shares the old grouped join over the whole week gave, however many units
  a dot stands for.
- Every cluster's dots, both weeks, come from one ranked read
  (``_sample_all``): the same rows ``_sample`` gives each cluster and week,
  drawn from the units the counts count.
- Every lobed topic's counted parts come from the same paired counts: the
  counts each topic's own read gave; a topic page of another kind counts
  its parts from the ones its build kept.
- A build that has lapsed is served while one rebuild runs in the
  background, at most REBUILD_THREADS at once in a process; storing a build
  drops the one it replaces.
"""

from __future__ import annotations

import threading
import time
from collections import Counter, defaultdict
from datetime import timedelta

import pytest
from django.core.cache import cache
from django.db.models import Count
from django.utils import timezone

from tracer.services.topics import map_read
from tracer.tests import test_topics_map_1_read as maps
from tracer.tests._topics import topic
from tracer.tests.test_topics_map_1_read import live_project as live_project
from tracer.tests.test_topics_map_1_read import no_map_lobes as no_map_lobes

pytestmark = pytest.mark.django_db

NOW = maps.NOW
THIS_START = NOW - timedelta(days=7)
DAY0 = NOW - timedelta(days=14)
NONE = object()
OUTCOMES = (
    "resolved",
    "unresolved",
    "escalated",
    "partially_resolved",
    "abandoned",
    "unclear",
)


@pytest.fixture(autouse=True)
def empty_cache():
    cache.clear()
    yield
    cache.clear()


# ─── Links: the drawn units against the old grouped join ─────────────────────
def _old_links(project, lens, other_lens):
    """The links as the build counted them before: one grouped read joining
    each of the week's assignments to its assignment in ``other_lens``, the
    units with none there counted as Other (none in Where it falls short)."""
    from tracer.models.topics import Topic, TopicStatus
    from tracer.services.topics import store

    every = list(Topic.objects.filter(project=project, lens=lens))
    by_id = {str(t.id): t for t in every}
    shown = {
        str(s) for s in (TopicStatus.ACTIVE, TopicStatus.CANDIDATE, TopicStatus.HIDDEN)
    }
    tops = [t for t in every if t.parent_id is None and str(t.status) in shown]
    removed = {str(t.id) for t in tops if map_read._removed(t)}
    catch_all = {str(t.id) for t in tops if map_read._catch_all(t)} | removed
    resolve = map_read._folding(map_read._resolver(by_id), catch_all)

    base = store.assignments(project, lens, window=(DAY0, NOW), include_other=True)
    if lens == "short":
        base = base.filter(topic_id__isnull=False)
    week = base.filter(started_at__gte=THIS_START, started_at__lt=NOW)
    totals: Counter = Counter()
    for row in week.order_by().values("topic_id").annotate(n=Count("id")):
        own = resolve(str(row["topic_id"])) if row["topic_id"] else map_read.OTHER
        totals[own] += row["n"]
    rows = (
        week.filter(
            fact__assignments__lens=other_lens, fact__assignments__deleted=False
        )
        .order_by()
        .values("topic_id", "fact__assignments__topic_id")
        .annotate(n=Count("id"))
    )
    table: dict[str, Counter] = defaultdict(Counter)
    matched: Counter = Counter()
    for row in rows:
        own = resolve(str(row["topic_id"])) if row["topic_id"] else map_read.OTHER
        paired = row["fact__assignments__topic_id"]
        matched[own] += row["n"]
        if paired is None and other_lens == "short":
            continue
        table[own][str(paired) if paired else map_read.OTHER] += row["n"]
    if other_lens != "short":
        for own, total in totals.items():
            if total - matched[own] > 0:
                table[own][map_read.OTHER] += total - matched[own]
    names = {
        str(k): v
        for k, v in Topic.objects.filter(project=project).values_list("id", "name")
    }
    found = {}
    for own, counter in table.items():
        # The fixture keeps every group's counts apart, so the order of the
        # top links never rests on a tie.
        assert len(set(counter.values())) == len(counter), (own, counter)
        whole = sum(counter.values())
        found[own] = [
            {
                "lens": other_lens,
                "cluster_id": target,
                "name": names.get(target, "Other"),
                "share": round(n / whole, 4),
            }
            for target, n in counter.most_common(map_read.LINKS_TOP)
        ]
    return found


def _unit(project, uid, days_ago, want, *, short=NONE, did=NONE, i=0):
    """One unit: its want assignment (a topic or None) placed on the want
    and What the AI did maps, and its short and did assignments when given
    (None: an assignment with no topic; NONE: no assignment)."""
    f = maps.fact(
        project,
        uid,
        NOW - timedelta(days=days_ago, minutes=i),
        outcome=OUTCOMES[i % len(OUTCOMES)],
    )
    maps.assign(project, "want", f, want)
    maps.place(project, "want", f, (i % 7) * 0.3, (i // 7) * 0.3)
    if short is not NONE:
        maps.assign(project, "short", f, short)
    if did is not NONE:
        maps.assign(project, "did", f, did)
        maps.place(project, "did", f, (i % 5) * 0.4, (i // 5) * 0.4)
    return f


def _units(project, prefix, want, days_ago, shorts, dids, start=0):
    for n, (short, did) in enumerate(zip(shorts, dids, strict=True)):
        _unit(
            project,
            f"{prefix}-{n:03d}",
            days_ago,
            want,
            short=short,
            did=did,
            i=start + n,
        )


def _links_world(project):
    refunds = topic(project, "Refunds")
    delivery = topic(project, "Delivery")
    login = topic(project, "Login", status="merged", merged_into=refunds)
    catch_all = topic(project, "Other")
    s1 = topic(project, "Said done while pending", lens="short")
    s2 = topic(project, "Wrong order number", lens="short")
    d1 = topic(project, "Looked up the order", lens="did")
    d2 = topic(project, "Issued a refund", lens="did")
    d3 = topic(project, "Handed to a person", lens="did")
    for lens in ("want", "did"):
        maps.layout(project, lens)
    # Refunds: S1 6, S2 2 (+3 Login), no shortfall 2; D1 7, D2 1, none 2
    # (Other), Login's D3 3.
    _units(
        project,
        "r",
        refunds,
        1,
        [s1] * 6 + [s2] * 2 + [None, NONE],
        [d1] * 7 + [d2] + [NONE] * 2,
    )
    _units(project, "l", login, 2, [s2] * 3, [d3] * 3, start=10)
    # Delivery: S2 4, S1 1, none 3; D2 5, D1 2, D3 1.
    _units(
        project,
        "d",
        delivery,
        3,
        [s2] * 4 + [s1] + [NONE] * 3,
        [d2] * 5 + [d1] * 2 + [d3],
        start=20,
    )
    # Other: units with no topic and the catch-all's. S1 3, none 4; D3 4,
    # none 2, D1 1.
    _units(project, "o", None, 4, [s1] * 3 + [NONE], [d3] * 4, start=30)
    _units(project, "c", catch_all, 5, [NONE] * 3, [d1] + [NONE] * 2, start=40)
    # Last week's units never count in this week's links.
    _units(project, "past", delivery, 10, [s1] * 5, [d1] * 5, start=50)
    return refunds, delivery


@pytest.mark.parametrize("lens", ["want", "did"])
@pytest.mark.parametrize("sparse", [False, True], ids=["every-unit", "sampled"])
def test_links_are_the_grouped_joins_exact_shares(
    live_project, no_map_lobes, monkeypatch, lens, sparse
):
    if sparse:
        # A dot stands for several units, and small groups draw few dots:
        # links counted from the dots would differ from the exact ones.
        monkeypatch.setattr(map_read, "MAX_DOTS_WEEK", 10)
        monkeypatch.setattr(map_read, "MIN_DOTS", 2)
        monkeypatch.setattr(map_read, "MIN_DOTS_LAST", 1)
    _links_world(live_project)

    result = maps.model_for(live_project, lens)

    assert result["meta"]["state"] == "ok"
    # What the build keeps for topic pages is never sent.
    assert not map_read.PRIVATE_KEYS & set(result)
    if sparse:
        assert result["meta"]["sessions_per_point"] > 1
        assert any(c["dots"] < c["size"] for c in result["clusters"] if c["size"])
    else:
        assert result["meta"]["sessions_per_point"] == 1
    pairs = [map_read.LINK_LENS[lens], *map_read.EXTRA_LINK_LENS.get(lens, ())]
    old = {pair: _old_links(live_project, lens, pair) for pair in pairs}
    linked = 0
    for cluster in result["clusters"]:
        if not cluster["size"]:
            continue
        expected = [link for pair in pairs for link in old[pair].get(cluster["id"], [])]
        assert cluster["links"] == expected, cluster["name"]
        linked += bool(expected)
    assert linked >= 3


def test_links_count_the_units_with_no_paired_topic_as_other():
    refunds, other = "t-refunds", map_read.OTHER
    # Topic ids that sort as named (a tie in share goes to the lower id).
    s1, s2, d1, d2 = (f"00000000-0000-0000-0000-00000000000{n}" for n in range(1, 5))
    login = "t-login"
    # Refunds' 12 units: 10 its own (2 of them its subtopic's), 2 of Login,
    # merged into it. Other's 4: 1 with no did assignment at all.
    totals = {refunds: 12, other: 4}
    rows = [
        [refunds, None, "short", s1, 5],
        [refunds, "t-late", "short", s2, 2],
        [login, None, "short", s2, 1],
        # A unit with no shortfall: no link in Where it falls short.
        [refunds, None, "short", None, 3],
        [refunds, None, "did", d1, 6],
        # No topic in What the AI did: its Other.
        [refunds, None, "did", None, 1],
        [None, None, "did", d2, 3],
    ]

    def resolve(topic_id):
        return refunds if topic_id == login else topic_id

    short = map_read._links_to(rows, totals, resolve, "short")
    did = map_read._links_to(rows, totals, resolve, "did")

    assert [(link["cluster_id"], link["share"]) for link in short[refunds]] == [
        (s1, 0.625),
        (s2, 0.375),
    ]
    # Refunds' 12 units: D1 6, Other 1 + the 5 with no did assignment.
    assert [(link["cluster_id"], link["share"]) for link in did[refunds]] == [
        (d1, 0.5),
        (other, 0.5),
    ]
    assert [(link["cluster_id"], link["share"]) for link in did[other]] == [
        (d2, 0.75),
        (other, 0.25),
    ]
    # No topic of these ids: the names fall back to Other's.
    assert {link["name"] for link in did[other]} == {"Other"}


# ─── Sampling: one ranked read, the rows _sample gives ───────────────────────
def test_one_ranked_read_draws_what_sampling_each_cluster_draws(live_project):
    from tracer.services.topics import store

    refunds = topic(live_project, "Refund status")
    delivery = topic(live_project, "Delivery")
    catch_all = topic(live_project, "Other")
    maps.layout(live_project, "want")
    for n in range(40):
        f = maps.fact(
            live_project,
            f"r-{n:03d}",
            NOW - timedelta(days=1 + n % 5, minutes=n),
            outcome=("resolved", "resolved", "resolved", "unresolved")[n % 4],
        )
        maps.assign(live_project, "want", f, refunds)
        if n % 3:
            # A third of the group has no place on the map.
            maps.place(live_project, "want", f, n * 0.1, 0.0)
    maps.group(
        live_project,
        "want",
        refunds,
        10,
        prefix="r-last",
        days_ago=9,
        outcomes=("resolved", "unresolved"),
    )
    maps.group(live_project, "want", delivery, 12, prefix="d", centre=(3.0, 0.0))
    maps.group(live_project, "want", None, 9, prefix="o", centre=(-3.0, 0.0))
    maps.group(live_project, "want", catch_all, 4, prefix="c", centre=(-4.0, 0.0))
    base = store.assignments(live_project, "want", window=(DAY0, NOW))
    members = {str(refunds.id): [str(refunds.id)], str(delivery.id): [str(delivery.id)]}
    other_ids = [str(catch_all.id)]
    weeks = {"this": (THIS_START, NOW), "last": (DAY0, THIS_START)}
    plan = [
        # Outcome quotas of 6 and 2 within the mapped units.
        (str(refunds.id), "this", 8, {"resolved": 300, "unresolved": 100}),
        # An outcome with no mapped units leaves its dots to the rest.
        (str(refunds.id), "last", 3, {"resolved": 1, "unresolved": 1, "escalated": 5}),
        # No outcome counts: the first units in md5 order.
        (str(delivery.id), "this", 5, {"resolved": 0}),
        # Other: no topic, or the catch-all's.
        (map_read.OTHER, "this", 6, {"resolved": 4, "unresolved": 9}),
        (map_read.OTHER, "last", 0, {"resolved": 1}),
    ]
    fields = map_read.POINT_FIELDS

    batched = map_read._sample_all(
        base,
        live_project,
        "want",
        "v1",
        plan,
        members,
        THIS_START,
        fields,
        other_ids=other_ids,
    )

    for key, week, limit, mix in plan:
        one = map_read._sample(
            base,
            live_project,
            "want",
            "v1",
            None if key == map_read.OTHER else members[key],
            weeks[week],
            limit,
            fields,
            other_ids=other_ids,
            mix=mix,
        )
        expected = [{name: row[name] for name in fields} for row in one]
        assert batched.get((key, week), []) == expected, (key, week)
    assert len(batched[(str(refunds.id), "this")]) == 8
    assert len(batched[(str(refunds.id), "last")]) == 3
    assert len(batched[(map_read.OTHER, "this")]) == 6


# ─── Counted parts: every lobed topic in one read ────────────────────────────
def _old_counted(project, lens, topic_id, key, value, window):
    """The count as each topic read it before: its units of the week (as
    topic or subtopic, with what merged into it) the paired topic holds."""
    from tracer.services.topics import store

    mine = (
        store.assignments(
            project, lens, window=window, topic_ids=[topic_id], include_other=False
        )
        .order_by()
        .values("fact_id")
    )
    return (
        store.assignments(project, key, window=window, include_other=False)
        .filter(topic_id=value, fact_id__in=mine)
        .count()
    )


@pytest.mark.parametrize("kept", [False, True], ids=["read", "from-build"])
def test_every_lobed_topics_parts_are_counted_as_each_topic_counted_them(
    live_project, monkeypatch, kept
):
    refunds = topic(live_project, "Refunds")
    late = topic(live_project, "Refund late", parent=refunds)
    login = topic(live_project, "Login", status="merged", merged_into=refunds)
    delivery = topic(live_project, "Delivery")
    s1 = topic(live_project, "Said done while pending", lens="short")
    s2 = topic(live_project, "Wrong order number", lens="short")
    f1 = topic(live_project, "Frustrated", lens="feel")
    plan = [
        # (prefix, want topic, its subtopic, short, feel, days ago, units)
        ("r", refunds, None, s1, f1, 1, 7),
        ("rl", refunds, late, s2, None, 2, 4),
        ("m", login, None, s1, f1, 3, 3),
        ("d", delivery, None, s2, f1, 2, 5),
        ("d2", delivery, None, s1, None, 4, 2),
        ("x", refunds, None, s1, f1, 9, 6),
    ]
    for prefix, want, sub, short, feel, days_ago, n in plan:
        for i in range(n):
            f = maps.fact(
                live_project,
                f"{prefix}-{i:03d}",
                NOW - timedelta(days=days_ago, minutes=i),
            )
            maps.assign(live_project, "want", f, want, sub_topic=sub)
            maps.assign(live_project, "short", f, short)
            if feel is not None:
                maps.assign(live_project, "feel", f, feel)

    def lobe(cid, key, value):
        return {
            "id": f"{cid}:{key}:{value}",
            "rule": {"source": "link", "key": key, "v": str(value)},
            "outcome_mix": {"resolved": 3, "unresolved": 1},
            "size": 99,
        }

    pairs = {
        str(refunds.id): [("short", s1.id), ("short", s2.id), ("feel", f1.id)],
        str(delivery.id): [("short", s1.id), ("short", s2.id), ("feel", f1.id)],
    }
    clusters = {
        cid: {"id": cid, "lobes": [lobe(cid, k, v) for k, v in rules]}
        for cid, rules in pairs.items()
    }
    window = (THIS_START, NOW)
    kept_pairs = None
    if kept:
        # The build's paired counts (short and did for want): only the
        # groupings they don't hold (feel) are read.
        lenses = map_read._paired_lenses("want")
        kept_pairs = {
            "lenses": list(lenses),
            "rows": map_read._pair_counts(live_project, "want", window, lenses),
        }
    reads = []
    real = map_read._pair_counts

    def noted(*args):
        reads.append(args[3])
        return real(*args)

    monkeypatch.setattr(map_read, "_pair_counts", noted)

    map_read._count_parts(
        live_project,
        "want",
        [(c, cid) for cid, c in clusters.items()],
        window,
        pairs=kept_pairs,
    )

    assert reads == [["feel"] if kept else ["feel", "short"]]

    seen = []
    for cid, rules in pairs.items():
        sizes = [part["size"] for part in clusters[cid]["lobes"]]
        expected = [
            _old_counted(live_project, "want", cid, k, v, window) for k, v in rules
        ]
        assert sizes == expected, cid
        seen.extend(sizes)
    # Refunds holds its subtopic's and Login's units: S1 7 + 3, S2 4, F1 10.
    lobes = clusters[str(refunds.id)]["lobes"]
    assert [part["size"] for part in lobes] == [10, 4, 10]
    # Each part's outcome mix is scaled to its counted size.
    assert [sum(part["outcome_mix"].values()) for part in lobes] == [10, 4, 10]
    assert all(seen)


# ─── A lapsed build: served while one rebuild runs ───────────────────────────
def _key(project, lens="want"):
    fresh = (
        f"{map_read._open_suggestions(project, lens)}:"
        f"{map_read._topics_changed(project, lens)}"
    )
    return f"{map_read._cache_key(project, lens, 'v1', NOW)}:{fresh}"


def _lapse(project):
    """The hour's build outlives its time: its fresh stamp is gone."""
    cache.delete(f"{_key(project)}:{map_read.FRESH_STAMP}")


def _noting(started):
    """``_start_rebuild`` that notes the work it is given, without running it."""

    def start(work):
        started.append(work)
        return True

    return start


def test_a_lapsed_build_is_served_while_one_rebuild_runs(
    live_project, no_map_lobes, monkeypatch
):
    refunds = topic(live_project, "Refund status")
    maps.layout(live_project, "want")
    maps.group(live_project, "want", refunds, 6, prefix="r")
    started: list = []
    monkeypatch.setattr(map_read, "_start_rebuild", _noting(started))

    def size(result):
        cluster = next(c for c in result["clusters"] if c["id"] == str(refunds.id))
        return cluster["size"]

    assert size(maps.model_for(live_project)) == 6
    assert started == []
    # Within its time the build is served without a rebuild.
    assert size(maps.model_for(live_project)) == 6
    assert started == []
    # The hour's build lapses, and a unit is read since.
    _lapse(live_project)
    maps.group(live_project, "want", refunds, 1, prefix="new", days_ago=2)

    # Served the last build at once, with one rebuild asked for ...
    assert size(maps.model_for(live_project)) == 6
    assert len(started) == 1
    # ... and only one while it runs.
    assert size(maps.model_for(live_project)) == 6
    assert len(started) == 1

    started[0]()
    assert size(maps.model_for(live_project)) == 7
    assert len(started) == 1
    # The rebuild gave its slot back: the next lapse rebuilds again.
    _lapse(live_project)
    assert size(maps.model_for(live_project)) == 7
    assert len(started) == 2
    # With no build kept at all, the read builds it itself.
    cache.delete(_key(live_project))
    assert size(maps.model_for(live_project)) == 7
    assert len(started) == 2


def test_a_lapsed_build_says_a_newer_one_is_coming(
    live_project, no_map_lobes, monkeypatch
):
    """The reader of a lapsed build is told so, and asks again: the read
    after the rebuild has the new map and says nothing."""
    refunds = topic(live_project, "Refund status")
    maps.layout(live_project, "want")
    maps.group(live_project, "want", refunds, 6, prefix="r")
    started: list = []
    monkeypatch.setattr(map_read, "_start_rebuild", _noting(started))

    def refreshing():
        return maps.model_for(live_project)["meta"]["refreshing"]

    # Built by this read, then read within its time.
    assert refreshing() is False
    assert refreshing() is False
    _lapse(live_project)
    assert refreshing() is True
    # Another reader while it is rebuilt is told too.
    assert refreshing() is True
    # The kept build itself says nothing: only the answers given from it do.
    assert cache.get(_key(live_project))["meta"]["refreshing"] is False
    started[0]()
    assert refreshing() is False
    assert len(started) == 1


def test_a_read_between_a_builds_two_writes_starts_no_rebuild(
    live_project, no_map_lobes, monkeypatch
):
    """A build's fresh stamp is stored before the build: a read that lands
    between the two never finds a build with no stamp, and never rebuilds
    what was just built."""
    refunds = topic(live_project, "Refund status")
    maps.layout(live_project, "want")
    maps.group(live_project, "want", refunds, 6, prefix="r")
    key = _key(live_project)
    started: list = []
    monkeypatch.setattr(map_read, "_start_rebuild", _noting(started))
    between = []
    real_set = cache.set

    def stored(name, value, *args, **kwargs):
        real_set(name, value, *args, **kwargs)
        # What another read finds after each of the two writes.
        if name in (key, f"{key}:{map_read.FRESH_STAMP}"):
            held = cache.get(key)
            stamp = cache.get(f"{key}:{map_read.FRESH_STAMP}")
            between.append((held is not None, stamp is not None))

    monkeypatch.setattr(cache, "set", stored)
    maps.model_for(live_project)
    assert between == [(False, True), (True, True)]

    # Built again over a lapsed one: between the writes the build found is
    # the old one, under the new one's stamp. It is served as lapsed (the
    # new one is there in a moment), and nothing more is started.
    monkeypatch.setattr(cache, "set", real_set)
    _lapse(live_project)
    map_read._mark_fresh(key, 60, "the-new-build")
    assert maps.model_for(live_project)["meta"]["refreshing"] is True
    assert started == []

    # The new one never came (its process died, or its write failed): once
    # it is late the old one has lapsed as any other, and is built again.
    monkeypatch.setattr(map_read, "STORING_S", 0, raising=False)
    assert maps.model_for(live_project)["meta"]["refreshing"] is True
    assert len(started) == 1
    started[0]()
    assert maps.model_for(live_project)["meta"]["refreshing"] is False


def test_two_builds_stored_at_once_leave_one_that_settles(
    live_project, no_map_lobes, monkeypatch
):
    """Two cold reads build the same map, and the second stamps and stores
    its own while the first stores: the cache then holds the first build
    under the second's stamp. Readers are not told a newer one is coming
    until that stamp runs out: one rebuild settles it."""
    refunds = topic(live_project, "Refund status")
    maps.layout(live_project, "want")
    maps.group(live_project, "want", refunds, 6, prefix="r")
    key = _key(live_project)
    started: list = []
    monkeypatch.setattr(map_read, "_start_rebuild", _noting(started))
    real_set = cache.set
    second = []

    def stored(name, value, *args, **kwargs):
        if name == key and not second:
            second.append(1)
            maps.model_for(live_project)
        real_set(name, value, *args, **kwargs)

    monkeypatch.setattr(cache, "set", stored)
    maps.model_for(live_project)
    assert second == [1]

    # For a moment the other build may still be on its way.
    assert maps.model_for(live_project)["meta"]["refreshing"] is True
    assert started == []
    monkeypatch.setattr(map_read, "STORING_S", 0, raising=False)
    assert maps.model_for(live_project)["meta"]["refreshing"] is True
    assert len(started) == 1
    started[0]()
    assert maps.model_for(live_project)["meta"]["refreshing"] is False
    assert len(started) == 1


def test_a_warm_keeps_only_a_build_its_stamp_names(live_project, no_map_lobes):
    """A warm that finds another build's stamp beside the build it made
    builds again, rather than keeping the two apart for longer."""
    from tracer.models.topics import TopicConfig

    refunds = topic(live_project, "Refund status")
    maps.layout(live_project, "want")
    maps.group(live_project, "want", refunds, 6, prefix="r")
    config = TopicConfig.objects.get(project=live_project)

    def build():
        assert map_read.warm_project(live_project, config, NOW) == 1
        return cache.get(_key(live_project))[map_read.BUILD_ID]

    first = build()
    assert build() == first
    map_read._mark_fresh(_key(live_project), 60, "another-build")
    second = build()
    assert second != first
    assert cache.get(f"{_key(live_project)}:{map_read.FRESH_STAMP}")["build"] == second


def test_a_lapsed_build_of_another_window_is_not_served(
    live_project, no_map_lobes, monkeypatch
):
    """The key holds the hour alone: a read whose window ends later in the
    hour is given that hour's build while it is fresh, and once it has
    lapsed builds its own rather than one that ends too soon."""
    refunds = topic(live_project, "Refund status")
    maps.layout(live_project, "want")
    maps.group(live_project, "want", refunds, 6, prefix="r")
    started: list = []
    monkeypatch.setattr(map_read, "_start_rebuild", _noting(started))
    built = []
    real_build = map_read._build

    def noted(*args):
        built.append(args[8])
        return real_build(*args)

    monkeypatch.setattr(map_read, "_build", noted)

    def read(end):
        return map_read.map_model(
            live_project,
            "want",
            window=(end - timedelta(days=7), end),
            unit_ids=None,
            topic_id=None,
            max_points=6000,
            compare=False,
        )["meta"]["refreshing"]

    later = NOW + timedelta(minutes=35)
    assert read(NOW) is False
    assert read(later) is False
    assert built == [NOW]
    _lapse(live_project)
    assert read(later) is False
    assert built == [NOW, later]
    assert started == []


def test_a_build_overtaken_by_an_edit_leaves_the_newer_one(
    live_project, no_map_lobes, monkeypatch
):
    """An edit lands while a build runs, and a read after it builds and keeps
    the map as edited. The older build, finishing last, neither takes its
    place nor drops it."""
    refunds = topic(live_project, "Refund status")
    maps.layout(live_project, "want")
    maps.group(live_project, "want", refunds, 6, prefix="r")
    before = _key(live_project)
    real_build = map_read._build
    built = []

    def overtaken(*args):
        built.append(1)
        result = real_build(*args)
        if len(built) == 1:
            refunds.name = "Refunds and returns"
            refunds.save()
            # The read after the edit builds and keeps its own.
            assert _name(maps.model_for(live_project)) == "Refunds and returns"
        return result

    def _name(result):
        cluster = next(c for c in result["clusters"] if c["id"] == str(refunds.id))
        return cluster["name"]

    monkeypatch.setattr(map_read, "_build", overtaken)
    # The older read still gets the map it asked for.
    assert _name(maps.model_for(live_project)) == "Refund status"
    after = _key(live_project)
    assert after != before
    assert cache.get(before) is None
    assert cache.get(f"{before}:{map_read.FRESH_STAMP}") is None
    assert cache.get(after) is not None
    assert len(built) == 2
    # The next read is served the newer build.
    assert _name(maps.model_for(live_project)) == "Refunds and returns"
    assert len(built) == 2


def test_a_build_overtaken_by_a_new_layout_leaves_the_newer_one(
    live_project, no_map_lobes, monkeypatch
):
    refunds = topic(live_project, "Refund status")
    maps.layout(live_project, "want")
    maps.group(live_project, "want", refunds, 6, prefix="r")
    key = _key(live_project)
    real_build = map_read._build

    def overtaken(*args):
        result = real_build(*args)
        newer = maps.layout(live_project, "want", version="v2")
        newer.computed_at = NOW
        newer.save()
        return result

    monkeypatch.setattr(map_read, "_build", overtaken)
    maps.model_for(live_project)
    assert cache.get(key) is None
    assert cache.get(f"{map_read.NEWEST_BUILDS}:{live_project.id}:want") is None


def test_a_build_is_kept_apart_from_the_shape_before_it(live_project):
    """Servers of the release before keep their builds under
    ``topics-map:<project>``: neither reads the other's."""
    key = map_read._cache_key(live_project, "want", "v1", NOW)
    assert not key.startswith(f"topics-map:{live_project.id}")
    assert key.startswith("topics-map:v3:")


def test_a_read_after_an_edit_never_gets_the_last_build(
    live_project, no_map_lobes, monkeypatch
):
    refunds = topic(live_project, "Refund status")
    maps.layout(live_project, "want")
    maps.group(live_project, "want", refunds, 6, prefix="r")
    started: list = []
    monkeypatch.setattr(map_read, "_start_rebuild", _noting(started))
    maps.model_for(live_project)

    refunds.name = "Refunds and returns"
    refunds.save()
    result = maps.model_for(live_project)

    cluster = next(c for c in result["clusters"] if c["id"] == str(refunds.id))
    assert cluster["name"] == "Refunds and returns"
    assert started == []


def test_a_map_that_cannot_be_drawn_drops_the_last_build(
    live_project, no_map_lobes, monkeypatch
):
    refunds = topic(live_project, "Refund status")
    maps.layout(live_project, "want")
    maps.group(live_project, "want", refunds, 6, prefix="r")
    monkeypatch.setattr(map_read, "_start_rebuild", lambda work: work() or True)
    key = _key(live_project)
    maps.model_for(live_project)
    assert cache.get(key) is not None

    # The same key built again while the grouping is sorting: not drawable.
    real_build = map_read._build

    def sorting(*args, **kwargs):
        result = real_build(*args, **kwargs)
        result["meta"]["state"] = "sorting"
        return result

    monkeypatch.setattr(map_read, "_build", sorting)
    _lapse(live_project)
    # The lapsed build is served once; its rebuild is not drawable.
    assert maps.model_for(live_project)["meta"]["state"] == "ok"
    assert cache.get(key) is None
    assert maps.model_for(live_project)["meta"]["state"] == "sorting"


def _rebuild_threads():
    return [t for t in threading.enumerate() if t.name == "topics-map-rebuild"]


def test_rebuilds_at_once_are_capped_per_process(monkeypatch):
    monkeypatch.setattr(map_read, "_rebuilds", threading.BoundedSemaphore(2))
    go = threading.Event()
    ran = []

    def work():
        go.wait(10)
        ran.append(1)

    assert map_read._start_rebuild(work)
    assert map_read._start_rebuild(work)
    # Two run already: a third is held back.
    assert not map_read._start_rebuild(work)
    go.set()
    for thread in _rebuild_threads():
        thread.join(10)
    assert ran == [1, 1]
    # Each gave its place back.
    assert map_read._start_rebuild(lambda: ran.append(2))
    for thread in _rebuild_threads():
        thread.join(10)
    assert ran == [1, 1, 2]


def test_a_rebuild_takes_one_of_the_process_reader_connections(monkeypatch):
    """The operator counts TOPICS_READER_CONNECTIONS for a process in
    ``max_connections``: a map's rebuild is within it, not on top of it."""
    from tracer.services.topics import analytics

    readers = analytics._Slots(1)
    monkeypatch.setattr(analytics, "_readers", lambda: readers)
    go, ran = threading.Event(), []

    def work():
        ran.append(readers.free)
        go.wait(10)

    assert map_read._start_rebuild(work)
    # Its other place for a rebuild is free, no connection is.
    assert not map_read._start_rebuild(work)
    go.set()
    for thread in _rebuild_threads():
        thread.join(10)
    assert ran == [0] and readers.free == 1
    # Neither the reader nor the place is lost when no thread can be had.
    with monkeypatch.context() as patched:

        def no_thread(*args, **kwargs):
            raise RuntimeError("can't start new thread")

        patched.setattr(threading.Thread, "start", no_thread)
        for _ in range(map_read.REBUILD_THREADS + 1):
            assert not map_read._start_rebuild(work)
    assert readers.free == 1
    assert map_read._start_rebuild(lambda: ran.append("again"))
    for thread in _rebuild_threads():
        thread.join(10)
    assert ran == [0, "again"]


def test_with_no_reader_connection_allowed_the_read_builds_the_map(
    live_project, no_map_lobes, monkeypatch, settings
):
    """TOPICS_READER_CONNECTIONS=0 never opens one: a lapsed map is built in
    the request, not served as it was until its hour is over."""
    settings.TOPICS_READER_CONNECTIONS = 0
    started: list = []
    monkeypatch.setattr(map_read, "_start_rebuild", _noting(started))
    refunds = topic(live_project, "Refund status")
    maps.layout(live_project, "want")
    maps.group(live_project, "want", refunds, 6, prefix="r")
    maps.model_for(live_project)
    _lapse(live_project)
    maps.group(live_project, "want", refunds, 1, prefix="new", days_ago=2)

    result = maps.model_for(live_project)

    cluster = next(c for c in result["clusters"] if c["id"] == str(refunds.id))
    assert cluster["size"] == 7 and result["meta"]["refreshing"] is False
    assert started == []


def test_a_lapsed_read_past_the_cap_is_served_and_asks_again(
    live_project, no_map_lobes, monkeypatch
):
    from tracer.services.exact_aggregation_cache import (
        claim_single_flight_slot,
        release_single_flight_slot,
    )

    full = threading.BoundedSemaphore(1)
    full.acquire()
    monkeypatch.setattr(map_read, "_rebuilds", full)
    refunds = topic(live_project, "Refund status")
    maps.layout(live_project, "want")
    maps.group(live_project, "want", refunds, 6, prefix="r")
    maps.model_for(live_project)
    _lapse(live_project)
    maps.group(live_project, "want", refunds, 1, prefix="new", days_ago=2)

    result = maps.model_for(live_project)

    cluster = next(c for c in result["clusters"] if c["id"] == str(refunds.id))
    assert cluster["size"] == 6
    assert _rebuild_threads() == []
    # Its rebuild slot was given back: the next read asks again.
    slot = f"{_key(live_project)}:{map_read.REBUILD_STAMP}"
    token = claim_single_flight_slot(slot, timeout_seconds=5)
    assert token is not None
    release_single_flight_slot(slot, token)


def test_a_map_whose_rebuild_failed_is_tried_again_a_minute_on(
    live_project, no_map_lobes, monkeypatch
):
    """Asked for again every few seconds, a lapsed map whose rebuild failed
    was read again each time, while the database was already slow."""
    from tracer.services.topics import analytics

    refunds = topic(live_project, "Refund status")
    maps.layout(live_project, "want")
    maps.group(live_project, "want", refunds, 6, prefix="r")
    started: list = []
    monkeypatch.setattr(map_read, "_start_rebuild", _noting(started))
    maps.model_for(live_project)
    _lapse(live_project)

    def poll() -> bool:
        refreshing: bool = maps.model_for(live_project)["meta"]["refreshing"]
        return refreshing

    def down(*args):
        raise RuntimeError("canceling statement due to statement timeout")

    with monkeypatch.context() as patched:
        patched.setattr(map_read, "_build", down)
        assert poll() is True
        started[0]()
        assert [poll(), poll(), poll()] == [True] * 3
    assert len(started) == 1
    monkeypatch.setattr(analytics, "REBUILD_EVERY_S", 0)
    assert poll() is True
    assert len(started) == 2
    started[1]()
    assert poll() is False


def test_a_map_whose_rebuild_was_killed_is_rebuilt_again_in_seconds(
    live_project, no_map_lobes, monkeypatch
):
    """Its slot was held for five minutes, and the map stayed as it was."""
    from tracer.services.topics import analytics

    monkeypatch.setattr(analytics, "LOCK_LIFE_S", 2)
    monkeypatch.setattr(analytics, "LOCK_RENEW_S", 0.2)
    monkeypatch.setattr(analytics, "_keeper", analytics._Keeper())
    refunds = topic(live_project, "Refund status")
    maps.layout(live_project, "want")
    maps.group(live_project, "want", refunds, 6, prefix="r")
    started: list = []
    monkeypatch.setattr(map_read, "_start_rebuild", _noting(started))
    maps.model_for(live_project)
    _lapse(live_project)
    maps.model_for(live_project)
    maps.model_for(live_project)
    assert len(started) == 1
    # Its process is gone: nothing does that work, nor renews its slot.
    time.sleep(2.5)
    maps.model_for(live_project)
    assert len(started) == 2

    # One that goes on keeps its slot for longer than that.
    slot = f"{_key(live_project)}:{map_read.REBUILD_STAMP}"
    held: list = []
    real = map_read._hour_build

    def slow(*args, **kwargs):
        time.sleep(3)
        held.append(cache.get(slot))
        return real(*args, **kwargs)

    monkeypatch.setattr(map_read, "_hour_build", slow)
    started[1]()
    assert len(held) == 1 and held[0] is not None
    assert cache.get(slot) is None


# ─── Redis: a build drops the one it replaces ────────────────────────────────
def test_storing_a_build_drops_the_one_it_replaces(
    live_project, no_map_lobes, monkeypatch
):
    refunds = topic(live_project, "Refund status")
    maps.layout(live_project, "want")
    maps.group(live_project, "want", refunds, 6, prefix="r")
    shortened = []
    monkeypatch.setattr(
        map_read, "_keep_only", lambda key, ttl: shortened.append((key, ttl))
    )

    def read(end):
        map_read.map_model(
            live_project,
            "want",
            window=(end - timedelta(days=7), end),
            unit_ids=None,
            topic_id=None,
            max_points=6000,
            compare=False,
        )
        fresh = (
            f"{map_read._open_suggestions(live_project, 'want')}:"
            f"{map_read._topics_changed(live_project, 'want')}"
        )
        return f"{map_read._cache_key(live_project, 'want', 'v1', end)}:{fresh}"

    first = read(NOW)
    # The next hour's build, which the warm makes ahead, leaves this hour's.
    second = read(NOW + timedelta(hours=1))
    assert cache.get(first) is not None
    assert cache.get(second) is not None
    # The hour's after it drops this one's, with its stamp.
    third = read(NOW + timedelta(hours=2))
    assert cache.get(third) is not None
    assert cache.get(second) is not None
    assert cache.get(first) is None
    assert cache.get(f"{first}:{map_read.FRESH_STAMP}") is None
    assert shortened == []
    # A past window's build replaces nothing, and is kept only while fresh.
    assert read(NOW) == first
    assert cache.get(first) is not None
    assert cache.get(second) is not None
    assert cache.get(third) is not None
    assert shortened == [(first, map_read.CACHE_SECONDS)]
    # So is a build of a window that is still to come.
    ahead = read(timezone.now() + timedelta(days=3))
    assert cache.get(second) is not None
    assert cache.get(third) is not None
    assert shortened[1:] == [(ahead, map_read.CACHE_SECONDS)]
    # An edit within the hour: the build from before it is dropped.
    refunds.name = "Refunds and returns"
    refunds.save()
    fourth = read(NOW + timedelta(hours=2))
    assert fourth != third
    assert cache.get(fourth) is not None
    assert cache.get(third) is None
    assert cache.get(second) is not None
    assert len(shortened) == 2


def test_the_hour_built_ahead_leaves_this_hours_build(
    live_project, no_map_lobes, monkeypatch
):
    from tracer.models.topics import TopicConfig
    from tracer.services.topics import org_overview

    refunds = topic(live_project, "Refund status")
    maps.layout(live_project, "want")
    maps.group(live_project, "want", refunds, 6, prefix="r")
    config = TopicConfig.objects.get(project=live_project)
    # As the hour ends the warm builds the next hour's map too.
    windows = org_overview.hour_windows(NOW - timedelta(minutes=5))
    assert [end for _, end in windows] == [NOW, NOW + timedelta(hours=1)]
    for _, end in windows:
        assert map_read.warm_project(live_project, config, end) == 1

    def rebuilt(*args, **kwargs):
        raise AssertionError("built again")

    monkeypatch.setattr(map_read, "_build", rebuilt)
    # The hub still reads this hour's, and the next warm keeps both.
    assert maps.model_for(live_project)["meta"]["state"] == "ok"
    for _, end in windows:
        assert map_read.warm_project(live_project, config, end) == 1


def test_a_build_kept_only_while_fresh_lapses_with_its_stamp():
    cache.set("a-build", {"n": 1}, timeout=map_read.KEPT_S)
    map_read._keep_only("a-build", 0)
    assert cache.get("a-build") is None


# ─── Count scoping: the dots and links are of the counted units ──────────────
def test_dots_and_links_are_of_the_units_the_counts_count(live_project, no_map_lobes):
    from tracer.models.topics import TopicSessionFact

    refunds = topic(live_project, "Refund status")
    looked = topic(live_project, "Looked up the order", lens="did")
    handed = topic(live_project, "Handed to a person", lens="did")
    maps.layout(live_project, "want")
    made = maps.group(live_project, "want", refunds, 8, prefix="r")
    # Live assignments whose facts the counts don't count: one deleted, one
    # started before the window.
    gone, moved = made[0], made[1]
    for f in made:
        maps.assign(live_project, "did", f, handed if f in (gone, moved) else looked)
    TopicSessionFact._base_manager.filter(id=gone.id).update(deleted=True)
    TopicSessionFact._base_manager.filter(id=moved.id).update(
        started_at=NOW - timedelta(days=20)
    )

    result = maps.model_for(live_project)

    cluster = next(c for c in result["clusters"] if c["id"] == str(refunds.id))
    drawn = {
        p["id"]
        for p in result["points"]
        if p["cluster_id"] == str(refunds.id) and p["day"] >= map_read.WEEK
    }
    assert cluster["size"] == 6
    assert drawn == {f.unit_id for f in made[2:]}
    assert [(link["cluster_id"], link["share"]) for link in cluster["links"]] == [
        (str(looked.id), 1.0)
    ]
    window = (THIS_START, NOW)
    assert map_read._pair_counts(live_project, "want", window, ("did",)) == [
        [str(refunds.id), None, "did", str(looked.id), 6]
    ]


def test_a_groups_size_and_links_take_the_same_units_of_the_week(
    live_project, no_map_lobes
):
    """A session that turns out to have begun last week, while its place in
    the grouping still says this week, is last week's everywhere: in the
    group's sizes, on its dot and in its links, whose shares would otherwise
    count it under Other."""
    from tracer.models.topics import TopicSessionFact

    refunds = topic(live_project, "Refund status")
    looked = topic(live_project, "Looked up the order", lens="did")
    maps.layout(live_project, "want")
    made = maps.group(live_project, "want", refunds, 8, prefix="r")
    for f in made:
        maps.assign(live_project, "did", f, looked)
    drifted = made[0]
    TopicSessionFact._base_manager.filter(id=drifted.id).update(
        started_at=THIS_START - timedelta(days=1)
    )

    result = maps.model_for(live_project)

    cluster = next(c for c in result["clusters"] if c["id"] == str(refunds.id))
    assert (cluster["size"], cluster["prev_size"]) == (7, 1)
    assert [(link["cluster_id"], link["share"]) for link in cluster["links"]] == [
        (str(looked.id), 1.0)
    ]
    days = {p["id"]: p["day"] for p in result["points"]}
    assert days.pop(drifted.unit_id) == map_read.WEEK - 1
    assert len(days) == 7 and min(days.values()) >= map_read.WEEK


# ─── A topic page of another kind: its parts from the build's counts ─────────
def test_a_behaviour_page_counts_its_parts_from_the_kept_pairs(
    live_project, no_map_lobes, monkeypatch
):
    looked = topic(live_project, "Looked up the order", lens="did")
    refunds = topic(live_project, "Refunds")
    maps.layout(live_project, "did")
    for f in maps.group(live_project, "did", looked, 5, prefix="d"):
        maps.assign(live_project, "want", f, refunds)
    passed = []
    monkeypatch.setattr(
        map_read,
        "_counted_parts",
        lambda *args, **kwargs: passed.append(kwargs.get("pairs")),
    )

    result = maps.model_for(live_project, "did", topic_id=str(looked.id))

    assert not map_read.PRIVATE_KEYS & set(result)
    assert len(passed) == 1
    assert passed[0]["lenses"] == ["want"]
    assert [str(looked.id), None, "want", str(refunds.id), 5] in passed[0]["rows"]
