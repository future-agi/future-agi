"""
Tests for the spend-summary endpoint used by the gateway to seed
budget counters on startup.
"""

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from django.utils import timezone
from rest_framework import status
from rest_framework.test import APIClient

from accounts.models.organization import Organization
from agentcc.models import (
    AgentccAPIKey,
    AgentccDeploymentGrant,
    AgentccEEAgentKey,
    AgentccOrgConfig,
    AgentccRequestLog,
    AgentccRequestMetricBucket,
    AgentccSavedLogRetention,
    AgentccSpendLedger,
)
from agentcc.services.deployment_grants import spend_of
from agentcc.services.ee_agent_key_policy import workspace_agent_keys
from agentcc.services.retention import purge_expired_request_logs

ADMIN_TOKEN = "0123456789abcdef0123456789abcdef"


@pytest.fixture(autouse=True)
def set_agentcc_admin_token():
    """Ensure AGENTCC_ADMIN_TOKEN is set for permission checks."""
    with (
        patch("agentcc.permissions.AGENTCC_ADMIN_TOKEN", ADMIN_TOKEN),
        patch("agentcc.services.gateway_client.AGENTCC_ADMIN_TOKEN", ADMIN_TOKEN),
    ):
        yield


@pytest.fixture
def admin_client():
    """API client authenticated with the gateway admin token."""
    client = APIClient()
    client.credentials(HTTP_AUTHORIZATION=f"Bearer {ADMIN_TOKEN}")
    return client


@pytest.fixture
def now():
    return timezone.now()


@pytest.fixture
def request_logs(organization, workspace, now):
    """Create a set of request logs with known costs."""
    AgentccAPIKey.objects.create(
        organization=organization, gateway_key_id="key-1", name="build-service"
    )
    logs = []
    base = [
        {
            "model": "gpt-4o",
            "api_key_id": "key-old",
            "metadata": {"auth_key_name": "build-service"},
            "user_id": "alice",
            "cost": Decimal("10.50"),
        },
        {
            "model": "gpt-4o",
            "api_key_id": "key-1",
            "user_id": "alice",
            "cost": Decimal("5.25"),
        },
        {
            "model": "claude-3",
            "api_key_id": "key-2",
            "metadata": {"auth_key_name": "batch-service"},
            "user_id": "bob",
            "cost": Decimal("20.00"),
        },
        {
            "model": "gpt-4o",
            "api_key_id": "key-2",
            "metadata": {"auth_key_name": "batch-service"},
            "user_id": "bob",
            "cost": Decimal("4.25"),
        },
    ]
    for entry in base:
        logs.append(
            AgentccRequestLog.objects.create(
                organization=organization,
                workspace=workspace,
                request_id=f"req-{len(logs)}",
                started_at=now,
                status_code=200,
                **entry,
            )
        )
    return logs


