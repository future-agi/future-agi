"""Endpoint tests for the project run summary API.

``GET /tracer/project/<project_id>/run-summary/?window=24h|7d|30d`` and the
batch ``GET /tracer/project/run-summary/?project_ids=a,b&window=24h`` return,
for an Observe project and a rolling window ending now: runs (root traces),
errors (root traces whose status is an error), the error rate, root latency
p50/p95, the estimated USD total of the traces' spans and the last run time.

Spans are seeded straight into ClickHouse across two projects of the caller's
organization, an empty project, a project in another workspace of the same
organization and a project of another organization. The request clock is
frozen so window edges are exact.
"""

import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest import mock

import pytest
from rest_framework import status

from accounts.models.organization import Organization
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import User
from accounts.models.workspace import Workspace, WorkspaceMembership
from conftest import WorkspaceAwareAPIClient
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles
from tracer.services.clickhouse.v2.query_service import V2AnalyticsQueryService
from tracer.tests._ch_seed import seed_ch_spans, truncate_ch_spans
from tracer.tests.test_public_query_api import _project, _span

NOW = datetime(2026, 11, 30, 12, 0, 0, tzinfo=UTC)
DAY_START = NOW - timedelta(hours=24)
BATCH_URL = "/tracer/project/run-summary/"


def _url(project_or_id):
    project_id = getattr(project_or_id, "id", project_or_id)
    return f"/tracer/project/{project_id}/run-summary/"


def _get(client, url, **params):
    with mock.patch("django.utils.timezone.now", return_value=NOW):
        return client.get(url, params)


def _ok(response):
    assert response.status_code == status.HTTP_200_OK, response.content
    body = response.json()
    assert body["status"] is True
    return body["result"]


def _client_for(user, workspace):
    client = WorkspaceAwareAPIClient()
    client.force_authenticate(user=user)
    client.set_workspace(workspace)
    return client


def _other_org_user():
    other_org = Organization.objects.create(name="Other Run Summary Org")
    other_user = User.objects.create_user(
        email=f"rs-{uuid.uuid4().hex[:8]}@futureagi.com",
        password="testpassword123",
        name="Other User",
        organization=other_org,
        organization_role=OrganizationRoles.OWNER,
    )
    membership, _ = OrganizationMembership.no_workspace_objects.get_or_create(
        user=other_user,
        organization=other_org,
        defaults={
            "role": OrganizationRoles.OWNER,
            "level": Level.OWNER,
            "is_active": True,
        },
    )
    other_workspace = Workspace.no_workspace_objects.create(
        name="Other Workspace",
        organization=other_org,
        is_default=True,
        is_active=True,
        created_by=other_user,
    )
    WorkspaceMembership.no_workspace_objects.get_or_create(
        user=other_user,
        workspace=other_workspace,
        defaults={
            "role": "workspace_admin",
            "level": Level.OWNER,
            "is_active": True,
            "organization_membership": membership,
        },
    )
    return other_org, other_user, other_workspace


