"""Roles and limits over every Topics and Why route of the buildout (F023,
CONTRACT §2.5, §2.7.1 E01-E58).

- A Workspace Viewer signed in for real gets exactly 403 on every route that
  writes or spends, and never 403 on a read or a read-only POST: the
  authentication class's workspace write check runs before any view code.
- Each hourly-bound route answers 429 ``rate_limited`` once the
  organization's hour is used up (the bound's cache key pre-seeded).
- The All projects page shows a Member in no workspace no project.

The routes are mounted by the WIRING step (``tracer/urls.py``); paths are
literal. What a route answers past the role check (404, 409, 400 …) is its
owner's business here: only 403 and 429 are asserted.
"""

from __future__ import annotations

import uuid

import pytest
from django.core.cache import cache
from rest_framework import status

from tracer.models.topics import TopicConfig, TopicConfigStatus
from tracer.tests._topics import (
    live,
    member,
    switch_on,
    topic,
    viewer,
    without_workspace,
)
from tracer.tests.test_instant_eval_insights_licensing import (
    _keep_service_state as _keep_service_state,
)
from tracer.tests.test_instant_eval_insights_roles import _signed_in

pytestmark = pytest.mark.django_db

REFUSED = "Write access denied to this workspace"

WRITE = "write"
READ_POST = "read_post"
READ = "read"


@pytest.fixture(autouse=True)
def everything_on(_keep_service_state, settings, monkeypatch):
    """Licensed and switched on: Topics, its Explore views, the map and the
    change explainer; the model gate open; nothing reaches a model."""
    switch_on(settings, monkeypatch, "insights", "turing_models")
    settings.TOPICS_EXPLORE = True
    settings.TOPICS_MAP = True
    settings.WHY_EXPLAINER = True
    monkeypatch.setattr("tfc.ee_gates.insights_turing_denied", lambda *a, **k: False)
    monkeypatch.setattr(
        "tracer.services.topics.map_gate.map_enabled", lambda *a, **k: True
    )
    monkeypatch.setattr(
        "tracer.services.topics.setup_preview.default_unit",
        lambda project: "sessions",
        raising=False,
    )
    cache.clear()
    yield
    cache.clear()


@pytest.fixture
def scene(observe_project):
    """A live project with one topic."""
    config = live(observe_project)
    TopicConfig.objects.filter(pk=config.pk).update(unit="sessions")
    refund = topic(observe_project, "Refund status")
    return {"project": observe_project, "topic": refund}


