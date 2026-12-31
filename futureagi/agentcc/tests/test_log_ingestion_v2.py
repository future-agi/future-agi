"""Log entry v2 fields and outcome events from the gateway's log webhook.

The gateway sends log-entry-v2 (agent, routing, billing, token and attempt
fields next to the v1 ones) and, in the same batch, outcome events (records
with kind "outcome" that name their org at the top level). The request
explorer reads the v2 fields from the request log, and an outcome event must
be stored under its own org rather than dropped as a request with no org.
"""

from datetime import UTC, datetime, timedelta
from unittest.mock import patch

import pytest
from structlog.testing import capture_logs

from accounts.models import Organization
from agentcc.models import AgentccAPIKey, AgentccRequestLog, AgentccRequestOutcome
from agentcc.services.log_ingestion import ingest_request_logs
from agentcc.services.retention import _delete_expired_request_logs_for_org
from ee.usage.schemas.event_types import BillingEventType

TS_MS = 1_793_000_000_000


def _entry(request_id, organization, **fields):
    return {
        "request_id": request_id,
        "timestamp": "2026-10-20T09:00:00Z",
        "model": "gpt-4o-mini",
        "provider": "openai",
        "prompt_tokens": 120,
        "completion_tokens": 30,
        "total_tokens": 150,
        "status_code": 200,
        "auth_key_id": "key-v2",
        "metadata": {"org_id": str(organization.id)},
        **fields,
    }


def _v2_fields(**overrides):
    fields = {
        "generation_id": "gen-1",
        "attempt_count": 2,
        "cached_tokens": 40,
        "cache_write_tokens": 5,
        "reasoning_tokens": 7,
        "billing_mode": "byok",
        "credential_type": "byok",
        "cost_source": "catalog",
        "served_upstream_provider": "openai",
        "content_mode": "full",
        "agent": {
            "framework": "langgraph",
            "agent_id": "support-bot",
            "agent_version": "v3",
            "run_id": "run-1",
            "parent_run_id": "run-0",
            "root_run_id": "run-root",
            "task_id": "task-9",
            "workflow": "triage",
            "step": "plan",
            "step_source": "header",
            "turn": 4,
            "env": "prod",
            "budget_scope": "team:support",
            "identity_source": "header",
        },
        "routing": {
            "policy_version": "7",
            "policy_variant": "candidate",
            "catalog_snapshot_id": "snap-1",
        },
        "app": {"title": "Support", "referer": "https://example.test"},
        "end_user": "end-user-1",
        "tags": ["team:support", "", 3],
    }
    fields.update(overrides)
    return fields


def _outcome_event(organization, **fields):
    return {
        "kind": "outcome",
        "event_id": "6f1c1f0e-1d7a-5b6e-9c1a-0f2b3c4d5e6f",
        "org_id": str(organization.id),
        "generation_id": "gen-1",
        "outcome": "bad",
        "source": "feedback",
        "score": 0.25,
        "agent_run_id": "run-1",
        "agent_id": "support-bot",
        "agent_step": "plan",
        "model": "gpt-4o-mini",
        "ts_ms": TS_MS,
        **fields,
    }


def _row(request_id):
    return AgentccRequestLog.no_workspace_objects.get(request_id=request_id)


def _metered_requests(mock_emit):
    return sum(
        call.args[0].amount
        for call in mock_emit.call_args_list
        if call.args[0].event_type == BillingEventType.GATEWAY_REQUEST
    )


@pytest.fixture
def key(organization):
    return AgentccAPIKey.objects.create(
        gateway_key_id="key-v2", name="v2", organization=organization
    )


@pytest.fixture
def storage_off(organization):
    from ee.usage.models.usage import PlanChoices, PlanEntitlement

    PlanEntitlement.objects.create(
        organization=organization,
        plan=PlanChoices.FREE,
        feature="gateway_log_storage_mode",
        value_bool=False,
        value_int=0,
    )


