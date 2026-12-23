"""What the topic sweep reads ahead so the first read of the hour is never
cold (``tracer.services.topics.warm``): every grouping's map build for the
hour, and All projects for the hour for each set of projects it was read
for lately."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from django.core.cache import cache

from tracer.models.topics import TopicConfig
from tracer.services.topics import map_read, org_overview, warm
from tracer.tests import test_topics_map_1_read as maps
from tracer.tests._topics import switch_on, topic
from tracer.tests.test_instant_eval_insights_licensing import (
    _keep_service_state as _keep_service_state,
)
from tracer.tests.test_topics_map_1_read import live_project as live_project
from tracer.tests.test_topics_map_1_read import no_map_lobes as no_map_lobes

pytestmark = pytest.mark.django_db


@pytest.fixture(autouse=True)
def empty_cache():
    cache.clear()
    yield
    cache.clear()


def counting(monkeypatch, module, name):
    calls = []
    real = getattr(module, name)

    def counted(*args, **kwargs):
        calls.append(1)
        return real(*args, **kwargs)

    monkeypatch.setattr(module, name, counted)
    return calls


# ── All projects ────────────────────────────────────────────────────────────
@pytest.mark.parametrize(
    "now, ends",
    [
        # The page's window ends on the next whole hour.
        ("2026-12-19T10:20:00", ["2026-12-19T11:00"]),
        # On the hour the window ends now; a second later, the next hour.
        ("2026-12-19T11:00:00", ["2026-12-19T11:00", "2026-12-19T12:00"]),
        # Close to the hour, the next hour's read too.
        ("2026-12-19T10:52:00", ["2026-12-19T11:00", "2026-12-19T12:00"]),
    ],
)
def test_the_hour_windows_are_the_pages(now, ends):
    at = datetime.fromisoformat(now).replace(tzinfo=UTC)
    windows = org_overview.hour_windows(at)
    assert [end.isoformat()[:16] for _, end in windows] == ends
    assert all(end - start == timedelta(days=7) for start, end in windows)


def test_all_projects_read_lately_is_read_ahead_for_the_hour(live_project, monkeypatch):
    now = datetime(2026, 12, 19, 10, 20, tzinfo=UTC)
    (window,) = org_overview.hour_windows(now)
    organization_id = live_project.organization_id
    # Never read: nothing to read ahead.
    assert org_overview.seen(organization_id) == []
    assert not warm.org_due(live_project)

    # A filtered read is not remembered.
    org_overview.note_read([live_project], "prev7", [{"column_id": "model"}])
    assert org_overview.seen(organization_id) == []
    org_overview.overview([live_project], window=window, compare="prev7")
    (entry,) = org_overview.seen(organization_id)
    assert entry["ids"] == [str(live_project.id)]
    assert warm.org_due(live_project)

    cache.delete(org_overview._cache_key([live_project], window, "prev7", []))
    assert org_overview.warm(organization_id, now) == 1
    computed = counting(monkeypatch, org_overview, "_compute")
    org_overview.overview([live_project], window=window, compare="prev7")
    assert computed == []


def test_all_projects_filter_fields_are_read_ahead_with_it(live_project, monkeypatch):
    now = datetime(2026, 12, 19, 10, 20, tzinfo=UTC)
    config = TopicConfig.objects.get(project=live_project)
    org_overview.note_read([live_project], "prev7", [])
    asked = []
    monkeypatch.setattr(
        org_overview, "warm", lambda organization_id, now: asked.append("page") or 1
    )
    monkeypatch.setattr(
        org_overview,
        "warm_filter_fields",
        lambda organization_id, now: asked.append("fields") or 1,
    )
    assert warm.warm_ahead(live_project, config, now) == 2
    assert asked == ["page", "fields"]
    # Within EVERY_S neither is read again.
    assert warm.warm_ahead(live_project, config, now) == 0


def test_a_project_set_that_changed_is_read_on_request(live_project):
    now = datetime(2026, 12, 19, 10, 20, tzinfo=UTC)
    (window,) = org_overview.hour_windows(now)
    org_overview.overview([live_project], window=window, compare="prev7")
    type(live_project)._base_manager.filter(pk=live_project.pk).update(deleted=True)
    assert org_overview.warm(live_project.organization_id, now) == 0


def model_is(value: str) -> list[dict]:
    return [
        {
            "column_id": "model",
            "filter_config": {
                "filter_type": "text",
                "filter_op": "equals",
                "filter_value": value,
            },
        }
    ]


def fake_compute(monkeypatch, fails=None):
    """``_compute`` answering at once, with the filters each read was for."""
    read = []

    def compute(projects, *, window, compare, filters):
        if fails is not None:
            raise fails
        read.append((window, list(filters)))
        return {**org_overview.empty(), "read_for": list(filters)}

    monkeypatch.setattr(org_overview, "_compute", compute)
    return read


def test_a_filter_applied_lately_is_read_ahead_for_the_hour(live_project, monkeypatch):
    now = datetime(2026, 12, 19, 10, 20, tzinfo=UTC)
    (window,) = org_overview.hour_windows(now)
    organization_id = live_project.organization_id
    read = fake_compute(monkeypatch)
    haiku = model_is("claude-haiku-5-5")

    org_overview.overview([live_project], window=window, compare="prev7", filters=haiku)
    assert read == [(window, haiku)]
    # Remembered apart from the project sets read without filters.
    assert org_overview.seen(organization_id) == []
    (entry,) = org_overview.seen_filtered(organization_id)
    assert entry["ids"] == [str(live_project.id)]
    assert entry["filters"] == haiku
    assert warm.org_due(live_project)

    # Read ahead under the key the page reads: its next apply is not cold.
    cache.delete(org_overview._cache_key([live_project], window, "prev7", haiku))
    assert org_overview.warm(organization_id, now) == 1
    assert read == [(window, haiku), (window, haiku)]
    found = org_overview.overview(
        [live_project], window=window, compare="prev7", filters=haiku
    )
    assert len(read) == 2
    assert found["read_for"] == haiku


def test_a_filter_read_over_another_window_is_not_read_ahead(live_project, monkeypatch):
    fake_compute(monkeypatch)
    end = datetime(2026, 12, 19, 10, 20, tzinfo=UTC)
    for window in [(end - timedelta(days=7), end), (end - timedelta(days=30), end)]:
        org_overview.overview(
            [live_project],
            window=window,
            compare="prev7",
            filters=model_is("claude-haiku-5-5"),
        )
    assert org_overview.seen_filtered(live_project.organization_id) == []


def test_only_the_newest_filters_are_read_ahead_within_the_budget(
    live_project, monkeypatch
):
    now = datetime(2026, 12, 19, 10, 20, tzinfo=UTC)
    (window,) = org_overview.hour_windows(now)
    organization_id = live_project.organization_id
    read = fake_compute(monkeypatch)
    models = ["m1", "m2", "m3", "m4"]
    for model in models:
        org_overview.note_read([live_project], "prev7", model_is(model), window)
    found = org_overview.seen_filtered(organization_id)
    assert [entry["filters"] for entry in found] == [
        model_is(model) for model in reversed(models[1:])
    ]

    # Past the budget nothing filtered is read; the unfiltered pages first.
    monkeypatch.setattr(org_overview, "FILTERED_BUDGET_S", 0)
    org_overview.note_read([live_project], "prev7", [], window)
    assert org_overview.warm(organization_id, now) == 1
    assert read == [(window, [])]


def test_filters_the_server_cannot_read_are_not_read_ahead_again(
    live_project, monkeypatch
):
    from tracer.services.topics import scope

    now = datetime(2026, 12, 19, 10, 20, tzinfo=UTC)
    (window,) = org_overview.hour_windows(now)
    organization_id = live_project.organization_id
    fake_compute(monkeypatch, fails=scope.ScopeUnavailable("unreadable"))
    org_overview.note_read([live_project], "prev7", model_is("m1"), window)
    assert org_overview.warm(organization_id, now) == 0
    assert org_overview.seen_filtered(organization_id) == []


# ── Maps ────────────────────────────────────────────────────────────────────
def test_every_grouping_with_a_layout_is_built_ahead(
    live_project, no_map_lobes, monkeypatch
):
    refunds = topic(live_project, "Refund status")
    maps.layout(live_project, "want")
    maps.group(live_project, "want", refunds, 6, prefix="r")
    config = TopicConfig.objects.get(project=live_project)
    assert map_read.warmed_lenses(live_project, config) == ["want"]

    assert map_read.warm_project(live_project, config, maps.NOW) == 1
    built = counting(monkeypatch, map_read, "_build")
    result = maps.model_for(live_project)
    assert result["meta"]["state"] == "ok"
    assert built == []

    # A warm keeps its own build while no session was read since it.
    assert map_read.warm_project(live_project, config, maps.NOW) == 1
    assert built == []


def test_a_warm_builds_the_map_again_only_for_new_reads_or_an_old_build(
    live_project, no_map_lobes, monkeypatch
):
    refunds = topic(live_project, "Refund status")
    maps.layout(live_project, "want")
    maps.group(live_project, "want", refunds, 6, prefix="r")
    config = TopicConfig.objects.get(project=live_project)
    built = counting(monkeypatch, map_read, "_build")

    # A copy a read built is built again by the warm: it has no warm stamp.
    assert maps.model_for(live_project)["meta"]["state"] == "ok"
    assert built == [1]
    assert map_read.warm_project(live_project, config, maps.NOW) == 1
    assert built == [1, 1]
    # The same newest read: the warm keeps its build, for WARM_TTL_S more.
    touched = []
    real_touch = cache.touch

    def touch(key, timeout):
        touched.append(timeout)
        return real_touch(key, timeout)

    monkeypatch.setattr(cache, "touch", touch)
    assert map_read.warm_project(live_project, config, maps.NOW) == 1
    assert built == [1, 1]
    assert touched == [map_read.WARM_TTL_S, map_read.WARM_TTL_S]

    # A session read since: built again.
    maps.fact(live_project, "u-new", maps.NOW - timedelta(hours=1))
    assert map_read.warm_project(live_project, config, maps.NOW) == 1
    assert built == [1, 1, 1]
    assert map_read.warm_project(live_project, config, maps.NOW) == 1
    assert built == [1, 1, 1]

    # A build WARM_REBUILD_S old is built again, whatever was read.
    monkeypatch.setattr(map_read, "WARM_REBUILD_S", 0)
    assert map_read.warm_project(live_project, config, maps.NOW) == 1
    assert built == [1, 1, 1, 1]

    # Each build the warm kept serves the next read without a build.
    assert maps.model_for(live_project)["meta"]["state"] == "ok"
    assert built == [1, 1, 1, 1]


def test_a_warm_builds_again_when_the_newest_read_cannot_be_read(
    live_project, no_map_lobes, monkeypatch
):
    refunds = topic(live_project, "Refund status")
    maps.layout(live_project, "want")
    maps.group(live_project, "want", refunds, 6, prefix="r")
    config = TopicConfig.objects.get(project=live_project)
    assert map_read.warm_project(live_project, config, maps.NOW) == 1
    built = counting(monkeypatch, map_read, "_build")
    from tracer.services.topics import analytics

    def unreadable(project):
        raise RuntimeError("database gone")

    monkeypatch.setattr(analytics, "_latest_read", unreadable)
    assert map_read.warm_project(live_project, config, maps.NOW) == 1
    assert built == [1]


def test_the_maps_are_read_ahead_once_per_turn(
    _keep_service_state, live_project, settings, monkeypatch
):
    from tracer.services.topics.explore import hurt_snapshot

    switch_on(settings, monkeypatch)
    settings.TOPICS_MAP = True
    config = TopicConfig.objects.get(project=live_project)
    warmed = []
    monkeypatch.setattr(
        map_read,
        "warm_project",
        lambda project, config, now: warmed.append(project.pk) or 2,
    )
    now = datetime(2026, 12, 19, 10, 20, tzinfo=UTC)
    # The landing was not read lately.
    assert not warm.maps_due(live_project, config)
    hurt_snapshot.mark_viewed(live_project.id)
    assert warm.due(live_project, config)

    assert warm.warm_ahead(live_project, config, now) == 2
    # Within EVERY_S nothing is read again.
    assert not warm.maps_due(live_project, config)
    assert warm.warm_ahead(live_project, config, now) == 0
    assert warmed == [live_project.pk]


# ── Topic pages ─────────────────────────────────────────────────────────────
def test_a_topic_page_read_lately_is_read_ahead_for_the_hour(live_project, monkeypatch):
    from tracer.services.topics import detail_warm, topic_detail

    refunds = topic(live_project, "Refund status")
    now = datetime(2026, 12, 19, 10, 52, tzinfo=UTC)
    this_hour, next_hour = org_overview.hour_windows(now)

    def read(window=this_hour, unit_ids=None):
        detail_warm.note_read(
            live_project,
            refunds,
            window=window,
            compare="prev7",
            measure_id="resolution_rate",
            unit_ids=unit_ids,
        )

    # A filtered read, or one over another window, is not remembered.
    read(unit_ids={"u1"})
    read(window=(this_hour[0] + timedelta(hours=1), this_hour[1]))
    assert detail_warm.seen(live_project) == []
    assert not warm.details_due(live_project)

    read()
    (entry,) = detail_warm.seen(live_project)
    assert entry["topic"] == str(refunds.id)
    assert warm.details_due(live_project)

    calls = []
    monkeypatch.setattr(
        topic_detail,
        "detail",
        lambda project, topic, **kwargs: calls.append((topic.id, kwargs)) or {},
    )
    # This hour's window and, within 10 minutes of the hour, the next one's.
    assert detail_warm.warm(live_project, now) == 2
    assert [kwargs["window"] for _, kwargs in calls] == [this_hour, next_hour]
    for topic_id, kwargs in calls:
        assert topic_id == refunds.id
        assert kwargs["compare"] == "prev7"
        assert kwargs["measure_id"] == "resolution_rate"
        assert kwargs["unit_ids"] is None


def test_topic_pages_are_read_ahead_once_per_turn(live_project, monkeypatch):
    from tracer.services.topics import detail_warm

    refunds = topic(live_project, "Refund status")
    now = datetime(2026, 12, 19, 10, 20, tzinfo=UTC)
    (window,) = org_overview.hour_windows(now)
    config = TopicConfig.objects.get(project=live_project)
    # No topic page read lately: nothing to read ahead.
    assert not warm.details_due(live_project)
    detail_warm.note_read(
        live_project,
        refunds,
        window=window,
        compare="prev7",
        measure_id="resolution_rate",
        unit_ids=None,
    )
    warmed = []
    monkeypatch.setattr(
        detail_warm, "warm", lambda project, now: warmed.append(project.pk) or 1
    )
    assert warm.due(live_project, config)
    assert warm.warm_ahead(live_project, config, now) == 1
    # Within EVERY_S nothing is read again.
    assert not warm.details_due(live_project)
    assert warm.warm_ahead(live_project, config, now) == 0
    assert warmed == [live_project.pk]


def test_the_biggest_topics_are_read_ahead_with_the_pages_read_lately(
    live_project, monkeypatch
):
    # The biggest topic's first read is the slowest, so it is read ahead
    # though nobody opened it; Other and a sub-topic are not.
    from django.utils import timezone

    from tracer.services.topics import detail_warm, topic_detail
    from tracer.tests.test_topics_topic_page_1_detail_service import add_facts

    monkeypatch.setattr(detail_warm, "BIG_PER_LENS", 2)
    now = timezone.now()
    (window, *_) = org_overview.hour_windows(now)
    track = topic(live_project, "Track an order")
    refunds = topic(live_project, "Refund status")
    small = topic(live_project, "Gift cards")
    other = topic(live_project, "Other")
    child = topic(live_project, "Where is it", parent=track)
    failed = topic(live_project, "Said done, tool failed", lens="short")
    add_facts(live_project, track, 30)
    add_facts(live_project, refunds, 20)
    add_facts(live_project, small, 5)
    add_facts(live_project, other, 50)
    add_facts(live_project, child, 40)
    add_facts(live_project, failed, 8)

    big = detail_warm.biggest(live_project, now)

    assert [(e["topic"], e["measure"]) for e in big] == [
        (str(track.id), "resolution_rate"),
        (str(refunds.id), "resolution_rate"),
        (str(failed.id), "ended_badly"),
    ]
    assert all(e["compare"] == "prev7" for e in big)

    # Read ahead beside the page read lately, each once.
    detail_warm.note_read(
        live_project,
        refunds,
        window=window,
        compare="prev7",
        measure_id="resolution_rate",
        unit_ids=None,
    )
    calls = []
    monkeypatch.setattr(
        topic_detail,
        "detail",
        lambda project, topic, **kwargs: calls.append(topic.id) or {},
    )
    windows = len(org_overview.hour_windows(now))
    assert detail_warm.warm(live_project, now) == 3 * windows
    assert sorted(map(str, set(calls))) == sorted(
        [str(track.id), str(refunds.id), str(failed.id)]
    )