@pytest.fixture
def run_world(db, organization, user, workspace):
    """Two seeded projects, an empty one, a hidden one and a foreign one.

    ``project`` (24h): roots at NOW-1h (100 ms, OK, child spends 0.25),
    NOW-2h (200 ms, ERROR, child spends 0.5), NOW-3h (300 ms, OK, its root
    row stored twice) and exactly at the window start (1000 ms, OK). One root
    one second before the window start (5000 ms, ERROR, spends 10.0) is only
    in the 7d window. ``sibling``: one root at NOW-5h (50 ms, OK) with no
    spend, reusing the trace id of the main project's first trace.
    """

    project = _project(organization, workspace, "Run Summary")
    sibling = _project(organization, workspace, "Run Summary Sibling")
    empty = _project(organization, workspace, "Run Summary Empty")

    other_org, other_user, other_workspace = _other_org_user()
    foreign = _project(other_org, other_workspace, "Foreign")
    hidden_workspace = Workspace.no_workspace_objects.create(
        name="Hidden Workspace",
        organization=organization,
        is_default=False,
        is_active=True,
        created_by=user,
    )
    hidden = _project(organization, hidden_workspace, "Hidden")

    t1, t2, t3, t4, t_out = (str(uuid.uuid4()) for _ in range(5))
    f1, f2, h1 = (str(uuid.uuid4()) for _ in range(3))
    hours = lambda n: NOW - timedelta(hours=n)  # noqa: E731
    later = lambda base, n: base + timedelta(seconds=n)  # noqa: E731

    spans = [
        _span(project, "t1-root", t1, "agent", hours(1), latency=100),
        _span(
            project,
            "t1-llm",
            t1,
            "llm",
            later(hours(1), 1),
            parent="t1-root",
            kind="llm",
            cost=0.25,
        ),
        _span(project, "t2-root", t2, "agent", hours(2), latency=200, status="ERROR"),
        _span(
            project,
            "t2-llm",
            t2,
            "llm",
            later(hours(2), 1),
            parent="t2-root",
            kind="llm",
            cost=0.5,
        ),
        _span(project, "t3-root", t3, "agent", hours(3), latency=300),
        _span(project, "t4-root", t4, "agent", DAY_START, latency=1000),
        _span(
            project,
            "out-root",
            t_out,
            "agent",
            DAY_START - timedelta(seconds=1),
            latency=5000,
            status="ERROR",
        ),
        _span(
            project,
            "out-llm",
            t_out,
            "llm",
            DAY_START,
            parent="out-root",
            kind="llm",
            cost=10.0,
        ),
        # Same trace id as the main project's first trace: must not pool.
        _span(sibling, "s1-root", t1, "agent", hours(5), latency=50),
        # Other organization and hidden workspace: never in the caller's view.
        _span(foreign, "f1-root", f1, "agent", hours(1), latency=700, cost=3.0),
        _span(foreign, "f2-root", f2, "agent", hours(2), latency=900, status="ERROR"),
        _span(hidden, "h1-root", h1, "agent", hours(1), latency=800, cost=8.0),
    ]
    seed_ch_spans(spans)
    # A second stored row for the same root (a ReplacingMergeTree duplicate
    # until a merge): still one run.
    seed_ch_spans([_span(project, "t3-root", t3, "agent", hours(3), latency=300)])
    yield SimpleNamespace(
        project=project,
        sibling=sibling,
        empty=empty,
        foreign=foreign,
        hidden=hidden,
        other_user=other_user,
        other_workspace=other_workspace,
    )
    truncate_ch_spans()