def _routes(scene) -> list[tuple[str, str, str, dict]]:
    """(id, method, path, body or query) for E01-E57 and E59. E58 is the
    existing session and trace lists, whose roles the list views own."""
    pid = str(scene["project"].id)
    tid = str(scene["topic"].id)
    any_id = str(uuid.uuid4())
    window = {"start": "2026-12-01T00:00:00Z", "end": "2026-12-08T00:00:00Z"}
    prop = {"key": "model", "type": "system", "value_type": "string", "label": "Model"}
    return [
        ("E01", "get", "/tracer/topics/config/", {"project_id": pid}),
        (
            "E02",
            "put",
            "/tracer/topics/config/",
            {"project_id": pid, "coverage_rate": 0.5},
        ),
        ("E03", "post", "/tracer/topics/setup/preview/", {"project_id": pid}),
        ("E04", "get", f"/tracer/topics/setup/preview/{any_id}/", {}),
        (
            "E05",
            "post",
            "/tracer/topics/setup/enable/",
            {"project_id": pid, "preview_id": None, "confirm": True},
        ),
        ("E06", "post", "/tracer/topics/setup/disable/", {"project_id": pid}),
        ("E07", "get", "/tracer/topics/overview/", {"project_id": pid, "lens": "want"}),
        ("E08", "get", "/tracer/topics/measures/", {"project_id": pid, "lens": "want"}),
        ("E09", "get", "/tracer/topics/changes/", {"project_id": pid, "lens": "want"}),
        ("E10", "get", f"/tracer/topics/{tid}/", {"project_id": pid}),
        ("E11", "get", f"/tracer/topics/{tid}/sessions/", {"project_id": pid}),
        (
            "E12",
            "get",
            "/tracer/topics/transcript/",
            {"project_id": pid, "unit_id": any_id, "lens": "want"},
        ),
        (
            "E13",
            "post",
            f"/tracer/topics/{tid}/root-cause/",
            {"project_id": pid, "refresh": False},
        ),
        (
            "E14",
            "post",
            "/tracer/topics/split/",
            {
                "project_id": pid,
                "lens": "want",
                "measure": "resolution_rate",
                **window,
                "filters": [],
                "source": "live",
                "run_id": None,
                "topic_ids": None,
                "property": prop,
            },
        ),
        (
            "E15",
            "post",
            "/tracer/topics/split/suggest/",
            {
                "project_id": pid,
                "lens": "want",
                "measure": "resolution_rate",
                **window,
                "filters": [],
                "source": "live",
                "run_id": None,
                "topic_id": None,
            },
        ),
        ("E16", "get", f"/tracer/topics/{tid}/errors/", {"project_id": pid}),
        (
            "E17",
            "post",
            "/tracer/topics/cross/",
            {
                "project_id": pid,
                "rows_lens": "want",
                "cols_lens": "short",
                **window,
                "filters": [],
            },
        ),
        (
            "E18",
            "post",
            "/tracer/topics/cross/cell/",
            {
                "project_id": pid,
                "row_topic_id": tid,
                "col_topic_id": any_id,
                **window,
                "filters": [],
            },
        ),
        (
            "E19",
            "get",
            "/tracer/topics/explore/trends/",
            {"project_id": pid, "lens": "want"},
        ),
        (
            "E20",
            "post",
            "/tracer/topics/grid/",
            {
                "project_id": pid,
                "lens": "want",
                "topic_id": tid,
                "measure": "resolution_rate",
                **window,
                "filters": [],
                "x": {"key": "model", "type": "system"},
                "y": {"key": "provider", "type": "system"},
            },
        ),
        ("E21", "get", "/tracer/topics/org-overview/", {}),
        ("E22", "get", "/tracer/topics/org-filter-fields/", {}),
        ("E23", "get", "/tracer/topics/review/", {"project_id": pid}),
        ("E24", "post", f"/tracer/topics/review/{any_id}/", {"action": "ignore"}),
        ("E25", "get", "/tracer/topics/edits/", {"project_id": pid, "lens": "want"}),
        (
            "E26",
            "post",
            "/tracer/topics/edits/",
            {
                "project_id": pid,
                "lens": "want",
                "op": "rename",
                "topic_ids": [tid],
                "name": "Refunds",
            },
        ),
        (
            "E27",
            "post",
            "/tracer/topics/split-suggest/",
            {"project_id": pid, "topic_id": tid},
        ),
        (
            "E28",
            "post",
            "/tracer/topics/add-preview/",
            {
                "project_id": pid,
                "lens": "want",
                "name": "Price match",
                "description": "",
                "examples": ["can you match a price"],
            },
        ),
        (
            "E29",
            "post",
            "/tracer/topics/track/",
            {
                "project_id": pid,
                "lens": "want",
                "name": "Refund status",
                "description": "",
                "force": False,
                "from": {
                    "kind": "ask",
                    "task_id": any_id,
                    "config_id": any_id,
                    "answer": "Yes",
                },
            },
        ),
        (
            "E30",
            "post",
            "/tracer/topics/lenses/",
            {
                "project_id": pid,
                "name": "Plan",
                "question": "Which plan?",
                "mode": "auto",
                "labels": [],
            },
        ),
        (
            "E31",
            "post",
            "/tracer/topics/lenses/preview/",
            {
                "project_id": pid,
                "question": "Which plan?",
                "mode": "auto",
                "labels": [],
            },
        ),
        (
            "E32",
            "post",
            "/tracer/topics/lenses/preview-groups/",
            {
                "project_id": pid,
                "name": "Plan",
                "question": "Which plan?",
                "mode": "auto",
                "labels": [],
                "sample_size": 500,
            },
        ),
        ("E33", "get", "/tracer/topics/map/", {"project_id": pid, "lens": "want"}),
        (
            "E34",
            "post",
            "/tracer/topics/map/explain/",
            {
                "project_id": pid,
                "lens": "want",
                "layout_version": "v1",
                "target": {"unit_ids": [any_id]},
                "window": "this",
            },
        ),
        (
            "E35",
            "get",
            "/tracer/topics/map/mini/",
            {"project_id": pid, "review_id": any_id},
        ),
        (
            "E36",
            "post",
            "/tracer/topics/assignments/lookup/",
            {"project_id": pid, "unit_ids": [any_id], "lenses": None},
        ),
        ("E37", "get", "/tracer/topics/rate/", {"project_id": pid, "lens": "want"}),
        ("E38", "get", "/tracer/topics/pricing/", {"project_id": pid}),
        ("E39", "get", "/tracer/topics/alerts/", {"project_id": pid}),
        (
            "E40",
            "post",
            "/tracer/topics/alerts/",
            {
                "project_id": pid,
                "topic_id": tid,
                "lens": "want",
                "kind": "measure_below",
                "measure": "resolution_rate",
                "threshold": 0.85,
                "slack_webhook_url": None,
                "emails": [],
                "name": None,
            },
        ),
        ("E41", "patch", f"/tracer/topics/alerts/{any_id}/", {"threshold": 0.8}),
        ("E42", "delete", f"/tracer/topics/alerts/{any_id}/", {}),
        (
            "E43",
            "post",
            "/tracer/topics/dashboard-widget/",
            {"project_id": None, "view": "org_overview", "params": {}},
        ),
        (
            "E44",
            "post",
            "/tracer/observe/filter-count/",
            {"project_id": pid, "unit": "sessions", "filters": [], **window},
        ),
        (
            "E45",
            "post",
            "/tracer/observe/filter-value-counts/",
            {
                "project_id": pid,
                "unit": "sessions",
                "property": {
                    "column_id": "model",
                    "attribute_key": None,
                    "type": "system",
                },
                "values": ["gpt-4o"],
                **window,
            },
        ),
        (
            "E46",
            "post",
            "/tracer/why/lookup/",
            {
                "project_id": pid,
                "queries": [
                    {
                        "key": "t1",
                        "metric": {"type": "topic_measure", "id": "resolution_rate"},
                        "topic_id": tid,
                        "lens": "want",
                        **window,
                    }
                ],
            },
        ),
        ("E47", "get", "/tracer/why/changes-summary/", {"project_id": pid, **window}),
        (
            "E48",
            "post",
            "/tracer/why/replay/",
            {"explanation_id": any_id, "sample": 200},
        ),
        (
            "E49",
            "post",
            "/tracer/why/actions/revert-eval/",
            {"explanation_id": any_id, "confirm": True},
        ),
        (
            "E50",
            "post",
            "/tracer/why/actions/guard/",
            {"explanation_id": any_id, "max_sessions": 200},
        ),
        (
            "E51",
            "post",
            "/tracer/why/explanations/",
            {
                "project_id": pid,
                "metric": {"type": "topic_measure", "id": "resolution_rate"},
                "scope": {"topic_id": tid, "lens": "want"},
                "compare": "prev7",
            },
        ),
        ("E52", "get", f"/tracer/why/explanations/{any_id}/", {}),
        (
            "E53",
            "post",
            "/tracer/why/decompose/",
            {
                "project_id": pid,
                "metric": {"type": "system_metric", "id": "latency"},
                **window,
            },
        ),
        ("E54", "get", "/tracer/why/events/", {"project_id": pid, **window}),
        ("E55-GET", "get", "/tracer/why/markers/", {"project_id": pid}),
        (
            "E55-POST",
            "post",
            "/tracer/why/markers/",
            {
                "project_id": pid,
                "name": "v2.4",
                "at": "2026-12-05T10:00:00Z",
                "kind": "release",
            },
        ),
        ("E56", "delete", f"/tracer/why/markers/{any_id}/", {}),
        ("E57", "post", "/tracer/why/behaviour/", {"project_id": pid, **window}),
        (
            "E59-GET",
            "get",
            "/tracer/topics/verdicts/",
            {"project_id": pid, "unit_id": any_id, "lens": "want"},
        ),
        (
            "E59-POST",
            "post",
            "/tracer/topics/verdicts/",
            {
                "project_id": pid,
                "unit_id": any_id,
                "lens": "want",
                "read_at": "2026-12-05T10:00:00Z",
                "verdict": "right",
            },
        ),
    ]


