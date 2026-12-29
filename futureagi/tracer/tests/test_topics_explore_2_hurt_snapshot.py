"""Who is hit hardest worked out ahead for the Topics landing
(tracer/services/topics/explore/hurt_snapshot.py).

A copy serves a default-scope read whose window spans 7 days and ends
within 15 minutes of the copy's, while the lens's topics are unchanged; any
other read runs on request. The sweep warms each (rows lens, default
measure) once, skips a fresh copy, never keeps a partial or undrawn answer,
and tries no read again within 5 minutes, kept or not. A warm's reads share
one deadline. Most tests fake the cache (its timeouts on a clock the test
moves) and the topics digest, so no database is needed; the last ones read
the digest from real topics.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from tracer.models.topics import Topic, TopicEdit
from tracer.services.topics import measures
from tracer.services.topics.explore import hurt, hurt_snapshot
from tracer.tests._topics import topic
from tracer.tests.test_topics_explore_2_hurt import SPLIT, WEEK
from tracer.tests.test_topics_explore_2_hurt import fake_stats as fake_stats
from tracer.tests.test_topics_explore_2_hurt import fakes as fakes

END = datetime(2026, 12, 8, 12, 0, tzinfo=UTC)
# A sweep pass early in the hour: the landing's window ends at END, the
# next whole hour, and the next hour is not read ahead yet.
EARLY = END - timedelta(minutes=50)
RESULT = {
    "title": "Who is hit hardest",
    "scope_tag": "What users want · Resolution rate",
    "state": "ok",
    "answer": {"text": "Prompt v2.4 in Refund status · 55% vs 91%"},
    "items": [{"topic_id": "t1", "name": "Refund status"}],
    "extra": {"partial": False, "sessions": 1000},
}
# The params the Explore view passes on the landing's own read.
LANDING_PARAMS = {
    "run_id": None,
    "run": None,
    "signal": None,
    "eval_id": None,
    "attributes": None,
    "split": None,
    "grid": False,
    "filters": [],
    "rows_lens": "want",
    "unit": "sessions",
}
ERRORED = {
    "column_id": "status",
    "filter_config": {
        "col_type": "SYSTEM_METRIC",
        "filter_type": "text",
        "filter_op": "equals",
        "filter_value": "ERROR",
    },
}


def project():
    return SimpleNamespace(id=uuid.uuid4(), source="")


def window(end=END, days=7, extra=timedelta(0)):
    return (end - timedelta(days=days) - extra, end)


class FakeCache:
    """The shared cache. Its timeouts run on ``clock``, which a test moves to
    the time of the sweep pass it plays."""

    def __init__(self):
        self.data = {}
        self.timeouts = {}
        self.expires = {}
        self.clock = END

    def _live(self, key):
        if key in self.data and self.clock >= self.expires[key]:
            del self.data[key]
        return key in self.data

    def get(self, key):
        return self.data[key] if self._live(key) else None

    def get_many(self, keys):
        return {key: self.data[key] for key in keys if self._live(key)}

    def set(self, key, value, timeout):
        self.data[key] = value
        self.timeouts[key] = timeout
        self.expires[key] = self.clock + timedelta(seconds=timeout)

    def add(self, key, value, timeout):
        if self._live(key):
            return False
        self.set(key, value, timeout)
        return True


@pytest.fixture
def cache(monkeypatch):
    fake = FakeCache()
    monkeypatch.setattr(hurt_snapshot, "cache", fake)
    return fake


@pytest.fixture
def outage(monkeypatch):
    def down(*args, **kwargs):
        raise ConnectionError("cache down")

    fake = SimpleNamespace(get=down, set=down, add=down, get_many=down)
    monkeypatch.setattr(hurt_snapshot, "cache", fake)
    return fake


@pytest.fixture
def digest(monkeypatch):
    state = SimpleNamespace(value="topics-v1", calls=[])

    def topics_digest(project, row_lens):
        state.calls.append(row_lens)
        return state.value

    monkeypatch.setattr(hurt_snapshot, "topics_digest", topics_digest)
    return state


def keep(p, *, end=END, result=RESULT, row_lens="want", measure="resolution_rate"):
    return hurt_snapshot.store(
        p,
        row_lens=row_lens,
        measure_id=measure,
        window=window(end),
        result=result,
        topics="topics-v1",
        computed_at=end,
    )


def look(p, *, end=END + timedelta(seconds=30), row_lens="want", **kwargs):
    return hurt_snapshot.lookup(
        p,
        row_lens=row_lens,
        measure_id=kwargs.pop("measure", "resolution_rate"),
        window=kwargs.pop("window", window(end)),
    )


def snapshots(cache):
    return [key for key in cache.data if key.startswith(hurt_snapshot.PREFIX)]


# ─── Serving a copy ──────────────────────────────────────────────────────────
def test_no_copy_gives_none_without_reading_the_topics(cache, digest):
    assert look(project()) is None
    assert digest.calls == []


def test_a_copy_serves_a_request_ending_30_s_later(cache, digest):
    p = project()
    kept = keep(p)
    key = hurt_snapshot.key(p.id, "want", "resolution_rate", 7, END)
    assert cache.timeouts[key] == hurt_snapshot.TTL_S
    assert kept["end"] == END.isoformat()
    served = look(p)
    assert served["items"] == RESULT["items"]
    assert served["answer"] == RESULT["answer"]
    assert served["extra"]["as_of"] == END.isoformat()
    assert served["extra"]["sessions"] == 1000
    # The copy itself is never changed by serving it.
    assert "as_of" not in RESULT["extra"]
    assert "as_of" not in cache.data[key]["result"]["extra"]


def test_a_copy_is_kept_per_rows_lens_and_measure(cache, digest):
    p = project()
    keep(p)
    assert look(p, row_lens="short") is None
    assert look(p, measure="error_share") is None
    assert look(project()) is None


@pytest.mark.parametrize("minutes", [16, -16])
def test_a_copy_more_than_15_minutes_off_gives_none(cache, digest, minutes):
    p = project()
    keep(p)
    assert look(p, end=END + timedelta(minutes=minutes)) is None


def test_a_copy_15_minutes_old_still_serves(cache, digest):
    p = project()
    keep(p)
    assert look(p, end=END + timedelta(seconds=hurt_snapshot.MAX_AGE_S)) is not None


@pytest.mark.parametrize(
    "span",
    [
        window(END, days=1),
        window(END, extra=timedelta(minutes=2)),
        window(END, days=14),
    ],
    ids=["one_day", "seven_days_and_two_minutes", "fourteen_days"],
)
def test_other_spans_give_none(cache, digest, span):
    p = project()
    keep(p)
    assert look(p, window=span) is None


def test_a_span_within_a_minute_of_seven_days_serves(cache, digest):
    p = project()
    keep(p)
    assert look(p, window=window(END, extra=timedelta(seconds=30))) is not None


def test_changed_topics_give_none(cache, digest):
    p = project()
    keep(p)
    digest.value = "topics-v2"
    assert look(p) is None


# ─── hurt.compute ────────────────────────────────────────────────────────────
@pytest.fixture
def hurt_cache(monkeypatch):
    stored = []
    monkeypatch.setattr(
        hurt,
        "cache",
        SimpleNamespace(
            get=lambda key: None,
            set=lambda key, value, timeout: stored.append(key),
        ),
    )
    monkeypatch.setattr(hurt, "data_stamp", lambda project, lens: "stamp")
    return stored


def compute(p, **overrides):
    kwargs = {
        "lens": "want",
        "window": window(END + timedelta(seconds=30)),
        "compare": "prev7",
        "measure_id": "resolution_rate",
        "unit_ids": None,
        "topic_id": None,
        "params": dict(LANDING_PARAMS),
        "source": "live",
    }
    kwargs.update(overrides)
    return hurt.compute(p, **kwargs)


def test_the_landing_read_is_served_from_the_copy(
    cache, digest, hurt_cache, monkeypatch
):
    def no_compute(*args, **kwargs):
        raise AssertionError("a copy serves this read")

    monkeypatch.setattr(hurt, "_compute", no_compute)
    p = project()
    keep(p)
    out = compute(p)
    assert out["items"] == RESULT["items"]
    assert out["extra"]["as_of"] == END.isoformat()
    # Every grouping but falls-short shows what users want: one copy.
    assert compute(p, lens="feel")["items"] == RESULT["items"]
    # Serving a copy writes nothing to hurt's own cache.
    assert hurt_cache == []


@pytest.mark.parametrize(
    "overrides",
    [
        {"params": {**LANDING_PARAMS, "filters": [ERRORED]}},
        {"params": {**LANDING_PARAMS, "attributes": ["plan_tier"]}},
        {"params": {**LANDING_PARAMS, "split": {"key": "plan_tier"}}},
        {"params": {**LANDING_PARAMS, "grid": True}},
        {"topic_id": "t1"},
        {"unit_ids": {"u1"}},
        {"source": "insights_report"},
    ],
    ids=["filters", "attributes", "split", "grid", "topic", "unit_ids", "report"],
)
def test_any_other_scope_runs_on_request(
    cache, digest, hurt_cache, monkeypatch, overrides
):
    def no_lookup(*args, **kwargs):
        raise AssertionError("only the landing's default read is worked out ahead")

    calls = []

    def run(project, **kwargs):
        calls.append(kwargs)
        return {**RESULT, "extra": {"partial": False}}

    monkeypatch.setattr(hurt_snapshot, "lookup", no_lookup)
    monkeypatch.setattr(hurt, "_compute", run)
    p = project()
    keep(p)
    out = compute(p, **overrides)
    assert len(calls) == 1
    assert "as_of" not in out["extra"]
    assert len(hurt_cache) == 1


def test_a_miss_runs_on_request_and_caches_as_before(
    cache, digest, hurt_cache, monkeypatch
):
    calls = []

    def run(project, **kwargs):
        calls.append(kwargs)
        return {**RESULT, "extra": {"partial": False}}

    monkeypatch.setattr(hurt, "_compute", run)
    out = compute(project())
    assert len(calls) == 1
    assert calls[0]["unit_ids"] is None
    assert "budget_s" not in calls[0]
    assert "deadline" not in calls[0]
    assert "as_of" not in out["extra"]
    assert len(hurt_cache) == 1


def test_precompute_reads_the_default_scope_with_its_budget(monkeypatch):
    seen = {}

    def run(project, **kwargs):
        seen.update(kwargs)
        return RESULT

    monkeypatch.setattr(hurt, "_compute", run)
    out = hurt.precompute(
        project(),
        row_lens="short",
        measure_id="ended_badly",
        window=window(),
        budget_s=120,
        deadline=5000.0,
    )
    assert out == RESULT
    assert seen == {
        "lens": "short",
        "window": window(),
        "measure_id": "ended_badly",
        "unit_ids": None,
        "topic_id": None,
        "params": {"filters": []},
        "source": "live",
        "budget_s": 120,
        "deadline": 5000.0,
    }
    seen.clear()
    hurt.precompute(
        project(),
        row_lens="short",
        measure_id="ended_badly",
        window=window(),
        budget_s=120,
    )
    assert seen["deadline"] is None


@pytest.mark.parametrize(
    ("deadline", "partial", "checked"),
    [
        (30.0, True, ["prompt_version"]),
        (None, False, ["prompt_version", "model", "metadata.plan_tier"]),
    ],
    ids=["deadline", "budget_only"],
)
def test_precompute_starts_no_split_past_its_deadline(
    fakes, monkeypatch, deadline, partial, checked
):
    # The splits start at 0 s; the second would start 50 s in: well inside
    # the budget, but past a deadline of 30 s.
    fakes.splits = {"prompt_version": SPLIT}
    ticks = iter([0.0, 0.0, 50.0])
    monkeypatch.setattr(
        hurt, "time", SimpleNamespace(monotonic=lambda: next(ticks, 50.0))
    )
    out = hurt.precompute(
        project(),
        row_lens="want",
        measure_id="resolution_rate",
        window=WEEK,
        budget_s=hurt_snapshot.WARM_BUDGET_S,
        deadline=deadline,
    )
    assert out["extra"]["partial"] is partial
    assert [c["key"] for c in fakes.calls] == checked


# ─── Warming ─────────────────────────────────────────────────────────────────
@pytest.fixture
def warm(monkeypatch, cache, digest):
    """precompute faked; each lens's catalog default is the built-in one.
    ``tick``, when set, runs during each read (to move a faked clock)."""
    state = SimpleNamespace(calls=[], result=RESULT, fail=set(), tick=None)

    def precompute(project, *, row_lens, measure_id, window, budget_s, deadline=None):
        state.calls.append(
            {
                "row_lens": row_lens,
                "measure_id": measure_id,
                "window": window,
                "budget_s": budget_s,
                "deadline": deadline,
            }
        )
        if state.tick is not None:
            state.tick()
        if row_lens in state.fail:
            raise LookupError("unreadable")
        return state.result

    def catalog(project, lens):
        return {"default": measures.default_for(lens)}

    monkeypatch.setattr(hurt, "precompute", precompute)
    monkeypatch.setattr(measures, "catalog", catalog)
    return state


@pytest.fixture
def clock(monkeypatch):
    """warm_project's monotonic clock, faked."""
    state = SimpleNamespace(now=1000.0)
    monkeypatch.setattr(
        hurt_snapshot, "time", SimpleNamespace(monotonic=lambda: state.now)
    )
    return state


