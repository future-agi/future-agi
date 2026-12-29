"""Settlement drain, managed-settlement-v2 and managed tool settlements:
exactly once per event key, a tool call never collides with the model call of
its request, transient failures back off, and the outbox lag, the dead-letter
stream and an evictable Redis raise named alarms.

The same real test Redis and helpers as test_managed_settlement.py.
"""

import json
import time
from decimal import Decimal
from unittest.mock import patch

import pytest
from django.db import OperationalError
from django.test import override_settings
from structlog.testing import capture_logs

from ee.usage.models.managed_credits import ManagedCreditEntry
from ee.usage.models.usage import UsageEventLog
from ee.usage.services import managed_settlement as ms
from ee.usage.tests import test_managed_settlement as base
from ee.usage.tests.test_managed_settlement import (
    EXAMPLES_DIR,
    WorkerKilled,
    _dead,
    _outbox,
    _pending,
    _record,
    _settled_spend,
    _spends,
    _xadd,
)

# The base file's fixtures: the real test Redis, its own discovery sets, orgs.
rds = base.rds
make_org = base.make_org
own_discovery_sets = base.own_discovery_sets

pytestmark = [pytest.mark.integration, pytest.mark.django_db]

V2_BILLED = 11_825
TOOL_BILLED = 5_250
SECOND_MS = 1_000


def _v2(org, request_id, key, **overrides):
    """The managed-settlement-v2 golden for ``org``, as the outbox carries it."""
    record = json.loads((EXAMPLES_DIR / "managed-settlement-v2.json").read_text())
    # The golden's workspace hint is syntax only; these tests drive no workspace.
    record.pop("workspace_id", None)
    record.update(
        org_id=str(org.pk),
        request_id=request_id,
        generation_id=request_id,
        idempotency_key=key,
        ts_ms=str(int(time.time() * 1000)),
    )
    record.update({k: str(v) for k, v in overrides.items()})
    return record


def _tool(org, request_id, key, **overrides):
    """A managed tool call's settlement: the MCP record plus the tool overlay."""
    record = json.loads(
        (EXAMPLES_DIR / "mcp-managed-tool-settlement-v1.json").read_text()
    )
    record.update(
        org_id=str(org.pk),
        request_id=request_id,
        generation_id=request_id,
        idempotency_key=key,
        product="tool",
        dimension="web_search",
        quantity="3",
        unit="search_query",
        vendor="exa",
        sku="exa/search-neural",
        cost_source="price_card",
        charge_state="charged",
        platform_loss_micros="0",
        upstream_cost_micros="5000",
        ts_ms=str(int(time.time() * 1000)),
    )
    record.update({k: str(v) for k, v in overrides.items()})
    return record


def _entry(org, **filters):
    return ManagedCreditEntry.objects.get(
        organization=org, kind=ManagedCreditEntry.Kind.SPEND, **filters
    )


def _set_idle(rds, org, entry_id, idle_ms):
    """Make a pending entry look idle for ``idle_ms``, keeping its delivery count."""
    (row,) = rds.xpending_range(_outbox(org), ms.GROUP, entry_id, entry_id, 1)
    rds.xclaim(
        _outbox(org),
        ms.GROUP,
        ms.CONSUMER,
        min_idle_time=0,
        message_ids=[entry_id],
        idle=idle_ms,
        retrycount=row["times_delivered"],
    )


def _deliveries(rds, org, entry_id):
    (row,) = rds.xpending_range(_outbox(org), ms.GROUP, entry_id, entry_id, 1)
    return row["times_delivered"]


# --- v2 ------------------------------------------------------------------------


def test_v2_spend_settles_once_keyed_by_its_request_id(rds, make_org):
    org = make_org()
    _xadd(rds, org, _v2(org, "req_v2_once", "ik:req_v2_once"))

    result = ms.drain_managed_settlements(rds)

    assert (result["settled"], result["dead"]) == (1, 0)
    entry = _entry(org)
    # r2: a model spend is its request id, never its idempotency key.
    assert entry.idempotency_key == "spend:req_v2_once"
    assert entry.request_id == "req_v2_once"
    assert -entry.amount_micros == V2_BILLED
    assert (entry.product, entry.dimension, entry.source_kind) == (
        "gateway",
        "managed_spend",
        "model_call",
    )
    assert _pending(rds, org) == 0