@pytest.mark.integration
@pytest.mark.usefixtures("key")
class TestLogEntryV2Columns:
    def test_a_v2_entry_fills_the_v2_columns(self, organization):
        ingest_request_logs(
            [
                _entry(
                    "req-v2",
                    organization,
                    status_code=429,
                    is_error=True,
                    error_code="budget_exceeded",
                    error_source="gateway",
                    error_category="budget",
                    **_v2_fields(),
                )
            ]
        )

        row = _row("req-v2")
        assert (row.error_code, row.error_source, row.error_category) == (
            "budget_exceeded",
            "gateway",
            "budget",
        )
        assert row.generation_id == "gen-1"
        assert row.attempt_count == 2
        assert (row.cached_tokens, row.cache_write_tokens, row.reasoning_tokens) == (
            40,
            5,
            7,
        )
        assert (row.billing_mode, row.credential_type, row.cost_source) == (
            "byok",
            "byok",
            "catalog",
        )
        assert row.served_upstream_provider == "openai"
        assert row.content_mode == "full"
        assert row.agent_framework == "langgraph"
        assert row.agent_id == "support-bot"
        assert row.agent_version == "v3"
        assert (row.agent_run_id, row.agent_parent_run_id, row.agent_root_run_id) == (
            "run-1",
            "run-0",
            "run-root",
        )
        assert (row.agent_task_id, row.agent_workflow) == ("task-9", "triage")
        assert (row.agent_step, row.agent_step_source, row.agent_turn) == (
            "plan",
            "header",
            4,
        )
        assert (row.agent_env, row.budget_scope, row.agent_identity_source) == (
            "prod",
            "team:support",
            "header",
        )
        assert (row.policy_version, row.policy_variant, row.catalog_snapshot_id) == (
            "7",
            "candidate",
            "snap-1",
        )
        assert (row.app_title, row.app_referer, row.end_user) == (
            "Support",
            "https://example.test",
            "end-user-1",
        )
        assert row.tags == ["team:support"]
        # A v2 entry omits a false usage_estimated and routing.auto.
        assert row.usage_estimated is False
        assert row.auto_routed is False
        # The budget refusal code stays in metadata for the daily cap reader.
        assert row.metadata["error_code"] == "budget_exceeded"

    def test_a_v1_entry_leaves_the_v2_columns_unreported(self, organization):
        ingest_request_logs([_entry("req-v1", organization)])

        row = _row("req-v1")
        assert row.generation_id is None
        assert row.agent_run_id is None
        assert row.billing_mode is None
        assert row.usage_estimated is None
        assert row.auto_routed is None
        assert row.error_code is None
        assert row.attempt_count == 1

    def test_a_v1_entry_takes_billing_from_its_metadata(self, organization):
        entry = _entry("req-v1-meta", organization)
        entry["metadata"].update(
            {
                "billing_mode": "managed",
                "cost_source": "catalog",
                "auto_decision": "cheapest",
                "usage_estimated": "true",
            }
        )
        ingest_request_logs([entry])

        row = _row("req-v1-meta")
        assert (row.billing_mode, row.cost_source) == ("managed", "catalog")
        assert row.auto_routed is True
        assert row.usage_estimated is True

    def test_v2_fields_do_not_change_the_billed_cost(self, organization):
        v1 = _entry("req-cost-v1", organization, cost=0.5)
        v2 = _entry(
            "req-cost-v2",
            organization,
            cost=0.5,
            **_v2_fields(cost_upstream=0.1, cost_markup=0.4, cost_landed=0.05),
        )
        ingest_request_logs([v1, v2])

        # Dev's own pricing decides the cost; the v2 amounts are not stored.
        assert _row("req-cost-v2").cost == _row("req-cost-v1").cost
        assert not hasattr(_row("req-cost-v2"), "cost_markup")

    def test_a_v2_cache_hit_without_attempts_made_none(self, organization):
        entry = _entry("req-hit", organization, cache_hit=True, generation_id="g-hit")
        ingest_request_logs([entry])

        assert _row("req-hit").attempt_count == 0

    def test_attempts_without_a_count_are_counted(self, organization):
        entry = _entry(
            "req-attempts",
            organization,
            generation_id="g-att",
            attempts=[{"attempt_id": "a1"}, {"attempt_id": "a2"}, {"attempt_id": "a3"}],
        )
        ingest_request_logs([entry])

        assert _row("req-attempts").attempt_count == 3

    def test_unknown_error_source_and_category_are_not_stored(self, organization):
        ingest_request_logs(
            [
                _entry(
                    "req-odd",
                    organization,
                    error_source="somebody",
                    error_category="denied",
                )
            ]
        )

        row = _row("req-odd")
        assert row.error_source is None
        assert row.error_category is None

    @patch("ee.usage.services.emitter.emit")
    @patch("ee.usage.deployment.DeploymentMode.is_oss", return_value=False)
    def test_an_oversized_v2_value_still_stores_and_meters_the_row(
        self, _mock_is_oss, mock_emit, organization
    ):
        entry = _entry(
            "req-big",
            organization,
            **_v2_fields(
                generation_id="g" * 500,
                agent={"run_id": "r" * 500, "step": "s" * 500, "turn": 10**12},
                app={"title": "t" * 500},
                attempt_count=10**9,
            ),
        )

        assert ingest_request_logs([entry]) == 1

        row = _row("req-big")
        # Identifiers that do not fit are left out, never cut.
        assert row.generation_id is None
        assert row.agent_run_id is None
        assert row.agent_step is None
        assert row.agent_turn is None
        assert row.attempt_count == 1
        # Display text is shortened to its column.
        assert row.app_title == "t" * 128
        assert _metered_requests(mock_emit) == 1

    def test_malformed_v2_values_are_ignored(self, organization):
        entry = _entry(
            "req-malformed",
            organization,
            generation_id={"not": "text"},
            agent=["not", "an", "object"],
            routing="nope",
            cached_tokens=-5,
            reasoning_tokens="many",
            usage_estimated="yes",
            tags="team:support",
        )

        assert ingest_request_logs([entry]) == 1

        row = _row("req-malformed")
        assert row.generation_id is None
        assert row.agent_run_id is None
        assert row.policy_variant is None
        assert row.cached_tokens is None
        assert row.reasoning_tokens is None
        assert row.usage_estimated is False
        assert row.tags is None

    @pytest.mark.parametrize("bad", ["a\x00b", "a\ud800b"])
    @patch("ee.usage.services.emitter.emit")
    @patch("ee.usage.deployment.DeploymentMode.is_oss", return_value=False)
    def test_text_postgres_refuses_never_drops_the_row(
        self, _mock_is_oss, mock_emit, organization, bad
    ):
        entry = _entry(
            "req-unstorable",
            organization,
            **_v2_fields(end_user=bad, agent={"run_id": bad}, tags=[bad, "ok"]),
        )

        assert ingest_request_logs([entry]) == 1

        row = _row("req-unstorable")
        assert row.end_user is None
        assert row.agent_run_id is None
        assert row.tags == ["ok"]
        assert row.generation_id == "gen-1"
        assert _metered_requests(mock_emit) == 1


