"""POST /tracer/topics/map/explain/ (E34).

The explain needs the topics entitlement, answers 404 while Topics or the map
is off (or for a project the caller can't read), 409 while Topics is not
live, 400 for a bad target or window, and 429 past the hourly bound. It is a
read in a POST body, so Viewers may call it, and a cached answer costs no
look-up.
"""

from __future__ import annotations

import pytest
from django.core.cache import cache
from rest_framework import status

from tracer.models.topics import (
    TopicConfig,
    TopicConfigStatus,
    TopicReviewItem,
    TopicReviewState,
)
from tracer.serializers.topics_map_explain import TopicMapExplainResponseSerializer
from tracer.services.topics import map_explain as service
from tracer.tests._topics import elsewhere, live, switch_on, topic, viewer
from tracer.tests.test_instant_eval_insights_licensing import (
    _keep_service_state as _keep_service_state,
)
from tracer.views.topics import map_explain as view_module
from tracer.views.topics.map_explain import TopicMapExplainView

pytestmark = [pytest.mark.django_db, pytest.mark.requires_ee]

URL = "/tracer/topics/map/explain/"
NO_ACTIONS = {
    "topic_route": None,
    "why_query": None,
    "can_rename": False,
    "can_split": False,
    "can_merge": False,
    "split": [],
    "merge_targets": [],
}
RESULT = {
    "kind": "cluster",
    "cluster_id": "c1",
    "lobe_id": None,
    "name": "Refund status",
    "chip": "New",
    "definition": "Customers ask where their refund is",
    "sessions": 400,
    "dots": 40,
    "share": 0.35,
    "change": {"label": "+33%", "dir": "up"},
    "keywords": [{"term": "pending", "here": 0.5, "rest": 0.0, "lift": 99.0}],
    "stands_out": [
        {
            "key": "prompt_version",
            "label": "Prompt version",
            "v": "v2.4",
            "v_label": "v2.4",
            "share": 0.5,
            "rest": 0.0,
            "lift": 25.0,
            "bad_here": 1.0,
            "bad_rest": 0.0,
            "kind": "fails",
        }
    ],
    "outcome_mix": {
        "resolved": 200,
        "partial": 0,
        "escalated": 0,
        "unresolved": 200,
        "unclear": 0,
    },
    "bad_share": 0.5,
    "bad_label": "Unresolved or Escalated",
    "when": {"first_day": 9, "label": "since Dec 5"},
    "typical": [
        {
            "unit_id": "u1",
            "summary": "Asked where the refund is",
            "outcome": "unresolved",
            "day": 9,
            "day_label": "Dec 5",
        }
    ],
    "edge_cases": [
        {
            "unit_id": "u2",
            "summary": "Asked about an invoice",
            "outcome": "resolved",
            "day": 10,
            "day_label": "Dec 6",
            "closer_to": {"cluster_id": "c2", "name": "Billing"},
            "reason": "Sits nearer Billing",
        }
    ],
    "neighbors": [
        {
            "cluster_id": "c2",
            "name": "Billing",
            "sessions": 300,
            "diff": [{"label": "Unresolved", "here": "50%", "there": "0%"}],
            "keywords": ["charged twice"],
        }
    ],
    "links": [
        {
            "lens": "did",
            "cluster_id": "d1",
            "name": "Looked up the order",
            "share": 0.75,
        }
    ],
    "lobe": {
        "lobe_id": "c1:fail",
        "name": "Prompt v2.4 part",
        "sessions": 200,
        "why": "Prompt v2.4 100% here",
    },
    "clusters": [
        {"cluster_id": "c1", "name": "Refund status", "sessions": 400, "share": 1.0}
    ],
    "actions": {
        **NO_ACTIONS,
        "topic_route": {"lens": "want", "topic_id": "c1"},
        "why_query": {"metric": "resolution_rate", "topic_id": "c1", "lens": "want"},
        "can_rename": True,
        "can_split": True,
        "split": [
            {"name": "Prompt v2.4 part", "unit_ids": ["u1"], "sessions": 200},
            {"name": "Rest of Refund status", "unit_ids": ["u2"], "sessions": 200},
        ],
        "merge_targets": [
            {
                "cluster_id": "c2",
                "topic_id": "c2",
                "name": "Billing",
                "sessions": 300,
                "suggested": True,
            }
        ],
    },
    "suggested_name": "Refund status",
    "text": "400 sessions · 50% failed",
}


