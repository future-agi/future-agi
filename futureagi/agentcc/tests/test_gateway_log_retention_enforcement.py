"""Tests for gateway request-log retention enforcement against org retention policies."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from agentcc.services import retention as gw_retention
from tfc.temporal.schedules import agentcc_retention

# Any entered days were saved since records are deleted by them.
SAVED = SimpleNamespace(request_log_days=1, attempt_days=1)


@pytest.fixture(autouse=True)
def _deletion_is_turned_on(settings):
    """These tests are about what goes then. Off: test_retention_counts_before_it_deletes."""
    settings.RETENTION_DELETES_DATA = True


def test_extract_privacy_request_log_days_handles_snake_and_camel_case():
    assert gw_retention.extract_privacy_request_log_days(None) is None
    assert gw_retention.extract_privacy_request_log_days({}) is None
    assert (
        gw_retention.extract_privacy_request_log_days(
            {"retention": {"request_log_days": 30}}
        )
        == 30
    )
    assert (
        gw_retention.extract_privacy_request_log_days(
            {"retention": {"requestLogDays": 14}}
        )
        == 14
    )
    assert (
        gw_retention.extract_privacy_request_log_days(
            {"retention": {"request_log_days": 0}}
        )
        is None
    )
    assert (
        gw_retention.extract_privacy_request_log_days(
            {"retention": {"request_log_days": True}}
        )
        is None
    )


@pytest.mark.parametrize(
    ("policy_days", "privacy", "expected"),
    [
        (90, {"retention": {"request_log_days": 30}}, 30),
        (30, {"retention": {"request_log_days": 180}}, 30),
        (30, {}, 30),
        (None, {"retention": {"request_log_days": 180}}, 180),
        (None, None, None),
    ],
    ids=["shorter TTL", "shorter policy", "policy alone", "TTL alone", "neither"],
)
def test_resolve_org_gateway_log_retention_days_picks_stricter_window(
    policy_days, privacy, expected
):
    with (
        patch(
            "ee.usage.services.retention_policy.plan_windows_enforced",
            return_value=True,
        ),
        patch(
            "ee.usage.services.retention_policy.get_effective_retention_days",
            return_value=policy_days,
        ),
        patch.object(gw_retention, "_saved_log_retention", return_value=SAVED),
    ):
        assert (
            gw_retention.resolve_org_gateway_log_retention_days(
                "org-1", privacy=privacy
            )
            == expected
        )


def test_a_failed_policy_lookup_is_an_error_and_never_the_stored_days():
    with (
        patch(
            "ee.usage.services.retention_policy.plan_windows_enforced",
            return_value=True,
        ),
        patch(
            "ee.usage.services.retention_policy.get_effective_retention_days",
            side_effect=RuntimeError("no database"),
        ),
        pytest.raises(RuntimeError, match="no database"),
    ):
        gw_retention.resolve_org_gateway_log_policy_days("org-1")


def test_purge_expired_request_logs_enforces_org_policy_even_without_org_config():
    now = datetime(2026, 12, 17, 12, 0, 0, tzinfo=UTC)
    cfg_org_a = SimpleNamespace(
        organization_id="org-a",
        privacy={"retention": {"request_log_days": 180}},
    )

    cfg_qs = MagicMock()
    cfg_qs.only.return_value = [cfg_org_a]
    policy_qs = MagicMock()
    policy_qs.values_list.return_value = ["org-a", "org-b"]

    seen_calls: list[tuple[str, datetime]] = []

    def fake_delete(org_id: str, cutoff: datetime, *, batch_size: int = 5000) -> int:
        seen_calls.append((org_id, cutoff))
        return 7 if org_id == "org-a" else 3

    with (
        patch(
            "ee.usage.services.retention_policy.plan_windows_enforced",
            return_value=True,
        ),
        patch(
            "agentcc.models.AgentccOrgConfig.no_workspace_objects.filter",
            return_value=cfg_qs,
        ) as mock_cfg_filter,
        patch(
            "ee.usage.models.retention_policy.OrganizationRetentionPolicy.objects.filter",
            return_value=policy_qs,
        ),
        patch(
            "ee.usage.services.retention_policy.get_effective_retention_days",
            side_effect=lambda org_id, _data_type, **_: {"org-a": 30, "org-b": 14}[
                org_id
            ],
        ),
        patch(
            "ee.usage.services.data_retention_enforcement.plan_entitlement_retention_days_by_org",
            return_value={},
        ),
        patch.object(gw_retention, "_saved_log_retention", return_value=SAVED),
        patch.object(
            gw_retention,
            "_delete_expired_request_logs_for_org",
            side_effect=fake_delete,
        ),
    ):
        result = gw_retention.purge_expired_request_logs(now=now)

    mock_cfg_filter.assert_called_once_with(deleted=False, is_active=True)
    assert result == {
        "org-a": {"request_logs": 7},
        "org-b": {"request_logs": 3},
    }
    assert seen_calls == [
        ("org-a", now - timedelta(days=30)),
        ("org-b", now - timedelta(days=14)),
    ]


def test_agentcc_retention_activity_calls_purge_and_returns_counts():
    expected = {"org-1": {"request_logs": 12}}
    with patch.object(
        gw_retention, "purge_expired_request_logs", return_value=expected
    ) as mock_purge:
        result = agentcc_retention.purge_expired_agentcc_request_logs_activity._original_func()
    assert result == expected
    mock_purge.assert_called_once_with()


@pytest.mark.django_db
def test_purge_expired_request_logs_db_active_longer_ttl_keeps_log_over_inactive_shorter_v1():
    from accounts.models import Organization
    from agentcc.models import (
        AgentccOrgConfig,
        AgentccRequestLog,
        AgentccSavedLogRetention,
    )

    now = datetime(2026, 12, 17, 12, 0, 0, tzinfo=UTC)
    org = Organization.objects.create(name="Retention Active Longer Org")
    AgentccOrgConfig.no_workspace_objects.create(
        organization=org,
        version=1,
        is_active=False,
        privacy={"retention": {"request_log_days": 7}},
    )
    AgentccOrgConfig.no_workspace_objects.create(
        organization=org,
        version=2,
        is_active=True,
        privacy={"retention": {"request_log_days": 365}},
    )
    AgentccSavedLogRetention.objects.create(organization=org, request_log_days=365)
    log = AgentccRequestLog.no_workspace_objects.create(
        organization=org,
        request_id="req-30d-keep",
        started_at=now - timedelta(days=30),
    )

    result = gw_retention.purge_expired_request_logs(now=now)

    assert result[str(org.id)] == {"request_logs": 0}
    assert AgentccRequestLog.no_workspace_objects.filter(id=log.id).exists()


@pytest.mark.django_db
def test_purge_expired_request_logs_db_active_shorter_ttl_deletes_log_over_inactive_unlimited_v1():
    from accounts.models import Organization
    from agentcc.models import (
        AgentccOrgConfig,
        AgentccRequestLog,
        AgentccSavedLogRetention,
    )

    now = datetime(2026, 12, 17, 12, 0, 0, tzinfo=UTC)
    org = Organization.objects.create(name="Retention Active Shorter Org")
    AgentccOrgConfig.no_workspace_objects.create(
        organization=org,
        version=1,
        is_active=False,
        privacy={},
    )
    AgentccOrgConfig.no_workspace_objects.create(
        organization=org,
        version=2,
        is_active=True,
        privacy={"retention": {"request_log_days": 7}},
    )
    AgentccSavedLogRetention.objects.create(organization=org, request_log_days=7)
    expired_log = AgentccRequestLog.no_workspace_objects.create(
        organization=org,
        request_id="req-30d-delete",
        started_at=now - timedelta(days=30),
    )
    fresh_log = AgentccRequestLog.no_workspace_objects.create(
        organization=org,
        request_id="req-2d-keep",
        started_at=now - timedelta(days=2),
    )

    result = gw_retention.purge_expired_request_logs(now=now)

    assert result[str(org.id)] == {"request_logs": 1}
    assert not AgentccRequestLog.no_workspace_objects.filter(id=expired_log.id).exists()
    assert AgentccRequestLog.no_workspace_objects.filter(id=fresh_log.id).exists()


@pytest.mark.django_db
@pytest.mark.parametrize("batch_size", [1, 2, 100])
def test_expired_request_logs_are_purged_in_batches_once(batch_size):
    """Every batch makes progress, also over equal start times and rows without
    one, and a second run finds nothing."""
    from accounts.models import Organization
    from agentcc.models import (
        AgentccOrgConfig,
        AgentccRequestLog,
        AgentccSavedLogRetention,
    )

    now = datetime(2026, 12, 17, 12, 0, 0, tzinfo=UTC)
    org = Organization.objects.create(name="Retention Batches Org")
    AgentccOrgConfig.no_workspace_objects.create(
        organization=org,
        version=1,
        is_active=True,
        privacy={"retention": {"request_log_days": 7}},
    )
    AgentccSavedLogRetention.objects.create(organization=org, request_log_days=7)
    same_time = now - timedelta(days=20)
    started = [same_time, same_time, same_time, now - timedelta(days=9), None, None]
    expired = [
        AgentccRequestLog.no_workspace_objects.create(
            organization=org, request_id=f"req-expired-{index}", started_at=started_at
        )
        for index, started_at in enumerate(started)
    ]
    AgentccRequestLog.no_workspace_objects.filter(
        organization=org, started_at__isnull=True
    ).update(created_at=now - timedelta(days=30))
    kept = AgentccRequestLog.no_workspace_objects.create(
        organization=org, request_id="req-kept", started_at=now - timedelta(days=6)
    )

    first = gw_retention.purge_expired_request_logs(now=now, batch_size=batch_size)
    second = gw_retention.purge_expired_request_logs(now=now, batch_size=batch_size)

    assert first == {str(org.id): {"request_logs": len(expired)}}
    assert second == {str(org.id): {"request_logs": 0}}
    assert list(
        AgentccRequestLog._base_manager.filter(organization=org).values_list(
            "id", flat=True
        )
    ) == [kept.id]
