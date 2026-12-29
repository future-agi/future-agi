"""The pushed floor never undercounts a record that moves from the dead stream
to the ledger while the push reads, survives a failing or hung Redis, and does
not rescan an unchanged dead stream."""

from unittest.mock import patch

import pytest
from django.db import IntegrityError, ProgrammingError

from ee.usage.models.managed_credits import ManagedCreditAccount
from ee.usage.services import gateway_push
from ee.usage.services import managed_settlement as ms
from ee.usage.tests import test_managed_settlement as base
from ee.usage.tests.test_managed_settlement import _dead, _pending, _spends, _xadd
from ee.usage.tests.test_managed_settlement_r2 import _real
from ee.usage.tests.test_managed_settlement_r4 import _booked, _floor, _park
from ee.usage.tests.test_managed_settlement_v2_tools import _tool

rds = base.rds
make_org = base.make_org
own_discovery_sets = base.own_discovery_sets

pytestmark = [pytest.mark.integration, pytest.mark.django_db]


@pytest.fixture(autouse=True)
def fresh_dead_sum_cache():
    cache = getattr(ms, "_DEAD_SUM_CACHE", None)
    if cache is not None:
        cache.clear()
    yield


def _account(org):
    account, _ = ManagedCreditAccount.objects.get_or_create(organization=org)
    return account


# --- The read order: parked first, then a fresh booked read -------------------


@pytest.mark.parametrize("when", ["before_the_read", "after_the_read"])
def test_a_retry_between_the_snapshot_and_the_reads_never_shortens_the_floor(
    rds, make_org, when
):
    org = make_org()
    dead_id = _park(
        rds, org, _real(org, "req_r5_race", "ik:r5_race", billed_micros=900)
    )
    account = _account(org)  # the snapshot push_granted loaded earlier
    assert account.settled_spend_micros == 0
    real = ms.dead_lettered_spend_micros

    def read_with_a_retry(org_id, client=None):
        if when == "before_the_read":
            assert ms.retry_managed_dead_letter(org_id, dead_id, client=rds) is True
        total = real(org_id, client=client)
        if when == "after_the_read":
            assert ms.retry_managed_dead_letter(org_id, dead_id, client=rds) is True
        return total

    with patch.object(ms, "dead_lettered_spend_micros", side_effect=read_with_a_retry):
        floor = gateway_push.pushed_value(account).settled_spend_floor_micros

    # The record is booked and gone from the stream now; at every point it was
    # either parked or booked, so the floor holds it (twice is the safe side).
    assert _booked(org) == 900 and not _dead(rds, org)
    assert floor >= 900


def test_the_booked_part_of_the_floor_is_read_after_the_dead_stream(rds, make_org):
    org = make_org()
    order = []
    account = _account(org)
    real = ms.dead_lettered_spend_micros

    def read(org_id, client=None):
        order.append("dead")
        return real(org_id, client=client)

    class Spy:
        def __init__(self, inner):
            self.inner = inner

        def __getattr__(self, name):
            return getattr(self.inner, name)

        def filter(self, *args, **kwargs):
            order.append("booked")
            return self.inner.filter(*args, **kwargs)

    with (
        patch.object(ms, "dead_lettered_spend_micros", side_effect=read),
        patch.object(
            ManagedCreditAccount, "objects", Spy(ManagedCreditAccount.objects)
        ),
    ):
        gateway_push.pushed_value(account)

    assert order.index("dead") < len(order) - 1 - order[::-1].index("booked")


# --- Any error, and a hung Redis ----------------------------------------------


