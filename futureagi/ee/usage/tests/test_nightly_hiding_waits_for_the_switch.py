"""The nightly job of Cloud hides nothing until ``RETENTION_DELETES_DATA`` is on."""

from __future__ import annotations

import importlib
from datetime import timedelta
from unittest.mock import MagicMock

import pytest
from django.utils import timezone

from agentcc.models import AgentccRequestLog
from ee.usage.models.usage import PlanEntitlement
from ee.usage.tests.test_data_retention_enforcement_db import (
    _make_org_context,
    _make_sim_call_and_snapshot,
)
from tfc.ee_loader import has_ee
from tfc.temporal.schedules.retention import soft_delete_expired_data_activity

# The job itself lives in the private cloud overlay (ee/cloud).
pytestmark = [
    pytest.mark.django_db,
    pytest.mark.skipif(not has_ee("ee.cloud"), reason="requires ee/cloud (OSS lane)"),
]


@pytest.mark.parametrize(
    ("switch", "hidden"),
    [(None, False), (False, False), (True, True)],
    ids=["not set", "off", "on"],
)
def test_old_logs_and_calls_are_hidden_only_with_the_switch_on(
    monkeypatch, settings, switch, hidden
):
    settings.RETENTION_DELETES_DATA = switch
    settings.RETENTION_DRY_RUN_ENABLED = False
    # Outside Cloud the days of a plan that nobody chose hide nothing.
    monkeypatch.setattr("tfc.retention_switch.runs_cloud", lambda: True)
    monkeypatch.setattr(
        importlib.import_module("ee.cloud.billing.entitlements_v2"),
        "effective_cloud_retention_days",
        lambda _org_id, _data_type, **_kwargs: 30,
    )
    org, workspace, user = _make_org_context("nightly")
    old = timezone.now() - timedelta(days=400)
    log = AgentccRequestLog.no_workspace_objects.create(
        organization=org, request_id="req-400", started_at=old
    )
    AgentccRequestLog._base_manager.filter(pk=log.pk).update(created_at=old)
    call, _snapshot = _make_sim_call_and_snapshot(org, workspace, user, created_at=old)

    result = soft_delete_expired_data_activity._original_func()

    log.refresh_from_db()
    call.refresh_from_db()
    assert log.deleted is hidden
    assert bool(result) is hidden
    if not hidden:
        assert call.deleted is False


@pytest.mark.parametrize(
    ("counts_only", "days_after"),
    [(True, 90), (False, 30)],
    ids=["count only", "not"],
)
def test_a_run_that_only_counts_changes_nothing(
    monkeypatch, settings, counts_only, days_after
):
    settings.RETENTION_DELETES_DATA = None
    settings.RETENTION_DRY_RUN_ENABLED = counts_only
    job_log = MagicMock()
    monkeypatch.setattr(
        importlib.import_module("ee.usage.tasks.retention"), "logger", job_log
    )
    org, _workspace, _user = _make_org_context("count")
    old = timezone.now() - timedelta(days=400)
    log = AgentccRequestLog.no_workspace_objects.create(
        organization=org, request_id="req-400", started_at=old
    )
    AgentccRequestLog._base_manager.filter(pk=log.pk).update(created_at=old)
    # The customer went from 90 days to 30, and the waiting time ended yesterday.
    yesterday = int(timezone.now().timestamp()) // 86400 - 1
    for name, value in (
        ("days", 90),
        ("pending_days", 30),
        ("grace_until_day", yesterday),
    ):
        PlanEntitlement.objects.create(
            organization=org,
            plan="custom",
            feature=f"retention_gateway_logs_{name}",
            value_int=value,
        )

    assert soft_delete_expired_data_activity._original_func() == {}

    log.refresh_from_db()
    assert log.deleted is False
    window = PlanEntitlement.objects.get(
        organization=org, feature="retention_gateway_logs_days"
    )
    assert window.value_int == days_after
    counted = [
        call.kwargs
        for call in job_log.info.call_args_list
        if call.args == ("soft_delete_dry_run",)
        and call.kwargs["org_id"] == str(org.id)
    ]
    assert [entry["eligible_rows"] for entry in counted] == [1] * counts_only