def config(lenses=None, reading_mode="model"):
    return SimpleNamespace(lenses=lenses or [], reading_mode=reading_mode)


def targets(calls):
    return [(c["row_lens"], c["measure_id"]) for c in calls]


def warm_at(cache, p, lenses, when, **kwargs):
    """One sweep pass at ``when``; the cache's timeouts run on the same
    clock."""
    cache.clock = when
    return hurt_snapshot.warm_project(p, lenses, when, **kwargs)


def forget_attempts(cache):
    """As if the small attempt stamps had been evicted before the copies."""
    prefix = hurt_snapshot.ATTEMPT_PREFIX
    for stamp in [key for key in cache.data if key.startswith(prefix)]:
        del cache.data[stamp]


def test_warm_works_each_rows_lens_and_default_measure_out_once(warm, cache):
    p = project()
    lenses = [
        "want",
        "short",
        "feel",
        {"id": "refund-reason", "name": "Refund reason", "question": "Why?"},
        {"id": "short", "enabled": False},
        {"id": "quiet", "name": "Quiet", "enabled": False},
        "did",
    ]
    assert hurt_snapshot.warm_project(p, config(lenses), END) == 2
    assert targets(warm.calls) == [
        ("want", "resolution_rate"),
        ("short", "ended_badly"),
    ]
    assert look(p) is not None
    assert look(p, row_lens="short", measure="ended_badly") is not None