KINDS = {
    **dict.fromkeys(
        [
            "E02",
            "E03",
            "E05",
            "E06",
            "E13",
            "E24",
            "E26",
            "E27",
            "E28",
            "E29",
            "E30",
            "E31",
            "E32",
            "E40",
            "E41",
            "E42",
            "E43",
            "E48",
            "E49",
            "E50",
            "E51",
            "E55-POST",
            "E56",
            "E59-POST",
        ],
        WRITE,
    ),
    **dict.fromkeys(
        [
            "E14",
            "E15",
            "E17",
            "E18",
            "E20",
            "E34",
            "E36",
            "E44",
            "E45",
            "E46",
            "E53",
            "E57",
        ],
        READ_POST,
    ),
}


def _kind(route_id: str, method: str) -> str:
    return KINDS.get(route_id, READ if method == "get" else WRITE)


def _call(client, method, path, payload):
    if method == "get":
        return client.get(path, payload)
    return getattr(client, method)(path, payload, format="json")


def _lenient(client):
    """A route that fails past the role check (a store it can't reach here)
    answers 500 instead of raising: only 403 and 429 are asserted."""
    client.raise_request_exception = False
    return client


ROUTE_IDS = [
    *(f"E{n:02d}" for n in range(1, 55)),
    "E55-GET",
    "E55-POST",
    "E56",
    "E57",
    "E59-GET",
    "E59-POST",
]


def test_every_route_is_classified(scene):
    ids = [route_id for route_id, *_ in _routes(scene)]
    assert len(ids) == len(set(ids))
    assert ids == ROUTE_IDS
    for route_id, method, _, _ in _routes(scene):
        assert _kind(route_id, method) in (WRITE, READ_POST, READ)


