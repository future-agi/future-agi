"""Settlement drain r3: a real model debit is never dead-lettered for a missing
ts_ms (it books at the stream-entry time), a booked record is simply acked, and
the model-call conflict guard never looks at another org's entries."""

import time
from unittest.mock import patch

import pytest

from ee.usage.services import managed_credits as mc
from ee.usage.services import managed_settlement as ms
from ee.usage.tests import test_managed_settlement as base
from ee.usage.tests.test_managed_settlement import _dead, _pending, _spends, _xadd
from ee.usage.tests.test_managed_settlement_r2 import _drain, _real
from ee.usage.tests.test_managed_settlement_v2_tools import SECOND_MS, _set_idle

rds = base.rds
make_org = base.make_org
own_discovery_sets = base.own_discovery_sets

pytestmark = [pytest.mark.integration, pytest.mark.django_db]


def _no_ts(org, request_id, key):
    record = _real(org, request_id, key)
    record.pop("ts_ms")
    return record


def _fail_once_then_idle(rds, org, entry_id):
    with (
        patch.object(ms, "settle_spend", side_effect=ms.OperationalError("db down")),
        patch(
            "ee.usage.services.tool_credit_settlement.settle_tool_outbox_spend",
            side_effect=ms.OperationalError("db down"),
        ),
        pytest.raises(ms.OperationalError),
    ):
        _drain(rds)
    _set_idle(rds, org, entry_id, 31 * SECOND_MS)


def test_a_model_record_without_ts_ms_is_booked_on_reclaim_at_entry_time(rds, make_org):
    org = make_org()
    stream_ms = int(time.time() * 1000) - 5 * 60 * 1000
    entry_id = _xadd(
        rds, org, _no_ts(org, "req_r3_a", "ik:r3_a"), entry_id=f"{stream_ms}-0"
    )
    _fail_once_then_idle(rds, org, entry_id)

    result = _drain(rds)

    assert (result["settled"], result["dead"]) == (1, 0)
    (entry,) = _spends(org)
    assert int(entry.occurred_at.timestamp() * 1000) == stream_ms
    assert _pending(rds, org) == 0 and not _dead(rds, org)


def test_retrying_a_dead_letter_of_such_a_record_books_it_once(rds, make_org):
    org = make_org()
    record = _no_ts(org, "req_r3_b", "ik:r3_b")
    entry_id = _xadd(rds, org, record)
    run = ms._Run(rds, deadline=time.monotonic() + 20)
    run._dead_letter(str(org.pk), entry_id, dict(record), "ts_ms_required")
    ((dead_id, _),) = rds.xrange(ms.dead_key(str(org.pk)))

    assert ms.retry_managed_dead_letter(str(org.pk), dead_id, client=rds) is True
    assert ms.retry_managed_dead_letter(str(org.pk), dead_id, client=rds) is False

    assert _spends(org).count() == 1
    assert not _dead(rds, org)


def test_a_committed_but_unacked_record_is_acked_not_dead_lettered(rds, make_org):
    org = make_org()
    entry_id = _xadd(rds, org, _no_ts(org, "req_r3_c", "ik:r3_c"))
    with patch.object(ms._Run, "_ack", lambda *args, **kwargs: None):
        assert _drain(rds)["settled"] == 1  # committed, the XACK is lost
    _set_idle(rds, org, entry_id, 31 * SECOND_MS)

    result = _drain(rds)

    assert (result["dead"], result["settled"]) == (0, 0)
    assert _spends(org).count() == 1
    assert _pending(rds, org) == 0 and not _dead(rds, org)


def test_a_tool_record_without_ts_ms_is_still_dead_lettered_on_replay(rds, make_org):
    from ee.usage.tests.test_managed_settlement_v2_tools import _tool

    org = make_org()
    record = _tool(org, "tc_r3", "tool:tc_r3")
    record.pop("ts_ms")
    entry_id = _xadd(rds, org, record)
    _fail_once_then_idle(rds, org, entry_id)

    result = _drain(rds)

    assert (result["dead"], result["settled"]) == (1, 0)
    assert not _spends(org).exists()


def test_the_model_call_conflict_guard_only_sees_its_own_orgs_entries(rds, make_org):
    org_a, org_b = make_org("A"), make_org("B")
    _xadd(rds, org_a, _real(org_a, "req_r3_shared", "ik:r3_a2"))
    assert _drain(rds)["settled"] == 1
    (entry_a,) = _spends(org_a)

    # Org A's call is a double meter for A, and invisible to B.
    with pytest.raises(mc.DoubleMeteredCall):
        mc._model_call_conflict(org_a, "req_r3_shared", mc.Kind.USAGE_DEBIT)
    assert mc._model_call_conflict(org_b, "req_r3_shared", mc.Kind.USAGE_DEBIT) is None

    # B's record with A's request id never books against, or reads, A's entry.
    _xadd(rds, org_b, _real(org_b, "req_r3_shared", "ik:r3_b2"))
    _drain(rds)
    entry_a.refresh_from_db()
    assert _spends(org_a).count() == 1 and _spends(org_b).count() <= 1