def test_a_non_redis_error_still_pushes_the_booked_floor_and_logs_the_class_only(
    rds, make_org
):
    org = make_org()
    _park(rds, org, _real(org, "req_r5_err", "ik:r5_err", billed_micros=800))
    account = _account(org)

    with (
        patch.object(
            ms, "dead_lettered_spend_micros", side_effect=ValueError("secret 800")
        ),
        patch.object(gateway_push, "logger") as log,
    ):
        value = gateway_push.pushed_value(account)

    assert value.settled_spend_floor_micros == max(account.settled_spend_micros, 0)
    log.warning.assert_called_once()
    shown = str(log.warning.call_args)
    assert "ValueError" in shown and str(org.pk) in shown
    assert "secret" not in shown and "800" not in shown


def test_a_client_that_cannot_be_built_is_not_a_failed_push(rds, make_org):
    org = make_org()
    account = _account(org)
    with patch("redis.ConnectionPool.from_url", side_effect=ValueError("bad url")):
        value = gateway_push.pushed_value(account)
    assert value.settled_spend_floor_micros == max(account.settled_spend_micros, 0)


def test_the_dead_stream_client_has_short_socket_timeouts(rds, make_org):
    org = make_org()
    seen = {}
    real = __import__("redis").ConnectionPool.from_url

    def spy(url, **kwargs):
        seen.update(kwargs)
        return real(url, **kwargs)

    with patch("redis.ConnectionPool.from_url", side_effect=spy):
        # A fresh pool is built when none is cached.
        getattr(ms, "_DEAD_POOLS", {}).clear()
        ms.dead_lettered_spend_micros(str(org.pk))
    assert 0 < seen["socket_timeout"] <= 2
    assert 0 < seen["socket_connect_timeout"] <= 2


# --- The cached sum -----------------------------------------------------------


def test_an_unchanged_stream_is_not_rescanned(rds, make_org):
    org = make_org()
    _park(rds, org, _real(org, "req_r5_c1", "ik:r5_c1", billed_micros=11))
    _park(rds, org, _real(org, "req_r5_c2", "ik:r5_c2", billed_micros=22))
    oid = str(org.pk)

    with patch.object(rds, "xrange", wraps=rds.xrange) as scan:
        assert ms.dead_lettered_spend_micros(oid, client=rds) == 33
        first = scan.call_count
        assert first >= 1
        assert ms.dead_lettered_spend_micros(oid, client=rds) == 33
        assert scan.call_count == first


def test_the_cache_is_dropped_when_an_entry_is_added_or_removed(rds, make_org):
    org = make_org()
    oid = str(org.pk)
    first = _park(rds, org, _real(org, "req_r5_d1", "ik:r5_d1", billed_micros=10))
    assert ms.dead_lettered_spend_micros(oid, client=rds) == 10

    _park(rds, org, _real(org, "req_r5_d2", "ik:r5_d2", billed_micros=5))
    assert ms.dead_lettered_spend_micros(oid, client=rds) == 15

    rds.xdel(ms.dead_key(oid), first)
    assert ms.dead_lettered_spend_micros(oid, client=rds) == 5

    # Remove the newest and add another: same length, a different last id.
    newest = rds.xrange(ms.dead_key(oid))[-1][0]
    rds.xdel(ms.dead_key(oid), newest)
    _park(rds, org, _real(org, "req_r5_d3", "ik:r5_d3", billed_micros=7))
    assert ms.dead_lettered_spend_micros(oid, client=rds) == 7


@pytest.mark.parametrize("count", [ms.BATCH, 2 * ms.BATCH])
def test_an_exact_page_multiple_of_entries_sums_completely(rds, make_org, count):
    org = make_org()
    pipe = rds.pipeline(transaction=False)
    for n in range(count):
        pipe.xadd(
            ms.dead_key(str(org.pk)),
            _real(org, f"req_r5_p{n}", f"ik:r5_p{n}", billed_micros=3),
        )
    pipe.execute()
    assert ms.dead_lettered_spend_micros(str(org.pk), client=rds) == 3 * count


# --- Records that book nothing ---------------------------------------------------