@pytest.mark.parametrize("route_id", ROUTE_IDS)
def test_a_viewer_is_refused_writes_and_never_reads(
    organization, workspace, scene, route_id
):
    routes = {r[0]: r for r in _routes(scene)}
    _, method, path, payload = routes[route_id]
    client = _lenient(viewer(organization, workspace))

    response = _call(client, method, path, payload)

    refused = response.status_code == status.HTTP_403_FORBIDDEN
    if _kind(route_id, method) == WRITE:
        assert refused, (route_id, response.status_code, response.content[:200])
    else:
        assert not refused, (route_id, response.content[:200])


def test_a_viewers_write_refusal_is_the_workspace_one(organization, workspace, scene):
    client = viewer(organization, workspace)
    response = client.post(
        "/tracer/topics/dashboard-widget/",
        {"project_id": None, "view": "org_overview", "params": {}},
        format="json",
    )
    assert response.status_code == status.HTTP_403_FORBIDDEN
    assert REFUSED in str(response.data)


# ─── Hourly bounds ───────────────────────────────────────────────────────────
BOUNDS = [
    # (route id, bound kind, limit)
    ("E03", "setup_preview", 10),
    ("E32", "setup_preview", 10),
    ("E31", "lens_preview", 30),
    ("E27", "split_suggest", 30),
    ("E13", "root_cause", 30),
    ("E29", "track", 60),
    ("E34", "explain_map", 120),
]


def _member_client(organization, workspace):
    from tfc.constants.levels import Level
    from tfc.constants.roles import OrganizationRoles

    return _signed_in(
        organization,
        workspace,
        org_role=OrganizationRoles.MEMBER,
        org_level=Level.MEMBER,
        ws_role=OrganizationRoles.WORKSPACE_MEMBER,
        ws_level=Level.WORKSPACE_MEMBER,
    )


@pytest.mark.parametrize("route_id, kind, limit", BOUNDS, ids=[b[0] for b in BOUNDS])
def test_each_hourly_bound_answers_429(
    organization, workspace, scene, monkeypatch, route_id, kind, limit
):
    routes = {r[0]: r for r in _routes(scene)}
    _, method, path, payload = routes[route_id]
    if route_id == "E13":
        # The cause is only read with enough failing units to read it from.
        monkeypatch.setattr(
            "tracer.views.topics.sessions.failing_summaries",
            lambda project, topic, now: [
                {"unit_id": str(uuid.uuid4()), "summary": "Refund shown as done"}
                for _ in range(5)
            ],
            raising=False,
        )
    cache.set(f"topics-hourly-{kind}:{organization.id}", limit, timeout=3600)
    client = _lenient(_member_client(organization, workspace))

    response = _call(client, method, path, payload)

    assert response.status_code == status.HTTP_429_TOO_MANY_REQUESTS, (
        route_id,
        response.status_code,
        response.content[:300],
    )
    assert response.json()["code"] == "rate_limited"


def test_the_add_preview_bound_answers_429(organization, workspace, scene, monkeypatch):
    from tracer.services.topics import add_preview
    from tracer.views.topics import edit_tools

    def unavailable(*args, **kwargs):
        raise add_preview.PreviewUnavailable()

    # The first call passes the bound; nothing past it is under test here.
    monkeypatch.setattr(add_preview, "preview", unavailable)
    monkeypatch.setattr(edit_tools, "ADD_PREVIEWS_PER_HOUR", 1)
    routes = {r[0]: r for r in _routes(scene)}
    _, method, path, payload = routes["E28"]
    client = _lenient(_member_client(organization, workspace))

    first = _call(client, method, path, payload)
    response = _call(client, method, path, payload)

    assert first.status_code != status.HTTP_429_TOO_MANY_REQUESTS, first.content

    assert response.status_code == status.HTTP_429_TOO_MANY_REQUESTS, (
        response.status_code,
        response.content[:300],
    )
    assert response.json()["code"] == "rate_limited"


# ─── All projects for a Member in no workspace ───────────────────────────────
def test_a_member_in_no_workspace_sees_no_project(monkeypatch, organization, scene):
    client = without_workspace(monkeypatch, organization, member(organization))
    response = client.get("/tracer/topics/org-overview/")
    assert response.status_code == status.HTTP_200_OK, response.content
    assert response.json()["result"]["projects"] == []


def test_a_viewer_reads_the_pricing_of_a_paused_project(organization, workspace, scene):
    TopicConfig.objects.filter(project=scene["project"]).update(
        status=TopicConfigStatus.PAUSED_CREDITS
    )
    response = viewer(organization, workspace).get(
        "/tracer/topics/pricing/", {"project_id": str(scene["project"].id)}
    )
    assert response.status_code == status.HTTP_200_OK, response.content