def test_warm_reads_the_built_in_lenses_when_none_are_saved(warm):
    hurt_snapshot.warm_project(project(), config(), END)
    assert targets(warm.calls) == [
        ("want", "resolution_rate"),
        ("short", "ended_badly"),
    ]


def test_warm_follows_the_catalog_default_and_falls_back(warm, monkeypatch):
    def catalog(project, lens):
        if lens == "short":
            raise LookupError("no sample")
        return {"default": "escalation_rate"}

    monkeypatch.setattr(measures, "catalog", catalog)
    hurt_snapshot.warm_project(project(), config(["want", "short"]), END)
    assert targets(warm.calls) == [
        ("want", "escalation_rate"),
        ("short", "ended_badly"),
    ]


def test_warm_passes_its_budget_and_the_7_day_window(warm, clock):
    hurt_snapshot.warm_project(project(), config(["want"]), END)
    (call,) = warm.calls
    assert call["budget_s"] == hurt_snapshot.WARM_BUDGET_S == 120
    assert call["window"] == (END - timedelta(days=7), END)
    # The only read gets the whole of the warm's time.
    assert call["deadline"] == clock.now + hurt_snapshot.WARM_DEADLINE_S


def test_warm_reads_the_window_the_landing_reads(warm, cache, digest):
    """The landing's window ends on the next whole hour: a pass at 11:10
    reads the 7 days to 12:00, so a landing read at 11:30 is served."""
    p = project()
    assert warm_at(cache, p, config(["want"]), EARLY) == 1
    (call,) = warm.calls
    assert call["window"] == (END - timedelta(days=7), END)
    cache.clock = EARLY + timedelta(minutes=20)
    served = look(p, end=END)
    assert served is not None
    # Worked out at 11:10, for a window that ends at 12:00.
    assert served["extra"]["as_of"] == EARLY.isoformat()


