"""Tests for gateway request-log retention enforcement against org retention policies."""

from __future__ import annotations

from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from agentcc.services import retention as gw_retention
from tfc.temporal.schedules import agentcc_retention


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


def test_resolve_org_gateway_log_retention_days_picks_stricter_window():
    now = datetime(2026, 12, 17, 12, 0, 0, tzinfo=UTC)
    policy_90 = SimpleNamespace(
        data_type="gateway_logs",
        retention_days=90,
        pending_days=None,
        pending_effective_at=None,
    )
    policy_30 = SimpleNamespace(
        data_type="gateway_logs",
        retention_days=30,
        pending_days=None,
        pending_effective_at=None,
    )

    with patch(
        "ee.usage.services.retention_policy.get_effective_retention_days",
        return_value=None,
    ):
        # Stricter privacy TTL (30) beats org policy (90)
        assert (
            gw_retention.resolve_org_gateway_log_retention_days(
                "org-1",
                privacy={"retention": {"request_log_days": 30}},
                now=now,
                policy_row=policy_90,
            )
            == 30
        )
        # Stricter org policy (30) beats privacy TTL (180)
        assert (
            gw_retention.resolve_org_gateway_log_retention_days(
                "org-1",
                privacy={"retention": {"request_log_days": 180}},
                now=now,
                policy_row=policy_30,
            )
            == 30
        )
        # Org policy alone applies when no privacy TTL is set
        assert (
            gw_retention.resolve_org_gateway_log_retention_days(
                "org-1",
                privacy={},
                now=now,
                policy_row=policy_30,
            )
            == 30
        )
        # Matured pending shortening takes effect
        policy_matured = SimpleNamespace(
            data_type="gateway_logs",
            retention_days=90,
            pending_days=14,
            pending_effective_at=now - timedelta(hours=1),
        )
        assert (
            gw_retention.resolve_org_gateway_log_retention_days(
                "org-1",
                privacy=None,
                now=now,
                policy_row=policy_matured,
            )
            == 14
        )
        # Unmatured pending shortening keeps active retention_days
        policy_unmatured = SimpleNamespace(
            data_type="gateway_logs",
            retention_days=90,
            pending_days=14,
            pending_effective_at=now + timedelta(days=3),
        )
        assert (
            gw_retention.resolve_org_gateway_log_retention_days(
                "org-1",
                privacy=None,
                now=now,
                policy_row=policy_unmatured,
            )
            == 90
        )


def test_purge_expired_request_logs_enforces_org_policy_even_without_org_config():
    now = datetime(2026, 12, 17, 12, 0, 0, tzinfo=UTC)
    cfg_org_a = SimpleNamespace(
        organization_id="org-a",
        privacy={"retention": {"request_log_days": 180}},
    )
    policy_org_a = SimpleNamespace(
        organization_id="org-a",
        data_type="gateway_logs",
        retention_days=30,
        pending_days=None,
        pending_effective_at=None,
    )
    policy_org_b = SimpleNamespace(
        organization_id="org-b",
        data_type="gateway_logs",
        retention_days=90,
        pending_days=14,
        pending_effective_at=now - timedelta(days=1),
    )
    # The Developer plan's 14 days with no pending change were never chosen.
    policy_org_c = SimpleNamespace(
        organization_id="org-c",
        data_type="gateway_logs",
        retention_days=14,
        pending_days=None,
        pending_effective_at=None,
    )

    cfg_qs = MagicMock()
    cfg_qs.only.return_value = [cfg_org_a]
    policy_qs = MagicMock()
    policy_qs.only.return_value = [policy_org_a, policy_org_b, policy_org_c]

    seen_calls: list[tuple[str, datetime]] = []

    def fake_delete(org_id: str, cutoff: datetime, *, batch_size: int = 5000) -> int:
        seen_calls.append((org_id, cutoff))
        return 7 if org_id == "org-a" else 3

    with (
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
            return_value=None,
        ),
        patch(
            "ee.usage.services.data_retention_enforcement.plan_entitlement_retention_days_by_org",
            return_value={},
        ),
        patch.object(
            gw_retention, "enforced_privacy", side_effect=lambda _org, privacy: privacy
        ),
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
    from agentcc.models import AgentccOrgConfig, AgentccRequestLog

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
    from agentcc.models import AgentccOrgConfig, AgentccRequestLog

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
    # Marked, not removed.
    stored = AgentccRequestLog._base_manager.get(id=expired_log.id)
    assert stored.deleted is True
    assert stored.deleted_at is not None


