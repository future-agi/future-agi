# ruff: noqa: F811
"""Settlement drain r2: a model spend is its request id (never its idempotency
key), a tool record is its own key, a void of a tool is refused, ``ts_ms`` is
never replaced by the retry time, a redelivery with another amount is a
conflict, and the alarms and dead-letter reasons stay quiet and value-free.

Real-shape records: every gateway record is labelled ``"v":"1"`` and carries
the v2 fields on it; an internal-service call also sets an idempotency key.
"""

import json
import threading
import time
from unittest.mock import patch

import pytest
from django.db import connection
from structlog.testing import capture_logs

from ee.usage.models.usage import UsageEventLog
from ee.usage.services import managed_settlement as ms
from ee.usage.tests import test_managed_settlement as base
from ee.usage.tests.test_managed_settlement import (
    _dead,
    _outbox,
    _pending,
    _spends,
    _xadd,
)
from ee.usage.tests.test_managed_settlement_v2_tools import (
    SECOND_MS,
    _entry,
    _set_idle,
    _tool,
    _v2,
)

rds = base.rds
make_org = base.make_org
own_discovery_sets = base.own_discovery_sets

pytestmark = [pytest.mark.integration, pytest.mark.django_db]


def _real(org, request_id, key=None, **overrides):
    """A real gateway model record: labelled v1, carrying the v2 fields."""
    record = _v2(org, request_id, key or f"ik:{request_id}")
    record["v"] = "1"
    if key == "":
        record.pop("idempotency_key")
    record.update({k: str(v) for k, v in overrides.items()})
    return record


def _drain(rds, **kwargs):
    return ms.drain_managed_settlements(rds, **kwargs)


# --- P1-1: a tool void is never acked silently -----------------------------------


def test_a_tool_void_with_a_billed_amount_is_dead_lettered(rds, make_org):
    org = make_org()
    _xadd(rds, org, _tool(org, "tc_void", "tool:tc_void", kind="void"))

    result = _drain(rds)

    assert (result["dead"], result["voids"], result["settled"]) == (1, 0, 0)
    assert len(_dead(rds, org)) == 1 and _pending(rds, org) == 0
    assert not _spends(org).exists()


# --- P1-2: model spends are keyed by their request id -------------------------------


def test_a_real_shape_record_books_under_its_request_id(rds, make_org):
    org = make_org()
    _xadd(rds, org, _real(org, "req_real_1", "ik:one"))

    assert _drain(rds)["settled"] == 1
    entry = _entry(org)
    assert entry.idempotency_key == "spend:req_real_1"
    assert entry.request_id == "req_real_1"


def test_two_real_records_of_one_request_book_once(rds, make_org):
    org = make_org()
    _xadd(rds, org, _real(org, "req_twice", "ik:twice"))
    _xadd(rds, org, _real(org, "req_twice", "ik:twice"))

    result = _drain(rds)

    assert (result["settled"], result["redelivered"], result["dead"]) == (1, 1, 0)
    assert _spends(org).count() == 1


def test_one_key_on_two_dispatches_books_both_and_is_flagged(rds, make_org):
    org = make_org()
    _xadd(rds, org, _real(org, "req_first", "ik:shared"))
    _xadd(rds, org, _real(org, "req_second", "ik:shared"))

    with capture_logs() as logs:
        result = _drain(rds)

    assert (result["settled"], result["dead"]) == (2, 0)
    assert _spends(org).count() == 2
    assert result["same_key_new_dispatch"] == 1
    events = [
        entry
        for entry in logs
        if entry["event"] == "managed_settlement_same_key_new_dispatch"
    ]
    assert len(events) == 1
    # ids only: the key and the two request ids, no amounts.
    assert set(events[0]) <= {
        "event",
        "log_level",
        "org_id",
        "request_id",
        "idempotency_key",
        "first_request_id",
    }


def test_a_v1_and_a_v2_record_of_one_request_make_one_debit_and_no_noise(rds, make_org):
    org = make_org()
    plain = _real(org, "req_both", key="")
    keyed = _real(org, "req_both", "ik:both")
    _xadd(rds, org, plain)
    _xadd(rds, org, keyed)

    result = _drain(rds)

    assert (result["settled"], result["redelivered"], result["dead"]) == (1, 1, 0)
    assert _spends(org).count() == 1 and not _dead(rds, org)