@pytest.mark.django_db
class TestSingleProject:
    def test_counts_rate_latency_estimated_spend_and_last_run(
        self, auth_client, run_world
    ):
        body = _ok(_get(auth_client, _url(run_world.project), window="24h"))

        assert body == {
            "project_id": str(run_world.project.id),
            "window": "24h",
            "window_start": "2026-11-29T12:00:00Z",
            "window_end": "2026-11-30T12:00:00Z",
            "runs": 4,
            "errors": 1,
            "error_rate": 0.25,
            "latency_ms": {"p50": 300, "p95": 1000},
            "cost": {"estimated_usd": 0.75, "source": "traces"},
            "last_run_at": "2026-11-30T11:00:00Z",
        }

    def test_default_window_is_24h(self, auth_client, run_world):
        body = _ok(_get(auth_client, _url(run_world.project)))

        assert body["window"] == "24h"
        assert body["window_start"] == "2026-11-29T12:00:00Z"
        assert body["runs"] == 4

    def test_trace_exactly_at_window_start_is_in_and_one_before_is_out(
        self, auth_client, run_world
    ):
        day = _ok(_get(auth_client, _url(run_world.project), window="24h"))
        week = _ok(_get(auth_client, _url(run_world.project), window="7d"))

        # The root at DAY_START counts in 24h; the root one second earlier
        # (and its 10.0 usd child) only in 7d.
        assert day["runs"] == 4
        assert week["runs"] == 5
        assert week["errors"] == 2
        assert week["error_rate"] == 0.4
        assert week["latency_ms"] == {"p50": 300, "p95": 5000}
        assert week["cost"] == {"estimated_usd": 10.75, "source": "traces"}
        assert week["window_start"] == "2026-11-23T12:00:00Z"

    def test_thirty_day_window(self, auth_client, run_world):
        body = _ok(_get(auth_client, _url(run_world.project), window="30d"))

        assert body["window"] == "30d"
        assert body["window_start"] == "2026-10-31T12:00:00Z"
        assert body["runs"] == 5

    def test_estimated_spend_is_null_when_no_span_carries_usd(
        self, auth_client, run_world
    ):
        body = _ok(_get(auth_client, _url(run_world.sibling), window="24h"))

        assert body["runs"] == 1
        assert body["errors"] == 0
        assert body["error_rate"] == 0.0
        assert body["latency_ms"] == {"p50": 50, "p95": 50}
        assert body["cost"] is None
        assert body["last_run_at"] == "2026-11-30T07:00:00Z"

    def test_project_without_runs_has_null_rate_latency_spend_and_last_run(
        self, auth_client, run_world
    ):
        body = _ok(_get(auth_client, _url(run_world.empty), window="7d"))

        assert body == {
            "project_id": str(run_world.empty.id),
            "window": "7d",
            "window_start": "2026-11-23T12:00:00Z",
            "window_end": "2026-11-30T12:00:00Z",
            "runs": 0,
            "errors": 0,
            "error_rate": None,
            "latency_ms": None,
            "cost": None,
            "last_run_at": None,
        }

    def test_empty_window_response_validates_against_the_response_serializers(
        self, auth_client, run_world
    ):
        from tracer.serializers.run_summary import (
            RunSummaryBatchResponseSerializer,
            RunSummaryResponseSerializer,
        )

        single = _get(auth_client, _url(run_world.empty), window="7d").json()
        assert single["result"]["runs"] == 0
        assert single["result"]["errors"] == 0
        for key in ("error_rate", "latency_ms", "cost", "last_run_at"):
            assert single["result"][key] is None
        serializer = RunSummaryResponseSerializer(data=single)
        assert serializer.is_valid(), serializer.errors

        batch = _get(
            auth_client,
            BATCH_URL,
            project_ids=str(run_world.empty.id),
            window="7d",
        ).json()
        assert batch["result"]["items"][0]["runs"] == 0
        serializer = RunSummaryBatchResponseSerializer(data=batch)
        assert serializer.is_valid(), serializer.errors

    def test_latency_with_null_percentiles_validates(self):
        from tracer.serializers.run_summary import RunSummaryLatencySerializer

        serializer = RunSummaryLatencySerializer(data={"p50": None, "p95": None})
        assert serializer.is_valid(), serializer.errors

    @pytest.mark.parametrize("window", ["12h", "1d", "24H", "", " 7d", "24h "])
    def test_invalid_window_is_400(self, auth_client, run_world, window):
        response = _get(auth_client, _url(run_world.project), window=window)

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert response.json()["code"] == "invalid_window"

    def test_out_of_scope_project_is_404_like_a_missing_one(
        self, auth_client, run_world
    ):
        missing = _get(auth_client, _url(uuid.uuid4()), window="24h")
        foreign = _get(auth_client, _url(run_world.foreign), window="24h")
        hidden = _get(auth_client, _url(run_world.hidden), window="24h")

        assert missing.status_code == status.HTTP_404_NOT_FOUND
        assert foreign.status_code == status.HTTP_404_NOT_FOUND
        assert hidden.status_code == status.HTTP_404_NOT_FOUND
        assert foreign.json() == missing.json()
        assert hidden.json() == missing.json()
        assert missing.json()["code"] == "not_found"

    def test_other_organization_reads_only_its_own_project(self, run_world):
        client = _client_for(run_world.other_user, run_world.other_workspace)
        try:
            body = _ok(_get(client, _url(run_world.foreign), window="24h"))
            own_view_of_main = _get(client, _url(run_world.project), window="24h")
        finally:
            client.stop_workspace_injection()

        assert body["runs"] == 2
        assert body["errors"] == 1
        assert body["error_rate"] == 0.5
        assert body["latency_ms"] == {"p50": 900, "p95": 900}
        assert body["cost"] == {"estimated_usd": 3.0, "source": "traces"}
        assert body["last_run_at"] == "2026-11-30T11:00:00Z"
        assert own_view_of_main.status_code == status.HTTP_404_NOT_FOUND

    def test_unauthenticated_is_refused(self, api_client, run_world):
        response = _get(api_client, _url(run_world.project), window="24h")

        assert response.status_code in (
            status.HTTP_401_UNAUTHORIZED,
            status.HTTP_403_FORBIDDEN,
        )