def test_a_v2_record_delivered_twice_and_claimed_by_two_passes_books_once(
    rds, make_org
):
    org = make_org()
    record = _v2(org, "req_v2_dup", "ik:req_v2_dup")
    first_id = _xadd(rds, org, record)

    # The first pass commits, then dies before its acknowledgement.
    with (
        patch.object(ms._Run, "_ack", side_effect=WorkerKilled),
        pytest.raises(WorkerKilled),
    ):
        ms.drain_managed_settlements(rds)
    # The gateway retried its XADD meanwhile, and a second pass reclaims the first.
    _xadd(rds, org, record)
    _set_idle(rds, org, first_id, ms.CLAIM_IDLE_MS + SECOND_MS)
    second = ms.drain_managed_settlements(rds)

    assert (second["settled"], second["redelivered"], second["dead"]) == (0, 2, 0)
    assert _spends(org).count() == 1
    assert _settled_spend(org) == V2_BILLED
    assert (
        UsageEventLog.objects.filter(
            organization=org, event_type="gateway_managed_spend"
        ).count()
        == 1
    )
    assert _pending(rds, org) == 0


def test_the_same_idempotency_key_with_another_amount_is_dead_lettered(rds, make_org):
    org = make_org()
    _xadd(rds, org, _v2(org, "req_v2_amount", "ik:req_v2_amount"))
    ms.drain_managed_settlements(rds)

    _xadd(rds, org, _v2(org, "req_v2_amount", "ik:req_v2_amount", billed_micros=99))
    result = ms.drain_managed_settlements(rds)

    assert (result["settled"], result["dead"]) == (0, 1)
    assert _spends(org).count() == 1
    assert _settled_spend(org) == V2_BILLED
    (dead,) = _dead(rds, org)
    assert "IdempotencyConflict" in dead[ms.DEAD_ERROR]


def test_v1_and_v2_records_of_one_request_make_one_debit(rds, make_org):
    org = make_org()
    _xadd(rds, org, _record(org, "req_both", billed_micros=V2_BILLED))
    _xadd(rds, org, _v2(org, "req_both", "ik:req_both"))

    ms.drain_managed_settlements(rds)

    assert _spends(org).count() == 1
    assert _settled_spend(org) == V2_BILLED
    assert _pending(rds, org) == 0


# --- tool settlements ------------------------------------------------------------


def test_a_tool_settlement_keeps_its_meter_and_does_not_collide_with_the_model_spend(
    rds, make_org
):
    org = make_org()
    _xadd(rds, org, _record(org, "req_agent_run"))
    _xadd(rds, org, _tool(org, "req_agent_run", "tool:req_agent_run:1"))
    _xadd(rds, org, _tool(org, "req_agent_run", "tool:req_agent_run:2"))

    result = ms.drain_managed_settlements(rds)

    assert (result["settled"], result["dead"]) == (3, 0)
    model = _entry(org, source_kind="model_call")
    assert model.product == "gateway"
    tools = list(_spends(org).filter(source_kind="tool_call").order_by("source_ref"))
    assert [t.source_ref for t in tools] == [
        "tool:req_agent_run:1",
        "tool:req_agent_run:2",
    ]
    tool = tools[0]
    assert tool.idempotency_key == f"tool:{org.pk}:tool:req_agent_run:1"
    assert (tool.product, tool.dimension, tool.unit) == (
        "tool",
        "web_search",
        "search_query",
    )
    assert tool.quantity == Decimal("3")
    assert (tool.provider, tool.model) == ("exa", "exa/search-neural")
    assert tool.cost_source == "price_card" and tool.usage_estimated is False
    assert tool.upstream_cost_micros == 5000
    assert -tool.amount_micros == TOOL_BILLED
    assert json.loads(tool.note) == {
        "charge_state": "charged",
        "platform_loss_micros": 0,
    }
    # Its display event carries the tool dimension, apart from the model spend's.
    dims = sorted(
        UsageEventLog.objects.filter(organization=org).values_list(
            "dimension", flat=True
        )
    )
    assert dims == ["managed_spend", "web_search", "web_search"]