def test_near_the_hour_the_next_hours_copy_is_kept_beside_it(warm, cache, digest):
    p = project()
    soon = END - timedelta(minutes=5)
    assert hurt_snapshot.windows_ahead(soon, 7) == [
        (END - timedelta(days=7), END),
        (END + timedelta(hours=1) - timedelta(days=7), END + timedelta(hours=1)),
    ]
    assert warm_at(cache, p, config(["want"]), soon) == 2
    # The hour's copy still serves; the next hour's waits for 12:00.
    assert look(p, end=END) is not None
    assert look(p, end=END + timedelta(hours=1)) is not None
    assert len(snapshots(cache)) == 2
    # On the hour itself, only that hour's window.
    assert hurt_snapshot.windows_ahead(END, 7) == [(END - timedelta(days=7), END)]


def test_warm_skips_a_fresh_copy_unless_forced(warm, cache, digest):
    # Every pass below reads the one window ending at END's hour.
    p = project()
    lenses = config(["want", "short"])
    assert warm_at(cache, p, lenses, EARLY) == 2
    warm.calls.clear()
    later = EARLY + timedelta(minutes=4)
    assert warm_at(cache, p, lenses, later) == 0
    assert warm.calls == []
    assert warm_at(cache, p, lenses, later, force=True) == 2
    warm.calls.clear()
    # Older than REFRESH_S since the forced one: worked out again.
    assert warm_at(cache, p, lenses, later + timedelta(minutes=6)) == 2
    warm.calls.clear()
    # Topics that change within REFRESH_S of the last try wait for it.
    digest.value = "topics-v2"
    soon = later + timedelta(minutes=7)
    assert warm_at(cache, p, lenses, soon) == 0
    assert warm.calls == []
    # With the attempt stamps gone, a fresh copy on unchanged topics is left
    # as it is; one whose topics changed no longer matches them.
    forget_attempts(cache)
    digest.value = "topics-v1"
    assert warm_at(cache, p, lenses, soon) == 0
    assert warm.calls == []
    digest.value = "topics-v2"
    assert warm_at(cache, p, lenses, soon) == 2


