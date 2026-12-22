"""Tests for grouping daily budget caps and unknown-cost reservation reconciliation."""

import json
import uuid
from decimal import Decimal
from io import StringIO

import pytest
from django.core.management import call_command
from django.test import override_settings

from tracer.models.trace_grouping import TraceGroupingCall, TraceGroupingScope
from tracer.services.grouping.accounting import (
    reconcile_unknown_call,
    reserve_call,
    settle_call,
)
from tracer.services.grouping.control import GroupingConflict
from tracer.tests.test_grouping_runtime import _claimed_runtime

pytestmark = [pytest.mark.django_db]


@override_settings(
    ERROR_FEED_GROUPING_ENABLED=True,
    ERROR_FEED_GROUPING_ALL_PROJECTS=True,
    ERROR_FEED_GROUPING_DEBOUNCE_SECONDS=0,
    ERROR_FEED_GROUPING_BUDGET_ENFORCED=True,
    ERROR_FEED_GROUPING_PROJECT_BUDGET_USD="10.00",
    ERROR_FEED_GROUPING_WORK_BUDGET_USD="10.00",
    ERROR_FEED_GROUPING_TENANT_BUDGET_USD="10.00",
    ERROR_FEED_GROUPING_DAILY_BUDGET_USD="0.015",
)
def test_daily_budget_cap_blocks_excess_reservations_same_day(
    observe_project, monkeypatch
):
    _, claim = _claimed_runtime(observe_project, monkeypatch)
    attempt_id = uuid.UUID(claim["attempt_id"])
    digest = "sha256:" + "d" * 64

    first = reserve_call(
        attempt_id=attempt_id,
        lease_token=claim["lease_token"],
        request_key="daily-1",
        request_digest=digest,
        max_cost_usd="0.010000000",
    )
    assert first["created"] is True

    with pytest.raises(GroupingConflict, match="budget"):
        reserve_call(
            attempt_id=attempt_id,
            lease_token=claim["lease_token"],
            request_key="daily-2",
            request_digest=digest,
            max_cost_usd="0.010000000",
        )


@override_settings(
    ERROR_FEED_GROUPING_ENABLED=True,
    ERROR_FEED_GROUPING_ALL_PROJECTS=True,
    ERROR_FEED_GROUPING_DEBOUNCE_SECONDS=0,
    ERROR_FEED_GROUPING_BUDGET_ENFORCED=True,
    ERROR_FEED_GROUPING_PROJECT_BUDGET_USD="10.00",
    ERROR_FEED_GROUPING_WORK_BUDGET_USD="10.00",
    ERROR_FEED_GROUPING_TENANT_BUDGET_USD="10.00",
)
def test_reconcile_unknown_call_releases_reservation_and_records_actual_cost(
    observe_project, monkeypatch
):
    _, claim = _claimed_runtime(observe_project, monkeypatch)
    attempt_id = uuid.UUID(claim["attempt_id"])
    digest = "sha256:" + "e" * 64
    request = {
        "attempt_id": attempt_id,
        "lease_token": claim["lease_token"],
        "request_key": "unknown-call-1",
        "request_digest": digest,
    }
    reserved = reserve_call(**request, max_cost_usd="5.000000000")
    call_id = uuid.UUID(reserved["receipt_id"])
    settle_call(
        **request,
        status="unknown",
        result=None,
        model_used=None,
        input_tokens=None,
        output_tokens=None,
        cost_usd=None,
    )

    scope = TraceGroupingScope.no_workspace_objects.get(project=observe_project)
    assert scope.reserved_usd == Decimal("5.000000000")
    assert scope.spent_usd == Decimal("0")

    preview = reconcile_unknown_call(
        call_id=call_id,
        cost_usd="0.125000000",
        gateway_request_id="gw-req-123",
        apply=False,
    )
    assert preview["apply"] is False
    assert preview["status"] == "unknown"
    scope.refresh_from_db()
    assert scope.reserved_usd == Decimal("5.000000000")

    out = StringIO()
    call_command(
        "reconcile_grouping_unknown_calls",
        "--call-id",
        str(call_id),
        "--cost-usd",
        "0.125000000",
        "--gateway-request-id",
        "gw-req-123",
        "--apply",
        stdout=out,
    )
    applied = json.loads(out.getvalue())
    assert applied["apply"] is True
    assert applied["status"] == "settled"
    assert applied["gateway_request_id"] == "gw-req-123"

    call = TraceGroupingCall.no_workspace_objects.get(pk=call_id)
    assert call.status == "settled"
    assert call.cost_usd == Decimal("0.125000000")

    scope.refresh_from_db()
    assert scope.reserved_usd == Decimal("0")
    assert scope.spent_usd == Decimal("0.125000000")

    with pytest.raises(GroupingConflict, match="unknown-status"):
        reconcile_unknown_call(call_id=call_id, cost_usd="0.125000000", apply=True)