@pytest.mark.django_db
class TestBatch:
    def test_items_follow_request_order_and_omit_out_of_scope_ids(
        self, auth_client, run_world
    ):
        ids = [
            run_world.sibling.id,
            run_world.foreign.id,
            run_world.project.id,
            uuid.uuid4(),
            run_world.hidden.id,
            run_world.empty.id,
        ]
        body = _ok(
            _get(
                auth_client,
                BATCH_URL,
                project_ids=",".join(str(i) for i in ids),
                window="24h",
            )
        )

        assert body["window"] == "24h"
        assert [item["project_id"] for item in body["items"]] == [
            str(run_world.sibling.id),
            str(run_world.project.id),
            str(run_world.empty.id),
        ]
        single = _ok(_get(auth_client, _url(run_world.project), window="24h"))
        assert body["items"][1] == single
        assert body["items"][0]["runs"] == 1
        assert body["items"][0]["cost"] is None
        assert body["items"][2]["runs"] == 0
        assert body["items"][2]["error_rate"] is None
        assert body["items"][2]["latency_ms"] is None

    def test_batch_issues_one_clickhouse_query(self, auth_client, run_world):
        original = V2AnalyticsQueryService.execute_ch_query
        with mock.patch.object(
            V2AnalyticsQueryService,
            "execute_ch_query",
            autospec=True,
            side_effect=original,
        ) as execute:
            body = _ok(
                _get(
                    auth_client,
                    BATCH_URL,
                    project_ids=",".join(
                        str(p.id)
                        for p in (run_world.project, run_world.sibling, run_world.empty)
                    ),
                    window="7d",
                )
            )

        assert execute.call_count == 1
        sql = execute.call_args.args[1]
        assert "project_id IN %(project_ids)s" in sql
        assert "GROUP BY project_id" in sql
        assert len(body["items"]) == 3
        assert body["items"][0]["runs"] == 5

    def test_more_than_fifty_ids_is_400(self, auth_client, run_world):
        ids = ",".join(str(uuid.uuid4()) for _ in range(51))
        response = _get(auth_client, BATCH_URL, project_ids=ids, window="24h")

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert response.json()["code"] == "too_many_projects"

    def test_fifty_ids_are_accepted(self, auth_client, run_world):
        ids = [str(run_world.project.id)] + [str(uuid.uuid4()) for _ in range(49)]
        body = _ok(
            _get(auth_client, BATCH_URL, project_ids=",".join(ids), window="24h")
        )

        assert [item["project_id"] for item in body["items"]] == [
            str(run_world.project.id)
        ]

    def test_invalid_window_is_400(self, auth_client, run_world):
        response = _get(
            auth_client,
            BATCH_URL,
            project_ids=str(run_world.project.id),
            window="90d",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert response.json()["code"] == "invalid_window"

    def test_only_out_of_scope_ids_return_no_items_without_a_query(
        self, auth_client, run_world
    ):
        with mock.patch.object(
            V2AnalyticsQueryService, "execute_ch_query", autospec=True
        ) as execute:
            body = _ok(
                _get(
                    auth_client,
                    BATCH_URL,
                    project_ids=f"{run_world.foreign.id},{run_world.hidden.id},not-a-uuid",
                    window="24h",
                )
            )

        assert body == {"window": "24h", "items": []}
        assert execute.call_count == 0

    def test_other_organization_batch_sees_only_its_project(self, run_world):
        client = _client_for(run_world.other_user, run_world.other_workspace)
        try:
            body = _ok(
                _get(
                    client,
                    BATCH_URL,
                    project_ids=f"{run_world.project.id},{run_world.foreign.id}",
                    window="24h",
                )
            )
        finally:
            client.stop_workspace_injection()

        assert [item["project_id"] for item in body["items"]] == [
            str(run_world.foreign.id)
        ]
        assert body["items"][0]["runs"] == 2
        assert body["items"][0]["cost"] == {"estimated_usd": 3.0, "source": "traces"}


@pytest.fixture
def rules_world(db, organization, workspace):
    """Error and estimated-spend rules on one project (24h window).

    Root A (NOW-1h, 400 ms) has the status "failed" in lower case. Root B
    (NOW-2h, 600 ms) is OK with an ERROR child, an additive child spending
    0.125 and a summary child (fi.usage.contribution = none) spending 5.0.
    """

    project = _project(organization, workspace, "Run Summary Rules")
    trace_a, trace_b = str(uuid.uuid4()), str(uuid.uuid4())
    start_a = NOW - timedelta(hours=1)
    start_b = NOW - timedelta(hours=2)
    summary = _span(
        project,
        "b-summary",
        trace_b,
        "summary",
        start_b + timedelta(seconds=3),
        parent="b-root",
        kind="llm",
        cost=5.0,
        attributes={"fi.usage.contribution": "none"},
    )
    summary["attrs_string"] = {"fi.usage.contribution": "none"}
    seed_ch_spans(
        [
            _span(
                project,
                "a-root",
                trace_a,
                "agent",
                start_a,
                latency=400,
                status="failed",
            ),
            _span(project, "b-root", trace_b, "agent", start_b, latency=600),
            _span(
                project,
                "b-tool",
                trace_b,
                "tool",
                start_b + timedelta(seconds=1),
                parent="b-root",
                kind="tool",
                status="ERROR",
            ),
            _span(
                project,
                "b-llm",
                trace_b,
                "llm",
                start_b + timedelta(seconds=2),
                parent="b-root",
                kind="llm",
                cost=0.125,
            ),
            summary,
        ]
    )
    yield project
    truncate_ch_spans()


@pytest.mark.django_db
class TestRunRules:
    def test_root_status_decides_errors_case_insensitively(
        self, auth_client, rules_world
    ):
        body = _ok(_get(auth_client, _url(rules_world), window="24h"))

        # "failed" on root A is an error; root B is OK although a child errored.
        assert body["runs"] == 2
        assert body["errors"] == 1
        assert body["error_rate"] == 0.5
        assert body["latency_ms"] == {"p50": 600, "p95": 600}
        assert body["last_run_at"] == "2026-11-30T11:00:00Z"

    def test_summary_spans_are_left_out_of_the_usd_total(
        self, auth_client, rules_world
    ):
        body = _ok(_get(auth_client, _url(rules_world), window="24h"))

        assert body["cost"] == {"estimated_usd": 0.125, "source": "traces"}

    def test_batch_without_project_ids_returns_no_items_without_a_query(
        self, auth_client, rules_world
    ):
        with mock.patch.object(
            V2AnalyticsQueryService, "execute_ch_query", autospec=True
        ) as execute:
            missing = _ok(_get(auth_client, BATCH_URL, window="7d"))
            empty = _ok(_get(auth_client, BATCH_URL, project_ids=" , ", window="7d"))

        assert missing == {"window": "7d", "items": []}
        assert empty == {"window": "7d", "items": []}
        assert execute.call_count == 0