@pytest.fixture(autouse=True)
def gates(_keep_service_state, settings, monkeypatch):
    switch_on(settings, monkeypatch)
    monkeypatch.setattr(view_module, "_map_on", lambda organization, user: True)
    cache.clear()
    yield settings
    cache.clear()


@pytest.fixture
def calls(monkeypatch):
    """explain() replaced: records each call and answers RESULT."""
    seen = []

    def fake(project, lens, target, *, window):
        seen.append(
            {"project": project, "lens": lens, "target": target, "window": window}
        )
        return RESULT

    monkeypatch.setattr(service, "explain", fake)
    return seen


def ask(client, project, **body):
    payload = {
        "project_id": str(project.id),
        "lens": "want",
        "target": {"cluster_id": "c1"},
        **body,
    }
    return client.post(URL, payload, format="json")


def test_explains_a_group(auth_client, observe_project, calls):
    live(observe_project)
    response = ask(auth_client, observe_project, layout_version="v9-2", window="last")
    assert response.status_code == status.HTTP_200_OK, response.content
    body = response.json()
    assert body["status"] is True
    assert body["result"] == RESULT
    assert calls[0]["lens"] == "want"
    assert calls[0]["target"] == {"cluster_id": "c1"}
    assert calls[0]["window"] == "last"
    assert calls[0]["project"].id == observe_project.id


def test_the_answer_matches_the_response_serializer(
    auth_client, observe_project, calls
):
    live(observe_project)
    response = ask(auth_client, observe_project)
    serializer = TopicMapExplainResponseSerializer(data=response.json())
    assert serializer.is_valid(), serializer.errors


def test_a_selection_is_sent_once_per_id(auth_client, observe_project, calls):
    live(observe_project)
    response = ask(auth_client, observe_project, target={"unit_ids": ["b", "a", "b"]})
    assert response.status_code == status.HTTP_200_OK, response.content
    assert calls[0]["target"] == {"unit_ids": ["b", "a"]}


def test_what_the_ai_did_is_a_map_grouping(auth_client, observe_project, calls):
    live(observe_project)
    assert (
        ask(auth_client, observe_project, lens="did").status_code == status.HTTP_200_OK
    )
    response = ask(auth_client, observe_project, lens="tone")
    assert response.status_code == status.HTTP_400_BAD_REQUEST


def test_not_found_while_topics_is_off(auth_client, observe_project, gates, calls):
    live(observe_project)
    gates.TOPICS_TAB = False
    assert ask(auth_client, observe_project).status_code == status.HTTP_404_NOT_FOUND
    assert calls == []


def test_not_found_while_the_map_is_off(
    auth_client, observe_project, monkeypatch, calls
):
    live(observe_project)
    monkeypatch.setattr(view_module, "_map_on", lambda organization, user: False)
    assert ask(auth_client, observe_project).status_code == status.HTTP_404_NOT_FOUND
    assert calls == []


def test_a_project_the_caller_cannot_read_is_not_found(
    auth_client, organization, user, calls
):
    hidden = elsewhere(organization, user)
    live(hidden)
    assert ask(auth_client, hidden).status_code == status.HTTP_404_NOT_FOUND
    assert calls == []


@pytest.mark.parametrize(
    "config_status", [None, TopicConfigStatus.OFF, TopicConfigStatus.BACKFILLING]
)
def test_needs_live_topics(auth_client, observe_project, config_status, calls):
    if config_status is not None:
        TopicConfig.objects.create(project=observe_project, status=config_status)
    response = ask(auth_client, observe_project)
    assert response.status_code == status.HTTP_409_CONFLICT
    assert response.json()["code"] == "topics_off"
    assert calls == []


def test_explains_while_paused_for_credits(auth_client, observe_project, calls):
    TopicConfig.objects.create(
        project=observe_project, enabled=True, status=TopicConfigStatus.PAUSED_CREDITS
    )
    response = ask(auth_client, observe_project)
    assert response.status_code == status.HTTP_200_OK, response.content
    assert len(calls) == 1


@pytest.mark.parametrize(
    "body",
    [
        {"target": {"cluster_id": "c1", "lobe_id": "c1:fail"}},
        {"target": {}},
        {"target": {"unit_ids": [f"u{i}" for i in range(5001)]}},
        {"target": {"unit_ids": []}},
        {"window": "month"},
    ],
)
def test_bad_targets_and_windows_are_refused(auth_client, observe_project, body, calls):
    live(observe_project)
    response = ask(auth_client, observe_project, **body)
    assert response.status_code == status.HTTP_400_BAD_REQUEST
    assert calls == []


