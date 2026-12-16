# ruff: noqa: F811  (pytest fixtures imported from the sibling module)
"""Endpoint tests for the public daily metrics API.

``GET /tracer/public/v1/projects/<project_id>/metrics/daily/`` aggregates the
traces of one project per UTC day (trace and observation counts, cost, tokens,
trace latency percentiles and usage by model). Real ``OrgApiKey`` clients read
spans seeded straight into ClickHouse across a project, a sibling project of
the same organization, a project in another workspace and a project of another
organization.
"""

import json
import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from django.utils import timezone
from rest_framework import status
from rest_framework.test import APIClient

from accounts.models.organization import Organization
from accounts.models.user import User
from accounts.models.workspace import Workspace
from tracer.tests._ch_seed import (
    _get_ch_client,
    seed_ch_spans,
    seed_ch_traces,
    truncate_ch_spans,
)

# Fixtures and helpers shared with the rest of the public query API tests.
from tracer.tests.test_public_query_api import (  # noqa: F401
    _client_for,
    _new_key,
    _project,
    _span,
    _swagger,
    api_key,
    key_client,
)

BASE = "/tracer/public/v1/projects"
DAILY_PATH = "/tracer/public/v1/projects/{project_id}/metrics/daily/"


def _url(project):
    return f"{BASE}/{project.id}/metrics/daily/"


def _day(offset):
    """Midnight UTC ``offset`` days before today."""

    today = datetime.now(UTC).replace(hour=0, minute=0, second=0, microsecond=0)
    return today - timedelta(days=offset)


def _iso(value):
    return value.strftime("%Y-%m-%dT%H:%M:%SZ")


def _window(**params):
    """Four complete days: D-4 .. D-1 (D = today)."""

    return {"from": _iso(_day(4)), "to": _iso(_day(0)), **params}


def _get(client, project, **params):
    return client.get(_url(project), params)


def _ok(response):
    assert response.status_code == status.HTTP_200_OK, response.content
    return response.json()


def _rows(body):
    return {row["date"]: row for row in body["data"]}


def _date(offset):
    return _day(offset).strftime("%Y-%m-%d")


def _seed_end_user(project, end_user_id, external_id):
    """Register an end user in the CH ``end_users`` dimension.

    ``external_id`` is the SDK user id a customer sends (``user.id``), the
    value the Observe Users view lists and filters by.
    """

    client = _get_ch_client()
    try:
        client.insert(
            "end_users",
            [
                (
                    uuid.UUID(str(project.id)),
                    uuid.UUID(str(end_user_id)),
                    uuid.UUID(str(project.organization_id)),
                    external_id,
                    "custom",
                    datetime.now(UTC),
                    datetime.now(UTC),
                )
            ],
            column_names=[
                "project_id",
                "end_user_id",
                "organization_id",
                "user_id",
                "user_id_type",
                "first_seen",
                "version",
            ],
        )
    finally:
        client.close()


def _seed(spans, **kwargs):
    """Seed spans, plus the native ``traces`` row carrying each root's tags.

    Trace tags are read from the curated ``traces`` dimension (as in the
    Observe trace list), not from span rows.
    """

    seed_ch_spans(spans, **kwargs)
    traces = {}
    for span in spans:
        if not span.get("parent_span_id") and span.get("tags"):
            traces.setdefault(span["trace_id"], span)
    seed_ch_traces(
        [
            {
                "id": span["trace_id"],
                "project_id": span["project_id"],
                "project_version_id": None,
                "name": span["name"],
                "session_id": None,
                "external_id": None,
                "tags": json.dumps(span["tags"]),
                "metadata": "{}",
                "input": "",
                "output": "",
                "error": "",
                "error_analysis_status": "PENDING",
                "created_at": span["start_time"],
                "updated_at": span["start_time"],
                "is_deleted": 0,
            }
            for span in traces.values()
        ]
    )


def _truncate_traces():
    client = _get_ch_client()
    try:
        client.command("TRUNCATE TABLE IF EXISTS traces")
    finally:
        client.close()


def _truncate_end_users():
    client = _get_ch_client()
    try:
        client.command("TRUNCATE TABLE IF EXISTS end_users")
    finally:
        client.close()


def _all_pages(client, project, limit, **params):
    """Every row of the default window, read ``limit`` days at a time."""

    rows, page = [], 1
    while True:
        body = _ok(_get(client, project, **_window(limit=limit, page=page, **params)))
        rows.extend(body["data"])
        if not body["has_more"]:
            return rows
        page += 1