@pytest.mark.integration
@pytest.mark.api
class TestSpendSummary:
    """Tests for GET /agentcc/spend-summary/."""

    def test_unauthenticated_returns_403(self, db):
        client = APIClient()
        response = client.get("/agentcc/spend-summary/")
        assert response.status_code == status.HTTP_403_FORBIDDEN

    def test_wrong_token_returns_403(self, db):
        client = APIClient()
        client.credentials(HTTP_AUTHORIZATION="Bearer wrong-token")
        response = client.get("/agentcc/spend-summary/")
        assert response.status_code == status.HTTP_403_FORBIDDEN

    def test_empty_response(self, admin_client, db):
        response = admin_client.get("/agentcc/spend-summary/")
        assert response.status_code == status.HTTP_200_OK
        data = response.json()
        assert data["status"] is True
        assert data["result"]["orgs"] == {}

    def test_total_spend(self, admin_client, request_logs, organization):
        response = admin_client.get("/agentcc/spend-summary/")
        assert response.status_code == status.HTTP_200_OK
        data = response.json()
        org_data = data["result"]["orgs"][str(organization.id)]
        assert org_data["total_spend"] == pytest.approx(40.0, abs=0.01)

    def test_per_key_spend_uses_budget_names(
        self, admin_client, request_logs, organization
    ):
        response = admin_client.get("/agentcc/spend-summary/")
        data = response.json()
        per_key = data["result"]["orgs"][str(organization.id)]["per_key"]
        assert per_key == {"build-service": 15.75, "batch-service": 24.25}

    def test_per_key_spend_keeps_request_name_after_rename(
        self, admin_client, organization, workspace, now
    ):
        key = AgentccAPIKey.objects.create(
            organization=organization, gateway_key_id="key-1", name="build-service"
        )
        AgentccRequestLog.objects.create(
            organization=organization,
            workspace=workspace,
            request_id="req-before-rename",
            api_key_id=key.gateway_key_id,
            metadata={"auth_key_name": key.name},
            model="gpt-4o",
            cost=Decimal("3.25"),
            started_at=now,
            status_code=200,
        )
        key.name = "renamed-service"
        key.save(update_fields=["name"])

        response = admin_client.get("/agentcc/spend-summary/?period=total")
        assert response.status_code == status.HTTP_200_OK
        org_data = response.json()["result"]["orgs"][str(organization.id)]
        assert org_data["per_key"] == {"build-service": 3.25}

    def test_per_key_spend_without_key_id(
        self, admin_client, organization, workspace, now
    ):
        AgentccRequestLog.objects.create(
            organization=organization,
            workspace=workspace,
            request_id="req-name-only",
            api_key_id="",
            metadata={"auth_key_name": "build-service"},
            model="gpt-4o",
            cost=Decimal("3.25"),
            started_at=now,
            status_code=200,
        )
        response = admin_client.get("/agentcc/spend-summary/?period=total")
        assert response.status_code == status.HTTP_200_OK
        org_data = response.json()["result"]["orgs"][str(organization.id)]
        assert org_data["per_key"] == {"build-service": 3.25}

    def test_per_user_spend(self, admin_client, request_logs, organization):
        response = admin_client.get("/agentcc/spend-summary/")
        data = response.json()
        per_user = data["result"]["orgs"][str(organization.id)]["per_user"]
        assert per_user["alice"] == pytest.approx(15.75, abs=0.01)
        assert per_user["bob"] == pytest.approx(24.25, abs=0.01)

    def test_per_model_spend(self, admin_client, request_logs, organization):
        response = admin_client.get("/agentcc/spend-summary/")
        data = response.json()
        per_model = data["result"]["orgs"][str(organization.id)]["per_model"]
        assert per_model["gpt-4o"] == pytest.approx(20.0, abs=0.01)
        assert per_model["claude-3"] == pytest.approx(20.0, abs=0.01)

    def test_period_param(self, admin_client, request_logs):
        for period in ["daily", "weekly", "monthly", "total"]:
            response = admin_client.get(f"/agentcc/spend-summary/?period={period}")
            assert response.status_code == status.HTTP_200_OK
            data = response.json()
            assert data["result"]["period"] == period
            assert "period_start" in data["result"]

    def test_default_period_is_monthly(self, admin_client, request_logs):
        response = admin_client.get("/agentcc/spend-summary/")
        data = response.json()
        assert data["result"]["period"] == "monthly"

    def test_multi_org_isolation(self, admin_client, request_logs, organization, db):
        """Logs from different orgs are separated."""
        from accounts.models.organization import Organization

        org2 = Organization.objects.create(name="Other Org")
        AgentccRequestLog.objects.create(
            organization=org2,
            request_id="req-other",
            api_key_id="key-1",  # Only the first org has a name for this ID.
            model="gpt-4o",
            cost=Decimal("99.00"),
            started_at=timezone.now(),
            status_code=200,
        )

        response = admin_client.get("/agentcc/spend-summary/")
        data = response.json()
        orgs = data["result"]["orgs"]

        assert orgs[str(organization.id)]["total_spend"] == pytest.approx(
            40.0, abs=0.01
        )
        assert orgs[str(org2.id)]["total_spend"] == pytest.approx(99.0, abs=0.01)
        assert orgs[str(org2.id)]["per_key"] == {}

    @pytest.fixture
    def spending_organizations(self, db, now):
        """Five organizations with spend, two of them only in metric buckets."""
        spend = {}
        for number in range(1, 8):
            org = Organization.objects.create(name=f"Org {number}")
            cost = Decimal(number)
            if number <= 3:
                AgentccRequestLog.objects.create(
                    organization=org,
                    request_id=f"req-page-{number}",
                    model="gpt-4o",
                    user_id="alice",
                    cost=cost,
                    started_at=now,
                    status_code=200,
                )
                spend[str(org.id)] = float(cost)
            elif number <= 5:
                AgentccRequestMetricBucket.no_workspace_objects.create(
                    organization=org,
                    bucket_start=now.replace(second=0, microsecond=0),
                    model="gpt-4o",
                    provider="openai",
                    request_count=1,
                    cost=cost,
                )
                spend[str(org.id)] = float(cost)
        return spend

    @pytest.mark.parametrize("page_size", [1, 2, 4, 5, 6])
    def test_the_pages_together_are_the_whole_summary(
        self, admin_client, spending_organizations, page_size
    ):
        whole = admin_client.get("/agentcc/spend-summary/").json()["result"]
        assert "next_cursor" not in whole
        assert {
            org_id: org["total_spend"] for org_id, org in whole["orgs"].items()
        } == spending_organizations

        joined, sizes, cursor = {}, [], None
        while cursor != "":
            query = {"period": "monthly", "page_size": page_size}
            if cursor:
                query["cursor"] = cursor
            response = admin_client.get("/agentcc/spend-summary/", query)
            assert response.status_code == status.HTTP_200_OK, response.json()
            page = response.json()["result"]
            assert page["period_start"] == whole["period_start"]
            assert not joined.keys() & page["orgs"].keys()
            joined.update(page["orgs"])
            sizes.append(len(page["orgs"]))
            cursor = page["next_cursor"]

        assert joined == whole["orgs"]
        full, rest = divmod(5, page_size)
        assert sizes == [page_size] * full + ([rest] if rest else [])

    @pytest.mark.parametrize("paging", [{}, {"page_size": 2}])
    def test_one_organization_can_be_asked_for(
        self, admin_client, spending_organizations, paging
    ):
        def orgs(org_id):
            query = {"period": "total", "org_id": org_id, **paging}
            response = admin_client.get("/agentcc/spend-summary/", query)
            assert response.status_code == status.HTTP_200_OK, response.json()
            assert not response.json()["result"].get("next_cursor")
            return response.json()["result"]["orgs"]

        for org_id, spend in spending_organizations.items():
            assert {k: v["total_spend"] for k, v in orgs(org_id).items()} == {
                org_id: spend
            }
        assert orgs("00000000-0000-0000-0000-000000000000") == {}

    @pytest.mark.parametrize("paging", [{}, {"page_size": 1}])
    @pytest.mark.parametrize("of_one", [False, True])
    def test_the_windows_together_are_the_whole_summary(
        self, admin_client, organization, workspace, now, paging, of_one
    ):
        """A caller can read a period in pieces: each request is in one of them."""
        other = Organization.objects.create(name="Other")
        edges = [now - timedelta(days=days) for days in (400, 40, 2)]
        edges[1] = edges[1].replace(hour=0, minute=0, second=0, microsecond=0)
        for org in (organization, other):
            for number, at in enumerate(
                [edges[0] - timedelta(days=900), *edges]
                + [edge - timedelta(microseconds=1) for edge in edges]
                + [now]
            ):
                AgentccRequestLog.objects.create(
                    organization=org,
                    workspace=workspace if org == organization else None,
                    request_id=f"req-{number}",
                    model=f"model-{number % 2}",
                    metadata={"auth_key_name": f"key-{number % 3}"},
                    user_id="alice",
                    started_at=at,
                    cost=Decimal(2**number),
                    status_code=200,
                )
                AgentccRequestMetricBucket.objects.create(
                    organization=org,
                    bucket_start=at,
                    model=f"model-{number}",
                    request_count=1,
                    cost=Decimal(2 ** (number + 8)),
                )
                AgentccSpendLedger.no_workspace_objects.create(
                    organization=org,
                    spend_date=at.date(),
                    key_name=f"key-{number % 3}",
                    user_id="alice",
                    model=f"model-{number}",
                    request_count=1,
                    cost=Decimal(2 ** (number + 16)),
                )

        def read(**query):
            if of_one:
                query["org_id"] = str(organization.id)
            orgs, cursor = {}, None
            while cursor != "":
                page = {"cursor": cursor} if cursor else {}
                response = admin_client.get(
                    "/agentcc/spend-summary/",
                    {"period": "total", **query, **paging, **page},
                )
                assert response.status_code == status.HTTP_200_OK, response.json()
                result = response.json()["result"]
                assert {k: v for k, v in result.items() if k in ("since", "until")} == {
                    k: v for k, v in query.items() if k in ("since", "until")
                }
                orgs.update(result["orgs"])
                cursor = result.get("next_cursor", "")
            return orgs

        bounds = [None, *(edge.isoformat() for edge in edges), None]
        added: dict = {}
        for since, until in zip(bounds, bounds[1:], strict=False):
            window = {"since": since, "until": until}
            piece = read(**{k: v for k, v in window.items() if v})
            assert len(piece) == (1 if of_one else 2)
            for org_id, spend in piece.items():
                total = added.setdefault(org_id, {"total_spend": 0.0})
                total["total_spend"] += spend["total_spend"]
                for level in ("per_key", "per_user", "per_model"):
                    for name, cost in spend[level].items():
                        names = total.setdefault(level, {})
                        names[name] = names.get(name, 0.0) + cost

        whole = read()
        assert added == whole
        assert whole[str(organization.id)]["total_spend"] == 2**24 - 1

    def test_a_day_of_the_ledger_is_in_one_of_its_hours(
        self, admin_client, organization
    ):
        day = datetime(2026, 1, 5, tzinfo=UTC)
        AgentccSpendLedger.no_workspace_objects.create(
            organization=organization, spend_date=day.date(), cost=Decimal("7")
        )
        spent = []
        for hour in range(-1, 25):
            window = {
                "since": (day + timedelta(hours=hour)).isoformat(),
                "until": (day + timedelta(hours=hour + 1)).isoformat(),
            }
            response = admin_client.get(
                "/agentcc/spend-summary/", {"period": "total", **window}
            )
            if orgs := response.json()["result"]["orgs"]:
                spent.append((hour, orgs[str(organization.id)]["total_spend"]))
        assert spent == [(0, 7.0)]

    def test_a_window_does_not_widen_the_period(
        self, admin_client, organization, workspace, now
    ):
        AgentccRequestLog.objects.create(
            organization=organization,
            workspace=workspace,
            request_id="req-old",
            model="gpt-4o",
            started_at=now - timedelta(days=400),
            cost=Decimal("3"),
            status_code=200,
        )
        query = {"since": (now - timedelta(days=500)).isoformat()}
        for period, orgs in (("daily", 0), ("total", 1)):
            response = admin_client.get(
                "/agentcc/spend-summary/", {"period": period, **query}
            )
            assert len(response.json()["result"]["orgs"]) == orgs

    @pytest.mark.parametrize(
        "query",
        [
            {"page_size": 0},
            {"page_size": 1001},
            {"page_size": 2, "cursor": "not-an-id"},
            {"cursor": "00000000-0000-0000-0000-000000000000"},
            {"org_id": "not-an-id"},
            {"since": "yesterday"},
            {"since": "2026-01-02T00:00:00Z", "until": "2026-01-01T00:00:00Z"},
            {"since": "2026-01-01T00:00:00Z", "until": "2026-01-01T00:00:00Z"},
        ],
    )
    def test_an_unusable_page_request_is_refused(self, admin_client, db, query):
        response = admin_client.get("/agentcc/spend-summary/", query)
        assert response.status_code == status.HTTP_400_BAD_REQUEST

    def test_zero_cost_logs_excluded(
        self, admin_client, organization, workspace, now, db
    ):
        """Logs with zero cost should not appear in the summary."""
        AgentccRequestLog.objects.create(
            organization=organization,
            workspace=workspace,
            request_id="req-free",
            model="gpt-4o",
            cost=Decimal("0"),
            started_at=now,
            status_code=200,
        )
        response = admin_client.get("/agentcc/spend-summary/")
        data = response.json()
        assert data["result"]["orgs"] == {}

    def test_old_logs_excluded_by_period(
        self, admin_client, organization, workspace, db
    ):
        """Logs outside the current period are not counted."""
        old_time = timezone.now() - timedelta(days=60)
        AgentccRequestLog.objects.create(
            organization=organization,
            workspace=workspace,
            request_id="req-old",
            model="gpt-4o",
            cost=Decimal("100.00"),
            started_at=old_time,
            status_code=200,
        )
        # daily period should exclude 60-day-old logs
        response = admin_client.get("/agentcc/spend-summary/?period=daily")
        data = response.json()
        assert data["result"]["orgs"] == {}

    def test_expired_log_still_counts_and_a_resent_duplicate_does_not(
        self, admin_client, organization, workspace, now, settings
    ):
        """Live logs are rolled up into the spend ledger on retention and
        removed, keeping spend summary and deployment grant spend intact;
        soft-deleted duplicate or hidden rows are never counted before or after
        retention."""
        settings.RETENTION_DELETES_DATA = True
        started_at = now - timedelta(days=40)
        AgentccOrgConfig.no_workspace_objects.create(
            organization=organization,
            version=1,
            is_active=True,
            privacy={"retention": {"request_log_days": 7}},
        )
        AgentccSavedLogRetention.objects.create(
            organization=organization, request_log_days=7
        )

        def store(request_id, **fields):
            defaults = {
                "organization": organization,
                "workspace": workspace,
                "request_id": request_id,
                "api_key_id": "key-1",
                "model": "gpt-4o",
                "cost": Decimal("7.50"),
                "started_at": started_at,
                "status_code": 200,
                **fields,
            }
            return AgentccRequestLog.objects.create(**defaults)

        store("req-resent")
        store("req-resent", deleted=True, deleted_at=now)
        store("req-second-live")
        marked_elsewhere = store("req-marked-elsewhere")
        AgentccRequestLog.objects.filter(pk=marked_elsewhere.pk).update(
            deleted=True, deleted_at=now
        )

        def spend():
            response = admin_client.get("/agentcc/spend-summary/?period=total")
            org_data = response.json()["result"]["orgs"][str(organization.id)]
            assert org_data["per_model"] == {
                "gpt-4o": pytest.approx(org_data["total_spend"])
            }
            return org_data["total_spend"]

        assert spend() == pytest.approx(15.00)

        result = purge_expired_request_logs(now=now)

        assert result == {str(organization.id): {"request_logs": 2}}
        assert not AgentccRequestLog.no_workspace_objects.filter(
            organization=organization
        ).exists()
        assert spend() == pytest.approx(15.00)

        parent_key = AgentccAPIKey.no_workspace_objects.create(
            organization=organization,
            workspace=workspace,
            gateway_key_id="parent-key-1",
            name="parent-key-1",
        )
        grant_key = AgentccAPIKey.no_workspace_objects.create(
            organization=organization,
            workspace=workspace,
            gateway_key_id="key-1",
            name="key-1",
        )
        grant = AgentccDeploymentGrant.objects.create(
            api_key=grant_key,
            parent_key=parent_key,
            organization=organization,
            workspace=workspace,
            deployment_id="dep-spend-1",
            revision=1,
            spend_cap_micros=20_000_000,
            expires_at=now + timedelta(days=7),
            created_at=started_at,
            idempotency_key_sha256="a" * 64,
            request_sha256="b" * 64,
        )
        assert spend_of([grant]) == {grant.pk: (15_000_000, 2)}

        # Additional live logs combine with rolled-up ledger rows.
        store(
            "req-live-after-purge",
            cost=Decimal("2.50"),
            started_at=now - timedelta(days=1),
        )
        assert spend_of([grant]) == {grant.pk: (17_500_000, 3)}

    def test_workspace_agent_keys_includes_spend_ledger_after_retention(
        self, organization, workspace, settings
    ):
        """An EE agent key's period spend and request count include rolled-up
        spend ledger rows after expired request logs are purged."""
        settings.RETENTION_DELETES_DATA = True
        # Pin mid-month so a 10-day-old log falls inside the same monthly period
        # while crossing the 7-day retention window.
        fixed_now = datetime(2026, 6, 20, 12, 0, 0, tzinfo=UTC)
        expired_in_period = fixed_now - timedelta(days=10)
        prior_period = fixed_now - timedelta(days=30)
        live_in_period = fixed_now - timedelta(days=2)

        AgentccOrgConfig.no_workspace_objects.create(
            organization=organization,
            version=1,
            is_active=True,
            privacy={"retention": {"request_log_days": 7}},
        )
        AgentccSavedLogRetention.objects.create(
            organization=organization, request_log_days=7
        )
        agent_key = AgentccAPIKey.no_workspace_objects.create(
            organization=organization,
            workspace=workspace,
            gateway_key_id="ee-agent-key-1",
            name="ee-agent-key-1",
        )
        AgentccEEAgentKey.objects.create(
            organization=organization,
            workspace=workspace,
            api_key=agent_key,
        )

        # Two expired logs inside the current monthly period, one from the prior
        # month (excluded by spend_date >= start.date()), and one live log.
        for req_id, cost, ts in (
            ("ee-exp-1", Decimal("4.250000"), expired_in_period),
            ("ee-exp-2", Decimal("3.750000"), expired_in_period),
            ("ee-prior", Decimal("99.000000"), prior_period),
            ("ee-live-1", Decimal("2.000000"), live_in_period),
        ):
            row = AgentccRequestLog.objects.create(
                organization=organization,
                workspace=workspace,
                request_id=req_id,
                api_key_id="ee-agent-key-1",
                model="gpt-4o",
                cost=cost,
                started_at=ts,
                status_code=200,
            )
            AgentccRequestLog.all_objects.filter(pk=row.pk).update(created_at=ts)

        result = purge_expired_request_logs(now=fixed_now)
        assert result == {str(organization.id): {"request_logs": 3}}

        with patch(
            "agentcc.services.ee_agent_key_policy.timezone.now",
            return_value=fixed_now,
        ):
            keys = workspace_agent_keys(organization, workspace)

        assert len(keys) == 1
        assert keys[0]["agent_key_id"] == "ee-agent-key-1"
        assert keys[0]["period_spend_usd"] == "10.000000"
        assert keys[0]["requests"] == 3

    def test_console_user_receives_only_own_org_spend(
        self, auth_client, db, organization
    ):
        from accounts.models import Organization

        second_organization = Organization.objects.create(name="Other Org Spend Test")
        AgentccRequestLog.no_workspace_objects.create(
            organization=organization,
            request_id="console-own-org",
            model="gpt-4o",
            provider="openai",
            status_code=200,
            cost=Decimal("0.094000"),
            started_at=timezone.now(),
        )
        AgentccRequestLog.no_workspace_objects.create(
            organization=second_organization,
            request_id="console-other-org",
            model="gpt-4o",
            provider="openai",
            status_code=200,
            cost=Decimal("9.990000"),
            started_at=timezone.now(),
        )

        response = auth_client.get("/agentcc/spend-summary/?period=daily")
        assert response.status_code == status.HTTP_200_OK
        orgs = response.json()["result"]["orgs"]
        assert str(organization.id) in orgs
        assert str(second_organization.id) not in orgs
        assert orgs[str(organization.id)]["total_spend"] == pytest.approx(0.094)

        paged = auth_client.get("/agentcc/spend-summary/?period=daily&page_size=1")
        assert paged.json()["result"]["orgs"] == orgs
        assert paged.json()["result"]["next_cursor"] == ""
        other = auth_client.get(
            f"/agentcc/spend-summary/?org_id={second_organization.id}"
        )
        assert other.json()["result"]["orgs"] == {}

    def test_console_user_bearer_jwt_receives_only_own_org_spend(
        self, user, db, organization
    ):
        """A real Bearer JWT (not force_authenticate) reaches the console path."""
        from accounts.models import Organization
        from accounts.services.token_service import issue_tokens

        second_organization = Organization.objects.create(
            name="Other Org Bearer Spend Test"
        )
        AgentccRequestLog.no_workspace_objects.create(
            organization=organization,
            request_id="bearer-own-org",
            model="gpt-4o",
            provider="openai",
            status_code=200,
            cost=Decimal("0.094000"),
            started_at=timezone.now(),
        )
        AgentccRequestLog.no_workspace_objects.create(
            organization=second_organization,
            request_id="bearer-other-org",
            model="gpt-4o",
            provider="openai",
            status_code=200,
            cost=Decimal("9.990000"),
            started_at=timezone.now(),
        )

        client = APIClient()
        client.credentials(HTTP_AUTHORIZATION="Bearer " + issue_tokens(user)["access"])
        response = client.get("/agentcc/spend-summary/?period=daily")
        assert response.status_code == status.HTTP_200_OK
        orgs = response.json()["result"]["orgs"]
        assert set(orgs) == {str(organization.id)}
        assert orgs[str(organization.id)]["total_spend"] == pytest.approx(0.094)

        anonymous = APIClient()
        response = anonymous.get("/agentcc/spend-summary/?period=daily")
        assert response.status_code == status.HTTP_403_FORBIDDEN

    def test_cache_hit_logs_excluded_from_all_aggregates(
        self, admin_client, request_logs, organization, workspace, now, db
    ):
        """Cache-hit rows are excluded from total, key, user, and model spend."""
        from accounts.models.organization import Organization

        AgentccRequestLog.objects.create(
            organization=organization,
            workspace=workspace,
            request_id="req-cache-shared",
            model="gpt-4o",
            api_key_id="key-1",
            metadata={"auth_key_name": "build-service"},
            user_id="alice",
            cost=Decimal("50.00"),
            cache_hit=True,
            started_at=now,
            status_code=200,
        )
        AgentccRequestLog.objects.create(
            organization=organization,
            workspace=workspace,
            request_id="req-cache-only-scope",
            model="cached-model",
            api_key_id="key-cache-only",
            metadata={"auth_key_name": "cached-service"},
            user_id="charlie",
            cost=Decimal("30.00"),
            cache_hit=True,
            started_at=now,
            status_code=200,
        )
        cache_only_org = Organization.objects.create(name="Cache Only Org")
        AgentccRequestLog.objects.create(
            organization=cache_only_org,
            request_id="req-cache-only-org",
            model="gpt-4o",
            metadata={"auth_key_name": "cache-org-key"},
            user_id="dana",
            cost=Decimal("25.00"),
            cache_hit=True,
            started_at=now,
            status_code=200,
        )

        response = admin_client.get("/agentcc/spend-summary/")
        assert response.status_code == status.HTTP_200_OK
        orgs = response.json()["result"]["orgs"]

        assert str(cache_only_org.id) not in orgs
        org_data = orgs[str(organization.id)]
        assert org_data["total_spend"] == pytest.approx(40.0, abs=0.01)
        assert org_data["per_key"] == {"build-service": 15.75, "batch-service": 24.25}
        assert org_data["per_user"] == {"alice": 15.75, "bob": 24.25}
        assert org_data["per_model"] == {"gpt-4o": 20.0, "claude-3": 20.0}


