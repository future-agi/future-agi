"""Regression tests for unstored metric buckets in spend and provider stats."""

import uuid
from datetime import timedelta
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from django.utils import timezone
from rest_framework import status
from rest_framework.test import APIClient

from accounts.models import Organization
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import User
from accounts.models.workspace import WorkspaceMembership
from accounts.services.token_service import issue_tokens
from agentcc.models import (
    AgentccAPIKey,
    AgentccRequestLog,
    AgentccRequestMetricBucket,
)
from agentcc.views.gateway import (
    _provider_bucket_stats_rows,
    _summarize_provider_stats,
)
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles

ADMIN_TOKEN = "0123456789abcdef0123456789abcdef"


def _make_org_user(organization, *, role, level, workspace=None):
    user = User.objects.create_user(
        email=f"bucket-{uuid.uuid4().hex[:8]}@futureagi.com",
        password="testpassword123",
        name="Bucket Test User",
        organization=organization,
        organization_role=role,
    )
    membership, _ = OrganizationMembership.no_workspace_objects.update_or_create(
        user=user,
        organization=organization,
        defaults={"role": role, "level": level, "is_active": True},
    )
    if workspace is not None:
        WorkspaceMembership.no_workspace_objects.update_or_create(
            user=user,
            workspace=workspace,
            defaults={
                "role": Level.to_ws_role(Level.WORKSPACE_MEMBER),
                "level": Level.WORKSPACE_MEMBER,
                "organization_membership": membership,
                "is_active": True,
            },
        )
    return user


def _jwt_client(user, *, org=None):
    client = APIClient()
    headers = {"HTTP_AUTHORIZATION": "Bearer " + issue_tokens(user)["access"]}
    if org is not None:
        headers["HTTP_X_ORGANIZATION_ID"] = str(org.id)
    client.credentials(**headers)
    return client


@pytest.fixture(autouse=True)
def set_agentcc_admin_token():
    with (
        patch("agentcc.permissions.AGENTCC_ADMIN_TOKEN", ADMIN_TOKEN),
        patch("agentcc.services.gateway_client.AGENTCC_ADMIN_TOKEN", ADMIN_TOKEN),
    ):
        yield


@pytest.fixture
def admin_client():
    client = APIClient()
    client.credentials(HTTP_AUTHORIZATION=f"Bearer {ADMIN_TOKEN}")
    return client


