"""Endpoint tests for the public, API-key Observe query API.

Real ``OrgApiKey`` clients read spans seeded straight into ClickHouse across
two projects of one organization and a project of another organization.
"""

import json
import uuid
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest
from django.utils import timezone
from rest_framework import status
from rest_framework.test import APIClient

from accounts.models import OrgApiKey
from accounts.models.organization import Organization
from accounts.models.user import User
from accounts.models.workspace import Workspace
from model_hub.models.ai_model import AIModel
from tracer.models.project import Project
from tracer.tests._ch_seed import (
    seed_ch_spans,
    seed_ch_trace_sessions,
    seed_ch_traces,
    truncate_ch_spans,
)

BASE = "/tracer/public/v1/projects"
RESOURCES = ("runs", "traces", "threads")


# ---------------------------------------------------------------------------
# fixtures
# ---------------------------------------------------------------------------


def _new_key(organization, user, name="Public Query Key"):
    secret = f"secret_{uuid.uuid4().hex}"
    key = OrgApiKey.objects.create(
        organization=organization,
        user=user,
        api_key=f"pq_{uuid.uuid4().hex}",
        secret_key=secret,
        name=name,
        enabled=True,
        type="user",
    )
    return key, secret


def _client_for(api_client_class, key, secret):
    client = api_client_class()
    client.credentials(HTTP_X_API_KEY=key.api_key, HTTP_X_SECRET_KEY=secret)
    return client


@pytest.fixture
def api_key(organization, user):
    return _new_key(organization, user)


@pytest.fixture
def key_client(api_client, api_key):
    key, secret = api_key
    api_client.credentials(HTTP_X_API_KEY=key.api_key, HTTP_X_SECRET_KEY=secret)
    return api_client


def _project(organization, workspace, name):
    return Project.no_workspace_objects.create(
        name=f"{name} {uuid.uuid4().hex[:8]}",
        organization=organization,
        workspace=workspace,
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        trace_type="observe",
    )


def _span(project, span_id, trace_id, name, start, **extra):
    latency = extra.pop("latency", 100)
    prompt = extra.pop("prompt", 0)
    completion = extra.pop("completion", 0)
    return {
        "id": span_id,
        "trace_id": trace_id,
        "project_id": str(project.id),
        "org_id": str(project.organization_id),
        "parent_span_id": extra.pop("parent", None),
        "name": name,
        "observation_type": extra.pop("kind", "chain"),
        "status": extra.pop("status", "OK"),
        "start_time": start,
        "end_time": start + timedelta(milliseconds=latency),
        "latency_ms": latency,
        "model": extra.pop("model", None),
        "provider": extra.pop("provider", None),
        "prompt_tokens": prompt,
        "completion_tokens": completion,
        "total_tokens": prompt + completion,
        "cost": extra.pop("cost", 0.0),
        "input": extra.pop("input", None),
        "output": extra.pop("output", None),
        "span_attributes": extra.pop("attributes", {}),
        "tags": extra.pop("tags", []),
        "trace_session_id": extra.pop("session", None),
        "created_at": start,
        "updated_at": start,
    }