def test_booked_keys_name_tool_keys_and_the_keys_of_real_model_records(rds, make_org):
    org = make_org()
    _xadd(rds, org, _real(org, "req_booked", "ik:booked"))
    _xadd(rds, org, _tool(org, "tc_booked", "tool:tc_booked"))
    _drain(rds)

    assert ms.booked_idempotency_keys(
        org.pk, ["ik:booked", "tool:tc_booked", "ik:never"]
    ) == {"ik:booked", "tool:tc_booked"}


def test_the_dimensional_receipt_of_a_real_record_is_validated(rds, make_org):
    org = make_org()
    _xadd(rds, org, _real(org, "req_bad_dims", "ik:bad", dimensions='{"x": 1}'))

    result = _drain(rds)

    assert (result["dead"], result["settled"]) == (1, 0)
    assert not _spends(org).exists()


# --- P2: occurred_at is always the original ----------------------------------------


def test_a_tool_record_without_ts_ms_is_dead_lettered(rds, make_org):
    org = make_org()
    record = _tool(org, "tc_no_ts", "tool:tc_no_ts")
    record.pop("ts_ms")
    _xadd(rds, org, record)

    result = _drain(rds)

    assert (result["dead"], result["settled"]) == (1, 0)
    assert not _spends(org).exists()


def test_a_replayed_model_record_without_ts_ms_is_booked_at_entry_time_not_retry_time(
    rds, make_org
):
    org = make_org()
    record = _real(org, "req_no_ts", "ik:no_ts")
    record.pop("ts_ms")
    entry_id = _xadd(rds, org, record)
    with (
        patch.object(ms, "settle_spend", side_effect=ms.OperationalError("db down")),
        pytest.raises(ms.OperationalError),
    ):
        _drain(rds)
    _set_idle(rds, org, entry_id, 31 * SECOND_MS)

    result = _drain(rds)

    # r3: a real debit is booked (at the stream-entry time), never parked.
    assert (result["dead"], result["settled"]) == (0, 1)
    assert _spends(org).count() == 1


def test_a_redelivery_with_another_amount_is_a_conflict_in_the_dead_letter(
    rds, make_org
):
    org = make_org()
    _xadd(rds, org, _real(org, "req_amount", "ik:amount"))
    _drain(rds)
    _xadd(rds, org, _real(org, "req_amount", "ik:amount", billed_micros=99))

    result = _drain(rds)

    assert (result["dead"], result["redelivered"]) == (1, 0)
    assert _spends(org).count() == 1
    assert -_entry(org).amount_micros == 11_825  # the original amount stands


# --- P2: the tool display event has its own event type -------------------------------


def test_a_tool_spend_event_does_not_use_the_managed_model_event_type(rds, make_org):
    org = make_org()
    _xadd(rds, org, _real(org, "req_mixed", "ik:mixed"))
    _xadd(rds, org, _tool(org, "req_mixed", "tool:mixed_tool"))
    _drain(rds)

    types = sorted(
        UsageEventLog.objects.filter(organization=org).values_list(
            "event_type", "dimension"
        )
    )
    assert ("gateway_managed_spend", "managed_spend") in types
    assert ("gateway_managed_tool_spend", "web_search") in types
    assert ("gateway_managed_spend", "web_search") not in types


# --- P3: reclaim, alarms, reasons -----------------------------------------------------


def test_reclaim_keeps_paging_past_not_yet_due_entries(rds, make_org, monkeypatch):
    org = make_org()
    monkeypatch.setattr(ms, "BATCH", 2)
    ids = [
        _xadd(rds, org, _real(org, f"req_page_{n}", f"ik:page_{n}")) for n in range(5)
    ]
    # Every entry is delivered once and left pending.
    rds.xgroup_create(_outbox(org), ms.GROUP, id="0", mkstream=True)
    rds.xreadgroup(ms.GROUP, ms.CONSUMER, {_outbox(org): ">"}, count=10)
    # Four entries idle 31 s after three deliveries (backoff 120 s): not due.
    # The last is long idle after one delivery: due, but on the third page.
    for entry_id in ids[:4]:
        for _ in range(2):
            rds.xclaim(
                _outbox(org),
                ms.GROUP,
                ms.CONSUMER,
                min_idle_time=0,
                message_ids=[entry_id],
            )
        _set_idle(rds, org, entry_id, 31 * SECOND_MS)
    _set_idle(rds, org, ids[4], 1000 * SECOND_MS)

    result = _drain(rds, deadline_s=0)

    assert result["settled"] == 1
    assert _spends(org).count() == 1


