"""GET /tracer/topics/map/ (E33).

The map needs the topics entitlement, answers 404 while Topics or the map is
off (or for a project the caller can't read), 409 while Topics is not live,
and 400 for bad filters or a grouping the map does not draw. Viewers may
read it.
"""

from __future__ import annotations

import json
import sys
from datetime import timedelta

import pytest
from django.core.cache import cache
from rest_framework import status

from tracer.models.topics import TopicConfig, TopicConfigStatus
from tracer.tests._topics import elsewhere, live, switch_on, topic, viewer
from tracer.tests.test_instant_eval_insights_licensing import (
    _keep_service_state as _keep_service_state,
)
from tracer.tests.test_topics_map_1_read import NOW, group, layout

pytestmark = pytest.mark.django_db

MAP = "/tracer/topics/map/"
META_KEYS = {
    "lens",
    "lens_label",
    "unit",
    "unit_label",
    "sessions_per_point",
    "min_dots",
    "total",
    "total_all",
    "days",
    "window",
    "releases",
    "highlights",
    "answer",
    "caption",
    "attr_keys",
    "story_key",
    "filter_note",
    "matched",
    "state",
    "sorting_pct",
    "layout_queued",
}
POINT_KEYS = {
    "id",
    "x",
    "y",
    "z",
    "cluster_id",
    "topic_id",
    "outcome",
    "feeling",
    "day",
    "placed",
    "attrs",
    "summary",
    "sessions",
    "lobe_id",
    "sub_topic_id",
    "edge",
    "matches",
    "links",
}
CLUSTER_KEYS = {
    "id",
    "kind",
    "topic_id",
    "name",
    "short_name",
    "centroid",
    "radius",
    "size",
    "prev_size",
    "share",
    "dots",
    "outcome_mix",
    "flags",
    "since",
    "emerging",
    "lobes",
    "neighbors",
    "region",
    "links",
    "merged_into",
    "color_index",
}


@pytest.fixture(autouse=True)
def map_on(_keep_service_state, settings, monkeypatch):
    switch_on(settings, monkeypatch)
    settings.TOPICS_MAP = True
    # The optional parts module is absent here; map_read skips its hooks.
    monkeypatch.setitem(sys.modules, "tracer.services.topics.map_lobes", None)
    cache.clear()
    return settings


def read(client, project, **query):
    params = {"project_id": str(project.id), "end": NOW.isoformat(), **query}
    return client.get(MAP, params)


def seeded(project):
    live(project, embed_model="hash-v1")
    refunds = topic(project, "Refund status")
    layout(project, "want")
    group(project, "want", refunds, 12, prefix="r", outcomes=("resolved", "unresolved"))
    group(project, "want", None, 3, prefix="o", centre=(5.0, 5.0))
    return refunds


def test_the_map_is_drawn_with_every_contract_key(auth_client, observe_project):
    refunds = seeded(observe_project)

    response = read(auth_client, observe_project)

    assert response.status_code == status.HTTP_200_OK, response.content
    body = response.json()
    assert body["status"] is True
    result = body["result"]
    assert {
        "layout_version",
        "refreshed_at",
        "bounds",
        "meta",
        "points",
        "clusters",
    } <= set(result)
    assert META_KEYS <= set(result["meta"])
    assert result["meta"]["state"] == "ok"
    assert result["meta"]["unit_label"] == {"one": "session", "many": "sessions"}
    assert len(result["points"]) == 15
    assert POINT_KEYS <= set(result["points"][0])
    assert CLUSTER_KEYS <= set(result["clusters"][0])
    cluster = next(c for c in result["clusters"] if c["id"] == str(refunds.id))
    assert cluster["size"] == 12
    assert cluster["outcome_mix"]["unresolved"] == 6
    # Half of 12 ended unresolved: too few to call the request bad.
    assert result["meta"]["answer"]["text"] == "Refund status · 12 sessions"
    assert result["meta"]["answer"]["bad"] is None
    assert set(result["bounds"]) == {"min", "max"}


def test_a_viewer_can_read_the_map(organization, workspace, observe_project):
    seeded(observe_project)
    response = read(viewer(organization, workspace), observe_project)
    assert response.status_code == status.HTTP_200_OK, response.content


def test_the_map_is_not_found_while_topics_is_off(auth_client, observe_project, map_on):
    seeded(observe_project)
    map_on.TOPICS_TAB = False
    assert read(auth_client, observe_project).status_code == status.HTTP_404_NOT_FOUND


def test_the_map_is_not_found_while_the_map_is_off(
    auth_client, observe_project, map_on
):
    seeded(observe_project)
    map_on.TOPICS_MAP = False
    assert read(auth_client, observe_project).status_code == status.HTTP_404_NOT_FOUND


def test_a_project_the_caller_cannot_read_is_not_found(auth_client, organization, user):
    hidden = elsewhere(organization, user)
    live(hidden)
    assert read(auth_client, hidden).status_code == status.HTTP_404_NOT_FOUND