@pytest.mark.integration
class TestOutcomeEvents:
    def test_an_outcome_event_is_stored_under_its_top_level_org(self, organization):
        with capture_logs() as logs:
            count = ingest_request_logs([_outcome_event(organization)])

        assert count == 0
        assert not AgentccRequestLog.no_workspace_objects.exists()
        outcome = AgentccRequestOutcome.objects.get()
        assert outcome.organization_id == organization.id
        assert outcome.request_id == "gen-1"
        assert (outcome.outcome, outcome.source) == ("bad", "feedback")
        assert outcome.score == 0.25
        assert (outcome.agent_run_id, outcome.agent_id, outcome.agent_step) == (
            "run-1",
            "support-bot",
            "plan",
        )
        assert outcome.model == "gpt-4o-mini"
        assert outcome.occurred_at == datetime.fromtimestamp(TS_MS / 1000, UTC)
        assert not [
            log for log in logs if log["event"] == "log_ingestion_skipped_no_org"
        ]

    @patch("ee.usage.services.emitter.emit")
    @patch("ee.usage.deployment.DeploymentMode.is_oss", return_value=False)
    def test_an_outcome_event_is_never_metered(
        self, _mock_is_oss, mock_emit, organization
    ):
        ingest_request_logs([_outcome_event(organization)])

        assert _metered_requests(mock_emit) == 0

    @pytest.mark.usefixtures("key")
    def test_a_mixed_batch_stores_requests_and_outcomes(self, organization):
        count = ingest_request_logs(
            [
                _entry("req-mixed", organization, **_v2_fields()),
                _outcome_event(organization),
            ]
        )

        assert count == 1
        assert _row("req-mixed").generation_id == "gen-1"
        assert AgentccRequestOutcome.objects.filter(request_id="gen-1").count() == 1

    def test_a_replayed_event_is_stored_once(self, organization):
        ingest_request_logs([_outcome_event(organization)])
        ingest_request_logs([_outcome_event(organization)])

        assert AgentccRequestOutcome.objects.count() == 1

    def test_events_of_two_orgs_go_to_their_own_org(self, organization):
        other = Organization.objects.create(name="Other Organization")
        ingest_request_logs(
            [
                _outcome_event(organization),
                _outcome_event(other, event_id="0d3a4e5f-6a7b-5c8d-9e0f-1a2b3c4d5e6f"),
            ]
        )

        assert set(
            AgentccRequestOutcome.objects.values_list("organization_id", flat=True)
        ) == {organization.id, other.id}

    @pytest.mark.parametrize(
        ("fields", "reason"),
        [
            ({"org_id": "00000000-0000-0000-0000-000000000000"}, "unknown_org"),
            ({"org_id": "not-a-uuid"}, "unknown_org"),
            ({"org_id": None}, "unknown_org"),
            ({"event_id": ""}, "missing_event_id"),
            ({"event_id": "e" * 65}, "event_id_too_long"),
            ({"generation_id": None}, "missing_generation_id"),
            ({"generation_id": "g" * 65}, "generation_id_too_long"),
            ({"outcome": "great"}, "invalid_outcome"),
            ({"source": "classified"}, "invalid_source"),
            ({"ts_ms": "soon"}, "invalid_ts_ms"),
        ],
    )
    def test_an_event_off_the_contract_is_rejected(self, organization, fields, reason):
        with capture_logs() as logs:
            ingest_request_logs([_outcome_event(organization, **fields)])

        assert not AgentccRequestOutcome.objects.exists()
        assert [
            log["reason"] for log in logs if log["event"] == "outcome_event_rejected"
        ] == [reason]

    def test_an_unstorable_event_does_not_drop_the_rest_of_the_batch(
        self, organization
    ):
        ingest_request_logs(
            [
                _outcome_event(
                    organization,
                    event_id="1f1c1f0e-1d7a-5b6e-9c1a-0f2b3c4d5e6f",
                    agent_id="a\x00b",
                ),
                _outcome_event(organization),
            ]
        )

        assert set(
            AgentccRequestOutcome.objects.values_list("agent_id", flat=True)
        ) == {None, "support-bot"}

    def test_outcomes_are_purged_with_their_orgs_request_logs(self, organization):
        other = Organization.objects.create(name="Other Organization")
        occurred_at = datetime.fromtimestamp(TS_MS / 1000, UTC)
        old_ms = TS_MS - 40 * 24 * 3600 * 1000
        ingest_request_logs(
            [
                _outcome_event(organization),
                _outcome_event(organization, event_id="old", ts_ms=old_ms),
                _outcome_event(other, event_id="other-old", ts_ms=old_ms),
            ]
        )

        deleted = _delete_expired_request_logs_for_org(
            str(organization.id), occurred_at - timedelta(days=30)
        )

        assert deleted == 0  # request logs only
        assert not AgentccRequestOutcome.objects.filter(event_id="old").exists()
        assert AgentccRequestOutcome.objects.filter(event_id="other-old").exists()
        assert AgentccRequestOutcome.objects.filter(organization=organization).exists()

    @pytest.mark.usefixtures("storage_off")
    def test_an_org_that_stores_no_logs_stores_no_outcomes(self, organization):
        ingest_request_logs([_outcome_event(organization)])

        assert not AgentccRequestOutcome.objects.exists()