def test_a_void_tool_record_is_not_counted(rds, make_org):
    org = make_org()
    _park(
        rds,
        org,
        _tool(org, "tc_r5_void", "tool:tc_r5_void", kind="void", billed_micros=444),
    )
    _park(rds, org, _tool(org, "tc_r5_spend", "tool:tc_r5_spend", billed_micros=55))
    assert ms.dead_lettered_spend_micros(str(org.pk), client=rds) == 55


def test_a_record_parked_as_permanently_invalid_still_counts_until_deleted(
    rds, make_org
):
    org = make_org()
    record = _real(org, "req_r5_perm", "ik:r5_perm", billed_micros=600)
    record.pop("ts_ms", None)
    entry = _park(rds, org, record)
    assert _floor(org) >= 600
    rds.xdel(ms.dead_key(str(org.pk)), entry)
    assert _floor(org) == _booked(org)
    assert not _spends(org).exists()


# --- Record-level refusals vs transient/unexpected errors ---------------------


@pytest.mark.parametrize(
    "exc",
    [
        ProgrammingError("column missing"),
        IntegrityError("unexpected constraint"),
        RuntimeError("unexpected runtime bug"),
    ],
)
def test_non_refusal_db_and_unexpected_errors_leave_entry_pending(rds, make_org, exc):
    org = make_org()
    _xadd(rds, org, _real(org, "req_r5_non_refusal", "ik:r5_non_refusal"))

    with (
        patch.object(ms, "settle_spend", side_effect=exc),
        pytest.raises(type(exc)),
    ):
        ms.drain_managed_settlements(rds)

    assert _dead(rds, org) == []
    assert _pending(rds, org) == 1
    assert not _spends(org).exists()


# --- Atomic dead-letter retry replacement & deduplicated floor sum ------------


def test_failed_retry_replaces_dead_letter_atomically_without_duplicate(rds, make_org):
    org = make_org()
    bad = _real(org, "req_r5_bad_retry", "ik:r5_bad_retry", billed_micros=450)
    bad["workspace_id"] = "00000000-0000-0000-0000-000000000099"
    bad["request_origin"] = "fa_internal_service"
    original_id = _park(rds, org, bad)

    assert ms.retry_managed_dead_letter(str(org.pk), original_id, client=rds) is False

    entries = rds.xrange(ms.dead_key(str(org.pk)))
    assert len(entries) == 1
    new_id, new_fields = entries[0]
    assert new_id != original_id
    assert new_fields["request_id"] == "req_r5_bad_retry"
    assert new_fields[ms.DEAD_ERROR] == "workspace_missing"
    assert ms.dead_lettered_spend_micros(str(org.pk), client=rds) == 450


def test_dead_lettered_spend_micros_dedupes_by_request_and_outbox_id(rds, make_org):
    org = make_org()
    oid = str(org.pk)
    rec = _real(org, "req_r5_dup", "ik:r5_dup", billed_micros=300)
    rds.xadd(ms.dead_key(oid), {**rec, ms.DEAD_SOURCE: "10-0", ms.DEAD_ERROR: "e1"})
    rds.xadd(ms.dead_key(oid), {**rec, ms.DEAD_SOURCE: "10-0", ms.DEAD_ERROR: "e2"})
    rds.xadd(ms.dead_key(oid), {**rec, ms.DEAD_SOURCE: "11-0", ms.DEAD_ERROR: "e3"})
    # Tool spend with the same request_id is distinct from the model spend.
    rds.xadd(
        ms.dead_key(oid),
        {
            **_tool(org, "req_r5_dup", "tool:dup_key", billed_micros=70),
            ms.DEAD_SOURCE: "12-0",
            ms.DEAD_ERROR: "e4",
        },
    )
    rds.xadd(
        ms.dead_key(oid),
        {
            **_tool(org, "req_r5_dup", "tool:dup_key", billed_micros=70),
            ms.DEAD_SOURCE: "12-0",
            ms.DEAD_ERROR: "e5",
        },
    )

    assert ms.dead_lettered_spend_micros(oid, client=rds) == 370
