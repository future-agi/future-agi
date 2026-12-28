"""Tests for durable gateway spend ledger rollups across request-log retention."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from unittest.mock import patch

import pytest
from django.utils import timezone
from rest_framework import status
from rest_framework.test import APIClient

from accounts.models.organization import Organization
from agentcc.models import (
    AgentccAPIKey,
    AgentccOrgConfig,
    AgentccRequestLog,
    AgentccSavedLogRetention,
    AgentccSpendLedger,
)
from agentcc.services import retention

ADMIN_TOKEN = "0123456789abcdef0123456789abcdef"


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


def _summary_for_org(admin_client, org_id, period="monthly"):
    response = admin_client.get("/agentcc/spend-summary/", {"period": period})
    assert response.status_code == status.HTTP_200_OK
    payload = response.json()
    assert payload["status"] is True
    return payload["result"]["orgs"].get(str(org_id))


def _fixed_datetime_class(fixed_now: datetime):
    class _FixedDateTime(datetime):
        @classmethod
        def now(cls, tz=None):
            return fixed_now if tz is None else fixed_now.astimezone(tz)

    return _FixedDateTime


pytestmark = [pytest.mark.django_db, pytest.mark.integration, pytest.mark.api]


class TestDurableSpendLedger:
    def test_spend_summary_matches_before_and_after_retention_purge(
        self, admin_client, organization, workspace, settings
    ):
        """Totals across org, key, user, and model stay equal after logs expire."""
        # Where the private part of Cloud lies beside this one, only the switch deletes.
        settings.RETENTION_DELETES_DATA = True
        # Pin to the 20th of the month so a 10-day-old log stays in the same
        # monthly window while crossing a 7-day retention cutoff.
        fixed_now = datetime(2026, 6, 20, 12, 0, 0, tzinfo=UTC)
        expired_ts = fixed_now - timedelta(days=10)
        live_ts = fixed_now - timedelta(days=2)

        AgentccAPIKey.objects.create(
            organization=organization,
            gateway_key_id="gw-key-1",
            name="primary-service",
        )
        AgentccOrgConfig.no_workspace_objects.create(
            organization=organization,
            version=1,
            is_active=True,
            privacy={"retention": {"request_log_days": 7}},
        )
        AgentccSavedLogRetention.objects.create(
            organization=organization, request_log_days=7
        )

        # Expired logs: explicit auth_key_name, ID-only key, cache hit, soft-deleted.
        AgentccRequestLog.objects.create(
            organization=organization,
            workspace=workspace,
            request_id="req-exp-1",
            model="gpt-4o",
            provider="openai",
            api_key_id="gw-key-old",
            metadata={"auth_key_name": "renamed-at-call-time"},
            user_id="alice",
            cost=Decimal("12.345000"),
            started_at=expired_ts,
            status_code=200,
        )
        AgentccRequestLog.objects.create(
            organization=organization,
            workspace=workspace,
            request_id="req-exp-2",
            model="claude-3-7-sonnet",
            provider="anthropic",
            api_key_id="gw-key-1",
            user_id="bob",
            cost=Decimal("7.655000"),
            started_at=expired_ts,
            status_code=200,
        )
        AgentccRequestLog.objects.create(
            organization=organization,
            workspace=workspace,
            request_id="req-exp-cache",
            model="gpt-4o",
            provider="openai",
            api_key_id="gw-key-1",
            user_id="alice",
            cost=Decimal("99.000000"),
            cache_hit=True,
            started_at=expired_ts,
            status_code=200,
        )
        AgentccRequestLog.objects.create(
            organization=organization,
            workspace=workspace,
            request_id="req-exp-deleted",
            model="gpt-4o",
            provider="openai",
            api_key_id="gw-key-1",
            user_id="alice",
            cost=Decimal("50.000000"),
            deleted=True,
            started_at=expired_ts,
            status_code=200,
        )
        # Live log that remains after retention.
        AgentccRequestLog.objects.create(
            organization=organization,
            workspace=workspace,
            request_id="req-live-1",
            model="gpt-4o",
            provider="openai",
            api_key_id="gw-key-1",
            user_id="alice",
            cost=Decimal("5.000000"),
            started_at=live_ts,
            status_code=200,
        )

        with patch(
            "agentcc.views.spend_summary.datetime",
            _fixed_datetime_class(fixed_now),
        ):
            before_monthly = _summary_for_org(admin_client, organization.id, "monthly")
            before_total = _summary_for_org(admin_client, organization.id, "total")
            before_daily = _summary_for_org(admin_client, organization.id, "daily")

        assert before_monthly == {
            "total_spend": 25.0,
            "per_key": {
                "renamed-at-call-time": 12.345,
                "primary-service": 12.655,
            },
            "per_user": {"alice": 17.345, "bob": 7.655},
            "per_model": {"gpt-4o": 17.345, "claude-3-7-sonnet": 7.655},
        }
        assert before_total == before_monthly
        assert before_daily is None

        with (
            patch(
                "ee.usage.services.retention_policy.get_effective_retention_days",
                return_value=None,
            ),
            patch(
                "ee.usage.services.data_retention_enforcement.plan_entitlement_retention_days_by_org",
                return_value={},
            ),
        ):
            purged = retention.purge_expired_request_logs(now=fixed_now)

        assert purged[str(organization.id)]["request_logs"] == 3
        assert (
            AgentccRequestLog.no_workspace_objects.filter(
                organization=organization
            ).count()
            == 1
        )
        assert (
            AgentccSpendLedger.no_workspace_objects.filter(
                organization=organization
            ).count()
            == 2
        )

        with patch(
            "agentcc.views.spend_summary.datetime",
            _fixed_datetime_class(fixed_now),
        ):
            after_monthly = _summary_for_org(admin_client, organization.id, "monthly")
            after_total = _summary_for_org(admin_client, organization.id, "total")
            after_daily = _summary_for_org(admin_client, organization.id, "daily")

        assert after_monthly == before_monthly
        assert after_total == before_total
        assert after_daily is None

        # A second purge run must not double-count.
        with (
            patch(
                "ee.usage.services.retention_policy.get_effective_retention_days",
                return_value=None,
            ),
            patch(
                "ee.usage.services.data_retention_enforcement.plan_entitlement_retention_days_by_org",
                return_value={},
            ),
        ):
            second = retention.purge_expired_request_logs(now=fixed_now)
        assert second[str(organization.id)]["request_logs"] == 0

        with patch(
            "agentcc.views.spend_summary.datetime",
            _fixed_datetime_class(fixed_now),
        ):
            after_second = _summary_for_org(admin_client, organization.id, "monthly")
        assert after_second == before_monthly

    def test_purge_org_request_records_rolls_up_weekly_and_preserves_pagination(
        self, admin_client, organization, workspace
    ):
        """``purge_org_request_records`` preserves weekly totals and org pagination."""
        # Wednesday 2026-06-17: Monday is 2026-06-15, so 2 days prior is in-week.
        fixed_now = datetime(2026, 6, 17, 15, 0, 0, tzinfo=UTC)
        expired_in_week = fixed_now - timedelta(days=2)

        other_org = Organization.objects.create(name="Other Spend Org")

        AgentccRequestLog.objects.create(
            organization=organization,
            workspace=workspace,
            request_id="req-week-1",
            model="gpt-4o-mini",
            provider="openai",
            api_key_id="gw-k-week",
            metadata={"auth_key_name": "week-key"},
            user_id="carol",
            cost=Decimal("4.250000"),
            started_at=expired_in_week,
            status_code=200,
        )
        AgentccRequestLog.objects.create(
            organization=other_org,
            request_id="req-other-org",
            model="gpt-4o",
            provider="openai",
            api_key_id="gw-k-other",
            metadata={"auth_key_name": "other-key"},
            user_id="dave",
            cost=Decimal("9.500000"),
            started_at=expired_in_week,
            status_code=200,
        )

        counts = retention.purge_org_request_records(
            organization,
            retention.RetentionPolicy(request_log_days=1, attempt_days=1),
            now=fixed_now,
        )
        assert counts["logs"] == 1
        assert not AgentccRequestLog._base_manager.filter(
            organization=organization
        ).exists()
        # Other organization's logs remain untouched (tenant isolation).
        assert (
            AgentccRequestLog._base_manager.filter(organization=other_org).count() == 1
        )

        with patch(
            "agentcc.views.spend_summary.datetime",
            _fixed_datetime_class(fixed_now),
        ):
            weekly = _summary_for_org(admin_client, organization.id, "weekly")
            # Tenant isolation: filtering by other_org never leaks organization's ledger rows.
            other_only = admin_client.get(
                "/agentcc/spend-summary/",
                {"period": "weekly", "org_id": str(other_org.id)},
            )
            assert other_only.status_code == status.HTTP_200_OK
            assert list(other_only.json()["result"]["orgs"].keys()) == [
                str(other_org.id)
            ]
            # Paging with page_size=1 must still discover the org whose live logs are gone.
            seen_orgs: set[str] = set()
            cursor = None
            while True:
                params = {"period": "weekly", "page_size": 1}
                if cursor:
                    params["cursor"] = cursor
                resp = admin_client.get("/agentcc/spend-summary/", params)
                assert resp.status_code == status.HTTP_200_OK
                res = resp.json()["result"]
                seen_orgs.update(res["orgs"].keys())
                cursor = res.get("next_cursor")
                if not cursor:
                    break

        assert weekly == {
            "total_spend": 4.25,
            "per_key": {"week-key": 4.25},
            "per_user": {"carol": 4.25},
            "per_model": {"gpt-4o-mini": 4.25},
        }
        assert str(organization.id) in seen_orgs
        assert str(other_org.id) in seen_orgs

    def test_failed_delete_rolls_back_spend_ledger_upsert(
        self, organization, workspace
    ):
        """If log deletion fails inside the transaction, no ledger row is committed."""
        now = timezone.now()
        old_ts = now - timedelta(days=20)
        AgentccRequestLog.objects.create(
            organization=organization,
            workspace=workspace,
            request_id="req-rollback-1",
            model="gpt-4o",
            provider="openai",
            api_key_id="gw-k-rb",
            user_id="eve",
            cost=Decimal("6.000000"),
            started_at=old_ts,
            status_code=200,
        )

        class _ExplodingManager:
            def filter(self, *args, **kwargs):
                return self

            def only(self, *args, **kwargs):
                return self

            def delete(self):
                raise RuntimeError("simulated delete failure")

        pks = list(
            AgentccRequestLog._base_manager.filter(
                organization=organization
            ).values_list("pk", flat=True)
        )
        with pytest.raises(RuntimeError, match="simulated delete failure"):
            retention._rollup_and_delete_request_log_batch(
                pks, manager=_ExplodingManager()
            )

        assert (
            AgentccRequestLog._base_manager.filter(organization=organization).count()
            == 1
        )
        assert (
            AgentccSpendLedger.no_workspace_objects.filter(
                organization=organization
            ).count()
            == 0
        )
