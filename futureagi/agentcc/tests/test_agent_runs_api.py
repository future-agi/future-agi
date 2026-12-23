"""The agent runs API: every run of a period in pages, and one run in full."""

from datetime import UTC, datetime, timedelta

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from accounts.models import Organization
from accounts.models.workspace import Workspace
from agentcc.models import AgentccRequestLog
from conftest import WorkspaceAwareAPIClient

T0 = datetime(2026, 12, 1, 12, tzinfo=UTC)
RUNS = "/agentcc/agent-runs/"
SUMMARY = "/agentcc/agent-runs/summary/"
PERIOD = {"started_after": (T0 - timedelta(days=2)).isoformat()}

pytestmark = [pytest.mark.integration, pytest.mark.api]


def _logs(organization, run_id, count=1, *, seconds=0, unpriced=False, **fields):
    """``count`` calls of a run, one a second from ``seconds`` after T0."""
    values = {
        "model": "gpt-4o",
        "provider": "openai",
        "status_code": 200,
        "latency_ms": 100,
        "total_tokens": 10,
        "cost": "0.1",
        "metadata": {},
    } | fields
    if unpriced:
        values |= {"cost": "0", "metadata": {"cost_source": "unpriced"}}
    first = values.pop("started_at", T0 + timedelta(seconds=seconds))
    # In bulk, as ingestion does: a single save would set the current workspace.
    AgentccRequestLog.no_workspace_objects.bulk_create(
        AgentccRequestLog(
            organization=organization,
            agent_run_id=run_id,
            started_at=first + timedelta(seconds=number),
            **values,
        )
        for number in range(count)
    )


def _runs(client, **params):
    response = client.get(RUNS, PERIOD | params)
    assert response.status_code == 200, response.json()
    return response.json()


def _ids(body):
    return [run["run_id"] for run in body["results"]]


