"""Tests for usage ingest timestamp window enforcement (35d past / 5m future)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from rest_framework.test import APIClient

from ee.usage.models.billing_ledger import UsageEventRefusal
from ee.usage.models.usage import UsageEventLog
from ee.usage.services import usage_ingest
from ee.usage.tests.ledger_support import v1_event, with_catalog

NOW = datetime(2026, 11, 30, 12, 0, tzinfo=UTC)
URL = "/usage/ledger/v1/events/"


@pytest.mark.unit
def test_require_event_timestamp_in_window_enforces_35d_past_and_5m_future():
    # 34 days old -> accepted
    usage_ingest.require_event_timestamp_in_window(
        NOW - timedelta(days=34), received_at=NOW
    )
    # Exactly 35 days old -> accepted (boundary)
    usage_ingest.require_event_timestamp_in_window(
        NOW - timedelta(days=35), received_at=NOW
    )
    # Exactly 5 minutes in the future -> accepted (boundary)
    usage_ingest.require_event_timestamp_in_window(
        NOW + timedelta(minutes=5), received_at=NOW
    )

    # 36 days old -> rejected 400
    with pytest.raises(usage_ingest.EventTimestampOutOfWindow) as too_old:
        usage_ingest.require_event_timestamp_in_window(
            NOW - timedelta(days=36), received_at=NOW
        )
    assert too_old.value.status_code == 400
    assert too_old.value.reason == "beyond_lateness_window"

    # 10 minutes in the future -> rejected 400
    with pytest.raises(usage_ingest.EventTimestampOutOfWindow) as too_future:
        usage_ingest.require_event_timestamp_in_window(
            NOW + timedelta(minutes=10), received_at=NOW
        )
    assert too_future.value.status_code == 400
    assert too_future.value.reason == "occurred_at_in_future"

    # Naive timestamp -> rejected 400
    with pytest.raises(usage_ingest.EventTimestampOutOfWindow) as naive_err:
        usage_ingest.require_event_timestamp_in_window(
            datetime(2026, 11, 30, 12, 0), received_at=NOW
        )
    assert naive_err.value.status_code == 400
    assert naive_err.value.reason == "malformed_event"

    # Explicit staff override permits backfill timestamps only when requested.
    usage_ingest.require_event_timestamp_in_window(
        NOW - timedelta(days=90), received_at=NOW, staff_override=True
    )


@pytest.mark.integration
def test_service_credential_http_ingest_enforces_timestamp_window(
    organization, workspace
):
    with with_catalog():
        credential, token = usage_ingest.create_service_credential(
            "svc-ts-window",
            systems=["ee_daemon"],
            products=["agents"],
            bindings=[(organization, workspace.pk)],
        )
        client = APIClient()
        client.credentials(HTTP_AUTHORIZATION=f"Bearer {token}")

        now = datetime.now(UTC)

        def _event(name: str, occurred: datetime) -> dict:
            return v1_event(
                organization.pk,
                f"omega:usage:v1:{organization.pk}:{workspace.pk}:task:{name}:run",
                dimension="agent_runs",
                event_type="task_run",
                product="agents",
                unit="runs",
                quantity="1",
                occurred_at=occurred.strftime("%Y-%m-%dT%H:%M:%SZ"),
                system="ee_daemon",
                ref=f"task:{name}",
                workspace_id=workspace.pk,
                agent_id="agent_a",
                agent_run_id="run_a",
            )

        ev_old = _event("old_36d", now - timedelta(days=36))
        ev_future = _event("future_10m", now + timedelta(minutes=10))
        ev_ok = _event("ok_34d", now - timedelta(days=34))

        resp = client.post(URL, {"events": [ev_old, ev_future, ev_ok]}, format="json")
        assert resp.status_code == 200
        results = resp.json()["results"]
        assert [(r["status"], r.get("reason")) for r in results] == [
            ("refused", "beyond_lateness_window"),
            ("refused", "occurred_at_in_future"),
            ("accepted", None),
        ]

        # Only the in-window event was stored; both out-of-window events logged refusals.
        assert UsageEventLog.objects.filter(organization=organization).count() == 1
        refusal_reasons = set(
            UsageEventRefusal.objects.filter(credential=credential).values_list(
                "reason", flat=True
            )
        )
        assert refusal_reasons == {"beyond_lateness_window", "occurred_at_in_future"}