def test_an_estimated_tool_cost_is_flagged_estimated(rds, make_org):
    org = make_org()
    _xadd(rds, org, _tool(org, "tc_est", "tool:tc_est", cost_source="estimate"))

    ms.drain_managed_settlements(rds)

    assert _entry(org).usage_estimated is True


@pytest.mark.parametrize(
    "overrides",
    [
        {"quantity": "0"},
        {"quantity": "-1"},
        {"dimension": "d" * 31},
        {"dimension": ""},
        {"unit": ""},
        {"idempotency_key": ""},
        {"platform_loss_micros": "-5"},
    ],
)
def test_an_invalid_tool_settlement_is_dead_lettered_and_never_written(
    rds, make_org, overrides
):
    org = make_org()
    _xadd(rds, org, _tool(org, "tc_bad", "tool:tc_bad", **overrides))

    result = ms.drain_managed_settlements(rds)

    assert (result["settled"], result["dead"]) == (0, 1)
    assert not ManagedCreditEntry.objects.filter(organization=org).exists()


@pytest.mark.parametrize("missing", ["idempotency_key", "dimensions", "ts_ms"])
def test_an_invalid_v2_record_is_dead_lettered_and_never_written(
    rds, make_org, missing
):
    org = make_org()
    record = _v2(org, "req_v2_bad", "ik:req_v2_bad")
    record.pop(missing)
    _xadd(rds, org, record)

    result = ms.drain_managed_settlements(rds)

    assert (result["settled"], result["dead"]) == (0, 1)
    assert not ManagedCreditEntry.objects.filter(organization=org).exists()


def test_a_v2_key_outside_the_contract_pattern_is_dead_lettered(rds, make_org):
    org = make_org()
    _xadd(rds, org, _v2(org, "req_v2_pattern", "has space"))

    assert ms.drain_managed_settlements(rds)["dead"] == 1
    assert not ManagedCreditEntry.objects.filter(organization=org).exists()


# --- replays (fi-security 2 and 4) ----------------------------------------------------


@pytest.mark.parametrize("make", [_v2, _tool])
def test_a_replay_after_booking_books_nothing_again(rds, make_org, make):
    org = make_org()
    record = make(org, "req_replay", "ik:req_replay")
    _xadd(rds, org, record)
    ms.drain_managed_settlements(rds)
    booked = _entry(org)

    # Redelivered after its acknowledgement.
    _xadd(rds, org, record)
    ms.drain_managed_settlements(rds)
    # Parked in the dead-letter stream (as an earlier refusal would) and retried.
    parked = rds.xadd(
        ms.dead_key(str(org.pk)),
        {**record, ms.DEAD_ERROR: "earlier refusal", ms.DEAD_SOURCE: "1-0"},
    )
    assert ms.retry_managed_dead_letter(str(org.pk), parked, client=rds) is True

    assert _spends(org).count() == 1
    assert _entry(org).pk == booked.pk
    assert _settled_spend(org) == -booked.amount_micros
    assert UsageEventLog.objects.filter(organization=org).count() == 1


@pytest.mark.parametrize("make", [_v2, _tool])
def test_a_replay_books_the_original_amount_and_time_never_a_reprice(
    rds, make_org, make
):
    org = make_org()
    ts_ms = 1_792_056_612_419
    record = make(org, "req_orig", "ik:req_orig", ts_ms=ts_ms)
    _xadd(rds, org, record)
    ms.drain_managed_settlements(rds)
    booked = _entry(org)
    assert int(booked.occurred_at.timestamp() * 1000) == ts_ms
    before = {
        f.attname: getattr(booked, f.attname) for f in ManagedCreditEntry._meta.fields
    }

    with patch(
        "ee.usage.services.rating.catalog_version_at", return_value="price-catalog.v99"
    ):
        _xadd(rds, org, record)
        ms.drain_managed_settlements(rds)

    after = _entry(org)
    assert {
        f.attname: getattr(after, f.attname) for f in ManagedCreditEntry._meta.fields
    } == before