def test_a_request_without_a_target_is_refused(auth_client, observe_project, calls):
    live(observe_project)
    response = auth_client.post(
        URL, {"project_id": str(observe_project.id)}, format="json"
    )
    assert response.status_code == status.HTTP_400_BAD_REQUEST


def _raising(error):
    def fake(project, lens, target, *, window):
        raise error

    return fake


def test_a_group_that_left_the_map(auth_client, observe_project, monkeypatch):
    live(observe_project)
    monkeypatch.setattr(service, "explain", _raising(service.TargetGone("c1")))
    response = ask(auth_client, observe_project)
    assert response.status_code == status.HTTP_404_NOT_FOUND
    assert response.json()["code"] == "map_target_gone"


def test_a_map_that_is_not_ready(auth_client, observe_project, monkeypatch):
    live(observe_project)
    monkeypatch.setattr(
        service, "explain", _raising(service.MapUnavailable("no_layout"))
    )
    response = ask(auth_client, observe_project)
    assert response.status_code == status.HTTP_409_CONFLICT
    assert response.json()["code"] == "map_not_ready"


def test_any_other_failure_is_a_503(auth_client, observe_project, monkeypatch):
    live(observe_project)
    monkeypatch.setattr(service, "explain", _raising(RuntimeError("boom")))
    response = ask(auth_client, observe_project)
    assert response.status_code == status.HTTP_503_SERVICE_UNAVAILABLE
    assert response.json()["code"] == "map_explain_unavailable"


def test_the_hourly_bound(auth_client, observe_project, monkeypatch, calls):
    live(observe_project)
    bounds = []

    def bound(kind, organization_id, limit):
        bounds.append((kind, limit))
        return False

    monkeypatch.setattr(view_module, "within_hourly_bound", bound)
    response = ask(auth_client, observe_project)
    assert response.status_code == status.HTTP_429_TOO_MANY_REQUESTS
    assert response.json()["code"] == "rate_limited"
    assert bounds == [("explain_map", 120)]
    assert calls == []


def test_a_cached_answer_costs_no_look_up(
    auth_client, observe_project, monkeypatch, calls
):
    live(observe_project)
    bounds = []

    def bound(kind, organization_id, limit):
        bounds.append(kind)
        return True

    monkeypatch.setattr(view_module, "within_hourly_bound", bound)
    first = ask(auth_client, observe_project, layout_version="v9-2")
    second = ask(auth_client, observe_project, layout_version="v9-2")
    assert first.status_code == second.status_code == status.HTTP_200_OK
    assert second.json()["result"] == RESULT
    assert len(calls) == 1
    assert bounds == ["explain_map"]
    # Another target is a fresh look-up.
    ask(
        auth_client, observe_project, layout_version="v9-2", target={"cluster_id": "c2"}
    )
    assert len(calls) == 2


def test_a_topic_edit_is_a_fresh_look_up(auth_client, observe_project, calls):
    live(observe_project)
    ask(auth_client, observe_project)
    ask(auth_client, observe_project)
    assert len(calls) == 1
    topic(observe_project, "Refund status")
    ask(auth_client, observe_project)
    assert len(calls) == 2


def test_a_decided_suggestion_is_a_fresh_look_up(auth_client, observe_project, calls):
    live(observe_project)
    item = TopicReviewItem.objects.create(
        project=observe_project, lens="want", proposed_name="Price match"
    )
    ask(auth_client, observe_project)
    ask(auth_client, observe_project)
    assert len(calls) == 1
    item.state = TopicReviewState.IGNORED
    item.save(update_fields=["state"])
    ask(auth_client, observe_project)
    assert len(calls) == 2


def test_a_viewer_may_explain(organization, workspace, observe_project, calls):
    live(observe_project)
    assert TopicMapExplainView.workspace_write_exempt is True
    response = ask(viewer(organization, workspace), observe_project)
    assert response.status_code == status.HTTP_200_OK, response.content


def test_a_viewer_may_explain_while_paused_for_credits(
    organization, workspace, observe_project, calls
):
    TopicConfig.objects.create(
        project=observe_project, enabled=True, status=TopicConfigStatus.PAUSED_CREDITS
    )
    response = ask(viewer(organization, workspace), observe_project)
    assert response.status_code == status.HTTP_200_OK, response.content
    assert len(calls) == 1