@pytest.fixture
def metrics_world(db, organization, user, workspace):
    """Three traces on D-3, one on D-1 and nothing on D-2 / D-4."""

    project = _project(organization, workspace, "Daily Metrics")
    sibling = _project(organization, workspace, "Daily Metrics Sibling")
    empty = _project(organization, workspace, "Daily Metrics Empty")

    other_org = Organization.objects.create(name="Other Daily Metrics Org")
    other_user = User.objects.create_user(
        email=f"dm-{uuid.uuid4().hex[:8]}@futureagi.com",
        password="testpassword123",
        name="Other User",
        organization=other_org,
    )
    other_workspace = Workspace.no_workspace_objects.create(
        name="Other Workspace",
        organization=other_org,
        is_default=True,
        is_active=True,
        created_by=other_user,
    )
    foreign = _project(other_org, other_workspace, "Foreign")
    hidden_workspace = Workspace.no_workspace_objects.create(
        name="Hidden Workspace",
        organization=organization,
        is_default=False,
        is_active=True,
        created_by=user,
    )
    hidden = _project(organization, hidden_workspace, "Hidden")

    trace_a, trace_b, trace_c, trace_d = (str(uuid.uuid4()) for _ in range(4))
    trace_e = str(uuid.uuid4())
    user_b = str(uuid.uuid4())
    d3 = _day(3) + timedelta(hours=10)
    d1 = _day(1) + timedelta(hours=10)
    sec = lambda base, n: base + timedelta(seconds=n)  # noqa: E731

    spans = [
        # trace A (D-3): named "chat", tagged prod, two models.
        _span(
            project, "a-root", trace_a, "chat", sec(d3, 0), latency=1000, tags=["prod"]
        ),
        _span(
            project,
            "a-1",
            trace_a,
            "llm-1",
            sec(d3, 1),
            parent="a-root",
            kind="llm",
            model="gpt-4o",
            prompt=100,
            completion=50,
            cost=0.02,
        ),
        _span(
            project,
            "a-2",
            trace_a,
            "llm-2",
            sec(d3, 2),
            parent="a-root",
            kind="llm",
            model="claude",
            prompt=10,
            completion=5,
            cost=0.01,
        ),
        # trace B (D-3): "batch", one end user.
        _span(project, "b-root", trace_b, "batch", sec(d3, 10), latency=3000),
        _span(
            project,
            "b-1",
            trace_b,
            "llm-3",
            sec(d3, 11),
            parent="b-root",
            kind="llm",
            model="gpt-4o",
            prompt=20,
            completion=10,
            cost=0.005,
        ),
        # trace C (D-3): a lone root.
        _span(project, "c-root", trace_c, "batch", sec(d3, 20), latency=2000),
        # trace D (D-1).
        _span(
            project, "d-root", trace_d, "chat", sec(d1, 0), latency=500, tags=["prod"]
        ),
        # other projects: must never leak into the main project's numbers.
        _span(
            sibling,
            "s-1",
            trace_e,
            "chat",
            sec(d3, 5),
            kind="llm",
            model="gpt-4o",
            prompt=1000,
            completion=1000,
            cost=9.0,
        ),
        _span(foreign, "f-1", str(uuid.uuid4()), "chat", sec(d3, 6), cost=7.0),
        _span(hidden, "h-1", str(uuid.uuid4()), "chat", sec(d3, 7), cost=8.0),
    ]
    for span in spans:
        if span["trace_id"] == trace_b:
            span["end_user_id"] = user_b
    _seed(spans)
    _seed_end_user(project, user_b, "user-b")
    yield SimpleNamespace(
        project=project,
        sibling=sibling,
        empty=empty,
        foreign=foreign,
        hidden=hidden,
        user_b=user_b,
    )
    truncate_ch_spans()
    _truncate_traces()
    _truncate_end_users()