# --- backoff --------------------------------------------------------------------------


def test_the_retry_backoff_doubles_from_30_seconds_up_to_15_minutes():
    assert [ms.retry_backoff_ms(n) for n in range(1, 8)] == [
        30_000,
        60_000,
        120_000,
        240_000,
        480_000,
        900_000,
        900_000,
    ]
    assert ms.retry_backoff_ms(10_000) == 900_000


def test_a_transient_database_error_waits_for_its_backoff(rds, make_org):
    org = make_org()
    entry_id = _xadd(rds, org, _v2(org, "req_backoff", "ik:req_backoff"))

    with (
        patch.object(ms, "settle_spend", side_effect=OperationalError("db down")),
        pytest.raises(OperationalError),
    ):
        ms.drain_managed_settlements(rds)
    assert _pending(rds, org) == 1 and _dead(rds, org) == []

    # Delivered once: not retried before 30 s.
    _set_idle(rds, org, entry_id, 20 * SECOND_MS)
    with patch.object(ms, "settle_spend") as settle:
        ms.drain_managed_settlements(rds)
    settle.assert_not_called()

    # Retried at 30 s, and the database is still down.
    _set_idle(rds, org, entry_id, 31 * SECOND_MS)
    with (
        patch.object(ms, "settle_spend", side_effect=OperationalError("db down")),
        pytest.raises(OperationalError),
    ):
        ms.drain_managed_settlements(rds)
    assert _deliveries(rds, org, entry_id) == 2

    # Delivered twice: not retried before 60 s.
    _set_idle(rds, org, entry_id, 45 * SECOND_MS)
    with patch.object(ms, "settle_spend") as settle:
        ms.drain_managed_settlements(rds)
    settle.assert_not_called()

    _set_idle(rds, org, entry_id, 61 * SECOND_MS)
    result = ms.drain_managed_settlements(rds)

    assert result["settled"] == 1
    assert _spends(org).count() == 1
    assert _pending(rds, org) == 0 and _dead(rds, org) == []


def test_a_redis_connection_error_leaves_the_entry_pending(rds, make_org):
    import redis

    org = make_org()
    _xadd(rds, org, _tool(org, "tc_redis", "tool:tc_redis"))

    with (
        patch.object(ms._Run, "_ack", side_effect=redis.ConnectionError("gone")),
        pytest.raises(redis.ConnectionError),
    ):
        ms.drain_managed_settlements(rds)

    assert _pending(rds, org) == 1 and _dead(rds, org) == []


# --- alarms ---------------------------------------------------------------------------


def _old_id(age_ms):
    return f"{int(time.time() * 1000) - age_ms}-0"


def _named(logs, name):
    return [e for e in logs if e["event"] == name]


def test_outbox_lag_over_15_minutes_raises_one_alarm_per_org(rds, make_org):
    lagging = [make_org("Lagging one"), make_org("Lagging two")]
    for org in lagging:
        for n in range(2):
            _xadd(
                rds,
                org,
                _record(org, f"req_lag_{n}"),
                entry_id=_old_id(ms.LAG_ALERT_S * 1000 + 60_000 - n),
            )
    fresh = make_org("Fresh")
    _xadd(rds, fresh, _record(fresh, "req_fresh"), entry_id=_old_id(100_000))

    with (
        capture_logs() as logs,
        patch.object(ms, "capture_message") as capture,
    ):
        ms.drain_managed_settlements(rds)

    alarms = _named(logs, "managed_settlement_lag_exceeded")
    assert sorted(a["org_id"] for a in alarms) == sorted(str(o.pk) for o in lagging)
    assert all(a["log_level"] == "error" for a in alarms)
    assert all(a["lag_seconds"] > ms.LAG_ALERT_S for a in alarms)
    assert all(a["oldest_entry_id"] for a in alarms)
    names = [c.args[0] for c in capture.call_args_list]
    assert names.count("managed_settlement_lag_exceeded") == 2