@pytest.mark.parametrize(
    "result",
    [
        {**RESULT, "extra": {"partial": True}},
        {**RESULT, "state": "sorting"},
        {**RESULT, "state": "cannot_draw"},
        {**RESULT, "state": "bridge_unavailable"},
    ],
    ids=["partial", "sorting", "cannot_draw", "bridge_unavailable"],
)
def test_warm_never_keeps_an_incomplete_or_undrawn_answer(warm, cache, result):
    warm.result = result
    p = project()
    assert hurt_snapshot.warm_project(p, config(["want"]), END) == 0
    assert snapshots(cache) == []
    assert look(p) is None


@pytest.mark.parametrize(
    "outcome",
    [
        {"result": {**RESULT, "extra": {"partial": True}}},
        {"result": {**RESULT, "state": "cannot_draw"}},
        {"fail": {"want"}},
    ],
    ids=["partial", "cannot_draw", "raised"],
)
def test_an_unkept_read_is_not_tried_again_within_refresh_s(warm, cache, outcome):
    warm.result = outcome.get("result", RESULT)
    warm.fail = outcome.get("fail", set())
    p = project()
    lenses = config(["want"])
    assert warm_at(cache, p, lenses, EARLY) == 0
    # The sweep's passes over the next REFRESH_S read nothing again.
    for seconds in (90, 180, hurt_snapshot.REFRESH_S - 1):
        assert warm_at(cache, p, lenses, EARLY + timedelta(seconds=seconds)) == 0
    assert len(warm.calls) == 1
    assert snapshots(cache) == []
    # Then it is tried again; a forced warm tries it whatever the stamp.
    warm_at(cache, p, lenses, EARLY + timedelta(seconds=hurt_snapshot.REFRESH_S))
    assert len(warm.calls) == 2
    soon = EARLY + timedelta(seconds=hurt_snapshot.REFRESH_S + 1)
    warm_at(cache, p, lenses, soon, force=True)
    assert len(warm.calls) == 3


