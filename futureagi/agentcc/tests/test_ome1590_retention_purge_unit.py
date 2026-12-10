"""OME-1590 unit tests: gateway log purge enforces saved OrganizationRetentionPolicy."""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import patch

from agentcc.services import retention as ret

NOW = datetime(2026, 12, 10, 12, 0, 0, tzinfo=UTC)


def test_effective_policy_uses_saved_window_when_privacy_ttl_unset():
    org = SimpleNamespace(id="org-saved-only")
    with patch.object(ret, "_saved_gateway_retention_days", return_value=14):
        policy = ret.effective_retention_policy(org, privacy={})
    assert policy.is_set is True
    assert policy.request_log_days == 14
    assert policy.attempt_days == 14


def test_effective_policy_picks_stricter_when_privacy_shorter_than_saved():
    org = SimpleNamespace(id="org-priv-shorter")
    with patch.object(ret, "_saved_gateway_retention_days", return_value=30):
        policy = ret.effective_retention_policy(
            org, privacy={"retention": {"request_log_days": 7}}
        )
    assert policy.request_log_days == 7
    assert policy.attempt_days == 7


def test_effective_policy_picks_stricter_when_saved_shorter_than_privacy():
    org = SimpleNamespace(id="org-saved-shorter")
    with patch.object(ret, "_saved_gateway_retention_days", return_value=14):
        policy = ret.effective_retention_policy(
            org, privacy={"retention": {"request_log_days": 90, "attempt_days": 60}}
        )
    assert policy.request_log_days == 14
    assert policy.attempt_days == 14


def test_purge_expired_request_logs_runs_for_saved_policy_even_without_privacy_ttl():
    org_with_saved_only = SimpleNamespace(id="org-1")
    org_with_none = SimpleNamespace(id="org-2")
    purged_calls = []

    def _fake_purge(org, policy, now, batch_size):
        purged_calls.append((org.id, policy.request_log_days, policy.attempt_days))
        return {"request_logs": 2, "outcomes": 1, "attempts": 3}

    with (
        patch.object(
            ret,
            "_orgs_for_retention_purge",
            return_value=[(org_with_saved_only, {}), (org_with_none, {})],
        ),
        patch.object(
            ret,
            "_saved_gateway_retention_days",
            side_effect=lambda oid: 14 if oid == "org-1" else None,
        ),
        patch.object(ret, "_purge_org", side_effect=_fake_purge),
        patch.object(ret, "log_audit"),
    ):
        result = ret.purge_expired_request_logs(now=NOW)

    assert purged_calls == [("org-1", 14, 14)]
    assert result == {"org-1": {"request_logs": 2, "outcomes": 1, "attempts": 3}}
