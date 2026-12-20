"""The fi-collector usage events, as the billing side reads them.

``fixtures/collector_observe_add.json`` holds usage:events entries exactly as
the collector writes them (flat string fields). fi-collector's
``TestEmitIngestionGoldenFixture`` (pkg/auth) writes the same entries with the
real emitter and fails when they drift from this file, so these tests pin the
wire contract from both sides:

- every storage entry parses into a ``UsageEvent`` and its amount follows its
  billing basis (stored bytes only for ``deduped_storage``, raw bytes for every
  other basis), never above the raw bytes;
- the events-mode entry has dev's shape: traces and source plus dev's byte
  telemetry (payload_bytes, raw_bytes, stored_bytes), with no other storage
  key;
- event ids are UUIDv5 of the request's trace key, so a re-poll repeats its id;
- the ledger keeps one row per event id, and the consumer bills a repeated id
  once, whichever of two amounts arrives first.
"""

from __future__ import annotations

import json
import uuid
from datetime import datetime
from decimal import Decimal
from pathlib import Path

import pytest
from django.db import IntegrityError, transaction

from ee.usage.schemas.events import UsageEvent
from tfc.ee_loader import has_ee

FIXTURE = Path(__file__).parent / "fixtures" / "collector_observe_add.json"

# fi-collector pkg/auth billingDedupNS.
BILLING_NAMESPACE = uuid.UUID("a7c3e1f0-5d29-4b6a-8c14-9f2b0e6d3a71")

STORAGE_BASES = {
    "raw",
    "raw_fallback",
    "raw_shadow",
    "deduped_storage",
    "raw_mode_unknown",
}
STORAGE_KEYS = {
    "billing_basis",
    "raw_bytes",
    "stored_bytes",
    "new_item_bytes",
    "dedup_saved_bytes",
    "new_items",
    "reused_items",
    "self_reused_bytes",
    "refresh_items",
    "refresh_item_bytes",
    "curated_copy_bytes",
    "item_meta_bytes",
    "promoted_copy_bytes",
    "project_ids",
}

requires_cloud_billing = pytest.mark.skipif(
    not has_ee("ee.cloud"), reason="requires ee/cloud billing.yaml and its consumer"
)


def _entries() -> list[dict]:
    return json.loads(FIXTURE.read_text())["entries"]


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


def test_collector_storage_entries_parse_and_amount_matches_basis():
    storage = [e for e in _entries() if e["fields"]["event_type"] == "observe_add"]
    assert {e["name"] for e in storage} == STORAGE_BASES

    for entry in storage:
        event = _parse(entry["fields"])
        props = event.properties
        basis = props["billing_basis"]
        assert basis == entry["name"]
        assert set(props) == STORAGE_KEYS | {"spans", "source"}
        assert props["source"] == "fi-collector"
        assert 0 < props["stored_bytes"] <= props["raw_bytes"]
        assert props["raw_bytes"] - props["stored_bytes"] == props["dedup_saved_bytes"]
        expected = (
            props["stored_bytes"] if basis == "deduped_storage" else props["raw_bytes"]
        )
        assert event.amount == expected
        assert isinstance(props["project_ids"], list) and props["project_ids"]
        if basis in {"raw_fallback", "raw_mode_unknown"}:
            # Stored inline, or the mode is unknown: no credit at all.
            assert props["stored_bytes"] == props["raw_bytes"]
            assert props["new_items"] == props["reused_items"] == 0
        assert event.event_id == str(uuid.uuid5(BILLING_NAMESPACE, entry["dedup_key"]))


def test_collector_events_entry_unchanged_shape():
    (entry,) = [e for e in _entries() if e["fields"]["event_type"] == "tracing_event"]
    event = _parse(entry["fields"])
    # dev records the accepted body size as byte telemetry on events-mode
    # entries too; nothing is deduplicated, so the three sizes are equal.
    assert event.properties == {
        "traces": 4,
        "source": "fi-collector",
        "payload_bytes": 10000,
        "raw_bytes": 10000,
        "stored_bytes": 10000,
    }
    assert not (STORAGE_KEYS - {"raw_bytes", "stored_bytes"}) & set(event.properties)
    # dev's events amount: traces + spans.
    assert event.amount == event.properties["traces"]
    assert event.event_id == str(uuid.uuid5(BILLING_NAMESPACE, entry["dedup_key"]))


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

    deduped = next(e for e in _entries() if e["name"] == "deduped_storage")
    event_id = deduped["fields"]["event_id"]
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
@pytest.mark.parametrize("first", ["deduped_storage", "raw_shadow"])
def test_collector_repeated_event_id_is_billed_once_either_order(
    billing_stream, organization, first, django_capture_on_commit_callbacks
):
    """Two collector events for one event id (a re-poll answered under another
    billing basis while a rollout restarts pods) are logged and counted once:
    the first one to arrive wins, in either order."""
    from ee.cloud.billing.consumer import STREAM_KEY
    from ee.usage.models.usage import UsageEventLog
    from ee.usage.services.config import BillingConfig

    by_name = {e["name"]: e for e in _entries()}
    second = "raw_shadow" if first == "deduped_storage" else "deduped_storage"
    event_id = by_name["deduped_storage"]["fields"]["event_id"]
    for name in (first, second):
        fields = dict(by_name[name]["fields"])
        fields["org_id"] = str(organization.id)
        fields["event_id"] = event_id
        billing_stream.xadd(STREAM_KEY, fields)
    # The consumer pushes its Redis counter deltas on commit; the test
    # transaction never commits, so run those callbacks as a real commit would.
    with django_capture_on_commit_callbacks(execute=True):
        _drain()

    rows = list(UsageEventLog.objects.filter(event_id=event_id))
    assert len(rows) == 1
    call_type = BillingConfig.get().get_call_type("observe_add")
    per_call = call_type.per_call if call_type.per_call is not None else 1
    want = Decimal(by_name[first]["fields"]["amount"]) * Decimal(str(per_call))
    assert rows[0].amount_raw == want
    assert rows[0].properties["billing_basis"] == first

    # The consumer counts an event in the period of its own timestamp, under the
    # dimension it resolved for this organization: a Pricing V2 dimension counts
    # display units (observe_add: GB), a legacy one raw units. Either way the
    # counter holds the first event alone, not the sum of both.
    row = rows[0]
    assert row.period == by_name[first]["fields"]["timestamp"][:7]
    counter = billing_stream.get(
        f"usage:{organization.id}:{row.dimension}:{row.period}"
    )
    assert counter is not None
    counted = Decimal(counter.decode() if isinstance(counter, bytes) else counter)
    assert counted.quantize(Decimal("0.000001")) in {row.amount_raw, row.amount_display}