def test_warm_keeps_a_weak_answer(warm, cache):
    warm.result = {**RESULT, "state": "weak", "items": []}
    p = project()
    assert hurt_snapshot.warm_project(p, config(["want"]), END) == 1
    assert look(p)["state"] == "weak"


def test_one_failed_read_never_stops_the_others(warm):
    warm.fail = {"want"}
    p = project()
    assert hurt_snapshot.warm_project(p, config(["want", "short"]), END) == 1
    assert look(p) is None
    assert look(p, row_lens="short", measure="ended_badly") is not None


def test_the_reads_share_one_deadline(warm, clock):
    start = clock.now

    def a_long_read():
        clock.now += 200

    warm.tick = a_long_read
    hurt_snapshot.warm_project(project(), config(["want", "short"]), END)
    first, second = warm.calls
    # An even share of the whole, the read of its units included...
    assert first["deadline"] == start + hurt_snapshot.WARM_DEADLINE_S / 2
    # ...and the last read gets what is left: never past the warm's deadline.
    assert second["deadline"] == start + hurt_snapshot.WARM_DEADLINE_S
    assert [c["budget_s"] for c in warm.calls] == [hurt_snapshot.WARM_BUDGET_S] * 2


def test_no_read_starts_with_too_little_time_left(warm, cache, clock):
    def runs_to_the_deadline():
        clock.now += hurt_snapshot.WARM_DEADLINE_S - hurt_snapshot.WARM_MIN_LEFT_S + 1

    warm.tick = runs_to_the_deadline
    p = project()
    lenses = config(["want", "short"])
    assert warm_at(cache, p, lenses, EARLY) == 1
    assert targets(warm.calls) == [("want", "resolution_rate")]
    # The read that never started was not stamped: the next warm reads it.
    warm.tick = None
    assert warm_at(cache, p, lenses, EARLY + timedelta(seconds=90)) == 1
    assert targets(warm.calls) == [
        ("want", "resolution_rate"),
        ("short", "ended_badly"),
    ]


def test_basic_mode_reads_error_share_and_has_no_feel_lens(warm, monkeypatch):
    def no_catalog(project, lens):
        raise AssertionError("basic mode always reads error share")

    monkeypatch.setattr(measures, "catalog", no_catalog)
    basic = config(["feel", "short"], reading_mode="basic")
    assert hurt_snapshot.targets(project(), basic) == [("short", "error_share")]
    hurt_snapshot.warm_project(project(), config(reading_mode="basic"), END)
    assert targets(warm.calls) == [
        ("want", "error_share"),
        ("short", "error_share"),
    ]


def test_warm_due_needs_a_landing_read_and_no_warm_in_refresh_s(warm, cache):
    p = project()
    assert hurt_snapshot.warm_due(p.id) is False
    hurt_snapshot.mark_viewed(p.id)
    assert hurt_snapshot.warm_due(p.id) is True
    # A warm that keeps nothing still counts as one.
    warm.result = {**RESULT, "state": "cannot_draw"}
    warm_at(cache, p, config(["want"]), END)
    cache.clock = END + timedelta(seconds=hurt_snapshot.REFRESH_S - 1)
    assert hurt_snapshot.warm_due(p.id) is False
    cache.clock = END + timedelta(seconds=hurt_snapshot.REFRESH_S)
    assert hurt_snapshot.warm_due(p.id) is True
    assert hurt_snapshot.warm_due(project().id) is False


# ─── Landing reads and cache outages ─────────────────────────────────────────
def test_viewed_round_trips(cache):
    project_id = uuid.uuid4()
    assert hurt_snapshot.viewed(project_id) is False
    hurt_snapshot.mark_viewed(project_id)
    assert hurt_snapshot.viewed(project_id) is True
    assert hurt_snapshot.viewed(str(project_id)) is True
    assert hurt_snapshot.viewed(uuid.uuid4()) is False
    key = f"{hurt_snapshot.VIEWED_PREFIX}:{project_id}"
    assert cache.timeouts[key] == hurt_snapshot.VIEWED_TTL_S == 7 * 86400


