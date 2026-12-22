"""Unit and API tests for gateway sessions activity/pagination and analytics fixes."""

from __future__ import annotations

from datetime import timedelta
from decimal import Decimal

import pytest
from django.utils import timezone
from rest_framework import status

from agentcc.models import AgentccAPIKey, AgentccRequestLog, AgentccSession
from agentcc.services.analytics import (
    get_cost_breakdown,
    get_error_breakdown,
    get_usage_timeseries,
)
from agentcc.services.provider_label import MANAGED_MODE_LABEL, OWN_KEY_LABEL


def _log(organization, workspace, **overrides):
    idx = AgentccRequestLog.no_workspace_objects.count()
    defaults = {
        "organization": organization,
        "workspace": workspace,
        "request_id": f"req-{overrides.get('model', 'm')}-{idx}",
        "model": "gpt-4o",
        "provider": "openai",
        "status_code": 200,
        "is_error": False,
        "cost": Decimal("0.25"),
        "total_tokens": 100,
        "input_tokens": 60,
        "output_tokens": 40,
        "latency_ms": 120,
        "started_at": timezone.now() - timedelta(minutes=5),
    }
    defaults.update(overrides)
    return AgentccRequestLog.no_workspace_objects.create(**defaults)


@pytest.mark.integration
@pytest.mark.api
class TestSessionActivityAndPagination:
    def test_idle_session_reads_closed_and_exposes_last_request_at(
        self, auth_client, organization, workspace
    ):
        old_ts = timezone.now() - timedelta(hours=2)
        recent_ts = timezone.now() - timedelta(minutes=2)

        idle_sess = AgentccSession.no_workspace_objects.create(
            organization=organization,
            workspace=workspace,
            session_id="sess-idle-1",
            name="Idle Session",
            status=AgentccSession.ACTIVE,
        )
        active_sess = AgentccSession.no_workspace_objects.create(
            organization=organization,
            workspace=workspace,
            session_id="sess-active-1",
            name="Active Session",
            status=AgentccSession.ACTIVE,
        )
        _log(
            organization,
            workspace,
            session_id=idle_sess.session_id,
            started_at=old_ts,
        )
        _log(
            organization,
            workspace,
            session_id=active_sess.session_id,
            started_at=recent_ts,
        )

        resp = auth_client.get("/agentcc/sessions/")
        assert resp.status_code == status.HTTP_200_OK
        rows = resp.json().get("results") or resp.json().get("result") or []
        by_id = {row["session_id"]: row for row in rows}

        assert by_id["sess-idle-1"]["status"] == AgentccSession.CLOSED
        assert by_id["sess-idle-1"]["closed_reason"] == "idle"
        assert by_id["sess-idle-1"]["last_request_at"] is not None

        assert by_id["sess-active-1"]["status"] == AgentccSession.ACTIVE
        assert by_id["sess-active-1"]["closed_reason"] == ""
        assert by_id["sess-active-1"]["last_request_at"] is not None

        active_only = auth_client.get("/agentcc/sessions/?status=active")
        assert active_only.status_code == status.HTTP_200_OK
        active_rows = (
            active_only.json().get("results") or active_only.json().get("result") or []
        )
        assert [r["session_id"] for r in active_rows] == ["sess-active-1"]

    def test_sessions_page_past_last_returns_empty_page_with_previous_link(
        self, auth_client, organization, workspace
    ):
        AgentccSession.no_workspace_objects.create(
            organization=organization,
            workspace=workspace,
            session_id="sess-page-1",
            name="Page Session",
            status=AgentccSession.ACTIVE,
        )

        resp = auth_client.get("/agentcc/sessions/?page=99")
        assert resp.status_code == status.HTTP_200_OK
        body = resp.json()
        assert body["count"] >= 1
        assert body["results"] == []
        assert body["next"] is None
        assert body["previous"] is not None


@pytest.mark.integration
class TestAnalyticsGroupingsAndLabels:
    def test_usage_timeseries_never_emits_blank_series_name(
        self, organization, workspace
    ):
        now = timezone.now()
        _log(organization, workspace, model="", started_at=now - timedelta(minutes=10))
        qs = AgentccRequestLog.no_workspace_objects.filter(organization=organization)

        result = get_usage_timeseries(
            qs, now - timedelta(hours=1), now, "hour", group_by="model"
        )
        assert "" not in result["groups"]
        assert "unknown" in result["groups"]

    def test_cost_breakdown_by_api_key_resolves_key_name(
        self, organization, workspace, user
    ):
        now = timezone.now()
        api_key = AgentccAPIKey.no_workspace_objects.create(
            organization=organization,
            user=user,
            gateway_key_id="gw-cost-key-1",
            key_prefix="sk-agentcc-c",
            name="Billing Key Alpha",
            status=AgentccAPIKey.ACTIVE,
        )
        _log(
            organization,
            workspace,
            api_key_id=api_key.gateway_key_id,
            cost=Decimal("1.50"),
            started_at=now - timedelta(minutes=5),
        )
        _log(
            organization,
            workspace,
            api_key_id="gw-deleted-key-9",
            cost=Decimal("0.50"),
            started_at=now - timedelta(minutes=4),
        )
        qs = AgentccRequestLog.no_workspace_objects.filter(organization=organization)

        result = get_cost_breakdown(
            qs,
            now - timedelta(hours=1),
            now,
            group_by="api_key_id",
            organization_id=organization.id,
        )
        names = [item["name"] for item in result["breakdown"]]
        assert "Billing Key Alpha" in names
        assert "gw-cost-key-1" not in names
        assert "gw-deleted-key-9" in names

    def test_billing_mode_and_error_category_groupings_are_supported(
        self, organization, workspace
    ):
        now = timezone.now()
        _log(
            organization,
            workspace,
            billing_mode="managed",
            is_error=True,
            status_code=429,
            error_category="budget_limit",
            started_at=now - timedelta(minutes=10),
        )
        _log(
            organization,
            workspace,
            billing_mode="byok",
            is_error=True,
            status_code=502,
            error_category="provider_error",
            started_at=now - timedelta(minutes=5),
        )
        qs = AgentccRequestLog.no_workspace_objects.filter(organization=organization)

        usage = get_usage_timeseries(
            qs, now - timedelta(hours=1), now, "hour", group_by="billing_mode"
        )
        assert usage["group_by"] == "billing_mode"
        assert set(usage["groups"].keys()) == {MANAGED_MODE_LABEL, OWN_KEY_LABEL}

        cost = get_cost_breakdown(
            qs, now - timedelta(hours=1), now, group_by="billing_mode"
        )
        assert cost["group_by"] == "billing_mode"
        assert {item["name"] for item in cost["breakdown"]} == {
            MANAGED_MODE_LABEL,
            OWN_KEY_LABEL,
        }

        errors_by_mode = get_error_breakdown(
            qs, now - timedelta(hours=1), now, "hour", group_by="billing_mode"
        )
        assert errors_by_mode["group_by"] == "billing_mode"
        assert {item["name"] for item in errors_by_mode["breakdown"]} == {
            MANAGED_MODE_LABEL,
            OWN_KEY_LABEL,
        }

        errors_by_cat = get_error_breakdown(
            qs, now - timedelta(hours=1), now, "hour", group_by="error_category"
        )
        assert errors_by_cat["group_by"] == "error_category"
        assert {item["name"] for item in errors_by_cat["breakdown"]} == {
            "budget_limit",
            "provider_error",
        }
