"""The fi-collector usage events, as the billing side reads them.

Pins the wire contract between ``fi-collector/pkg/auth/usage.go`` and the
billing consumer:

- storage-mode ``observe_add`` entries carry payload byte counts and span count;
- events-mode ``tracing_event`` entries carry ``traces + spans`` as amount along
  with byte telemetry (``payload_bytes``, ``raw_bytes``, ``stored_bytes``);
- event ids are UUIDv5 under the shared collector billing namespace, scoped by
  organization for single-trace requests so a re-export repeats its id while
  another organization sending the same trace id gets its own;
- the ledger keeps one row per event id, and the consumer bills a repeated id
  once, whichever of two amounts arrives first.
"""

from __future__ import annotations

import json
import uuid
from datetime import datetime
from decimal import Decimal

import pytest
from django.db import IntegrityError, transaction

from ee.usage.schemas.events import UsageEvent
from tfc.ee_loader import has_ee

# fi-collector pkg/auth billingDedupNS.
BILLING_NAMESPACE = uuid.UUID("a7c3e1f0-5d29-4b6a-8c14-9f2b0e6d3a71")
ORG_A = "00000000-0000-4000-8000-0000000000a1"
ORG_B = "00000000-0000-4000-8000-0000000000b2"
TIMESTAMP = "2026-11-28T12:00:00Z"

requires_cloud_billing = pytest.mark.skipif(
    not has_ee("ee.cloud"), reason="requires ee/cloud billing.yaml and its consumer"
)


def _storage_fields(
    *,
    org_id: str = ORG_A,
    spans: int = 3,
    payload_bytes: int = 10000,
    dedup_key: str = f"{ORG_A}:trace-0001",
    event_id: str | None = None,
    timestamp: str = TIMESTAMP,
) -> dict[str, str]:
    """Flat string fields matching fi-collector storage-mode XADD."""
    return {
        "event_id": event_id or str(uuid.uuid5(BILLING_NAMESPACE, dedup_key)),
        "org_id": org_id,
        "event_type": "observe_add",
        "timestamp": timestamp,
        "amount": str(payload_bytes),
        "properties": json.dumps(
            {
                "spans": spans,
                "source": "fi-collector",
                "payload_bytes": payload_bytes,
                "raw_bytes": payload_bytes,
                "stored_bytes": payload_bytes,
            },
            separators=(",", ":"),
        ),
    }


def _events_fields(
    *,
    org_id: str = ORG_A,
    traces: int = 1,
    spans: int = 3,
    payload_bytes: int = 10000,
    dedup_key: str = f"{ORG_A}:trace-events",
    event_id: str | None = None,
    timestamp: str = TIMESTAMP,
) -> dict[str, str]:
    """Flat string fields matching fi-collector events-mode XADD."""
    tracing_units = traces + spans
    return {
        "event_id": event_id or str(uuid.uuid5(BILLING_NAMESPACE, dedup_key)),
        "org_id": org_id,
        "event_type": "tracing_event",
        "timestamp": timestamp,
        "amount": str(tracing_units),
        "properties": json.dumps(
            {
                "traces": tracing_units,
                "source": "fi-collector",
                "payload_bytes": payload_bytes,
                "raw_bytes": payload_bytes,
                "stored_bytes": payload_bytes,
            },
            separators=(",", ":"),
        ),
    }


def _parse(fields: dict[str, str]) -> UsageEvent:
    """Parse a stream entry the way the billing consumer does."""
    return UsageEvent(
        event_id=fields["event_id"],
        org_id=fields["org_id"],
        event_type=fields["event_type"],
        timestamp=datetime.fromisoformat(fields["timestamp"].replace("Z", "+00:00")),
        amount=float(fields["amount"]),
        properties=json.loads(fields["properties"]),
    )


def test_collector_storage_entry_parses_plain_shape():
    dedup_key = f"{ORG_A}:aa010000000000000000000000000000"
    event = _parse(_storage_fields(spans=3, payload_bytes=10000, dedup_key=dedup_key))
    assert event.event_type == "observe_add"
    assert event.amount == 10000
    assert event.properties == {
        "spans": 3,
        "source": "fi-collector",
        "payload_bytes": 10000,
        "raw_bytes": 10000,
        "stored_bytes": 10000,
    }
    assert event.event_id == str(uuid.uuid5(BILLING_NAMESPACE, dedup_key))

    other_org = _parse(
        _storage_fields(
            org_id=ORG_B,
            spans=3,
            payload_bytes=10000,
            dedup_key=f"{ORG_B}:aa010000000000000000000000000000",
        )
    )
    assert other_org.event_id != event.event_id