def _make_org_user(
    organization,
    *,
    role,
    level,
    workspace=None,
    ws_level=None,
    active_membership=True,
):
    import uuid

    from accounts.models.organization_membership import OrganizationMembership
    from accounts.models.user import User
    from accounts.models.workspace import WorkspaceMembership
    from tfc.constants.levels import Level

    user = User.objects.create_user(
        email=f"spend-{uuid.uuid4().hex[:8]}@futureagi.com",
        password="testpassword123",
        name="Spend Test User",
        organization=organization,
        organization_role=role,
    )
    membership, _ = OrganizationMembership.no_workspace_objects.update_or_create(
        user=user,
        organization=organization,
        defaults={
            "role": role,
            "level": level,
            "is_active": active_membership,
        },
    )
    if workspace is not None:
        resolved_ws_level = ws_level if ws_level is not None else Level.WORKSPACE_MEMBER
        WorkspaceMembership.no_workspace_objects.update_or_create(
            user=user,
            workspace=workspace,
            defaults={
                "role": Level.to_ws_role(resolved_ws_level),
                "level": resolved_ws_level,
                "organization_membership": membership,
                "is_active": True,
            },
        )
    return user


def _jwt_client(user, *, org=None):
    from accounts.services.token_service import issue_tokens

    client = APIClient()
    client.credentials(HTTP_AUTHORIZATION="Bearer " + issue_tokens(user)["access"])
    if org is not None:
        client.credentials(
            HTTP_AUTHORIZATION="Bearer " + issue_tokens(user)["access"],
            HTTP_X_ORGANIZATION_ID=str(org.id),
        )
    return client