@pytest.fixture
def world(db, organization, user, workspace):
    """Seed P (main), P2 (same org) and PB (other org) in ClickHouse."""

    base = timezone.now().replace(microsecond=0) - timedelta(hours=1)
    project = _project(organization, workspace, "Public Query")
    sibling = _project(organization, workspace, "Public Query Sibling")

    other_org = Organization.objects.create(name="Other Public Query Org")
    other_user = User.objects.create_user(
        email=f"pq-{uuid.uuid4().hex[:8]}@futureagi.com",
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

    s1, s2 = str(uuid.uuid4()), str(uuid.uuid4())
    t1, t2, t3, t4, t5, t6, t7 = (str(uuid.uuid4()) for _ in range(7))
    sec = lambda n: base + timedelta(seconds=n)  # noqa: E731

    spans = [
        _span(
            project,
            "r1",
            t1,
            "chat-root",
            sec(0),
            kind="agent",
            latency=1500,
            session=s1,
            tags=["prod"],
        ),
        _span(
            project,
            "c1",
            t1,
            "chat-llm",
            sec(1),
            parent="r1",
            kind="llm",
            latency=1200,
            model="gpt-4o",
            provider="openai",
            prompt=100,
            completion=50,
            cost=0.02,
            session=s1,
            attributes={"metadata.customer": "acme", "llm.temperature": 0.2},
            input={"messages": "hi"},
            output={"text": "hello"},
        ),
        _span(
            project,
            "c2",
            t1,
            "lookup",
            sec(2),
            parent="r1",
            kind="tool",
            latency=300,
            status="ERROR",
            session=s1,
        ),
        _span(project, "r2", t2, "chat-root-2", sec(10), latency=800, session=s1),
        _span(
            project,
            "c3",
            t2,
            "chat-llm-2",
            sec(11),
            parent="r2",
            kind="llm",
            latency=700,
            model="claude",
            provider="anthropic",
            prompt=10,
            completion=5,
            cost=0.001,
            session=s1,
            attributes={"metadata.customer": "globex"},
        ),
        _span(
            project,
            "r3",
            t3,
            "batch-job",
            sec(20),
            latency=5000,
            status="ERROR",
            session=s2,
        ),
        _span(project, "r4", t4, "bulk", sec(30), latency=50),
    ]
    # Twelve children with repeated latencies and start times: every custom
    # order needs the identity tie-breakers to page without gaps.
    for i in range(12):
        spans.append(
            _span(
                project,
                f"b{i:02d}",
                t4,
                f"bulk-{i}",
                sec(31 + i // 2),
                parent="r4",
                kind="tool",
                latency=(i % 4) * 10,
                cost=i * 0.001,
            )
        )
    spans += [
        _span(sibling, "other-span", t5, "other-root", sec(5)),
        _span(foreign, "foreign-span", t6, "foreign-root", sec(6)),
        _span(hidden, "hidden-span", t7, "hidden-root", sec(7), session=s1),
    ]
    seed_ch_spans(spans)
    seed_ch_traces(
        [
            {
                "id": t1,
                "project_id": str(project.id),
                "project_version_id": None,
                "name": "chat-root",
                "session_id": s1,
                "external_id": None,
                "tags": json.dumps(["prod", "beta"]),
                "metadata": "{}",
                "input": "",
                "output": "",
                "error": "",
                "error_analysis_status": "PENDING",
                "created_at": base,
                "updated_at": base,
                "is_deleted": 0,
            }
        ]
    )
    seed_ch_trace_sessions(
        [
            SimpleNamespace(
                project_id=project.id, id=s1, name="conv-1", created_at=base
            ),
            SimpleNamespace(
                project_id=project.id, id=s2, name="conv-2", created_at=base
            ),
        ]
    )
    yield SimpleNamespace(
        base=base,
        project=project,
        sibling=sibling,
        foreign=foreign,
        hidden=hidden,
        sessions=(s1, s2),
        traces=(t1, t2, t3, t4, t5, t6, t7),
        span_count=19,
    )
    truncate_ch_spans()


def _url(project, resource, item=None):
    url = f"{BASE}/{project.id}/{resource}/"
    return f"{url}{item}/" if item is not None else url


def _get(client, project, resource, item=None, **params):
    return client.get(_url(project, resource, item), params)


def _ok(response):
    assert response.status_code == status.HTTP_200_OK, response.content
    return response.json()


def _ids(body):
    return [row["id"] for row in body["data"]]


def _page_all(client, project, resource, **params):
    ids, pages, cursor = [], 0, None
    while True:
        query = dict(params)
        if cursor:
            query["cursor"] = cursor
        body = _ok(_get(client, project, resource, **query))
        ids += _ids(body)
        pages += 1
        assert body["has_more"] == (body["next_cursor"] is not None)
        cursor = body["next_cursor"]
        if not cursor:
            return ids, pages
        assert pages < 50, "pagination did not terminate"


# ---------------------------------------------------------------------------
# runs
# ---------------------------------------------------------------------------


@pytest.mark.django_db
class TestRuns:
    def test_lists_the_projects_runs_newest_first(self, key_client, world):
        body = _ok(_get(key_client, world.project, "runs"))

        assert len(body["data"]) == world.span_count
        assert body["has_more"] is False and body["next_cursor"] is None
        starts = [row["start_time"] for row in body["data"]]
        assert starts == sorted(starts, reverse=True)
        assert not {"other-span", "foreign-span", "hidden-span"} & set(_ids(body))
        llm = next(row for row in body["data"] if row["id"] == "c1")
        assert llm == {
            **llm,
            "trace_id": world.traces[0],
            "parent_run_id": "r1",
            "session_id": world.sessions[0],
            "project_id": str(world.project.id),
            "name": "chat-llm",
            "run_type": "llm",
            "status": "OK",
            "error": False,
            "latency_ms": 1200,
            "model": "gpt-4o",
            "provider": "openai",
            "prompt_tokens": 100,
            "completion_tokens": 50,
            "total_tokens": 150,
            "inputs": {"messages": "hi"},
            "outputs": {"text": "hello"},
        }
        assert llm["cost"] == pytest.approx(0.02)
        assert llm["attributes"]["metadata.customer"] == "acme"
        assert llm["start_time"].endswith("Z")

    @pytest.mark.parametrize(
        "expression,expected",
        [
            ('and(eq(run_type, "llm"), gt(latency, 1000))', {"c1"}),
            ('contains(name, "chat")', {"r1", "c1", "r2", "c3"}),
            ('in(status, ["ERROR"])', {"c2", "r3"}),
            ("eq(error, true)", {"c2", "r3"}),
            ('eq(metadata.customer, "acme")', {"c1"}),
            ('neq(metadata.customer, "acme")', {"c3"}),
            ("gte(attributes.llm.temperature, 0.1)", {"c1"}),
            ('and(eq(model, "claude"), eq(provider, "anthropic"))', {"c3"}),
            ("and(gte(total_tokens, 15), lt(tokens, 151))", {"c1", "c3"}),
            ("and(gt(prompt_tokens, 50), eq(completion_tokens, 50))", {"c1"}),
            ("gt(cost, 0.0095)", {"c1", "b10", "b11"}),
            ("PLACEHOLDER_SESSION", {"r1", "c1", "c2", "r2", "c3"}),
            ("PLACEHOLDER_TRACE", {"r3"}),
            ('contains(tags, "beta")', {"r1", "c1", "c2"}),
            ("PLACEHOLDER_START", {"r3", "r4"} | {f"b{i:02d}" for i in range(12)}),
            ("PLACEHOLDER_END", {"r1", "c1", "c2"}),
        ],
    )
    def test_filter_expressions(self, key_client, world, expression, expected):
        placeholders = {
            "PLACEHOLDER_SESSION": f'eq(session_id, "{world.sessions[0]}")',
            "PLACEHOLDER_TRACE": f'eq(trace_id, "{world.traces[2]}")',
            "PLACEHOLDER_START": (
                f'gte(start_time, "{(world.base + timedelta(seconds=20)).isoformat()}")'
            ),
            "PLACEHOLDER_END": (
                f'lt(end_time, "{(world.base + timedelta(seconds=3)).isoformat()}")'
            ),
        }
        expression = placeholders.get(expression, expression)
        body = _ok(
            _get(key_client, world.project, "runs", filter=expression, limit=100)
        )
        assert set(_ids(body)) == expected

    def test_time_range_parameters(self, key_client, world):
        body = _ok(
            _get(
                key_client,
                world.project,
                "runs",
                start_time=(world.base + timedelta(seconds=10)).isoformat(),
                end_time=(world.base + timedelta(seconds=20)).isoformat(),
            )
        )
        assert set(_ids(body)) == {"r2", "c3"}

    def test_select_projects_only_the_requested_fields(self, key_client, world):
        body = _ok(
            _get(key_client, world.project, "runs", select="name,latency_ms", limit=3)
        )
        assert body["data"]
        for row in body["data"]:
            assert set(row) == {"id", "name", "latency_ms"}

    @pytest.mark.parametrize(
        "order,key",
        [
            ("latency", lambda r: (r["latency_ms"], r["start_time"])),
            ("-latency", lambda r: (-r["latency_ms"],)),
            ("cost", lambda r: (r["cost"],)),
            ("-total_tokens", lambda r: (-r["total_tokens"],)),
            ("name", lambda r: (r["name"],)),
            ("start_time", lambda r: (r["start_time"],)),
        ],
    )
    def test_cursor_pages_every_order_without_gaps_or_duplicates(
        self, key_client, world, order, key
    ):
        ids, pages = _page_all(key_client, world.project, "runs", order=order, limit=4)

        assert pages == 5
        assert len(ids) == len(set(ids)) == world.span_count
        full = _ok(_get(key_client, world.project, "runs", order=order, limit=100))[
            "data"
        ]
        assert ids == [row["id"] for row in full]
        assert [key(row)[0] for row in full] == sorted(key(row)[0] for row in full)

    def test_filtered_custom_order_pages_completely(self, key_client, world):
        expression = 'eq(run_type, "tool")'
        ids, _ = _page_all(
            key_client,
            world.project,
            "runs",
            filter=expression,
            order="-latency",
            limit=3,
        )
        assert len(ids) == len(set(ids)) == 13  # c2 + twelve bulk children
        assert ids[0] == "c2"

    def test_get_one_run(self, key_client, world):
        body = _ok(_get(key_client, world.project, "runs", "c1"))
        assert body["data"]["id"] == "c1"
        assert body["data"]["inputs"] == {"messages": "hi"}

        narrow = _ok(_get(key_client, world.project, "runs", "c1", select="model"))
        assert narrow == {"data": {"id": "c1", "model": "gpt-4o"}}

    def test_run_of_another_project_is_not_found(self, key_client, world):
        for span_id in ("other-span", "foreign-span", "hidden-span", "missing"):
            response = _get(key_client, world.project, "runs", span_id)
            assert response.status_code == status.HTTP_404_NOT_FOUND
            assert response.json()["status"] is False

    def test_sibling_project_is_readable_with_its_own_id(self, key_client, world):
        body = _ok(_get(key_client, world.sibling, "runs"))
        assert _ids(body) == ["other-span"]


# ---------------------------------------------------------------------------
# cursors
# ---------------------------------------------------------------------------


@pytest.mark.django_db
class TestCursor:
    def _first_cursor(self, client, world, **params):
        body = _ok(_get(client, world.project, "runs", limit=2, **params))
        assert body["next_cursor"]
        return body["next_cursor"]

    def test_cursor_is_bound_to_filter_order_and_page_size(self, key_client, world):
        cursor = self._first_cursor(key_client, world, order="latency")

        for params in (
            {"order": "-latency"},
            {"order": "latency", "filter": 'eq(run_type, "tool")'},
            {"order": "latency", "limit": 3},
        ):
            query = {"limit": 2, **params, "cursor": cursor}
            response = _get(key_client, world.project, "runs", **query)
            assert response.status_code == status.HTTP_400_BAD_REQUEST
            assert response.json()["code"] == "cursor_mismatch"

    def test_cursor_does_not_depend_on_select(self, key_client, world):
        cursor = self._first_cursor(key_client, world, order="latency")
        body = _ok(
            _get(
                key_client,
                world.project,
                "runs",
                order="latency",
                limit=2,
                cursor=cursor,
                select="name",
            )
        )
        assert all(set(row) == {"id", "name"} for row in body["data"])

    def test_cursor_is_bound_to_project_and_resource(self, key_client, world):
        cursor = self._first_cursor(key_client, world)
        for project, resource in ((world.sibling, "runs"), (world.project, "traces")):
            response = _get(key_client, project, resource, limit=2, cursor=cursor)
            assert response.status_code == status.HTTP_400_BAD_REQUEST
            assert response.json()["code"] == "cursor_mismatch"

    def test_cursor_is_bound_to_the_api_key(
        self, key_client, world, organization, user
    ):
        cursor = self._first_cursor(key_client, world)
        other = _client_for(APIClient, *_new_key(organization, user, "Second"))

        response = _get(other, world.project, "runs", limit=2, cursor=cursor)
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert response.json()["code"] == "cursor_mismatch"

    def test_tampered_cursor_is_rejected(self, key_client, world):
        cursor = self._first_cursor(key_client, world)
        response = _get(
            key_client, world.project, "runs", limit=2, cursor=cursor[:-3] + "abc"
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert response.json()["code"] == "invalid_cursor"


# ---------------------------------------------------------------------------
# traces
# ---------------------------------------------------------------------------


@pytest.mark.django_db
class TestTraces:
    def test_lists_root_runs_as_traces(self, key_client, world):
        t1, t2, t3, t4 = world.traces[:4]
        body = _ok(_get(key_client, world.project, "traces"))

        assert _ids(body) == [t4, t3, t2, t1]
        first = body["data"][-1]
        assert first["root_run_id"] == "r1"
        assert first["name"] == "chat-root"
        assert first["session_id"] == world.sessions[0]
        assert first["latency_ms"] == 1500
        # Native trace tags (the traces row) win over the root span's tags.
        assert first["tags"] == ["prod", "beta"]
        assert body["data"][0]["tags"] == []

    def test_filters_follow_trace_list_semantics(self, key_client, world):
        t1, t2, t3, _t4 = world.traces[:4]
        cases = {
            'eq(model, "claude")': {t2},  # any run of the trace
            "gt(latency, 1000)": {t1, t3},  # the root run
            "eq(error, true)": {t1, t3},
            'contains(tags, "beta")': {t1},
            'eq(metadata.customer, "acme")': {t1},
        }
        for expression, expected in cases.items():
            body = _ok(_get(key_client, world.project, "traces", filter=expression))
            assert set(_ids(body)) == expected, expression

    def test_order_and_pagination(self, key_client, world):
        t1, t2, t3, t4 = world.traces[:4]
        ids, pages = _page_all(
            key_client, world.project, "traces", order="-latency", limit=1
        )
        assert ids == [t3, t1, t2, t4]
        assert pages == 4

    def test_get_one_trace(self, key_client, world):
        t1 = world.traces[0]
        body = _ok(_get(key_client, world.project, "traces", t1))
        assert body["data"]["id"] == t1
        assert body["data"]["root_run_id"] == "r1"
        assert body["data"]["tags"] == ["prod", "beta"]

    def test_trace_of_another_project_is_not_found(self, key_client, world):
        for trace_id in (world.traces[4], world.traces[5], world.traces[6], "nope"):
            response = _get(key_client, world.project, "traces", trace_id)
            assert response.status_code == status.HTTP_404_NOT_FOUND
            assert response.json()["code"] == "not_found"


# ---------------------------------------------------------------------------
# threads
# ---------------------------------------------------------------------------


@pytest.mark.django_db
class TestThreads:
    def test_lists_sessions_with_aggregates(self, key_client, world):
        s1, s2 = world.sessions
        body = _ok(_get(key_client, world.project, "threads"))

        assert _ids(body) == [s2, s1]
        thread = body["data"][1]
        assert thread["name"] == "conv-1"
        assert thread["trace_count"] == 2
        assert thread["run_count"] == 5  # the hidden project's run is excluded
        assert thread["error_count"] == 1
        assert thread["total_tokens"] == 165
        assert thread["cost"] == pytest.approx(0.021)
        assert thread["latency_ms"] == 11700

    def test_filter_order_and_pagination(self, key_client, world):
        s1, s2 = world.sessions
        body = _ok(
            _get(key_client, world.project, "threads", filter="gt(trace_count, 1)")
        )
        assert _ids(body) == [s1]
        body = _ok(_get(key_client, world.project, "threads", filter=f'eq(id, "{s2}")'))
        assert _ids(body) == [s2]
        body = _ok(
            _get(key_client, world.project, "threads", filter="gt(latency, 6000)")
        )
        assert _ids(body) == [s1]

        ids, pages = _page_all(
            key_client, world.project, "threads", order="trace_count", limit=1
        )
        assert ids == [s2, s1] and pages == 2

    def test_unsupported_thread_field_is_rejected(self, key_client, world):
        response = _get(key_client, world.project, "threads", filter='eq(model, "x")')
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert response.json()["code"] == "unknown_field"

    def test_get_one_thread(self, key_client, world):
        s1 = world.sessions[0]
        body = _ok(_get(key_client, world.project, "threads", s1))
        assert body["data"]["id"] == s1
        assert body["data"]["trace_count"] == 2
        assert body["data"]["run_count"] == 5

    def test_unknown_thread_is_not_found(self, key_client, world):
        for session_id in (str(uuid.uuid4()), "not-a-uuid"):
            response = _get(key_client, world.project, "threads", session_id)
            assert response.status_code == status.HTTP_404_NOT_FOUND
            assert response.json()["code"] == "not_found"


# ---------------------------------------------------------------------------
# scoping, authentication, validation, throttling
# ---------------------------------------------------------------------------


def _all_routes(world, project):
    return [
        _url(project, "runs"),
        _url(project, "runs", "r1"),
        _url(project, "traces"),
        _url(project, "traces", world.traces[0]),
        _url(project, "threads"),
        _url(project, "threads", world.sessions[0]),
    ]


@pytest.mark.django_db
class TestAccess:
    def test_other_org_and_other_workspace_projects_are_not_found(
        self, key_client, world
    ):
        for project in (world.foreign, world.hidden):
            for url in _all_routes(world, project):
                response = key_client.get(url)
                assert response.status_code == status.HTTP_404_NOT_FOUND, url
                assert response.json()["code"] == "not_found"

    def test_unknown_project_is_not_found(self, key_client, world):
        project = SimpleNamespace(id=uuid.uuid4())
        for url in _all_routes(world, project):
            response = key_client.get(url)
            assert response.status_code == status.HTTP_404_NOT_FOUND
            assert response.json()["code"] == "not_found"

    def test_requests_without_a_key_are_unauthenticated(self, api_client, world):
        for url in _all_routes(world, world.project):
            response = api_client.get(url)
            assert response.status_code == status.HTTP_401_UNAUTHORIZED, url

    def test_wrong_secret_is_unauthenticated(self, api_client, api_key, world):
        key, _secret = api_key
        api_client.credentials(HTTP_X_API_KEY=key.api_key, HTTP_X_SECRET_KEY="wrong")
        response = api_client.get(_url(world.project, "runs"))
        assert response.status_code == status.HTTP_401_UNAUTHORIZED

    def test_only_get_is_allowed(self, key_client, world):
        response = key_client.post(_url(world.project, "runs"), {}, format="json")
        assert response.status_code == status.HTTP_405_METHOD_NOT_ALLOWED

    @pytest.mark.parametrize(
        "resource,params,code",
        [
            ("runs", {"select": "name,secret"}, "invalid_select"),
            ("traces", {"select": "attributes"}, "invalid_select"),
            (
                "runs",
                {"filter": 'or(eq(name, "a"), eq(name, "b"))'},
                "unsupported_operator",
            ),
            ("runs", {"filter": 'eq(password, "a")'}, "unknown_field"),
            ("runs", {"filter": "eq(name"}, "invalid_filter"),
            ("threads", {"filter": 'gt(latency, "x")'}, "invalid_filter"),
        ],
    )
    def test_invalid_query_language_is_a_400(
        self, key_client, world, resource, params, code
    ):
        response = _get(key_client, world.project, resource, **params)
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        body = response.json()
        assert body["status"] is False
        assert body["code"] == code

    @pytest.mark.parametrize(
        "params",
        [
            {"order": "status"},
            {"order": "-password"},
            {"limit": 0},
            {"limit": 101},
            {"unknown": "1"},
            {"start_time": "yesterday"},
            {"start_time": "2026-11-02T00:00:00Z", "end_time": "2026-11-01T00:00:00Z"},
        ],
    )
    def test_invalid_parameters_are_a_400(self, key_client, world, params):
        response = _get(key_client, world.project, "runs", **params)
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert response.json()["status"] is False

    def test_throttle_returns_429_with_retry_after(self, key_client, world, settings):
        settings.TRACER_PUBLIC_QUERY_KEY_THROTTLE_RATE = "2/min"
        url = _url(world.project, "runs")

        assert key_client.get(url, {"limit": 1}).status_code == status.HTTP_200_OK
        assert key_client.get(url, {"limit": 1}).status_code == status.HTTP_200_OK
        refused = key_client.get(url, {"limit": 1})

        assert refused.status_code == status.HTTP_429_TOO_MANY_REQUESTS
        assert int(refused["Retry-After"]) >= 1
        assert refused.json()["code"] == "throttled"

    def test_org_budget_is_shared_by_every_key(
        self, key_client, world, settings, organization, user
    ):
        settings.TRACER_PUBLIC_QUERY_ORG_THROTTLE_RATE = "2/min"
        url = _url(world.project, "threads")
        other = _client_for(APIClient, *_new_key(organization, user, "Second"))

        assert key_client.get(url).status_code == status.HTTP_200_OK
        assert other.get(url).status_code == status.HTTP_200_OK
        assert other.get(url).status_code == status.HTTP_429_TOO_MANY_REQUESTS


# ---------------------------------------------------------------------------
# OpenAPI
# ---------------------------------------------------------------------------


def _swagger():
    path = Path(__file__).resolve().parents[3] / "api_contracts/openapi/swagger.json"
    with path.open() as handle:
        return json.load(handle)


PUBLIC_PATHS = {
    "/tracer/public/v1/projects/": "tracer_public_v1_projects_list",
    "/tracer/public/v1/projects/{project_id}/runs/": "tracer_public_v1_runs_list",
    "/tracer/public/v1/projects/{project_id}/runs/{run_id}/": "tracer_public_v1_runs_read",
    "/tracer/public/v1/projects/{project_id}/traces/": "tracer_public_v1_traces_list",
    "/tracer/public/v1/projects/{project_id}/traces/{trace_id}/": "tracer_public_v1_traces_read",
    "/tracer/public/v1/projects/{project_id}/threads/": "tracer_public_v1_threads_list",
    "/tracer/public/v1/projects/{project_id}/threads/{session_id}/": "tracer_public_v1_threads_read",
}


@pytest.mark.parametrize("path,operation_id", sorted(PUBLIC_PATHS.items()))
def test_openapi_documents_every_public_route(path, operation_id):
    swagger = _swagger()
    item = swagger["paths"][path]

    # The trace detail route also takes DELETE (row 57, public trace delete),
    # documented in its own operation; every other public route is read-only.
    expected = {"get", "delete"} if path.endswith("/traces/{trace_id}/") else {"get"}
    assert set(item) - {"parameters"} == expected
    operation = item["get"]
    assert operation["operationId"] == operation_id
    responses = operation["responses"]
    assert responses["200"]["schema"]["$ref"].startswith("#/definitions/Public")
    for code in ("400", "401", "404", "429", "500", "503"):
        assert responses[code]["schema"] == {"$ref": "#/definitions/ApiErrorResponse"}
    query = {p["name"] for p in operation["parameters"] if p["in"] == "query"}
    if path.endswith(("runs/", "traces/", "threads/")):
        assert query == {
            "filter",
            "select",
            "order",
            "limit",
            "cursor",
            "start_time",
            "end_time",
        }
    elif path == "/tracer/public/v1/projects/":
        # The projects list pages; it has no filter, fields or time window.
        assert query == {"limit", "cursor"}
    else:
        assert query == {"select"}


# ---------------------------------------------------------------------------
# multi-root traces and sub-millisecond thread latency
# ---------------------------------------------------------------------------


@pytest.fixture
def multi_root(db, organization, workspace):
    """One trace with two root spans next to ordinary single-root traces."""

    base = timezone.now().replace(microsecond=0) - timedelta(hours=1)
    project = _project(organization, workspace, "Public Query Multi Root")
    sec = lambda n: base + timedelta(seconds=n)  # noqa: E731
    multi, single_a, single_b, single_c = (str(uuid.uuid4()) for _ in range(4))
    s_exact, s_long = str(uuid.uuid4()), str(uuid.uuid4())

    exact = _span(project, "x-root", str(uuid.uuid4()), "exact", sec(40))
    # 1500.4 ms: DateTime64(6) keeps the sub-millisecond remainder.
    exact["end_time"] = exact["start_time"] + timedelta(microseconds=1_500_400)
    exact["latency_ms"] = 1500
    exact["trace_session_id"] = s_exact

    seed_ch_spans(
        [
            # The later root sorts first under -latency and name; the detail
            # endpoint's representative is the earliest root.
            _span(project, "m-late", multi, "zz-late-root", sec(5), latency=900),
            _span(project, "m-early", multi, "aa-early-root", sec(2), latency=100),
            _span(project, "m-child", multi, "child", sec(3), parent="m-early"),
            _span(project, "a-root", single_a, "single-a", sec(0), latency=300),
            _span(project, "b-root", single_b, "single-b", sec(8), latency=50),
            _span(project, "c-root", single_c, "single-c", sec(10), latency=2000),
            exact,
            _span(
                project,
                "l-root",
                str(uuid.uuid4()),
                "long",
                sec(50),
                latency=3000,
                session=s_long,
            ),
        ]
    )
    yield SimpleNamespace(
        project=project,
        multi=multi,
        singles=(single_a, single_b, single_c),
        exact_session=s_exact,
        long_session=s_long,
    )
    truncate_ch_spans()


@pytest.mark.django_db
class TestMultiRootTraces:
    @pytest.mark.parametrize(
        "order", [None, "start_time", "-start_time", "latency", "-latency", "name"]
    )
    def test_each_trace_is_listed_once_as_its_detail_row(
        self, key_client, multi_root, order
    ):
        params = {"order": order} if order else {}
        ids, pages = _page_all(
            key_client, multi_root.project, "traces", limit=1, **params
        )

        expected = {multi_root.multi, *multi_root.singles}
        trace_ids = [i for i in ids if i in expected]
        assert len(trace_ids) == len(set(trace_ids)) == len(expected)
        assert set(trace_ids) == expected

        full = _ok(_get(key_client, multi_root.project, "traces", limit=100, **params))[
            "data"
        ]
        assert [row["id"] for row in full] == ids
        listed = next(row for row in full if row["id"] == multi_root.multi)
        detail = _ok(_get(key_client, multi_root.project, "traces", multi_root.multi))[
            "data"
        ]
        assert listed["root_run_id"] == detail["root_run_id"] == "m-early"
        assert listed["name"] == detail["name"] == "aa-early-root"
        assert listed["latency_ms"] == detail["latency_ms"] == 100
        assert listed["start_time"] == detail["start_time"]

    def test_trace_mode_filter_lists_a_matching_trace_once(
        self, key_client, multi_root
    ):
        # Trace-list semantics: a root-metric predicate matches the trace when
        # one of its roots matches (here the later 900 ms root); the trace is
        # still listed once, as its detail row.
        body = _ok(
            _get(
                key_client,
                multi_root.project,
                "traces",
                filter="gt(latency, 500)",
                limit=100,
            )
        )
        ids = _ids(body)
        assert len(ids) == len(set(ids))
        assert multi_root.multi in ids and multi_root.singles[2] in ids
        assert not {multi_root.singles[0], multi_root.singles[1]} & set(ids)
        listed = next(row for row in body["data"] if row["id"] == multi_root.multi)
        assert listed["root_run_id"] == "m-early"


@pytest.mark.django_db
class TestThreadLatencyFilter:
    @pytest.mark.parametrize(
        "expression,included",
        [
            ("eq(latency, 1500)", True),
            ("lte(latency, 1500)", True),
            ("gte(latency, 1500)", True),
            ("gt(latency, 1500)", False),
            ("lt(latency, 1500)", False),
            ("eq(latency_ms, 1500)", True),
        ],
    )
    def test_filter_matches_the_returned_whole_milliseconds(
        self, key_client, multi_root, expression, included
    ):
        detail = _ok(
            _get(key_client, multi_root.project, "threads", multi_root.exact_session)
        )["data"]
        assert detail["latency_ms"] == 1500

        body = _ok(_get(key_client, multi_root.project, "threads", filter=expression))
        ids = _ids(body)
        assert (multi_root.exact_session in ids) is included, expression
        for row in body["data"]:
            if row["id"] == multi_root.exact_session:
                assert row["latency_ms"] == 1500