def test_collector_events_entry_parses_plain_shape():
    dedup_key = f"{ORG_A}:dedup-events"
    event = _parse(
        _events_fields(traces=1, spans=3, payload_bytes=10000, dedup_key=dedup_key)
    )
    assert event.event_type == "tracing_event"
    assert event.properties == {
        "traces": 4,
        "source": "fi-collector",
        "payload_bytes": 10000,
        "raw_bytes": 10000,
        "stored_bytes": 10000,
    }
    assert event.amount == event.properties["traces"]
    assert event.event_id == str(uuid.uuid5(BILLING_NAMESPACE, dedup_key))


def _log_row(organization, event_id: str, amount: int):
    from ee.usage.models.usage import UsageEventLog

    return UsageEventLog.objects.create(
        event_id=event_id,
        organization=organization,
        event_type="observe_add",
        dimension="storage",
        amount_raw=Decimal(amount),
        amount_display=Decimal(amount) / Decimal(1_000_000_000),
        period="2026-11",
        timestamp=datetime.fromisoformat("2026-11-28T12:00:00+00:00"),
        properties={"source": "fi-collector"},
    )


@pytest.mark.django_db
def test_usage_event_log_rejects_second_row_for_same_event_id(organization):
    from ee.usage.models.usage import UsageEventLog

    event_id = _storage_fields()["event_id"]
    _log_row(organization, event_id, 4000)
    with pytest.raises(IntegrityError), transaction.atomic():
        _log_row(organization, event_id, 10000)
    assert UsageEventLog.objects.filter(event_id=event_id).count() == 1


@pytest.fixture
def billing_stream(db, organization):
    """The real usage stream and consumer group, emptied before and after."""
    from ee.cloud.billing.consumer import _ensure_consumer_group
    from ee.usage.models.usage import (
        OrganizationSubscription,
        PlanChoices,
        SubscriptionTier,
    )
    from ee.usage.services.emitter import get_redis

    tier, _ = SubscriptionTier.objects.get_or_create(
        name="free", defaults={"wallet_refill_amount": 0}
    )
    OrganizationSubscription.objects.create(
        organization=organization, subscription_tier=tier, plan=PlanChoices.FREE.value
    )
    redis = get_redis()

    def purge():
        for pattern in ("usage:*", "plan:*", "pause:*", "budget:*"):
            for key in redis.keys(pattern):
                redis.delete(key)

    purge()
    _ensure_consumer_group()
    yield redis
    purge()


def _drain():
    from ee.cloud.billing.consumer import process_batch

    while process_batch():
        pass


@pytest.mark.django_db
@pytest.mark.requires_ee
@requires_cloud_billing
@pytest.mark.parametrize("amounts", [(4000, 10000), (10000, 4000)])
def test_collector_repeated_event_id_is_billed_once_either_order(
    billing_stream, organization, amounts, django_capture_on_commit_callbacks
):
    """Two collector events for one event id are logged and counted once:
    the first one to arrive wins, in either order."""
    from ee.cloud.billing.consumer import STREAM_KEY
    from ee.usage.models.usage import UsageEventLog
    from ee.usage.services.config import BillingConfig

    first_amount, second_amount = amounts
    event_id = str(uuid.uuid5(BILLING_NAMESPACE, f"{organization.id}:repeat-trace"))
    for amount in (first_amount, second_amount):
        fields = _storage_fields(
            org_id=str(organization.id),
            payload_bytes=amount,
            event_id=event_id,
        )
        billing_stream.xadd(STREAM_KEY, fields)
    # The consumer pushes its Redis counter deltas on commit; the test
    # transaction never commits, so run those callbacks as a real commit would.
    with django_capture_on_commit_callbacks(execute=True):
        _drain()

    rows = list(UsageEventLog.objects.filter(event_id=event_id))
    assert len(rows) == 1
    call_type = BillingConfig.get().get_call_type("observe_add")
    per_call = call_type.per_call if call_type.per_call is not None else 1
    want = Decimal(first_amount) * Decimal(str(per_call))
    assert rows[0].amount_raw == want
    assert rows[0].properties["raw_bytes"] == first_amount

    # The consumer counts an event in the period of its own timestamp, under the
    # dimension it resolved for this organization: a Pricing V2 dimension counts
    # display units (observe_add: GB), a legacy one raw units. Either way the
    # counter holds the first event alone, not the sum of both.
    row = rows[0]
    assert row.period == TIMESTAMP[:7]
    counter = billing_stream.get(
        f"usage:{organization.id}:{row.dimension}:{row.period}"
    )
    assert counter is not None
    counted = Decimal(counter.decode() if isinstance(counter, bytes) else counter)
    assert counted.quantize(Decimal("0.000001")) in {row.amount_raw, row.amount_display}