@pytest.mark.django_db
class TestSpendSummaryScoping:
    """Role, API key pair, and membership-checked org isolation on spend-summary."""

    def test_org_admin_sees_per_user_spend_for_own_org_only(
        self, organization, workspace, now
    ):
        from accounts.models import Organization
        from tfc.constants.levels import Level
        from tfc.constants.roles import OrganizationRoles

        admin = _make_org_user(
            organization,
            role=OrganizationRoles.ADMIN,
            level=Level.ADMIN,
        )
        member_a = _make_org_user(
            organization,
            role=OrganizationRoles.MEMBER,
            level=Level.MEMBER,
            workspace=workspace,
        )
        member_b = _make_org_user(
            organization,
            role=OrganizationRoles.MEMBER,
            level=Level.MEMBER,
            workspace=workspace,
        )
        other_org = Organization.objects.create(name="Spend Other Org Admin")
        other_user = _make_org_user(
            other_org,
            role=OrganizationRoles.MEMBER,
            level=Level.MEMBER,
        )

        AgentccRequestLog.no_workspace_objects.create(
            organization=organization,
            workspace=workspace,
            request_id="org-admin-m1",
            user_id=str(member_a.id),
            api_key_id="gw-m1",
            metadata={"auth_key_name": "key-m1"},
            model="gpt-4o",
            cost=Decimal("11.25"),
            started_at=now,
            status_code=200,
        )
        AgentccRequestLog.no_workspace_objects.create(
            organization=organization,
            workspace=workspace,
            request_id="org-admin-m2",
            user_id=str(member_b.id),
            api_key_id="gw-m2",
            metadata={"auth_key_name": "key-m2"},
            model="claude-3",
            cost=Decimal("19.50"),
            started_at=now,
            status_code=200,
        )
        AgentccRequestLog.no_workspace_objects.create(
            organization=organization,
            workspace=workspace,
            request_id="org-admin-unattributed",
            user_id="",
            api_key_id="gw-sys",
            metadata={"auth_key_name": "key-sys"},
            model="gpt-4o",
            cost=Decimal("4.00"),
            started_at=now,
            status_code=200,
        )
        AgentccRequestLog.no_workspace_objects.create(
            organization=other_org,
            request_id="org-admin-foreign",
            user_id=str(other_user.id),
            model="gpt-4o",
            cost=Decimal("75.00"),
            started_at=now,
            status_code=200,
        )

        response = _jwt_client(admin).get("/agentcc/spend-summary/?period=daily")
        assert response.status_code == status.HTTP_200_OK
        orgs = response.json()["result"]["orgs"]
        assert set(orgs) == {str(organization.id)}
        org_data = orgs[str(organization.id)]
        assert org_data["total_spend"] == pytest.approx(34.75)
        assert org_data["per_user"] == {
            str(member_a.id): pytest.approx(11.25),
            str(member_b.id): pytest.approx(19.50),
        }

    def test_non_admin_member_sees_only_own_spend(self, organization, workspace, now):
        from tfc.constants.levels import Level
        from tfc.constants.roles import OrganizationRoles

        member = _make_org_user(
            organization,
            role=OrganizationRoles.MEMBER,
            level=Level.MEMBER,
            workspace=workspace,
        )
        other_member = _make_org_user(
            organization,
            role=OrganizationRoles.MEMBER,
            level=Level.MEMBER,
            workspace=workspace,
        )
        viewer = _make_org_user(
            organization,
            role=OrganizationRoles.MEMBER_VIEW_ONLY,
            level=Level.VIEWER,
            workspace=workspace,
            ws_level=Level.WORKSPACE_VIEWER,
        )
        ws_admin = _make_org_user(
            organization,
            role=OrganizationRoles.WORKSPACE_ADMIN,
            level=Level.WORKSPACE_ADMIN,
            workspace=workspace,
            ws_level=Level.WORKSPACE_ADMIN,
        )
        silent_member = _make_org_user(
            organization,
            role=OrganizationRoles.MEMBER,
            level=Level.MEMBER,
            workspace=workspace,
        )

        AgentccRequestLog.no_workspace_objects.create(
            organization=organization,
            workspace=workspace,
            request_id="member-own",
            user_id=str(member.id),
            api_key_id="gw-member",
            metadata={"auth_key_name": "member-key"},
            model="gpt-4o",
            cost=Decimal("7.50"),
            started_at=now,
            status_code=200,
        )
        AgentccRequestLog.no_workspace_objects.create(
            organization=organization,
            workspace=workspace,
            request_id="member-other",
            user_id=str(other_member.id),
            api_key_id="gw-other",
            metadata={"auth_key_name": "other-key"},
            model="claude-3",
            cost=Decimal("18.25"),
            started_at=now,
            status_code=200,
        )
        AgentccRequestLog.no_workspace_objects.create(
            organization=organization,
            workspace=workspace,
            request_id="member-unattributed",
            user_id="",
            api_key_id="gw-anon",
            metadata={"auth_key_name": "anon-key"},
            model="gpt-4o",
            cost=Decimal("5.00"),
            started_at=now,
            status_code=200,
        )
        AgentccRequestLog.no_workspace_objects.create(
            organization=organization,
            workspace=workspace,
            request_id="viewer-own",
            user_id=str(viewer.id),
            api_key_id="gw-viewer",
            metadata={"auth_key_name": "viewer-key"},
            model="gpt-4o",
            cost=Decimal("2.25"),
            started_at=now,
            status_code=200,
        )
        AgentccRequestLog.no_workspace_objects.create(
            organization=organization,
            workspace=workspace,
            request_id="ws-admin-own",
            user_id=str(ws_admin.id),
            api_key_id="gw-ws-admin",
            metadata={"auth_key_name": "ws-admin-key"},
            model="gpt-4o",
            cost=Decimal("3.75"),
            started_at=now,
            status_code=200,
        )

        # Standard org member sees only their own spend.
        resp = _jwt_client(member).get("/agentcc/spend-summary/?period=daily")
        assert resp.status_code == status.HTTP_200_OK
        orgs = resp.json()["result"]["orgs"]
        assert set(orgs) == {str(organization.id)}
        org_data = orgs[str(organization.id)]
        assert org_data["total_spend"] == pytest.approx(7.50)
        assert org_data["per_user"] == {str(member.id): pytest.approx(7.50)}
        assert str(other_member.id) not in org_data["per_user"]
        assert org_data["per_key"] == {"member-key": pytest.approx(7.50)}

        # Viewer sees only their own spend.
        viewer_resp = _jwt_client(viewer).get("/agentcc/spend-summary/?period=daily")
        assert viewer_resp.status_code == status.HTTP_200_OK
        viewer_org = viewer_resp.json()["result"]["orgs"][str(organization.id)]
        assert viewer_org["total_spend"] == pytest.approx(2.25)
        assert viewer_org["per_user"] == {str(viewer.id): pytest.approx(2.25)}

        # Workspace admin is not an org admin and sees only their own spend.
        ws_admin_resp = _jwt_client(ws_admin).get(
            "/agentcc/spend-summary/?period=daily"
        )
        assert ws_admin_resp.status_code == status.HTTP_200_OK
        ws_admin_org = ws_admin_resp.json()["result"]["orgs"][str(organization.id)]
        assert ws_admin_org["total_spend"] == pytest.approx(3.75)
        assert ws_admin_org["per_user"] == {str(ws_admin.id): pytest.approx(3.75)}

        # Member with no spend sees empty orgs rather than leaking org totals.
        silent_resp = _jwt_client(silent_member).get(
            "/agentcc/spend-summary/?period=daily"
        )
        assert silent_resp.status_code == status.HTTP_200_OK
        assert silent_resp.json()["result"]["orgs"] == {}

    def test_api_key_pair_sees_only_own_key_spend(self, organization, workspace, now):
        import hashlib

        from accounts.models import Organization
        from accounts.models.user import OrgApiKey
        from tfc.constants.levels import Level
        from tfc.constants.roles import OrganizationRoles

        admin = _make_org_user(
            organization,
            role=OrganizationRoles.ADMIN,
            level=Level.ADMIN,
            workspace=workspace,
            ws_level=Level.WORKSPACE_ADMIN,
        )
        member = _make_org_user(
            organization,
            role=OrganizationRoles.MEMBER,
            level=Level.MEMBER,
            workspace=workspace,
        )
        key_a = OrgApiKey.no_workspace_objects.create(
            name="key-a",
            organization=organization,
            workspace=workspace,
            type="user",
            user=admin,
            api_key="fi-test-key-a-001",
            secret_key="fi-test-secret-a-001",
        )
        key_b = OrgApiKey.no_workspace_objects.create(
            name="key-b",
            organization=organization,
            workspace=workspace,
            type="user",
            user=admin,
            api_key="fi-test-key-b-002",
            secret_key="fi-test-secret-b-002",
        )
        system_key = OrgApiKey.no_workspace_objects.create(
            name="sys-key",
            organization=organization,
            type="system",
            api_key="fi-test-key-sys-003",
            secret_key="fi-test-secret-sys-003",
        )
        hashed_gw_key = AgentccAPIKey.no_workspace_objects.create(
            organization=organization,
            gateway_key_id="gw-hashed-a",
            key_hash=hashlib.sha256(key_a.api_key.encode()).hexdigest(),
            name="hashed-a",
        )
        other_org = Organization.objects.create(name="Spend Other Org Key")

        AgentccRequestLog.no_workspace_objects.create(
            organization=organization,
            workspace=workspace,
            request_id="kp-a-direct",
            api_key_id=str(key_a.id),
            metadata={"auth_key_name": "alpha-key"},
            user_id=str(admin.id),
            model="gpt-4o",
            cost=Decimal("12.50"),
            started_at=now,
            status_code=200,
        )
        AgentccRequestLog.no_workspace_objects.create(
            organization=organization,
            workspace=workspace,
            request_id="kp-a-hashed",
            api_key_id=hashed_gw_key.gateway_key_id,
            user_id=str(admin.id),
            model="gpt-4o",
            cost=Decimal("2.50"),
            started_at=now,
            status_code=200,
        )
        AgentccRequestLog.no_workspace_objects.create(
            organization=organization,
            workspace=workspace,
            request_id="kp-b",
            api_key_id=str(key_b.id),
            metadata={"auth_key_name": "beta-key"},
            user_id=str(admin.id),
            model="gpt-4o",
            cost=Decimal("31.00"),
            started_at=now,
            status_code=200,
        )
        AgentccRequestLog.no_workspace_objects.create(
            organization=organization,
            workspace=workspace,
            request_id="kp-sys",
            api_key_id=str(system_key.id),
            metadata={"auth_key_name": "sys-key"},
            user_id=str(admin.id),
            model="claude-3",
            cost=Decimal("8.00"),
            started_at=now,
            status_code=200,
        )
        AgentccRequestLog.no_workspace_objects.create(
            organization=organization,
            workspace=workspace,
            request_id="kp-other-user",
            api_key_id="",
            user_id=str(member.id),
            model="gpt-4o",
            cost=Decimal("20.00"),
            started_at=now,
            status_code=200,
        )
        AgentccRequestLog.no_workspace_objects.create(
            organization=other_org,
            request_id="kp-cross-org",
            api_key_id=str(key_a.id),
            metadata={"auth_key_name": "alpha-key"},
            model="gpt-4o",
            cost=Decimal("99.00"),
            started_at=now,
            status_code=200,
        )

        # Even though key_a acts as an org admin, it sees only its own key's spend.
        client_a = APIClient()
        client_a.credentials(
            HTTP_X_API_KEY=key_a.api_key,
            HTTP_X_SECRET_KEY=key_a.secret_key,
        )
        resp_a = client_a.get("/agentcc/spend-summary/?period=daily")
        assert resp_a.status_code == status.HTTP_200_OK
        orgs_a = resp_a.json()["result"]["orgs"]
        assert set(orgs_a) == {str(organization.id)}
        assert orgs_a[str(organization.id)]["total_spend"] == pytest.approx(15.00)
        assert orgs_a[str(organization.id)]["per_key"] == {
            "alpha-key": pytest.approx(12.50),
            "hashed-a": pytest.approx(2.50),
        }
        assert orgs_a[str(organization.id)]["per_user"] == {}

        # System API key pair sees only its own key's spend.
        client_sys = APIClient()
        client_sys.credentials(
            HTTP_X_API_KEY=system_key.api_key,
            HTTP_X_SECRET_KEY=system_key.secret_key,
        )
        resp_sys = client_sys.get("/agentcc/spend-summary/?period=daily")
        assert resp_sys.status_code == status.HTTP_200_OK
        orgs_sys = resp_sys.json()["result"]["orgs"]
        assert set(orgs_sys) == {str(organization.id)}
        assert orgs_sys[str(organization.id)]["total_spend"] == pytest.approx(8.00)
        assert orgs_sys[str(organization.id)]["per_key"] == {
            "sys-key": pytest.approx(8.00)
        }
        assert orgs_sys[str(organization.id)]["per_user"] == {}

    def test_cross_org_and_unverified_scope_refusals(
        self, organization, workspace, now
    ):
        from rest_framework.test import APIRequestFactory

        from accounts.models import Organization
        from accounts.models.user import OrgApiKey
        from accounts.models.workspace import Workspace
        from agentcc.views.spend_summary import (
            SpendSummaryView,
            _IsAdminTokenOrConsoleOrg,
        )
        from tfc.constants.levels import Level
        from tfc.constants.roles import OrganizationRoles

        admin_a = _make_org_user(
            organization,
            role=OrganizationRoles.ADMIN,
            level=Level.ADMIN,
            workspace=workspace,
            ws_level=Level.WORKSPACE_ADMIN,
        )
        org_b = Organization.objects.create(name="Forbidden Spend Org B")
        ws_b = Workspace.objects.create(
            name="Forbidden WS B",
            organization=org_b,
            is_default=True,
            is_active=True,
            created_by=admin_a,
        )
        AgentccRequestLog.no_workspace_objects.create(
            organization=org_b,
            workspace=ws_b,
            request_id="cross-org-log",
            model="gpt-4o",
            cost=Decimal("55.00"),
            started_at=now,
            status_code=200,
        )

        # 1. Cross-org X-Organization-Id via Bearer JWT -> 403.
        jwt_cross = _jwt_client(admin_a, org=org_b).get(
            "/agentcc/spend-summary/?period=daily"
        )
        assert jwt_cross.status_code == status.HTTP_403_FORBIDDEN

        # 2. Cross-org via API key pair -> 403.
        key_a = OrgApiKey.no_workspace_objects.create(
            name="cross-org-key-a",
            organization=organization,
            workspace=workspace,
            type="user",
            user=admin_a,
            api_key="fi-test-cross-a",
            secret_key="fi-test-cross-secret-a",
        )
        key_client = APIClient()
        key_client.credentials(
            HTTP_X_API_KEY=key_a.api_key,
            HTTP_X_SECRET_KEY=key_a.secret_key,
            HTTP_X_ORGANIZATION_ID=str(org_b.id),
        )
        assert (
            key_client.get("/agentcc/spend-summary/?period=daily").status_code
            == status.HTTP_403_FORBIDDEN
        )

        # 3. Removed / deactivated membership even when user.organization points to org -> 403.
        deactivated = _make_org_user(
            organization,
            role=OrganizationRoles.ADMIN,
            level=Level.ADMIN,
            active_membership=False,
        )
        assert (
            _jwt_client(deactivated)
            .get("/agentcc/spend-summary/?period=daily")
            .status_code
            == status.HTTP_403_FORBIDDEN
        )

        # 4. Raw Django request user (without APIKeyAuthentication credentials) -> 403.
        factory = APIRequestFactory()
        raw_get = factory.get("/agentcc/spend-summary/?period=daily")
        raw_get.user = admin_a
        raw_get.organization = organization
        raw_resp = SpendSummaryView.as_view()(raw_get)
        assert raw_resp.status_code == status.HTTP_403_FORBIDDEN

        # 5. Unscoped request.organization without _authenticated_request_scope -> False.
        mock_req = SimpleNamespace(
            user=admin_a,
            organization=organization,
            headers={},
            META={},
            _request=SimpleNamespace(user=admin_a, organization=organization),
        )
        assert _IsAdminTokenOrConsoleOrg().has_permission(mock_req, None) is False