@pytest.mark.django_db
class TestAggregation:
    def test_day_with_data_is_aggregated(self, key_client, metrics_world):
        body = _ok(_get(key_client, metrics_world.project, **_window()))
        row = _rows(body)[_date(3)]

        assert row["trace_count"] == 3
        assert row["observation_count"] == 6
        assert row["total_cost"] == pytest.approx(0.035)
        assert row["input_tokens"] == 130
        assert row["output_tokens"] == 65
        # Latency percentiles are over the three traces' root spans.
        assert row["latency_p50"] == pytest.approx(2000)
        assert row["latency_p95"] == pytest.approx(3000)

    def test_usage_by_model(self, key_client, metrics_world):
        body = _ok(_get(key_client, metrics_world.project, **_window()))
        usage = _rows(body)[_date(3)]["usage"]

        assert usage == [
            {
                "model": "gpt-4o",
                "count": 2,
                "cost": pytest.approx(0.025),
                "input_tokens": 120,
                "output_tokens": 60,
            },
            {
                "model": "claude",
                "count": 1,
                "cost": pytest.approx(0.01),
                "input_tokens": 10,
                "output_tokens": 5,
            },
        ]

    def test_days_are_newest_first_and_empty_days_are_zero_rows(
        self, key_client, metrics_world
    ):
        body = _ok(_get(key_client, metrics_world.project, **_window()))

        assert [row["date"] for row in body["data"]] == [
            _date(1),
            _date(2),
            _date(3),
            _date(4),
        ]
        for empty_day in (_date(2), _date(4)):
            row = _rows(body)[empty_day]
            assert row["trace_count"] == 0
            assert row["observation_count"] == 0
            assert row["total_cost"] == 0
            assert row["input_tokens"] == 0
            assert row["output_tokens"] == 0
            assert row["latency_p50"] is None
            assert row["latency_p95"] is None
            assert row["usage"] == []
        assert _rows(body)[_date(1)]["trace_count"] == 1

    def test_project_without_data_returns_zero_rows(self, key_client, metrics_world):
        body = _ok(_get(key_client, metrics_world.empty, **_window()))

        assert len(body["data"]) == 4
        assert {row["trace_count"] for row in body["data"]} == {0}

    def test_sibling_project_is_read_with_its_own_id_only(
        self, key_client, metrics_world
    ):
        body = _ok(_get(key_client, metrics_world.sibling, **_window()))
        row = _rows(body)[_date(3)]

        assert row["trace_count"] == 1
        assert row["total_cost"] == pytest.approx(9.0)
        main = _rows(_ok(_get(key_client, metrics_world.project, **_window())))
        assert main[_date(3)]["total_cost"] == pytest.approx(0.035)

    def test_pagination_over_days(self, key_client, metrics_world):
        first = _ok(_get(key_client, metrics_world.project, **_window(limit=2)))
        second = _ok(
            _get(key_client, metrics_world.project, **_window(limit=2, page=2))
        )

        assert [r["date"] for r in first["data"]] == [_date(1), _date(2)]
        assert first["has_more"] is True
        assert [r["date"] for r in second["data"]] == [_date(3), _date(4)]
        assert second["has_more"] is False
        assert second["data"][0]["trace_count"] == 3


@pytest.mark.django_db
class TestFilters:
    def test_trace_name(self, key_client, metrics_world):
        body = _ok(_get(key_client, metrics_world.project, **_window(name="chat")))
        rows = _rows(body)

        assert rows[_date(3)]["trace_count"] == 1
        assert rows[_date(3)]["observation_count"] == 3
        assert rows[_date(3)]["total_cost"] == pytest.approx(0.03)
        assert rows[_date(1)]["trace_count"] == 1

    def test_tags(self, key_client, metrics_world):
        body = _ok(_get(key_client, metrics_world.project, **_window(tags="prod")))

        assert _rows(body)[_date(3)]["trace_count"] == 1
        assert _rows(body)[_date(1)]["trace_count"] == 1

    def test_user_id(self, key_client, metrics_world):
        # The external (SDK) user id, as listed by the Observe Users view.
        body = _ok(_get(key_client, metrics_world.project, **_window(user_id="user-b")))

        assert _rows(body)[_date(3)]["trace_count"] == 1
        assert _rows(body)[_date(3)]["total_cost"] == pytest.approx(0.005)
        assert _rows(body)[_date(1)]["trace_count"] == 0

    def test_filter_that_matches_nothing_returns_zero_rows(
        self, key_client, metrics_world
    ):
        body = _ok(_get(key_client, metrics_world.project, **_window(name="nope")))

        assert {row["trace_count"] for row in body["data"]} == {0}

    def test_malformed_user_id_is_a_400(self, key_client, metrics_world):
        response = _get(key_client, metrics_world.project, **_window(user_id="x" * 513))

        assert response.status_code == status.HTTP_400_BAD_REQUEST