@pytest.mark.django_db
class TestAgentRunList:
    def test_a_busy_run_leaves_the_other_runs_in_the_list(
        self, auth_client, organization
    ):
        for number in range(3):
            _logs(organization, f"small-{number}", 2, seconds=number)
        _logs(organization, "busy", 450, seconds=100)

        body = _runs(auth_client)

        assert body["count"] == 4
        assert _ids(body) == ["busy", "small-2", "small-1", "small-0"]
        assert body["results"][0]["request_count"] == 450

    def test_pages_hold_every_run_once(self, auth_client, organization):
        # Stored together, so only the id decides their order.
        for number in range(7):
            _logs(organization, f"run-{number}")

        pages = [_runs(auth_client, limit=3, page=page) for page in (1, 2, 3)]

        assert [_ids(page) for page in pages] == [
            ["run-0", "run-1", "run-2"],
            ["run-3", "run-4", "run-5"],
            ["run-6"],
        ]
        assert {page["count"] for page in pages} == {7}

    def test_a_page_past_the_end_is_empty_and_keeps_the_count(
        self, auth_client, organization
    ):
        _logs(organization, "run-1")
        body = _runs(auth_client, page=9)
        assert (body["count"], body["results"]) == (1, [])

    def test_a_page_reads_the_same_number_of_queries_for_any_run(
        self, auth_client, organization
    ):
        _logs(organization, "run-0")
        with CaptureQueriesContext(connection) as one:
            _runs(auth_client)
        for number in range(1, 9):
            _logs(organization, f"run-{number}", 3)
        with CaptureQueriesContext(connection) as many:
            assert len(_ids(_runs(auth_client))) == 9
        assert len(many) == len(one)

    def test_a_run_adds_up_its_calls(self, auth_client, organization):
        _logs(
            organization,
            "run-1",
            agent_id=None,
            agent_step="plan",
            agent_workflow="triage",
            agent_env="prod",
        )
        _logs(
            organization,
            "run-1",
            seconds=1,
            agent_id="support-agent",
            agent_step="act",
            model="gpt-4o-mini",
            unpriced=True,
        )
        _logs(
            organization,
            "run-1",
            seconds=2,
            agent_id="helper-agent",
            agent_step="plan",
            agent_parent_run_id="run-0",
            status_code=502,
            is_error=True,
            latency_ms=2500,
        )
        # The caller stopped this one, which is not an error.
        _logs(organization, "run-1", seconds=3, status_code=499, latency_ms=10)

        [run] = _runs(auth_client)["results"]

        assert run == {
            "run_id": "run-1",
            "agent_id": "support-agent",
            "workflow": "triage",
            "env": "prod",
            "framework": "",
            "parent_run_id": "run-0",
            "root_run_id": "",
            "steps": ["plan", "act"],
            "models": ["gpt-4o", "gpt-4o-mini"],
            "request_count": 4,
            "error_count": 1,
            "unpriced_request_count": 1,
            "total_cost": "0.300000",
            "total_tokens": 40,
            "total_latency_ms": 2710,
            "first_request_at": "2026-12-01T12:00:00Z",
            "last_request_at": "2026-12-01T12:00:03Z",
            "duration_ms": 4500,
        }

    def test_a_run_without_a_known_price_has_no_cost(self, auth_client, organization):
        _logs(organization, "run-1", 2, unpriced=True)
        [run] = _runs(auth_client)["results"]
        assert (run["total_cost"], run["unpriced_request_count"]) == (None, 2)

    def test_the_period_limits_the_runs_and_their_totals(
        self, auth_client, organization
    ):
        _logs(organization, "older", started_at=T0 - timedelta(days=5))
        _logs(organization, "across", started_at=T0 - timedelta(days=5))
        _logs(organization, "across", 2)
        _logs(organization, "later", started_at=T0 + timedelta(days=1))

        body = _runs(auth_client, started_before=(T0 + timedelta(hours=1)).isoformat())

        assert [(r["run_id"], r["request_count"]) for r in body["results"]] == [
            ("across", 2)
        ]

    def test_the_last_seven_days_are_the_default_period(
        self, auth_client, organization
    ):
        now = timezone.now()
        _logs(organization, "recent", started_at=now - timedelta(days=6))
        _logs(organization, "old", started_at=now - timedelta(days=8))
        response = auth_client.get(RUNS)
        assert _ids(response.json()) == ["recent"]

    @pytest.mark.parametrize(
        "text", ["RUN-7", "checkout", "nightly", "summar", "claude"]
    )
    def test_search_finds_a_run_by_any_call_and_keeps_its_totals(
        self, auth_client, organization, text
    ):
        _logs(organization, "other-run", 2, agent_id="triage-agent")
        _logs(organization, "run-7", 3, agent_id="checkout-agent")
        _logs(
            organization,
            "run-7",
            seconds=9,
            agent_workflow="nightly",
            agent_step="summarize",
            model="claude-haiku",
        )
        body = _runs(auth_client, search=text)
        assert body["count"] == 1
        assert [(r["run_id"], r["request_count"]) for r in body["results"]] == [
            ("run-7", 4)
        ]

    def test_search_takes_wildcards_as_text(self, auth_client, organization):
        _logs(organization, "run-1")
        assert _runs(auth_client, search="%")["count"] == 0

    @pytest.mark.parametrize(
        ("ordering", "expected"),
        [
            ("-last_request_at", ["c", "b", "a", "free"]),
            ("last_request_at", ["free", "a", "b", "c"]),
            ("-request_count", ["a", "b", "c", "free"]),
            ("-error_count", ["b", "a", "c", "free"]),
            # An unknown cost is last both ways.
            ("-total_cost", ["c", "a", "b", "free"]),
            ("total_cost", ["b", "a", "c", "free"]),
            ("-total_tokens", ["b", "a", "c", "free"]),
            ("-duration", ["b", "a", "c", "free"]),
            ("agent_id", ["c", "a", "b", "free"]),
        ],
    )
    def test_the_server_sorts_across_pages(
        self, auth_client, organization, ordering, expected
    ):
        _logs(organization, "free", unpriced=True, total_tokens=0, latency_ms=0)
        _logs(organization, "a", 3, seconds=10, latency_ms=10, agent_id="m-agent")
        _logs(
            organization,
            "b",
            2,
            seconds=20,
            is_error=True,
            total_tokens=99,
            latency_ms=60000,
            agent_id="z-agent",
        )
        _logs(
            organization, "c", seconds=30, cost="5", latency_ms=20, agent_id="b-agent"
        )

        pages = [
            _runs(auth_client, ordering=ordering, limit=2, page=page) for page in (1, 2)
        ]
        assert _ids(pages[0]) + _ids(pages[1]) == expected

    @pytest.mark.parametrize(
        "params", [{"ordering": "secret"}, {"page": 0}, {"started_after": "soon"}]
    )
    def test_a_wrong_parameter_is_refused(self, auth_client, params):
        assert auth_client.get(RUNS, params).status_code == 400

    def test_only_requests_the_user_sees_in_logs_count(self, auth_client, organization):
        other = Organization.objects.create(name="Other organization")
        _logs(organization, "run-1", 2)
        _logs(organization, "run-1", deleted=True)
        _logs(organization, "deleted", deleted=True)
        _logs(organization, None)
        _logs(organization, "")
        _logs(other, "run-1", 5)
        _logs(other, "foreign")

        body = _runs(auth_client)

        assert [(r["run_id"], r["request_count"]) for r in body["results"]] == [
            ("run-1", 2)
        ]
        assert auth_client.get(SUMMARY, {"run_id": "foreign"}).status_code == 404
        summary = auth_client.get(SUMMARY, {"run_id": "run-1"}).json()["result"]
        assert summary["request_count"] == 2

    def test_an_owner_sees_organization_runs_from_any_workspace(
        self, organization, user
    ):
        second = Workspace.objects.create(
            name="Second workspace", organization=organization, created_by=user
        )
        _logs(organization, "run-1")
        client = WorkspaceAwareAPIClient()
        client.force_authenticate(user=user)
        client.set_workspace(second)
        try:
            assert _ids(_runs(client)) == ["run-1"]
        finally:
            client.stop_workspace_injection()

    def test_signing_in_is_required(self, api_client):
        assert api_client.get(RUNS).status_code in (401, 403)
        assert api_client.get(SUMMARY, {"run_id": "x"}).status_code in (401, 403)