@pytest.mark.parametrize(
    "config_status", [None, TopicConfigStatus.OFF, TopicConfigStatus.BACKFILLING]
)
def test_the_map_needs_live_topics(auth_client, observe_project, config_status):
    if config_status is not None:
        TopicConfig.objects.create(project=observe_project, status=config_status)
    response = read(auth_client, observe_project)
    assert response.status_code == status.HTTP_409_CONFLICT
    assert response.json()["code"] == "topics_off"


@pytest.mark.parametrize(
    "filters",
    ["not json", json.dumps({"column_id": "model"}), json.dumps([{"nope": 1}])],
)
def test_bad_filters_are_refused(auth_client, observe_project, filters):
    seeded(observe_project)
    response = read(auth_client, observe_project, filters=filters)
    assert response.status_code == status.HTTP_400_BAD_REQUEST


def test_a_grouping_the_map_does_not_draw_is_refused(auth_client, observe_project):
    seeded(observe_project)
    response = read(auth_client, observe_project, lens="tone")
    assert response.status_code == status.HTTP_400_BAD_REQUEST


def test_what_the_ai_did_is_always_a_map_grouping(auth_client, observe_project):
    seeded(observe_project)
    layout(observe_project, "did")
    response = read(auth_client, observe_project, lens="did")
    assert response.status_code == status.HTTP_200_OK, response.content
    # No did topics yet: the map waits for the grouping to finish sorting.
    assert response.json()["result"]["meta"]["state"] == "sorting"


def test_a_filter_is_drawn_and_counted_from_every_match(
    auth_client, observe_project, monkeypatch
):
    from tracer.services.topics import scope

    seeded(observe_project)
    asked = []
    kept = {f"r-{i:03d}" for i in range(4)}

    def matching_unit_ids(project_id, unit, filters, window, limit=None):
        asked.append((window, limit))
        return kept

    monkeypatch.setattr(scope, "matching_unit_ids", matching_unit_ids)
    filters = [
        {
            "column_id": "model",
            "filter_config": {
                "filter_type": "text",
                "filter_op": "equals",
                "filter_value": "gpt-5.1-mini",
            },
        }
    ]
    response = read(auth_client, observe_project, filters=json.dumps(filters))
    assert response.status_code == status.HTTP_200_OK, response.content
    # No limit: a sample of the matches would fade dots that match and count
    # only itself.
    assert asked == [((NOW - timedelta(days=14), NOW), None)]
    result = response.json()["result"]
    assert result["meta"]["matched"] == 4
    assert {p["id"] for p in result["points"] if p["matches"]} == kept
    # What the build keeps for itself stays off a filtered answer too.
    assert not [key for key in result if key.startswith("_")]


def test_filters_that_cannot_be_resolved_leave_a_note(
    auth_client, observe_project, monkeypatch
):
    import types

    from tracer.services.instant_eval_rows import PopulationUnavailable

    seeded(observe_project)
    scope = types.ModuleType("tracer.services.topics.scope")

    def matching_unit_ids(*args, **kwargs):
        raise PopulationUnavailable("down")

    scope.matching_unit_ids = matching_unit_ids
    import tracer.services.topics as topics_package

    monkeypatch.setitem(sys.modules, "tracer.services.topics.scope", scope)
    monkeypatch.setattr(topics_package, "scope", scope, raising=False)
    filters = [
        {
            "column_id": "model",
            "filter_config": {
                "filter_type": "text",
                "filter_op": "equals",
                "filter_value": "gpt-5.1-mini",
            },
        }
    ]
    response = read(auth_client, observe_project, filters=json.dumps(filters))
    assert response.status_code == status.HTTP_200_OK, response.content
    meta = response.json()["result"]["meta"]
    assert meta["filter_note"] == "Filter on Model isn't drawn on the map yet"
    assert meta["matched"] is None


def test_my_annotations_match_the_callers_own_dots(
    auth_client, observe_project, organization, workspace, user, monkeypatch
):
    """The filter is bound to whoever asks, as the Topics list beside the map
    binds it: left unbound it keeps no session, so no dot matched."""
    from tracer.services.topics import scope

    seeded(observe_project)
    asked = []

    def matching_unit_ids(project_id, unit, filters, window, limit=None):
        (item,) = filters
        asked.append(item["filter_config"].get("user_id"))
        return {"r-000", "r-001"} if asked[-1] == str(user.id) else {"r-002"}

    monkeypatch.setattr(scope, "matching_unit_ids", matching_unit_ids)
    filters = json.dumps(
        [
            {
                "column_id": "my_annotations",
                "filter_config": {
                    "col_type": "ANNOTATION",
                    "filter_type": "boolean",
                    "filter_op": "equals",
                    "filter_value": True,
                },
            }
        ]
    )
    matched = []
    for client in (auth_client, viewer(organization, workspace)):
        response = read(client, observe_project, filters=filters)
        assert response.status_code == status.HTTP_200_OK, response.content
        result = response.json()["result"]
        assert result["meta"]["filter_note"] is None
        matched.append({p["id"] for p in result["points"] if p["matches"]})

    assert asked[0] == str(user.id)
    assert asked[1] not in (None, "", str(user.id))
    assert matched == [{"r-000", "r-001"}, {"r-002"}]
