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


def test_a_project_set_that_changed_is_read_on_request(live_project):
    now = datetime(2026, 12, 19, 10, 20, tzinfo=UTC)
    (window,) = org_overview.hour_windows(now)
    org_overview.overview([live_project], window=window, compare="prev7")
    type(live_project)._base_manager.filter(pk=live_project.pk).update(deleted=True)
    assert org_overview.warm(live_project.organization_id, now) == 0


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

    # A warm builds again, whatever is kept.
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
