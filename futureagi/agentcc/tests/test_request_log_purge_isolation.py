"""One organization's failure must not stop request-log retention for the rest."""

from __future__ import annotations

from datetime import timedelta
from unittest.mock import patch

import pytest
from django.utils import timezone

from accounts.models import Organization
from agentcc.models import AgentccOrgConfig, AgentccRequestLog
from agentcc.services import retention

pytestmark = [pytest.mark.django_db, pytest.mark.integration]


def test_purge_continues_past_a_failing_org_and_reports_it():
    now = timezone.now()
    logs = {}
    for name in ("Purge Org A", "Purge Org B"):
        org = Organization.objects.create(name=name)
        AgentccOrgConfig.no_workspace_objects.create(
            organization=org,
            version=1,
            is_active=True,
            privacy={"retention": {"request_log_days": 7}},
        )
        logs[str(org.pk)] = AgentccRequestLog.objects.create(
            organization=org,
            request_id=f"req-{org.pk}",
            model="gpt-4o",
            provider="openai",
            started_at=now - timedelta(days=10),
        )
    # Organizations are purged in id order, so fail the one that goes first.
    failing_id, healthy_id = sorted(logs)
    real_delete = retention._delete_expired_request_logs_for_org

    def flaky_delete(org_id, cutoff, **kwargs):
        if org_id == failing_id:
            raise RuntimeError("boom")
        return real_delete(org_id, cutoff, **kwargs)

    with (
        patch.object(
            retention, "_delete_expired_request_logs_for_org", side_effect=flaky_delete
        ),
        pytest.raises(Exception) as raised,
    ):
        retention.purge_expired_request_logs(now=now)

    assert not AgentccRequestLog._base_manager.filter(pk=logs[healthy_id].pk).exists()
    assert AgentccRequestLog._base_manager.filter(pk=logs[failing_id].pk).exists()
    # The run still fails, so the failure is not silently swallowed.
    assert isinstance(raised.value, retention.RetentionPurgeError)