def test_outbox_lag_under_15_minutes_raises_no_alarm(rds, make_org):
    org = make_org()
    _xadd(rds, org, _record(org, "req_recent"), entry_id=_old_id(800_000))

    with (
        capture_logs() as logs,
        patch.object(ms, "capture_message") as capture,
    ):
        ms.drain_managed_settlements(rds)

    assert _named(logs, "managed_settlement_lag_exceeded") == []
    capture.assert_not_called()


def _park(rds, org, entry_id="*"):
    return rds.xadd(
        ms.dead_key(str(org.pk)),
        {"request_id": "req_parked", ms.DEAD_ERROR: "refused", ms.DEAD_SOURCE: "1-0"},
        id=entry_id,
    )


def test_an_old_dead_letter_raises_one_alarm_per_org(rds, make_org):
    org = make_org()
    rds.sadd(ms.OUTBOX_ORGS, str(org.pk))
    _park(rds, org, _old_id(ms.DEAD_ALERT_AGE_S * 1000 + 60_000))
    _park(rds, org)

    with (
        capture_logs() as logs,
        patch.object(ms, "capture_message") as capture,
    ):
        ms.drain_managed_settlements(rds)

    (alarm,) = _named(logs, "managed_settlement_dead_letter")
    assert alarm["org_id"] == str(org.pk) and alarm["depth"] == 2
    assert alarm["log_level"] == "error"
    names = [c.args[0] for c in capture.call_args_list]
    assert names == ["managed_settlement_dead_letter"]


def test_a_deep_dead_letter_stream_raises_the_alarm(rds, make_org):
    org = make_org()
    rds.sadd(ms.OUTBOX_ORGS, str(org.pk))
    for _ in range(ms.DEAD_ALERT_DEPTH):
        _park(rds, org)

    with capture_logs() as logs:
        ms.drain_managed_settlements(rds)

    (alarm,) = _named(logs, "managed_settlement_dead_letter")
    assert alarm["depth"] == ms.DEAD_ALERT_DEPTH


def test_a_young_shallow_dead_letter_stream_raises_no_alarm(rds, make_org):
    org = make_org()
    rds.sadd(ms.OUTBOX_ORGS, str(org.pk))
    _park(rds, org)

    with capture_logs() as logs:
        ms.drain_managed_settlements(rds)

    assert _named(logs, "managed_settlement_dead_letter") == []


def _policy_reply(rds, reply):
    import redis

    if reply is not None:
        return patch.object(rds, "config_get", return_value=reply)
    return patch.object(
        rds, "config_get", side_effect=redis.ResponseError("unknown command")
    )


# The shared REDIS_URL fallback of a single-host install: alarmed, never refused.
_SHARED_FALLBACK = override_settings(
    AGENTCC_BILLING_REDIS_URL="",
    AGENTCC_BILLING_REDIS_REQUIRED=False,
)
# A dedicated billing Redis: its policy is enforced.
_DEDICATED = override_settings(
    AGENTCC_BILLING_REDIS_URL="redis://billing-redis.invalid:6379/3",
    AGENTCC_BILLING_REDIS_REQUIRED=False,
)


@pytest.mark.parametrize(
    "reply, expected",
    [
        ({"maxmemory-policy": "allkeys-lru"}, ["allkeys-lru"]),
        ({"maxmemory-policy": "noeviction"}, []),
        (None, []),  # an unreadable policy has its own event (r2)
    ],
)
def test_an_evictable_dedicated_billing_redis_is_refused(rds, reply, expected):
    with _DEDICATED, _policy_reply(rds, reply), capture_logs() as logs:
        if expected:
            with pytest.raises(ms.BillingRedisEvictableError):
                ms.drain_managed_settlements(rds)
        else:
            ms.drain_managed_settlements(rds)

    refused = _named(logs, "managed_settlement_redis_evictable")
    assert [w["maxmemory_policy"] for w in refused] == expected
    unknown = _named(logs, "managed_settlement_redis_policy_unknown")
    assert len(unknown) == (1 if reply is None else 0)
    assert all(w["log_level"] == "error" for w in refused)
    assert all(w["billing_redis"] == "dedicated" for w in refused)