def test_a_cache_outage_is_swallowed(outage, digest):
    p = project()
    hurt_snapshot.mark_viewed(p.id)
    assert hurt_snapshot.viewed(p.id) is False
    assert hurt_snapshot.warm_due(p.id) is False
    assert keep(p) is None
    assert look(p) is None


def test_a_cache_outage_reads_nothing_ahead(warm, outage):
    # Nothing could be kept, and no read could be stamped as tried.
    assert hurt_snapshot.warm_project(project(), config(["want"]), END) == 0
    assert warm.calls == []


# ─── The digest, from real topics ────────────────────────────────────────────
@pytest.mark.django_db
def test_the_digest_reads_the_topics_with_no_scope_bound(observe_project, cache):
    from tfc.middleware.workspace_context import clear_workspace_context

    refunds = topic(observe_project, "Refund status")
    login = topic(observe_project, "Login")
    topic(observe_project, "Ended badly", lens="short")
    # As in the sweep's activity: no organization or workspace is bound.
    clear_workspace_context()
    first = hurt_snapshot.topics_digest(observe_project, "want")
    assert first == hurt_snapshot.topics_digest(observe_project, "want")
    assert first != hurt_snapshot.topics_digest(observe_project, "short")
    assert first != hurt_snapshot.topics_digest(observe_project, "feel")

    hurt_snapshot.store(
        observe_project,
        row_lens="want",
        measure_id="resolution_rate",
        window=window(),
        result=RESULT,
        topics=first,
        computed_at=END,
    )
    assert look(observe_project) is not None

    # A rename written past the model still changes the digest.
    Topic.objects.filter(pk=refunds.pk).update(name="Refunds")
    renamed = hurt_snapshot.topics_digest(observe_project, "want")
    assert renamed != first
    assert look(observe_project) is None
    # A merged topic names its target (topic_merged_needs_target).
    Topic.objects.filter(pk=refunds.pk).update(status="merged", merged_into=login)
    assert hurt_snapshot.topics_digest(observe_project, "want") != renamed


def keep_real(p) -> str:
    """Keeps a copy under the lens's real digest, with no scope bound."""
    from tfc.middleware.workspace_context import clear_workspace_context

    clear_workspace_context()
    digest = hurt_snapshot.topics_digest(p, "want")
    hurt_snapshot.store(
        p,
        row_lens="want",
        measure_id="resolution_rate",
        window=window(),
        result=RESULT,
        topics=digest,
        computed_at=END,
    )
    assert look(p) is not None
    return digest


@pytest.mark.django_db
def test_a_session_moved_by_hand_changes_the_digest(observe_project, cache):
    topic(observe_project, "Refund status")
    first = keep_real(observe_project)
    # Another lens's edit leaves this lens's copy alone.
    TopicEdit.no_workspace_objects.create(
        project=observe_project, lens="short", op="move_session"
    )
    assert hurt_snapshot.topics_digest(observe_project, "want") == first
    # A move writes an edit and no topic row.
    TopicEdit.no_workspace_objects.create(
        project=observe_project, lens="want", op="move_session"
    )
    assert hurt_snapshot.topics_digest(observe_project, "want") != first
    assert look(observe_project) is None


@pytest.mark.django_db
def test_a_re_parent_changes_the_digest(observe_project, cache):
    a = topic(observe_project, "Refund status")
    b = topic(observe_project, "Refund delay")
    first = keep_real(observe_project)
    Topic.objects.filter(pk=b.pk).update(parent=a)
    assert hurt_snapshot.topics_digest(observe_project, "want") != first
    assert look(observe_project) is None


@pytest.mark.django_db
def test_sorting_alone_keeps_the_copy(observe_project, cache):
    a = topic(observe_project, "Refund status")
    first = keep_real(observe_project)
    Topic.objects.filter(pk=a.pk).update(position=5, sort_progress={"x": 1})
    assert hurt_snapshot.topics_digest(observe_project, "want") == first
    assert look(observe_project) is not None