def test_a_lag_alarm_is_rate_limited_across_runs(rds, make_org):
    org = make_org()
    old = int(time.time() * 1000) - 2 * 3600 * 1000
    _xadd(rds, org, _real(org, "req_lag", "ik:lag"), entry_id=f"{old}-0")
    with patch.object(ms, "capture_message") as capture:
        with patch.object(ms, "settle_spend", side_effect=ms.OperationalError("d")):
            with pytest.raises(ms.OperationalError):
                _drain(rds)  # the first run raises the alarm
        second = _drain(rds, deadline_s=0)
        third = _drain(rds, deadline_s=0)

    assert second["lag_alarms"] == 0 and third["lag_alarms"] == 0
    assert capture.call_count == 1


def test_an_unreadable_redis_policy_has_its_own_event_name(rds, make_org):
    class Refusing:
        def __getattr__(self, name):
            return getattr(rds, name)

        def config_get(self, *args):
            raise RuntimeError("CONFIG refused")

    with capture_logs() as logs:
        ms._Run(Refusing(), deadline=time.monotonic() + 5).check_redis_policy()

    names = [entry["event"] for entry in logs]
    assert "managed_settlement_redis_policy_unknown" in names
    assert "managed_settlement_redis_evictable" not in names


def test_dead_letter_reasons_are_codes_with_no_record_values(rds, make_org):
    org = make_org()
    _xadd(
        rds, org, _tool(org, "tc_secret", "tool:tc_secret", quantity="not-a-secret-9")
    )
    _xadd(rds, org, _real(org, "req_codes", "ik:codes", usage_estimated="zzz-leak"))

    with capture_logs() as logs:
        _drain(rds)

    reasons = [fields[ms.DEAD_ERROR] for fields in _dead(rds, org)]
    assert len(reasons) == 2
    for reason in reasons:
        assert "not-a-secret-9" not in reason and "zzz-leak" not in reason
        assert " " not in reason and len(reason) <= 64
    logged = json.dumps(
        [e for e in logs if e["event"] == "managed_settlement_dead_lettered"],
        default=str,
    )
    assert "not-a-secret-9" not in logged and "zzz-leak" not in logged


# --- P3: real concurrency -------------------------------------------------------------


@pytest.mark.django_db(transaction=True)
def test_two_drain_workers_handling_one_record_book_it_once(rds, make_org):
    org = make_org()
    fields = _real(org, "req_race", "ik:race")
    entry_id = _xadd(rds, org, fields)
    barrier = threading.Barrier(2)
    errors = []

    def worker():
        try:
            run = ms._Run(rds, deadline=time.monotonic() + 20)
            barrier.wait(timeout=10)
            run._handle(str(org.pk), entry_id, dict(fields))
        except Exception as exc:  # noqa: BLE001 - surfaced below
            errors.append(exc)
        finally:
            connection.close()

    threads = [threading.Thread(target=worker) for _ in range(2)]
    [t.start() for t in threads]
    [t.join(30) for t in threads]

    assert not errors, errors
    assert _spends(org).count() == 1


@pytest.mark.django_db(transaction=True)
def test_a_drain_racing_an_operator_retry_of_one_dead_letter_books_it_once(
    rds, make_org
):
    org = make_org()
    fields = _real(org, "req_retry_race", "ik:retry_race")
    entry_id = _xadd(rds, org, fields)
    run = ms._Run(rds, deadline=time.monotonic() + 20)
    run._dead_letter(str(org.pk), entry_id, dict(fields), "operator_parked")
    ((dead_id, _),) = rds.xrange(ms.dead_key(str(org.pk)))
    barrier = threading.Barrier(2)
    errors = []

    def drain():
        try:
            barrier.wait(timeout=10)
            ms._Run(rds, deadline=time.monotonic() + 20)._handle(
                str(org.pk), entry_id, dict(fields)
            )
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)
        finally:
            connection.close()

    def retry():
        try:
            barrier.wait(timeout=10)
            ms.retry_managed_dead_letter(str(org.pk), dead_id, client=rds)
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)
        finally:
            connection.close()

    threads = [threading.Thread(target=drain), threading.Thread(target=retry)]
    [t.start() for t in threads]
    [t.join(30) for t in threads]

    assert not errors, errors
    assert _spends(org).count() == 1