@pytest.mark.django_db
class TestSpendSummaryUnstoredBuckets:
    def test_counts_unstored_metric_buckets_when_logs_absent(
        self, admin_client, organization
    ):
        now = timezone.now()
        AgentccAPIKey.no_workspace_objects.create(
            organization=organization,
            gateway_key_id="gw-key-unstored",
            name="unstored-service",
        )
        AgentccRequestMetricBucket.no_workspace_objects.create(
            organization=organization,
            bucket_start=now - timedelta(minutes=5),
            api_key_id="gw-key-unstored",
            model="gpt-4o",
            provider="openai",
            request_count=4,
            cost=Decimal("2.500000"),
            latency_ms_sum=800,
        )

        resp = admin_client.get("/agentcc/spend-summary/?period=monthly")
        assert resp.status_code == status.HTTP_200_OK
        org_data = resp.json()["result"]["orgs"][str(organization.id)]
        assert org_data["total_spend"] == pytest.approx(2.5)
        assert org_data["per_key"]["unstored-service"] == pytest.approx(2.5)
        assert org_data["per_model"]["gpt-4o"] == pytest.approx(2.5)

    def test_combines_stored_logs_and_unstored_metric_buckets(
        self, admin_client, organization
    ):
        now = timezone.now()
        AgentccAPIKey.no_workspace_objects.create(
            organization=organization,
            gateway_key_id="gw-key-combo",
            name="combo-service",
        )
        AgentccRequestLog.no_workspace_objects.create(
            organization=organization,
            request_id="req-combo-1",
            model="gpt-4o",
            provider="openai",
            api_key_id="gw-key-combo",
            cost=Decimal("1.250000"),
            started_at=now - timedelta(minutes=10),
        )
        AgentccRequestMetricBucket.no_workspace_objects.create(
            organization=organization,
            bucket_start=now - timedelta(minutes=5),
            api_key_id="gw-key-combo",
            model="gpt-4o",
            provider="openai",
            request_count=2,
            cost=Decimal("0.750000"),
            latency_ms_sum=400,
        )

        resp = admin_client.get("/agentcc/spend-summary/?period=monthly")
        assert resp.status_code == status.HTTP_200_OK
        org_data = resp.json()["result"]["orgs"][str(organization.id)]
        assert org_data["total_spend"] == pytest.approx(2.0)
        assert org_data["per_key"]["combo-service"] == pytest.approx(2.0)
        assert org_data["per_model"]["gpt-4o"] == pytest.approx(2.0)

    def test_excludes_soft_deleted_metric_buckets(self, admin_client, organization):
        now = timezone.now()
        AgentccRequestMetricBucket.no_workspace_objects.create(
            organization=organization,
            bucket_start=now - timedelta(minutes=5),
            model="gpt-4o",
            provider="openai",
            request_count=3,
            cost=Decimal("4.000000"),
            latency_ms_sum=600,
            deleted=True,
        )

        resp = admin_client.get("/agentcc/spend-summary/?period=monthly")
        assert resp.status_code == status.HTTP_200_OK
        assert str(organization.id) not in resp.json()["result"]["orgs"]

    def test_member_scope_does_not_leak_unstored_org_buckets(
        self, organization, workspace
    ):
        now = timezone.now()
        member = _make_org_user(
            organization,
            role=OrganizationRoles.MEMBER,
            level=Level.MEMBER,
            workspace=workspace,
        )
        AgentccRequestMetricBucket.no_workspace_objects.create(
            organization=organization,
            bucket_start=now - timedelta(minutes=5),
            model="gpt-4o",
            provider="openai",
            request_count=6,
            cost=Decimal("9.500000"),
            latency_ms_sum=1200,
        )

        resp = _jwt_client(member, org=organization).get(
            "/agentcc/spend-summary/?period=monthly"
        )
        assert resp.status_code == status.HTTP_200_OK
        assert resp.json()["result"]["orgs"] == {}

    def test_org_admin_sees_only_own_org_unstored_buckets(self, organization):
        now = timezone.now()
        other_org = Organization.objects.create(name="Other Bucket Org")
        admin = _make_org_user(
            organization,
            role=OrganizationRoles.ADMIN,
            level=Level.ADMIN,
        )
        AgentccRequestMetricBucket.no_workspace_objects.create(
            organization=organization,
            bucket_start=now - timedelta(minutes=5),
            model="gpt-4o",
            provider="openai",
            request_count=2,
            cost=Decimal("1.500000"),
            latency_ms_sum=300,
        )
        AgentccRequestMetricBucket.no_workspace_objects.create(
            organization=other_org,
            bucket_start=now - timedelta(minutes=5),
            model="gpt-4o",
            provider="openai",
            request_count=5,
            cost=Decimal("50.000000"),
            latency_ms_sum=900,
        )

        resp = _jwt_client(admin, org=organization).get(
            "/agentcc/spend-summary/?period=monthly"
        )
        assert resp.status_code == status.HTTP_200_OK
        orgs = resp.json()["result"]["orgs"]
        assert list(orgs.keys()) == [str(organization.id)]
        assert orgs[str(organization.id)]["total_spend"] == pytest.approx(1.5)


@pytest.mark.django_db
class TestProvider24hUnstoredBuckets:
    def test_metric_buckets_fold_into_provider_24h_summary(self, organization):
        now = timezone.now()
        since = now - timedelta(hours=24)
        AgentccRequestMetricBucket.no_workspace_objects.create(
            organization=organization,
            bucket_start=now - timedelta(hours=1),
            provider="openai",
            model="gpt-4o",
            request_count=5,
            error_count=1,
            latency_ms_sum=1000,
        )
        # Soft-deleted bucket must be excluded.
        AgentccRequestMetricBucket.no_workspace_objects.create(
            organization=organization,
            bucket_start=now - timedelta(hours=2),
            provider="openai",
            model="gpt-4o",
            request_count=7,
            error_count=7,
            latency_ms_sum=7000,
            deleted=True,
        )
        # Older than 24h must be excluded.
        AgentccRequestMetricBucket.no_workspace_objects.create(
            organization=organization,
            bucket_start=now - timedelta(hours=30),
            provider="openai",
            model="gpt-4o",
            request_count=9,
            error_count=9,
            latency_ms_sum=9000,
        )

        admin = _make_org_user(
            organization,
            role=OrganizationRoles.ADMIN,
            level=Level.ADMIN,
        )
        req = SimpleNamespace(
            user=admin,
            organization=organization,
            workspace=None,
        )
        recent = now - timedelta(minutes=5)
        rows = _provider_bucket_stats_rows(req, organization, since, recent)
        summary = _summarize_provider_stats(rows, None, set())
        assert summary["request_count"] == 5
        assert summary["avg_latency_ms"] == pytest.approx(200.0)
        assert summary["error_rate"] == pytest.approx(20.0)