@pytest.mark.parametrize(
    "reply, expected",
    [
        ({"maxmemory-policy": "allkeys-lru"}, ["allkeys-lru"]),
        ({"maxmemory-policy": "noeviction"}, []),
        (None, []),
    ],
)
def test_an_evictable_shared_fallback_redis_alarms_and_still_drains(
    rds, make_org, reply, expected
):
    org = make_org()
    _xadd(rds, org, _v2(org, "req_shared_evict", "ik:req_shared_evict"))

    with _SHARED_FALLBACK, _policy_reply(rds, reply), capture_logs() as logs:
        result = ms.drain_managed_settlements(rds)

    # The drain ran: the spend is in the ledger.
    assert (result["settled"], result["dead"]) == (1, 0)
    assert -_entry(org).amount_micros == V2_BILLED
    alarmed = _named(logs, "managed_settlement_redis_evictable")
    assert [w["maxmemory_policy"] for w in alarmed] == expected
    assert all(w["log_level"] == "error" for w in alarmed)
    assert all(w["billing_redis"] == "shared" for w in alarmed)


def test_the_shared_fallback_evictable_alarm_is_rate_limited(rds, make_org):
    org = make_org()
    reply = {"maxmemory-policy": "allkeys-lru"}
    with _SHARED_FALLBACK, _policy_reply(rds, reply), capture_logs() as logs:
        ms.drain_managed_settlements(rds)
        _xadd(rds, org, _v2(org, "req_shared_evict_2", "ik:req_shared_evict_2"))
        second = ms.drain_managed_settlements(rds)

    assert second["settled"] == 1
    assert len(_named(logs, "managed_settlement_redis_evictable")) == 1


def test_an_evictable_dedicated_billing_redis_settles_nothing(rds, make_org):
    org = make_org()
    _xadd(rds, org, _v2(org, "req_dedicated_evict", "ik:req_dedicated_evict"))

    with (
        _DEDICATED,
        _policy_reply(rds, {"maxmemory-policy": "allkeys-lru"}),
        pytest.raises(ms.BillingRedisEvictableError),
    ):
        ms.drain_managed_settlements(rds)

    assert not _spends(org).exists()
    assert len(_outbox_entries(rds, org)) == 1


def _outbox_entries(rds, org):
    return rds.xrange(_outbox(org))


# --- booked keys (the usage view) -------------------------------------------------------


def test_booked_idempotency_keys_names_only_this_orgs_booked_keys(rds, make_org):
    org, other = make_org("Mine"), make_org("Theirs")
    _xadd(rds, org, _v2(org, "req_k1", "ik:model"))
    _xadd(rds, org, _tool(org, "req_k1", "ik:tool"))
    _xadd(rds, other, _tool(other, "req_k2", "ik:theirs"))
    ms.drain_managed_settlements(rds)

    keys = ["ik:model", "ik:tool", "ik:theirs", "ik:never"]

    assert ms.booked_idempotency_keys(str(org.pk), keys) == {"ik:model", "ik:tool"}
    assert ms.booked_idempotency_keys(str(other.pk), keys) == {"ik:theirs"}
    assert ms.booked_idempotency_keys(str(org.pk), []) == set()


# --- review follow-ups -------------------------------------------------------------------


def test_a_spend_booked_from_a_v2_record_can_be_refunded(rds, make_org):
    from ee.usage.services.managed_credits import refund

    org = make_org()
    _xadd(rds, org, _v2(org, "req_v2_refund", "ik:req_v2_refund"))
    ms.drain_managed_settlements(rds)

    entry, created = refund(org, "req_v2_refund", reason="test", actor=None)

    assert created and entry.amount_micros == V2_BILLED


def test_a_tool_record_flagged_estimated_stays_estimated(rds, make_org):
    org = make_org()
    _xadd(rds, org, _tool(org, "tc_flag", "tool:tc_flag", usage_estimated="1"))

    ms.drain_managed_settlements(rds)

    assert _entry(org).usage_estimated is True


