"""Split by (POST /tracer/topics/split/) and Ask's rate (GET
/tracer/topics/rate/) keep their live reads as the Topics overview does:
``analytics.shared_read`` under every input that changes the answer and the
lens's data stamp (the newest read, the taxonomy version and the topics).
A changed input or a changed stamp reads again; the same ask reads the copy.
A report run's split is read every time. A big live week reads only its
newest assignments, by their start.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

import pytest
from django.core.cache import cache
from django.utils import timezone
from rest_framework import status

from tracer.models.insights import InsightConfig, InsightRun
from tracer.models.topics import TopicSessionFact, TopicStatus
from tracer.services.topics import analytics, store
from tracer.services.topics import measures as topic_measures
from tracer.services.topics import scope as topic_scope
from tracer.services.topics import split as split_service
from tracer.tests import _topics
from tracer.tests.test_instant_eval_insights_licensing import (
    _keep_service_state as _keep_service_state,
)
from tracer.views.topics import rate as rate_view

pytestmark = pytest.mark.django_db

SPLIT = "/tracer/topics/split/"
RATE = "/tracer/topics/rate/"
SUGGEST = "/tracer/topics/split/suggest/"
PLAN_TIER = {"key": "plan_tier", "type": "attribute", "value_type": "string"}
START = "2026-12-01T00:00:00Z"
END = "2026-12-08T00:00:00Z"
FILTER = {
    "column_id": "status",
    "filter_config": {
        "col_type": "SYSTEM_METRIC",
        "filter_type": "text",
        "filter_op": "equals",
        "filter_value": "ERROR",
    },
}
CANNED = {
    "property": {
        "key": "plan_tier",
        "label": "plan_tier",
        "type": "attribute",
        "value_type": "string",
        "kind": "enum",
        "distinct": 2,
    },
    "rule": "last_root_span",
    "note": None,
    "values": [],
    "rows": [],
    "quiet_count": 0,
    "sessions_total": 0,
    "floor": 100,
    "blocked": None,
}


@pytest.fixture(autouse=True)
def topics_on(_keep_service_state, settings, monkeypatch):
    _topics.switch_on(settings, monkeypatch, "turing_models", "insights")
    cache.clear()
    yield settings
    cache.clear()


@pytest.fixture
def splits(monkeypatch):
    """Each split the service is asked for, answering a canned result."""
    calls = []

    def fake_split(project, **kwargs):
        calls.append({"project": project, **kwargs})
        return dict(CANNED, sessions_total=len(calls))

    monkeypatch.setattr(split_service, "split", fake_split)
    return calls


@pytest.fixture
def rates(monkeypatch):
    """Each live rate read, reading the real one."""
    calls = []
    real = rate_view._live_rate

    def counted(*args, **kwargs):
        calls.append(args)
        return real(*args, **kwargs)

    monkeypatch.setattr(rate_view, "_live_rate", counted)
    return calls


def post_split(client, project, **body):
    payload = {
        "project_id": str(project.id),
        "property": PLAN_TIER,
        "start": START,
        "end": END,
        **body,
    }
    response = client.post(SPLIT, payload, format="json")
    assert response.status_code == status.HTTP_200_OK, response.content
    return response.json()["result"]


def get_rate(client, project, **params):
    query = {"project_id": str(project.id), "start": START, "end": END, **params}
    return client.get(RATE, query)


def rate_of(response) -> dict:
    assert response.status_code == status.HTTP_200_OK, response.content
    return response.json()["result"]


def reading(project, unit_id, outcome="resolved", **fields):
    """A live reading that started inside START..END; read when given."""
    started = datetime(2026, 12, 5, 12, 0, tzinfo=UTC)
    values = {
        "user_id": "",
        "started_at": started,
        "last_seen_at": started,
        "summary": "",
        "lens_readings": {},
        "outcome": outcome,
        "signals": {},
        "metrics": {},
        "attrs": {},
        "evals": {},
        "embeddings": {},
        "embed_model": "hash-v1",
        "reading_mode": "model",
        "read_at": started,
    }
    values.update(fields)
    return store.upsert_fact(project, "sessions", unit_id, **values)


def _sort_into(project, fact, owner):
    store.assign(
        project,
        "want",
        fact,
        str(owner.id),
        assigned_by="centroid",
        taxonomy_version=1,
    )


def report_run(project):
    config = InsightConfig.objects.create(
        project=project,
        organization=project.organization,
        workspace=project.workspace,
        name="Usage",
        question="What do users want?",
        lens="usage",
        unit="sessions",
    )
    return InsightRun.objects.create(
        config=config,
        project=project,
        organization=project.organization,
        workspace=project.workspace,
        unit="sessions",
        status="completed",
        scope={"window": [START, END]},
        result={"categories": []},
    )


# ── Split by ────────────────────────────────────────────────────────────────
def test_the_same_live_split_is_read_once(auth_client, observe_project, splits):
    first = post_split(auth_client, observe_project)
    again = post_split(auth_client, observe_project)
    assert len(splits) == 1
    assert again == first


@pytest.mark.parametrize(
    "changed",
    [
        {"property": {**PLAN_TIER, "key": "region"}},
        {"property": {**PLAN_TIER, "label": "Plan"}},
        {"property": {**PLAN_TIER, "value_type": "number"}},
        {"property": {**PLAN_TIER, "type": "system"}},
        {"measure": "escalation_rate"},
        {"lens": "short"},
        {"start": "2026-12-02T00:00:00Z"},
        {"end": "2026-12-07T00:00:00Z"},
        {"topic_ids": [str(uuid.uuid4())]},
        {"filters": [FILTER]},
    ],
    ids=[
        "key",
        "label",
        "value_type",
        "type",
        "measure",
        "lens",
        "start",
        "end",
        "topics",
        "filters",
    ],
)
def test_each_input_of_a_split_is_its_own_copy(
    auth_client, observe_project, splits, monkeypatch, changed
):
    monkeypatch.setattr(
        topic_scope, "matching_unit_ids", lambda *args, **kwargs: {"s-1", "s-2"}
    )
    post_split(auth_client, observe_project)
    post_split(auth_client, observe_project, **changed)
    assert len(splits) == 2
    # Each is kept: asked again, neither reads again.
    post_split(auth_client, observe_project)
    post_split(auth_client, observe_project, **changed)
    assert len(splits) == 2


def test_the_units_the_same_filters_keep_are_part_of_the_key(
    auth_client, observe_project, splits, monkeypatch
):
    kept = iter([{"s-1"}, {"s-1", "s-2"}, {"s-1", "s-2"}])
    monkeypatch.setattr(
        topic_scope, "matching_unit_ids", lambda *args, **kwargs: next(kept)
    )
    post_split(auth_client, observe_project, filters=[FILTER])
    post_split(auth_client, observe_project, filters=[FILTER])
    post_split(auth_client, observe_project, filters=[FILTER])
    assert [call["unit_ids"] for call in splits] == [{"s-1"}, {"s-1", "s-2"}]


def test_a_new_read_or_a_topic_change_reads_the_split_again(
    auth_client, observe_project, splits
):
    refunds = _topics.topic(observe_project, "Refunds")
    reading(observe_project, "s-old")
    post_split(auth_client, observe_project)
    post_split(auth_client, observe_project)
    assert len(splits) == 1

    # A batch read later moves the newest read.
    reading(observe_project, "s-new", read_at=timezone.now())
    post_split(auth_client, observe_project)
    assert len(splits) == 2

    # A rename of one of the lens's topics.
    refunds.name = "Refund status"
    refunds.save(update_fields=["name"])
    post_split(auth_client, observe_project)
    assert len(splits) == 3

    # Another lens's topic is not this lens's copy.
    hurt = _topics.topic(observe_project, "Hurt", lens="short")
    post_split(auth_client, observe_project)
    assert len(splits) == 3
    hurt.name = "Hurt more"
    hurt.save(update_fields=["name"])
    post_split(auth_client, observe_project)
    assert len(splits) == 3


def test_a_report_runs_split_is_read_every_time(auth_client, observe_project, splits):
    run = report_run(observe_project)
    body = {"source": "insights_report", "run_id": str(run.id)}
    post_split(auth_client, observe_project, **body)
    post_split(auth_client, observe_project, **body)
    assert len(splits) == 2


# ── Ask's rate ──────────────────────────────────────────────────────────────
def test_the_same_live_rate_is_read_once(auth_client, observe_project, rates):
    _topics.live(observe_project)
    for index in range(3):
        reading(observe_project, f"s{index}")
    first = rate_of(get_rate(auth_client, observe_project, measure="ask_resolution"))
    again = rate_of(get_rate(auth_client, observe_project, measure="ask_resolution"))
    assert len(rates) == 1
    assert again == first
    assert first["n"] == 3
    assert first["value"] == pytest.approx(1.0)


@pytest.mark.parametrize(
    "changed",
    [
        {"measure": "resolution_rate"},
        {"start": "2026-12-02T00:00:00Z"},
        {"end": "2026-12-07T00:00:00Z"},
        {"lens": "short"},
    ],
    ids=["measure", "start", "end", "lens"],
)
def test_each_input_of_a_rate_is_its_own_copy(
    auth_client, observe_project, rates, changed
):
    _topics.live(observe_project)
    reading(observe_project, "s1")
    base = {"measure": "ask_resolution"}
    rate_of(get_rate(auth_client, observe_project, **base))
    rate_of(get_rate(auth_client, observe_project, **{**base, **changed}))
    assert len(rates) == 2
    rate_of(get_rate(auth_client, observe_project, **base))
    rate_of(get_rate(auth_client, observe_project, **{**base, **changed}))
    assert len(rates) == 2


def test_a_topic_is_its_own_copy_and_a_merge_reads_again(
    auth_client, observe_project, rates
):
    _topics.live(observe_project)
    refunds = _topics.topic(observe_project, "Refunds")
    billing = _topics.topic(observe_project, "Billing")
    for index, owner in enumerate([refunds, refunds, billing]):
        fact = reading(observe_project, f"s{index}")
        store.assign(
            observe_project,
            "want",
            fact,
            str(owner.id),
            assigned_by="centroid",
            taxonomy_version=1,
        )
    of_refunds = rate_of(
        get_rate(auth_client, observe_project, topic_id=str(refunds.id))
    )
    of_billing = rate_of(
        get_rate(auth_client, observe_project, topic_id=str(billing.id))
    )
    assert (of_refunds["n"], of_billing["n"]) == (2, 1)
    assert len(rates) == 2

    # Billing merged into Refunds: the topics changed, so Billing reads again
    # and reads as Refunds, which now holds Billing's session too.
    billing.status = TopicStatus.MERGED
    billing.merged_into = refunds
    billing.save(update_fields=["status", "merged_into"])
    merged = rate_of(get_rate(auth_client, observe_project, topic_id=str(billing.id)))
    assert len(rates) == 3
    assert merged["n"] == 3


def test_a_new_read_reads_the_rate_again(auth_client, observe_project, rates):
    _topics.live(observe_project)
    reading(observe_project, "s1")
    before = rate_of(get_rate(auth_client, observe_project, measure="ask_resolution"))
    assert before["n"] == 1

    reading(observe_project, "s2", outcome="unresolved", read_at=timezone.now())
    after = rate_of(get_rate(auth_client, observe_project, measure="ask_resolution"))
    assert len(rates) == 2
    assert after["n"] == 2
    assert after["value"] == pytest.approx(0.5)


def test_an_unknown_topic_is_not_kept(auth_client, observe_project, rates):
    _topics.live(observe_project)
    missing = str(uuid.uuid4())
    for _ in range(2):
        response = get_rate(auth_client, observe_project, topic_id=missing)
        assert response.status_code == status.HTTP_404_NOT_FOUND
    assert len(rates) == 2


# ── A big live week ─────────────────────────────────────────────────────────
def _split_live(project, measure="resolution_rate"):
    return split_service.split(
        project,
        lens="want",
        prop={"key": "plan_tier", "type": "attribute", "value_type": "string"},
        measure_id=measure,
        window=(datetime(2026, 12, 1, tzinfo=UTC), datetime(2026, 12, 8, tzinfo=UTC)),
        unit_ids=None,
        topic_ids=None,
        source="live",
        run_id=None,
        filters=[],
    )


@pytest.mark.parametrize("tied", [False, True], ids=["distinct", "tied"])
def test_a_week_over_the_limit_reads_exactly_its_newest_units(
    observe_project, monkeypatch, tied
):
    """Over the limit a split reads the limit newest units, the same ones
    the unit-by-unit read takes, whether or not the next older unit started
    at the same instant as the oldest one read."""
    refunds = _topics.topic(observe_project, "Refunds")
    base = datetime(2026, 12, 6, tzinfo=UTC)
    for index in range(12):
        # Tied: the 5th and 6th newest share a start.
        hours = 4 if tied and index == 5 else index
        started = base - timedelta(hours=hours)
        fact = reading(
            observe_project,
            f"s{index}",
            outcome="resolved" if index % 3 else "unresolved",
            started_at=started,
            last_seen_at=started,
            attrs={"plan_tier": "free" if index % 2 else "team"},
        )
        store.assign(
            observe_project,
            "want",
            fact,
            str(refunds.id),
            assigned_by="centroid",
            taxonomy_version=1,
        )
    monkeypatch.setattr(split_service, "SPLIT_MAX_UNITS", 5)
    grouped = _split_live(observe_project)
    assert grouped["sessions_total"] == 5

    # One by one (no grouped read for the measure): the same units, a tie
    # taken in the same order on both reads.
    monkeypatch.setattr(split_service, "_group_plan", lambda measure: None)
    assert _split_live(observe_project) == grouped


def test_the_newest_bound_keeps_the_scope_it_narrows(observe_project):
    """``_newest`` over the limit narrows the scope by start from the
    limit-th newest on, and leaves a scope within the limit as it is."""
    refunds = _topics.topic(observe_project, "Refunds")
    base = datetime(2026, 12, 6, tzinfo=UTC)
    for index in range(6):
        started = base - timedelta(hours=index)
        fact = reading(
            observe_project, f"s{index}", started_at=started, last_seen_at=started
        )
        store.assign(
            observe_project,
            "want",
            fact,
            str(refunds.id),
            assigned_by="centroid",
            taxonomy_version=1,
        )
    scope = store.assignments(observe_project, "want", include_other=False)
    narrowed, truncated = split_service._newest(scope, 4)
    assert truncated
    assert narrowed.count() == 4
    assert min(narrowed.values_list("started_at", flat=True)) == base - timedelta(
        hours=3
    )
    whole, truncated = split_service._newest(scope, 6)
    assert not truncated
    assert whole.count() == 6
    assert TopicSessionFact.objects.filter(project=observe_project).count() == 6


def test_a_tie_at_the_bound_still_reads_the_limit_within_it(observe_project):
    """When the next older assignment started at the same instant as the
    limit-th newest, exactly the limit newest are read, all from that start
    on, and the read keeps the start bound."""
    refunds = _topics.topic(observe_project, "Refunds")
    base = datetime(2026, 12, 6, tzinfo=UTC)
    for index, hours in enumerate([0, 1, 2, 2, 2, 3]):
        started = base - timedelta(hours=hours)
        fact = reading(
            observe_project, f"s{index}", started_at=started, last_seen_at=started
        )
        store.assign(
            observe_project,
            "want",
            fact,
            str(refunds.id),
            assigned_by="centroid",
            taxonomy_version=1,
        )
    scope = store.assignments(observe_project, "want", include_other=False)
    narrowed, truncated = split_service._newest(scope, 3)
    assert truncated
    assert narrowed.count() == 3
    starts = list(narrowed.values_list("started_at", flat=True))
    assert min(starts) == base - timedelta(hours=2)
    assert '"started_at" >=' in str(narrowed.query)

    # Of the three that started at the bound, the one whose fact id sorts
    # last, every time, and the unit-by-unit read takes the same ones.
    tied = scope.filter(started_at=base - timedelta(hours=2))
    expected = {
        *scope.filter(started_at__gt=base - timedelta(hours=2)).values_list(
            "fact_id", flat=True
        ),
        tied.order_by("-fact_id").values_list("fact_id", flat=True)[0],
    }
    assert len(expected) == 3
    for _ in range(3):
        again, _ = split_service._newest(scope, 3)
        assert set(again.values_list("fact_id", flat=True)) == expected
        by_unit, truncated = split_service._fact_topics(
            observe_project,
            lens="want",
            window=None,
            unit_ids=None,
            topic_ids=None,
            limit=3,
        )
        assert truncated
        assert set(by_unit) == expected


# ── An answer read past a part it could not read ────────────────────────────
WINDOW = (datetime(2026, 12, 1, tzinfo=UTC), datetime(2026, 12, 8, tzinfo=UTC))


@pytest.fixture
def kept_for(monkeypatch):
    """How long each shared copy is kept, in the order they are kept."""
    ttls = []
    real = analytics._cache_call

    def spy(method, *args):
        if method == "set" and str(args[0]).startswith(analytics.SHARED_CACHE_PREFIX):
            ttls.append(args[-1])
        return real(method, *args)

    monkeypatch.setattr(analytics, "_cache_call", spy)
    return ttls


def _shared(project, payload, compute):
    return analytics.shared_read(
        "test", project, "want", payload, compute, stamp="stamp"
    )


def test_a_degraded_answer_is_kept_only_briefly(observe_project, kept_for):
    def degraded():
        analytics.mark_degraded("part")
        return {"n": 1}

    assert _shared(observe_project, {"a": 1}, degraded) == {"n": 1}
    assert _shared(observe_project, {"a": 2}, lambda: {"n": 2}) == {"n": 2}
    assert kept_for == [analytics.DEGRADED_CACHE_S, analytics.OVERVIEW_CACHE_S]
    assert analytics.DEGRADED_CACHE_S < analytics.OVERVIEW_CACHE_S


def test_a_read_holding_a_degraded_read_is_degraded_too(observe_project, kept_for):
    def inner():
        analytics.mark_degraded("part")
        return 1

    def outer():
        return _shared(observe_project, {"inner": 1}, inner) + 1

    assert _shared(observe_project, {"outer": 1}, outer) == 2
    assert kept_for == [analytics.DEGRADED_CACHE_S, analytics.DEGRADED_CACHE_S]

    # Outside a shared read a mark changes nothing.
    analytics.mark_degraded("part")
    _shared(observe_project, {"clean": 1}, lambda: 3)
    assert kept_for[-1] == analytics.OVERVIEW_CACHE_S


def test_a_read_that_finds_a_degraded_copy_is_degraded_too(observe_project, kept_for):
    computed = []

    def inner():
        computed.append(1)
        analytics.mark_degraded("part", "part")
        return 1

    # Kept by a read of its own first, then found by the read that holds it.
    assert _shared(observe_project, {"inner": 1}, inner) == 1
    assert (
        _shared(
            observe_project,
            {"outer": 1},
            lambda: _shared(observe_project, {"inner": 1}, inner) + 1,
        )
        == 2
    )
    assert computed == [1]
    assert kept_for == [analytics.DEGRADED_CACHE_S, analytics.DEGRADED_CACHE_S]


def test_a_degraded_split_is_read_again_once_its_copy_lapses(
    auth_client, observe_project, monkeypatch
):
    calls = []

    def fake_split(project, **kwargs):
        calls.append(kwargs)
        split_service._degraded("blocked_keys_unreadable")
        return dict(CANNED)

    monkeypatch.setattr(split_service, "split", fake_split)
    monkeypatch.setattr(analytics, "DEGRADED_CACHE_S", 0)
    post_split(auth_client, observe_project)
    post_split(auth_client, observe_project)
    assert len(calls) == 2


def test_unreadable_keys_keep_a_blocked_split_briefly(
    observe_project, monkeypatch, kept_for
):
    def unreadable(*args, **kwargs):
        raise RuntimeError("down")

    monkeypatch.setattr(split_service, "attribute_keys", unreadable)
    found = [{"key": "plan_tier", "label": "plan_tier"}]

    def padded():
        return split_service._padded(
            found, observe_project, "want", WINDOW, None, None, set()
        )

    assert _shared(observe_project, {"padded": 1}, padded) == found
    assert kept_for == [analytics.DEGRADED_CACHE_S]


def test_a_split_on_an_id_nothing_reads_is_a_settled_answer(
    auth_client, observe_project, monkeypatch, kept_for
):
    """An id measures.py refuses is refused however often it is asked: the
    units are counted with no reading, in one read, and the answer is kept as
    any whole one, not as one short of a part that may come back."""
    refunds = _topics.topic(observe_project, "Refunds")
    for index in range(4):
        fact = reading(
            observe_project,
            f"s{index}",
            attrs={"plan_tier": "free" if index % 2 else "team"},
        )
        _sort_into(observe_project, fact, refunds)

    def one_by_one(*args, **kwargs):
        raise AssertionError("the units were read one by one")

    monkeypatch.setattr(split_service, "_load_live", one_by_one)
    result = post_split(auth_client, observe_project, measure="custom:measure")
    [row] = result["rows"]
    assert (row["sessions"], row["value"]) == (4, None)
    assert [cell["value"] for cell in row["cells"]] == [None, None]
    assert kept_for == [analytics.OVERVIEW_CACHE_S]


def test_a_rate_of_an_id_nothing_reads_is_a_settled_answer(
    auth_client, observe_project, kept_for
):
    _topics.live(observe_project)
    reading(observe_project, "s1")
    rate = rate_of(get_rate(auth_client, observe_project, measure="custom:measure"))
    assert (rate["value"], rate["n"]) == (None, 1)
    assert kept_for == [analytics.OVERVIEW_CACHE_S]


def test_a_rate_its_measure_cannot_read_is_kept_briefly(
    auth_client, observe_project, monkeypatch, kept_for
):
    _topics.live(observe_project)
    reading(observe_project, "s1")

    def unreadable(*args, **kwargs):
        raise ValueError("unknown measure")

    monkeypatch.setattr(topic_measures, "value", unreadable)
    rate = rate_of(get_rate(auth_client, observe_project, measure="resolution_rate"))
    assert rate["value"] is None
    assert kept_for == [analytics.DEGRADED_CACHE_S]


def test_suggestions_without_their_attributes_are_kept_briefly(
    auth_client, observe_project, monkeypatch
):
    """The picker's own copy: attribute keys that could not be read are asked
    for again soon, not shown as none for ten minutes."""
    calls = []
    readable = {"now": False}
    entry = {"key": "plan_tier", "value_type": "string", "distinct": 2, "units": 4}

    def keys(project, **kwargs):
        calls.append(kwargs)
        if not readable["now"]:
            raise RuntimeError("down")
        return [entry], True

    monkeypatch.setattr(split_service, "suggest", lambda *a, **k: [])
    monkeypatch.setattr(split_service, "attribute_keys_read", keys)
    monkeypatch.setattr(analytics, "DEGRADED_CACHE_S", 0)
    body = {"project_id": str(observe_project.id), "start": START, "end": END}

    def attributes():
        response = auth_client.post(SUGGEST, body, format="json")
        assert response.status_code == status.HTTP_200_OK, response.content
        return response.json()["result"]["attributes"]

    assert attributes() == []
    readable["now"] = True
    assert [item["key"] for item in attributes()] == ["plan_tier"]
    assert len(calls) == 2
    # Read whole, the copy serves.
    assert [item["key"] for item in attributes()] == ["plan_tier"]
    assert len(calls) == 2


# ── Sessions moved with no edit ─────────────────────────────────────────────
def test_sessions_a_job_moved_are_read_again(auth_client, observe_project, splits):
    """A merged suggestion's sessions move into its target after the merge,
    with no topic, edit or read touched: the job's note drops the copies made
    before the move."""
    _topics.live(observe_project)
    reading(observe_project, "s1")
    post_split(auth_client, observe_project)
    post_split(auth_client, observe_project)
    assert len(splits) == 1
    analytics.note_moved(observe_project)
    post_split(auth_client, observe_project)
    assert len(splits) == 2


# ── The lens ────────────────────────────────────────────────────────────────
@pytest.mark.parametrize(
    "lens", ["Want", "want lens", "../want", "-want", "w" * 65, ""]
)
@pytest.mark.parametrize(
    "route, body",
    [(SPLIT, {"property": PLAN_TIER}), (SUGGEST, {})],
    ids=["split", "suggest"],
)
def test_a_lens_that_is_not_a_lens_id_is_refused(
    auth_client, observe_project, splits, route, body, lens
):
    response = auth_client.post(
        route,
        {"project_id": str(observe_project.id), **body, "lens": lens},
        format="json",
    )
    assert response.status_code == status.HTTP_400_BAD_REQUEST, response.content
    assert "lens" in response.content.decode()
    assert splits == []


def test_a_lens_id_splits(auth_client, observe_project, splits):
    post_split(auth_client, observe_project, lens="usage_2-b")
    assert splits[0]["lens"] == "usage_2-b"
