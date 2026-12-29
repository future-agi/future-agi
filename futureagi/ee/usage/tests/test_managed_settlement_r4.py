"""Settlement drain r4: after a gateway Redis loss the pushed spent floor counts
the records parked in the org's dead stream, once, and never less than they."""

import time
from unittest.mock import patch

import pytest
import redis

from ee.usage.models.managed_credits import ManagedCreditAccount
from ee.usage.services import gateway_push
from ee.usage.services import managed_settlement as ms
from ee.usage.tests import test_managed_settlement as base
from ee.usage.tests.test_managed_settlement import _dead, _spends, _xadd
from ee.usage.tests.test_managed_settlement_r2 import _drain, _real
from ee.usage.tests.test_managed_settlement_v2_tools import _tool

rds = base.rds
make_org = base.make_org
own_discovery_sets = base.own_discovery_sets

pytestmark = [pytest.mark.integration, pytest.mark.django_db]


def _park(rds, org, record):
    """Dead-letter ``record`` the way the drain does; the dead stream's id."""
    entry_id = _xadd(rds, org, record)
    run = ms._Run(rds, deadline=time.monotonic() + 20)
    run._dead_letter(str(org.pk), entry_id, dict(record), "drain_error")
    return rds.xrange(ms.dead_key(str(org.pk)))[-1][0]


def _floor(org):
    account, _ = ManagedCreditAccount.objects.get_or_create(organization=org)
    return gateway_push.pushed_value(account).settled_spend_floor_micros


def _booked(org):
    account, _ = ManagedCreditAccount.objects.get_or_create(organization=org)
    return max(account.settled_spend_micros, 0)


def test_the_floor_is_the_booked_spend_plus_every_parked_record(rds, make_org):
    org = make_org()
    _xadd(rds, org, _real(org, "req_r4_booked", "ik:r4_booked", billed_micros=700))
    assert _drain(rds)["settled"] == 1
    for n, amount in enumerate((1000, 2000, 3000)):
        _park(rds, org, _real(org, f"req_r4_p{n}", f"ik:r4_p{n}", billed_micros=amount))

    assert _booked(org) == 700
    assert _floor(org) == 700 + 6000


def test_a_redis_loss_does_not_let_parked_spend_back_under_the_cap(rds, make_org):
    org = make_org()
    amounts = [5_000_000, 5_000_000, 5_000_000]
    for n, amount in enumerate(amounts):
        _park(rds, org, _real(org, f"req_r4_l{n}", f"ik:r4_l{n}", billed_micros=amount))

    # Nothing is booked, so the booked floor alone would be 0: the re-pushed
    # floor must reflect all three parked records.
    assert _booked(org) == 0
    assert _floor(org) == sum(amounts)


def test_parked_v2_and_tool_records_count_by_their_billed_amount(rds, make_org):
    org = make_org()
    _park(rds, org, _real(org, "req_r4_v1", "ik:r4_v1", billed_micros=111))
    v2 = _real(org, "req_r4_v2", "ik:r4_v2", billed_micros=222)
    v2["v"] = "2"
    _park(rds, org, v2)
    _park(rds, org, _tool(org, "tc_r4", "tool:tc_r4", billed_micros=333))

    assert ms.dead_lettered_spend_micros(str(org.pk), client=rds) == 111 + 222 + 333


def test_records_that_book_nothing_are_not_counted(rds, make_org):
    org = make_org()
    _park(rds, org, _real(org, "req_r4_void", "ik:r4_void", kind="void"))
    _park(rds, org, _real(org, "req_r4_other", "ik:r4_other", billed_micros=50))
    other = make_org("Another org")
    _park(rds, other, _real(other, "req_r4_theirs", "ik:r4_theirs", billed_micros=900))

    assert ms.dead_lettered_spend_micros(str(org.pk), client=rds) == 50


@pytest.mark.parametrize("bad", ["abc", "-5", "1.5", "12e3"])
def test_an_unparseable_amount_is_skipped_and_the_rest_still_count(rds, make_org, bad):
    org = make_org()
    _park(rds, org, _real(org, "req_r4_bad", "ik:r4_bad", billed_micros=bad))
    _park(rds, org, _real(org, "req_r4_good", "ik:r4_good", billed_micros=40))

    assert ms.dead_lettered_spend_micros(str(org.pk), client=rds) == 40


def test_the_whole_dead_stream_is_read_not_one_page(rds, make_org):
    org = make_org()
    count = ms.BATCH + 25
    pipe = rds.pipeline(transaction=False)
    for n in range(count):
        record = _real(org, f"req_r4_m{n}", f"ik:r4_m{n}", billed_micros=2)
        pipe.xadd(ms.dead_key(str(org.pk)), record)
    pipe.execute()

    assert ms.dead_lettered_spend_micros(str(org.pk), client=rds) == 2 * count


def test_a_retried_dead_letter_is_counted_exactly_once(rds, make_org):
    org = make_org()
    dead_id = _park(
        rds, org, _real(org, "req_r4_once", "ik:r4_once", billed_micros=900)
    )
    assert _floor(org) == 900

    assert ms.retry_managed_dead_letter(str(org.pk), dead_id, client=rds) is True

    assert _spends(org).count() == 1 and not _dead(rds, org)
    assert _booked(org) == 900
    assert _floor(org) == 900


def test_a_crash_between_booking_and_removal_overcounts_by_that_record_only(
    rds, make_org
):
    org = make_org()
    dead_id = _park(
        rds, org, _real(org, "req_r4_crash", "ik:r4_crash", billed_micros=900)
    )
    with (
        patch.object(rds, "xdel", side_effect=redis.ConnectionError("lost")),
        pytest.raises(redis.ConnectionError),
    ):
        ms.retry_managed_dead_letter(str(org.pk), dead_id, client=rds)

    # Booked and still parked: the safe direction is to count it twice for now.
    assert _booked(org) == 900 and len(_dead(rds, org)) == 1
    assert _floor(org) == 900 + 900

    # The operator retries again: the booked record is only acked and removed.
    assert ms.retry_managed_dead_letter(str(org.pk), dead_id, client=rds) is True
    assert _spends(org).count() == 1
    assert _floor(org) == 900


def test_when_redis_cannot_be_read_the_booked_floor_is_pushed_and_one_code_logged(
    rds, make_org
):
    org = make_org()
    _park(rds, org, _real(org, "req_r4_down", "ik:r4_down", billed_micros=800))
    account, _ = ManagedCreditAccount.objects.get_or_create(organization=org)

    with (
        patch.object(
            ms, "dead_lettered_spend_micros", side_effect=redis.ConnectionError("x")
        ),
        patch.object(gateway_push, "logger") as log,
    ):
        value = gateway_push.pushed_value(account)

    assert value.settled_spend_floor_micros == max(account.settled_spend_micros, 0)
    log.warning.assert_called_once()
    code, kwargs = log.warning.call_args.args[0], log.warning.call_args.kwargs
    assert code == "managed_credits_dead_letter_floor_unavailable"
    assert "800" not in str(kwargs)