@pytest.mark.django_db
@pytest.mark.parametrize("batch_size", [1, 2, 100])
def test_expired_request_logs_are_marked_in_batches_once(batch_size):
    """Every batch makes progress, also over equal start times and rows without
    one, and a second run finds nothing: marked rows are never selected again."""
    from accounts.models import Organization
    from agentcc.models import AgentccOrgConfig, AgentccRequestLog

    now = datetime(2026, 12, 17, 12, 0, 0, tzinfo=UTC)
    org = Organization.objects.create(name="Retention Batches Org")
    AgentccOrgConfig.no_workspace_objects.create(
        organization=org,
        version=1,
        is_active=True,
        privacy={"retention": {"request_log_days": 7}},
    )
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
    rows = AgentccRequestLog._base_manager.filter(organization=org)
    marked = dict(rows.filter(deleted=True).values_list("id", "deleted_at"))
    second = gw_retention.purge_expired_request_logs(now=now, batch_size=batch_size)

    assert first == {str(org.id): {"request_logs": len(expired)}}
    assert set(marked) == {log.id for log in expired}
    assert second == {str(org.id): {"request_logs": 0}}
    assert dict(rows.filter(deleted=True).values_list("id", "deleted_at")) == marked
    assert list(rows.filter(deleted=False).values_list("id", flat=True)) == [kept.id]


NOW = datetime(2026, 12, 17, 12, 0, 0, tzinfo=UTC)
UPGRADED_AT = NOW - timedelta(days=5)


@contextmanager
def _upgraded(at=UPGRADED_AT):
    with patch("tfc.utils.upgrade_time.migration_applied_at", return_value=at):
        yield


def _org_with_versions(before, since):
    """An org whose saves on v1.68, then after the upgrade, held these log TTLs.
    The last one is active. Returns the org, its versions and a 60-day-old log."""
    from accounts.models import Organization
    from agentcc.models import AgentccOrgConfig, AgentccRequestLog

    org = Organization.objects.create(name="Retention upgraded org")
    times = [UPGRADED_AT - timedelta(hours=n) for n in range(len(before), 0, -1)]
    times += [UPGRADED_AT + timedelta(hours=n) for n in range(1, len(since) + 1)]
    versions = []
    for number, (days, saved_at) in enumerate(
        zip([*before, *since], times, strict=True), 1
    ):
        version = AgentccOrgConfig.no_workspace_objects.create(
            organization=org,
            version=number,
            is_active=number == len(times),
            privacy={"retention": {"request_log_days": days}},
        )
        AgentccOrgConfig._base_manager.filter(pk=version.pk).update(
            created_at=saved_at, updated_at=saved_at
        )
        versions.append(version)
    log = AgentccRequestLog.no_workspace_objects.create(
        organization=org, request_id="req-60d", started_at=NOW - timedelta(days=60)
    )
    return org, versions, log


def _is_hidden(log):
    from agentcc.models import AgentccRequestLog

    return AgentccRequestLog._base_manager.get(pk=log.pk).deleted


@pytest.mark.django_db
@pytest.mark.parametrize(
    "before,since,hidden",
    [
        pytest.param([30], [], False, id="nothing-saved-since"),
        pytest.param([30], [30, 30], False, id="copied-by-other-saves"),
        pytest.param([30], [7], True, id="changed"),
        pytest.param([30], [None, 30], True, id="cleared-and-set-again"),
        pytest.param([30, None], [30], True, id="was-cleared-before-the-upgrade"),
        pytest.param([], [30], True, id="new-org"),
    ],
)
def test_a_ttl_from_before_the_upgrade_waits_for_a_change(before, since, hidden):
    """v1.68 stored the setting and kept every log, so the upgrade hides none."""
    from agentcc.services.log_ingestion import _retention_cutoff

    org, _, log = _org_with_versions(before, since)

    with _upgraded():
        result = gw_retention.purge_expired_request_logs(now=NOW)
        records = gw_retention.purge_expired_request_records(now=NOW)
        cutoff = _retention_cutoff(org, now=NOW)

    assert _is_hidden(log) is hidden
    assert result == ({str(org.id): {"request_logs": 1}} if hidden else {})
    assert bool(records) is hidden
    assert (cutoff is not None) is hidden


@pytest.mark.django_db
@pytest.mark.parametrize("doubt", ["restored", "deleted", "no-record"])
def test_in_doubt_an_old_ttl_hides_no_log(doubt):
    """The TTL of a version restored on v1.68, or deleted since, was in force at the
    upgrade too; without a record of the upgrade every TTL may be an old one."""
    from agentcc.models import AgentccOrgConfig

    before, since = ([30, None], [30]) if doubt == "restored" else ([None, 30], [30])
    org, versions, log = _org_with_versions(before, since)
    version = AgentccOrgConfig._base_manager.filter(pk=versions[before.index(30)].pk)
    if doubt == "restored":
        version.update(updated_at=UPGRADED_AT - timedelta(minutes=1))
    if doubt == "deleted":
        version.update(deleted=True)

    with _upgraded(None if doubt == "no-record" else UPGRADED_AT):
        assert gw_retention.purge_expired_request_logs(now=NOW) == {}

    assert _is_hidden(log) is False


def test_the_migration_that_dates_the_upgrade_exists():
    from pathlib import Path

    import agentcc

    app, name = gw_retention.TTL_ENFORCED_SINCE_MIGRATION
    assert app == "prism"
    assert (Path(agentcc.__file__).parent / "migrations" / f"{name}.py").is_file()