@pytest.mark.django_db
class TestAgentRunSummary:
    def test_a_summary_covers_every_call_of_the_run(self, auth_client, organization):
        _logs(organization, "run/old 7", 300, agent_step="plan")
        _logs(organization, "run/old 7", 150, seconds=300, agent_step="act")
        _logs(organization, "other")

        run = auth_client.get(SUMMARY, {"run_id": "run/old 7"}).json()["result"]

        assert run["request_count"] == 450
        assert run["total_cost"] == "45.000000"
        assert run["duration_ms"] == 449_100
        assert [(s["key"], s["request_count"]) for s in run["by_step"]] == [
            ("plan", 300),
            ("act", 150),
        ]
        assert [(m["key"], m["total_tokens"]) for m in run["by_model"]] == [
            ("gpt-4o", 4500)
        ]

    def test_the_period_does_not_limit_a_summary(self, auth_client, organization):
        _logs(organization, "run-1", started_at=T0 - timedelta(days=300))
        response = auth_client.get(SUMMARY, {"run_id": "run-1"})
        assert response.json()["result"]["request_count"] == 1

    def test_calls_without_a_step_or_model_have_their_own_group(
        self, auth_client, organization
    ):
        _logs(organization, "run-1", agent_step=None, model="")
        _logs(organization, "run-1", seconds=1, agent_step="", model="")
        # A refused tool call never reached a model.
        _logs(
            organization,
            "run-1",
            seconds=2,
            agent_step="act",
            model="",
            error_category="denied",
            is_error=True,
        )
        run = auth_client.get(SUMMARY, {"run_id": "run-1"}).json()["result"]
        assert [(s["key"], s["request_count"]) for s in run["by_step"]] == [
            ("", 2),
            ("act", 1),
        ]
        assert [(m["key"], m["request_count"]) for m in run["by_model"]] == [("", 2)]
        assert run["error_count"] == 1

    def test_an_unknown_run_is_not_found(self, auth_client):
        assert auth_client.get(SUMMARY, {"run_id": "nope"}).status_code == 404
        assert auth_client.get(SUMMARY).status_code == 400