def test_booked_idempotency_keys_accepts_the_org_id_in_any_uuid_form(rds, make_org):
    org = make_org()
    _xadd(rds, org, _tool(org, "tc_uuid", "ik:uuid"))
    ms.drain_managed_settlements(rds)

    assert ms.booked_idempotency_keys(org.pk, ["ik:uuid"]) == {"ik:uuid"}
    assert ms.booked_idempotency_keys(org.pk.hex, ["ik:uuid"]) == {"ik:uuid"}
    assert ms.booked_idempotency_keys("not-an-org", ["ik:uuid"]) == set()


def test_pending_entries_are_retried_even_when_new_entries_used_the_deadline(
    rds, make_org
):
    org = make_org()
    entry_id = _xadd(rds, org, _tool(org, "tc_late", "tool:tc_late"))
    with (
        patch(
            "ee.usage.services.tool_credit_settlement.settle_tool_outbox_spend",
            side_effect=OperationalError("db down"),
        ),
        pytest.raises(OperationalError),
    ):
        ms.drain_managed_settlements(rds)
    _set_idle(rds, org, entry_id, 31 * SECOND_MS)

    result = ms.drain_managed_settlements(rds, deadline_s=0)

    assert result["settled"] == 1 and _pending(rds, org) == 0


# --- tool settlements as v2 records ----------------------------------------------------

DAY_S = 24 * 3600


def _tool_v2(org, request_id, key, **overrides):
    """A managed tool call's settlement as a managed-settlement-v2 record."""
    record = _v2(org, request_id, key)
    tool = _tool(org, request_id, key)
    record.update(
        {
            name: tool[name]
            for name in (
                "product",
                "dimension",
                "quantity",
                "unit",
                "vendor",
                "sku",
                "cost_source",
                "charge_state",
                "platform_loss_micros",
                "upstream_cost_micros",
                "billed_micros",
            )
        }
    )
    record.update({k: str(v) for k, v in overrides.items()})
    return record


def test_a_v2_tool_record_books_as_a_tool_spend(rds, make_org):
    org = make_org()
    _xadd(rds, org, _v2(org, "req_v2_mix", "ik:model"))
    _xadd(rds, org, _tool_v2(org, "req_v2_mix", "ik:tool"))

    result = ms.drain_managed_settlements(rds)

    assert (result["settled"], result["dead"]) == (2, 0)
    tool = _entry(org, source_kind="tool_call")
    assert tool.idempotency_key == f"tool:{org.pk}:ik:tool"
    assert (tool.product, tool.dimension, tool.unit, tool.quantity) == (
        "tool",
        "web_search",
        "search_query",
        Decimal("3"),
    )
    assert -tool.amount_micros == TOOL_BILLED
    assert _entry(org, source_kind="model_call").product == "gateway"


@pytest.mark.parametrize("make", [_tool_v2, _tool])
def test_a_tool_record_replayed_after_a_day_still_books_once(rds, make_org, make):
    org = make_org()
    record = make(org, "req_late", "ik:late_tool")
    _xadd(rds, org, record)
    ms.drain_managed_settlements(rds)
    booked = _entry(org, source_kind="tool_call")

    later = time.time() + DAY_S + 3600
    with patch.object(ms.time, "time", return_value=later):
        # Redelivered and retried from the dead-letter stream more than 24 h on:
        # the gateway's 24 h dedupe window is not the ledger's.
        _xadd(rds, org, record)
        ms.drain_managed_settlements(rds)
        parked = rds.xadd(
            ms.dead_key(str(org.pk)),
            {**record, ms.DEAD_ERROR: "earlier refusal", ms.DEAD_SOURCE: "1-0"},
        )
        assert ms.retry_managed_dead_letter(str(org.pk), parked, client=rds) is True

    assert _spends(org).count() == 1
    assert _entry(org).pk == booked.pk
    assert _settled_spend(org) == TOOL_BILLED
    assert ms.booked_idempotency_keys(str(org.pk), ["ik:late_tool"]) == {"ik:late_tool"}