@pytest.mark.django_db
class TestWindow:
    def test_default_window_is_the_last_30_days(self, key_client, metrics_world):
        body = _ok(_get(key_client, metrics_world.project))

        assert 30 <= len(body["data"]) <= 31
        assert body["data"][0]["date"] == datetime.now(UTC).strftime("%Y-%m-%d")

    def test_ninety_days_is_allowed(self, key_client, metrics_world):
        end = _day(0)
        response = _get(
            key_client,
            metrics_world.project,
            **{"from": _iso(end - timedelta(days=90)), "to": _iso(end), "limit": 90},
        )

        assert len(_ok(response)["data"]) == 90

    def test_more_than_ninety_days_is_a_400(self, key_client, metrics_world):
        end = _day(0)
        response = _get(
            key_client,
            metrics_world.project,
            **{"from": _iso(end - timedelta(days=91)), "to": _iso(end)},
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert response.json()["status"] is False

    @pytest.mark.parametrize(
        "params",
        [
            {"from": "yesterday"},
            {"to": "tomorrow-ish"},
            {"from": "2026-11-02T00:00:00Z", "to": "2026-11-01T00:00:00Z"},
            {"from": "2026-11-02T00:00:00Z", "to": "2026-11-02T00:00:00Z"},
            {"limit": 0},
            {"limit": 91},
            {"page": 0},
            {"unknown": "1"},
        ],
    )
    def test_invalid_parameters_are_a_400(self, key_client, metrics_world, params):
        response = _get(key_client, metrics_world.project, **params)

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert response.json()["status"] is False

    def test_window_is_utc(self, key_client, metrics_world):
        offset = timezone.get_fixed_timezone(330)  # +05:30
        start = (_day(4)).astimezone(offset).isoformat()
        end = (_day(0)).astimezone(offset).isoformat()
        body = _ok(
            _get(key_client, metrics_world.project, **{"from": start, "to": end})
        )

        assert [row["date"] for row in body["data"]][-1] == _date(4)
        assert _rows(body)[_date(3)]["trace_count"] == 3


@pytest.mark.django_db
class TestAccess:
    def test_other_org_and_other_workspace_projects_are_not_found(
        self, key_client, metrics_world
    ):
        for project in (metrics_world.foreign, metrics_world.hidden):
            response = _get(key_client, project, **_window())
            assert response.status_code == status.HTTP_404_NOT_FOUND
            assert response.json()["code"] == "not_found"

    def test_unknown_project_is_not_found(self, key_client, metrics_world):
        response = _get(key_client, SimpleNamespace(id=uuid.uuid4()), **_window())

        assert response.status_code == status.HTTP_404_NOT_FOUND
        assert response.json()["code"] == "not_found"

    def test_requests_without_a_key_are_unauthenticated(
        self, api_client, metrics_world
    ):
        response = _get(api_client, metrics_world.project, **_window())

        assert response.status_code == status.HTTP_401_UNAUTHORIZED

    def test_wrong_secret_is_unauthenticated(self, api_client, api_key, metrics_world):
        key, _secret = api_key
        api_client.credentials(HTTP_X_API_KEY=key.api_key, HTTP_X_SECRET_KEY="wrong")

        response = _get(api_client, metrics_world.project, **_window())

        assert response.status_code == status.HTTP_401_UNAUTHORIZED

    def test_only_get_is_allowed(self, key_client, metrics_world):
        response = key_client.post(_url(metrics_world.project), {}, format="json")

        assert response.status_code == status.HTTP_405_METHOD_NOT_ALLOWED

    def test_key_reuse_does_not_cross_projects(self, key_client, metrics_world):
        # The same key reads its own organization's projects only.
        assert _get(key_client, metrics_world.project, **_window()).status_code == 200
        assert _get(key_client, metrics_world.foreign, **_window()).status_code == 404
        assert _get(key_client, metrics_world.project, **_window()).status_code == 200


@pytest.mark.django_db
class TestThrottle:
    def test_key_rate_limit_returns_429_with_retry_after(
        self, key_client, metrics_world, settings
    ):
        settings.TRACER_PUBLIC_QUERY_KEY_THROTTLE_RATE = "2/min"

        assert _get(key_client, metrics_world.project, limit=1).status_code == 200
        assert _get(key_client, metrics_world.project, limit=1).status_code == 200
        refused = _get(key_client, metrics_world.project, limit=1)

        assert refused.status_code == status.HTTP_429_TOO_MANY_REQUESTS
        assert int(refused["Retry-After"]) >= 1
        assert refused.json()["code"] == "throttled"

    def test_org_budget_is_shared_by_every_key(
        self, key_client, metrics_world, settings, organization, user
    ):
        settings.TRACER_PUBLIC_QUERY_ORG_THROTTLE_RATE = "2/min"
        other = _client_for(APIClient, *_new_key(organization, user, "Second"))

        assert _get(key_client, metrics_world.project, limit=1).status_code == 200
        assert _get(other, metrics_world.project, limit=1).status_code == 200
        assert (
            _get(other, metrics_world.project, limit=1).status_code
            == status.HTTP_429_TOO_MANY_REQUESTS
        )


def test_openapi_documents_the_daily_metrics_route():
    item = _swagger()["paths"][DAILY_PATH]

    assert set(item) - {"parameters"} == {"get"}
    operation = item["get"]
    assert operation["operationId"] == "tracer_public_v1_metrics_daily"
    responses = operation["responses"]
    assert responses["200"]["schema"]["$ref"].startswith("#/definitions/Public")
    for code in ("400", "401", "404", "429", "500", "503"):
        assert responses[code]["schema"] == {"$ref": "#/definitions/ApiErrorResponse"}
    query = {p["name"] for p in operation["parameters"] if p["in"] == "query"}
    assert query == {
        "from",
        "to",
        "name",
        "user_id",
        "tags",
        "environment",
        "limit",
        "page",
    }


# ---------------------------------------------------------------------------
# edge cases: each test seeds its own project
# ---------------------------------------------------------------------------


@pytest.fixture
def edge_project(db, organization, workspace):
    project = _project(organization, workspace, f"Daily Edge {uuid.uuid4().hex[:8]}")
    yield project
    truncate_ch_spans()
    _truncate_traces()
    _truncate_end_users()


def _by_date(rows):
    return {row["date"]: row for row in rows}


@pytest.mark.django_db
class TestFullWindowTotals:
    """Totals must not depend on how the window is paged (``limit``)."""

    @pytest.mark.parametrize("limit", [1, 2, 4])
    @pytest.mark.parametrize("params", [{}, {"tags": "prod"}])
    def test_child_run_past_midnight_is_counted_whatever_the_limit(
        self, key_client, edge_project, limit, params
    ):
        trace = str(uuid.uuid4())
        root_start = _day(1) - timedelta(seconds=1)  # D-2 23:59:59
        _seed(
            [
                _span(edge_project, "m-root", trace, "chat", root_start, tags=["prod"]),
                _span(
                    edge_project,
                    "m-1",
                    trace,
                    "llm",
                    _day(1) + timedelta(seconds=5),  # D-1 00:00:05
                    parent="m-root",
                    kind="llm",
                    model="gpt-4o",
                    prompt=10,
                    completion=5,
                    cost=0.02,
                ),
            ]
        )

        rows = _by_date(_all_pages(key_client, edge_project, limit, **params))

        assert rows[_date(2)]["trace_count"] == 1
        assert rows[_date(1)]["trace_count"] == 0
        # The child is bucketed by its own start day, under its trace's window.
        assert rows[_date(1)]["observation_count"] == 1
        assert rows[_date(1)]["total_cost"] == pytest.approx(0.02)
        assert rows[_date(1)]["usage"][0]["model"] == "gpt-4o"
        assert sum(r["total_cost"] for r in rows.values()) == pytest.approx(0.02)
        assert sum(r["observation_count"] for r in rows.values()) == 2

    @pytest.mark.parametrize("limit", [1, 2, 4])
    @pytest.mark.parametrize("params", [{}, {"tags": "prod"}])
    def test_multi_root_trace_across_midnight_is_counted_once(
        self, key_client, edge_project, limit, params
    ):
        trace = str(uuid.uuid4())
        _seed(
            [
                _span(
                    edge_project,
                    "r-root-1",
                    trace,
                    "chat",
                    _day(1) - timedelta(minutes=1),  # D-2 23:59
                    latency=700,
                    tags=["prod"],
                ),
                _span(
                    edge_project,
                    "r-root-2",
                    trace,
                    "chat",
                    _day(1) + timedelta(minutes=1),  # D-1 00:01
                    latency=900,
                    tags=["prod"],
                ),
            ]
        )

        rows = _by_date(_all_pages(key_client, edge_project, limit, **params))

        assert sum(r["trace_count"] for r in rows.values()) == 1
        # The trace is its earliest root, like the trace list and detail.
        assert rows[_date(2)]["trace_count"] == 1
        assert rows[_date(2)]["latency_p50"] == pytest.approx(700)
        assert rows[_date(1)]["trace_count"] == 0
        assert rows[_date(1)]["latency_p50"] is None

    def test_filtered_and_unfiltered_totals_share_one_population(
        self, key_client, edge_project
    ):
        # A trace whose root starts before the window and a child inside it.
        early = str(uuid.uuid4())
        inside = str(uuid.uuid4())
        _seed(
            [
                _span(edge_project, "e-root", early, "chat", _day(6), tags=["prod"]),
                _span(
                    edge_project,
                    "e-1",
                    early,
                    "llm",
                    _day(1) + timedelta(hours=1),
                    parent="e-root",
                    kind="llm",
                    model="gpt-4o",
                    cost=0.5,
                ),
                _span(
                    edge_project,
                    "i-root",
                    inside,
                    "chat",
                    _day(1) + timedelta(hours=2),
                    tags=["prod"],
                ),
                _span(
                    edge_project,
                    "i-1",
                    inside,
                    "llm",
                    _day(1) + timedelta(hours=2, seconds=1),
                    parent="i-root",
                    kind="llm",
                    model="gpt-4o",
                    cost=0.01,
                ),
            ]
        )

        unfiltered = _rows(_ok(_get(key_client, edge_project, **_window())))
        # A filter every trace satisfies.
        everything = _rows(_ok(_get(key_client, edge_project, **_window(tags="prod"))))

        for key in ("trace_count", "observation_count", "total_cost", "usage"):
            assert unfiltered[_date(1)][key] == everything[_date(1)][key], key
        assert unfiltered[_date(1)]["total_cost"] == pytest.approx(0.01)
        assert unfiltered[_date(1)]["observation_count"] == 2


@pytest.mark.django_db
class TestExternalUserFilter:
    def _world(self, project):
        alice, bob = str(uuid.uuid4()), str(uuid.uuid4())
        _seed_end_user(project, alice, "alice")
        _seed_end_user(project, bob, "bob")
        on_root, on_child, other = (str(uuid.uuid4()) for _ in range(3))
        at = _day(2) + timedelta(hours=9)
        spans = [
            # alice on the root span.
            _span(project, "u1-root", on_root, "chat", at),
            _span(
                project,
                "u1-1",
                on_root,
                "llm",
                at + timedelta(seconds=1),
                parent="u1-root",
                kind="llm",
                model="gpt-4o",
                cost=0.01,
            ),
            # alice only on a child span.
            _span(project, "u2-root", on_child, "chat", at + timedelta(minutes=1)),
            _span(
                project,
                "u2-1",
                on_child,
                "llm",
                at + timedelta(minutes=1, seconds=1),
                parent="u2-root",
                kind="llm",
                model="gpt-4o",
                cost=0.02,
            ),
            # bob.
            _span(project, "u3-root", other, "chat", at + timedelta(minutes=2)),
            _span(
                project,
                "u3-1",
                other,
                "llm",
                at + timedelta(minutes=2, seconds=1),
                parent="u3-root",
                kind="llm",
                model="gpt-4o",
                cost=0.04,
            ),
        ]
        for span in spans:
            if span["id"] in {"u1-root", "u1-1", "u2-1"}:
                span["end_user_id"] = alice
            if span["trace_id"] == other:
                span["end_user_id"] = bob
        _seed(spans)

    def test_external_user_id_matches_root_and_child_only_users(
        self, key_client, edge_project
    ):
        self._world(edge_project)

        row = _rows(_ok(_get(key_client, edge_project, **_window(user_id="alice"))))[
            _date(2)
        ]

        assert row["trace_count"] == 2
        assert row["observation_count"] == 4
        assert row["total_cost"] == pytest.approx(0.03)

    def test_other_user_and_unknown_user(self, key_client, edge_project):
        self._world(edge_project)

        bob = _rows(_ok(_get(key_client, edge_project, **_window(user_id="bob"))))
        nobody = _ok(_get(key_client, edge_project, **_window(user_id="carol")))

        assert bob[_date(2)]["trace_count"] == 1
        assert bob[_date(2)]["total_cost"] == pytest.approx(0.04)
        assert {row["trace_count"] for row in nobody["data"]} == {0}

    def test_user_id_combines_with_other_filters(self, key_client, edge_project):
        self._world(edge_project)

        body = _ok(
            _get(key_client, edge_project, **_window(user_id="alice", name="nope"))
        )

        assert {row["trace_count"] for row in body["data"]} == {0}


@pytest.mark.django_db
class TestRowSemantics:
    def test_reingested_span_counts_once_with_its_newest_version(
        self, key_client, edge_project
    ):
        trace = str(uuid.uuid4())
        at = _day(2) + timedelta(hours=8)
        root = _span(edge_project, "v-root", trace, "chat", at)
        child = _span(
            edge_project,
            "v-1",
            trace,
            "llm",
            at + timedelta(seconds=1),
            parent="v-root",
            kind="llm",
            model="gpt-4o",
            prompt=10,
            completion=5,
            cost=0.01,
        )
        newer = {
            **child,
            "cost": 0.05,
            "prompt_tokens": 40,
            "completion_tokens": 20,
            "total_tokens": 60,
            "created_at": child["created_at"] + timedelta(seconds=30),
            "updated_at": child["updated_at"] + timedelta(seconds=30),
        }
        _seed([root, child, newer], version_from_created_at=True)

        row = _rows(_ok(_get(key_client, edge_project, **_window())))[_date(2)]

        assert row["trace_count"] == 1
        assert row["observation_count"] == 2
        assert row["total_cost"] == pytest.approx(0.05)
        assert row["input_tokens"] == 40
        assert row["output_tokens"] == 20
        assert row["usage"] == [
            {
                "model": "gpt-4o",
                "count": 1,
                "cost": pytest.approx(0.05),
                "input_tokens": 40,
                "output_tokens": 20,
            }
        ]

    def test_missing_cost_is_zero(self, key_client, edge_project):
        trace = str(uuid.uuid4())
        at = _day(2) + timedelta(hours=8)
        _seed(
            [
                _span(edge_project, "n-root", trace, "chat", at),
                _span(
                    edge_project,
                    "n-1",
                    trace,
                    "llm",
                    at + timedelta(seconds=1),
                    parent="n-root",
                    kind="llm",
                    model="unpriced",
                    prompt=3,
                    completion=2,
                    cost=None,
                ),
                _span(
                    edge_project,
                    "n-2",
                    trace,
                    "llm",
                    at + timedelta(seconds=2),
                    parent="n-root",
                    kind="llm",
                    model="gpt-4o",
                    cost=0.01,
                ),
            ]
        )

        row = _rows(_ok(_get(key_client, edge_project, **_window())))[_date(2)]

        assert row["total_cost"] == pytest.approx(0.01)
        assert row["observation_count"] == 3
        usage = {entry["model"]: entry for entry in row["usage"]}
        assert usage["unpriced"]["cost"] == 0
        assert usage["unpriced"]["input_tokens"] == 3
        assert [entry["model"] for entry in row["usage"]] == ["gpt-4o", "unpriced"]

    def test_summary_span_usage_is_not_double_counted(self, key_client, edge_project):
        trace = str(uuid.uuid4())
        at = _day(2) + timedelta(hours=8)
        _seed(
            [
                _span(
                    edge_project,
                    "s-root",
                    trace,
                    "agent",
                    at,
                    model="gpt-4o",
                    cost=0.03,
                    attributes={"fi.usage.contribution": "none"},
                ),
                _span(
                    edge_project,
                    "s-1",
                    trace,
                    "llm",
                    at + timedelta(seconds=1),
                    parent="s-root",
                    kind="llm",
                    model="gpt-4o",
                    cost=0.03,
                ),
            ]
        )

        row = _rows(_ok(_get(key_client, edge_project, **_window())))[_date(2)]

        assert row["total_cost"] == pytest.approx(0.03)
        # Both runs are counted; only the summary's usage is left out.
        assert row["observation_count"] == 2

    def test_several_tags_match_traces_carrying_any_of_them(
        self, key_client, edge_project
    ):
        at = _day(2) + timedelta(hours=8)
        _seed(
            [
                _span(edge_project, "t1", str(uuid.uuid4()), "chat", at, tags=["prod"]),
                _span(
                    edge_project,
                    "t2",
                    str(uuid.uuid4()),
                    "chat",
                    at + timedelta(minutes=1),
                    tags=["beta", "eu"],
                ),
                _span(
                    edge_project,
                    "t3",
                    str(uuid.uuid4()),
                    "chat",
                    at + timedelta(minutes=2),
                    tags=["dev"],
                ),
            ]
        )

        both = _rows(_ok(_get(key_client, edge_project, **_window(tags="prod,beta"))))
        one = _rows(_ok(_get(key_client, edge_project, **_window(tags="eu"))))

        assert both[_date(2)]["trace_count"] == 2
        assert one[_date(2)]["trace_count"] == 1

    def test_percentiles_are_exact_ranks_without_interpolation(
        self, key_client, edge_project
    ):
        # Documented: p50 of [1000, 3000] is the upper middle value, 3000.
        at = _day(2) + timedelta(hours=8)
        _seed(
            [
                _span(edge_project, "q1", str(uuid.uuid4()), "chat", at, latency=1000),
                _span(
                    edge_project,
                    "q2",
                    str(uuid.uuid4()),
                    "chat",
                    at + timedelta(minutes=1),
                    latency=3000,
                ),
            ]
        )

        row = _rows(_ok(_get(key_client, edge_project, **_window())))[_date(2)]

        assert row["latency_p50"] == pytest.approx(3000)
        assert row["latency_p95"] == pytest.approx(3000)


def test_openapi_help_text_documents_user_and_population_semantics():
    operation = _swagger()["paths"][DAILY_PATH]["get"]
    params = {p["name"]: p for p in operation["parameters"] if p["in"] == "query"}

    user_help = params["user_id"]["description"]
    assert "external" in user_help.lower()
    assert "uuid" not in user_help.lower()
    assert params["user_id"].get("format") != "uuid"
    assert "environment" in operation.get("description", "").lower()


# ---------------------------------------------------------------------------
# environment filter (row 51 follow-up)
# ---------------------------------------------------------------------------


def _env(environment):
    """Span attributes the ingest derives the ``environment`` column from."""

    return {"deployment.environment": environment}


@pytest.mark.django_db
class TestEnvironmentFilter:
    """``environment`` narrows the trace population of both daily queries.

    A trace matches when any of its runs carries a picked environment, exactly
    like the Observe trace list's environment filter (an unset environment is
    ``default``).
    """

    def _world(self, project, sibling):
        prod, staging, child_only, unset = (str(uuid.uuid4()) for _ in range(4))
        at = _day(3) + timedelta(hours=9)
        later = _day(1) + timedelta(hours=9)
        spans = [
            # production on every run, D-3.
            _span(
                project,
                "p-root",
                prod,
                "chat",
                at,
                latency=1000,
                attributes=_env("production"),
            ),
            _span(
                project,
                "p-1",
                prod,
                "llm",
                at + timedelta(seconds=1),
                parent="p-root",
                kind="llm",
                model="gpt-4o",
                prompt=100,
                completion=50,
                cost=0.02,
                attributes=_env("production"),
            ),
            # staging, D-3.
            _span(
                project,
                "s-root",
                staging,
                "chat",
                at + timedelta(minutes=1),
                latency=3000,
                attributes=_env("staging"),
            ),
            _span(
                project,
                "s-1",
                staging,
                "llm",
                at + timedelta(minutes=1, seconds=1),
                parent="s-root",
                kind="llm",
                model="claude",
                prompt=10,
                completion=5,
                cost=0.5,
                attributes=_env("staging"),
            ),
            # production only on a child run, D-1.
            _span(project, "c-root", child_only, "chat", later, latency=500),
            _span(
                project,
                "c-1",
                child_only,
                "llm",
                later + timedelta(seconds=1),
                parent="c-root",
                kind="llm",
                model="gpt-4o",
                cost=0.04,
                attributes=_env("production"),
            ),
            # no environment at all ("default"), D-1.
            _span(project, "u-root", unset, "chat", later + timedelta(minutes=1)),
            # the sibling project's production traffic must never leak in.
            _span(
                sibling,
                "x-root",
                str(uuid.uuid4()),
                "chat",
                at + timedelta(minutes=2),
                kind="llm",
                model="gpt-4o",
                prompt=1000,
                completion=1000,
                cost=9.0,
                attributes=_env("production"),
            ),
        ]
        _seed(spans)

    @pytest.fixture
    def sibling(self, edge_project, organization, workspace):
        return _project(
            organization, workspace, f"Daily Env Sibling {uuid.uuid4().hex[:8]}"
        )

    def test_environment_narrows_traces_and_usage(
        self, key_client, edge_project, sibling
    ):
        self._world(edge_project, sibling)

        rows = _rows(
            _ok(_get(key_client, edge_project, **_window(environment="production")))
        )

        d3 = rows[_date(3)]
        assert d3["trace_count"] == 1
        assert d3["observation_count"] == 2
        assert d3["total_cost"] == pytest.approx(0.02)
        assert d3["input_tokens"] == 100
        assert d3["output_tokens"] == 50
        assert d3["latency_p50"] == pytest.approx(1000)
        assert d3["usage"] == [
            {
                "model": "gpt-4o",
                "count": 1,
                "cost": pytest.approx(0.02),
                "input_tokens": 100,
                "output_tokens": 50,
            }
        ]
        # The trace list's semantics: a run of the trace carries it.
        d1 = rows[_date(1)]
        assert d1["trace_count"] == 1
        assert d1["observation_count"] == 2
        assert d1["total_cost"] == pytest.approx(0.04)

    def test_unset_environment_is_default(self, key_client, edge_project, sibling):
        self._world(edge_project, sibling)

        rows = _rows(
            _ok(_get(key_client, edge_project, **_window(environment="default")))
        )

        # D-1: the unset trace, and the child-only trace whose root is unset.
        assert rows[_date(3)]["trace_count"] == 0
        assert rows[_date(1)]["trace_count"] == 2
        assert rows[_date(1)]["observation_count"] == 3
        assert rows[_date(1)]["total_cost"] == pytest.approx(0.04)

    @pytest.mark.parametrize(
        "environment", ["production,staging", ["production", "staging"]]
    )
    def test_comma_list_and_repeated_parameter_pick_any(
        self, key_client, edge_project, sibling, environment
    ):
        self._world(edge_project, sibling)

        rows = _rows(
            _ok(_get(key_client, edge_project, **_window(environment=environment)))
        )

        d3 = rows[_date(3)]
        assert d3["trace_count"] == 2
        assert d3["total_cost"] == pytest.approx(0.52)
        assert [usage["model"] for usage in d3["usage"]] == ["claude", "gpt-4o"]

    def test_unknown_environment_is_empty_not_an_error(
        self, key_client, edge_project, sibling
    ):
        self._world(edge_project, sibling)

        body = _ok(_get(key_client, edge_project, **_window(environment="nowhere")))

        assert body["total_days"] == 4
        assert {row["trace_count"] for row in body["data"]} == {0}
        assert {row["observation_count"] for row in body["data"]} == {0}
        assert all(row["usage"] == [] for row in body["data"])

    def test_other_project_is_never_included(self, key_client, edge_project, sibling):
        self._world(edge_project, sibling)

        own = _rows(
            _ok(_get(key_client, edge_project, **_window(environment="production")))
        )
        theirs = _rows(
            _ok(_get(key_client, sibling, **_window(environment="production")))
        )

        assert own[_date(3)]["total_cost"] == pytest.approx(0.02)
        assert theirs[_date(3)]["trace_count"] == 1
        assert theirs[_date(3)]["total_cost"] == pytest.approx(9.0)
        assert theirs[_date(1)]["trace_count"] == 0

    def test_environment_combines_with_other_filters(
        self, key_client, edge_project, sibling
    ):
        self._world(edge_project, sibling)

        body = _ok(
            _get(
                key_client,
                edge_project,
                **_window(environment="production", name="nope"),
            )
        )

        assert {row["trace_count"] for row in body["data"]} == {0}

    @pytest.mark.parametrize(
        "environment",
        [
            "",
            "production,,staging",
            ",",
            "x" * 257,
            ",".join(f"env-{n}" for n in range(21)),
            ["production", ""],
        ],
    )
    def test_malformed_environment_is_a_400(
        self, key_client, edge_project, environment
    ):
        response = _get(key_client, edge_project, **_window(environment=environment))

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert response.json()["status"] is False


def test_openapi_documents_the_environment_parameter():
    operation = _swagger()["paths"][DAILY_PATH]["get"]
    params = {p["name"]: p for p in operation["parameters"] if p["in"] == "query"}

    assert "environment" in params
    assert "environment" in params["environment"]["description"].lower()
    assert "not available yet" not in operation["description"]