@pytest.mark.integration
@pytest.mark.api
class TestRequestLogV2Api:
    @pytest.fixture
    def rows(self, organization, workspace):
        now = datetime.now(UTC)

        def make(request_id, **fields):
            return AgentccRequestLog.objects.create(
                organization=organization,
                workspace=workspace,
                request_id=request_id,
                model="gpt-4o-mini",
                status_code=200,
                started_at=now,
                **fields,
            )

        return {
            "v2": make(
                "req-v2",
                generation_id="gen-1",
                attempt_count=2,
                billing_mode="managed",
                credential_type="managed",
                cost_source="catalog",
                usage_estimated=False,
                agent_id="support-bot",
                agent_run_id="run-1",
                agent_step="plan",
                agent_step_source="header",
                agent_turn=3,
                agent_env="prod",
                policy_version="7",
                policy_variant="candidate",
                catalog_snapshot_id="snap-1",
                auto_routed=False,
                error_category="budget",
                error_source="gateway",
                error_code="budget_exceeded",
            ),
            "old": make(
                "req-old",
                metadata={"billing_mode": "managed", "error_category": "denied"},
            ),
            "plain": make("req-plain"),
        }

    @staticmethod
    def _ids(response):
        assert response.status_code == 200, response.content
        body = response.content.decode()
        return {rid for rid in ("req-v2", "req-old", "req-plain") if rid in body}

    def test_the_list_returns_the_v2_columns(self, auth_client, rows):
        response = auth_client.get("/agentcc/request-logs/?request_id=req-v2")

        assert response.status_code == 200
        body = response.json()
        result = body.get("result", body)
        results = result["results"] if isinstance(result, dict) else result
        (log,) = results
        assert log["generation_id"] == "gen-1"
        assert log["attempt_count"] == 2
        assert log["billing_mode"] == "managed"
        assert log["agent_run_id"] == "run-1"
        assert log["agent_step"] == "plan"
        assert log["error_category"] == "budget"
        assert log["error_source"] == "gateway"
        assert log["error_code"] == "budget_exceeded"

    def test_the_detail_returns_the_agent_routing_and_billing_blocks(
        self, auth_client, rows
    ):
        response = auth_client.get(f"/agentcc/request-logs/{rows['v2'].id}/")

        assert response.status_code == 200
        log = response.json()["result"]
        assert log["agent"]["step"] == "plan"
        assert log["agent"]["step_source"] == "header"
        assert log["agent"]["run_id"] == "run-1"
        assert log["agent"]["turn"] == 3
        assert log["routing"] == {
            "policy_version": "7",
            "policy_variant": "candidate",
            "catalog_snapshot_id": "snap-1",
            "auto_routed": False,
        }
        assert log["billing"]["mode"] == "managed"
        assert log["billing"]["cost_source"] == "catalog"
        assert "cost_landed" not in log["billing"]

    def test_billing_mode_matches_the_column_or_the_metadata(self, auth_client, rows):
        response = auth_client.get("/agentcc/request-logs/?billing_mode=managed")

        assert self._ids(response) == {"req-v2", "req-old"}

    def test_error_category_matches_the_column_or_the_metadata(self, auth_client, rows):
        started_after = (datetime.now(UTC) - timedelta(hours=1)).isoformat()
        assert self._ids(
            auth_client.get(
                "/agentcc/request-logs/",
                {"error_category": "budget", "started_after": started_after},
            )
        ) == {"req-v2"}
        assert self._ids(
            auth_client.get("/agentcc/request-logs/?error_category=denied")
        ) == {"req-old"}

    @pytest.mark.parametrize(
        ("param", "value"),
        [
            ("run_id", "run-1"),
            ("agent_id", "support-bot"),
            ("step", "act,plan"),
            ("policy_variant", "candidate"),
            ("env", "prod"),
            ("credential_type", "managed"),
        ],
    )
    def test_v2_filters_match_their_column(self, auth_client, rows, param, value):
        params = {param: value}
        if param in {"agent_id", "step", "policy_variant"}:
            params["started_after"] = (
                datetime.now(UTC) - timedelta(hours=1)
            ).isoformat()
        response = auth_client.get("/agentcc/request-logs/", params)

        assert self._ids(response) == {"req-v2"}
