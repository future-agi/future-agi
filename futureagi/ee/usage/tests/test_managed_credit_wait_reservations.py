"""A managed call that waits for held credit, on the real reservation table and
the real settlement: one reservation, one charge, whatever the number of sends."""

import httpx
import pytest

from ee.usage.models import ManagedReservation
from ee.usage.models.managed_credits import ManagedCreditEntry
from ee.usage.services.gateway_metered_ledger import GatewayMeteredLedger
from ee.usage.tests.test_gateway_metered_reservations import record, run_record
from model_hub.services import model_route as mr
from model_hub.tests.test_managed_credit_wait import (
    MODEL,
    _answered,
    _refused,
    managed_world,
)

pytestmark = pytest.mark.django_db(transaction=True)


@pytest.fixture
def world(monkeypatch, organization, workspace):
    with managed_world(
        monkeypatch, organization, workspace, GatewayMeteredLedger()
    ) as w:
        yield w


def _only_row(w):
    row = ManagedReservation.objects.get(organization=w.organization)
    assert {send.key for send in w.sends} == {row.dispatch_id}
    return row


@pytest.mark.parametrize("is_async", [False, True], ids=["sync", "async"])
@pytest.mark.parametrize("stream", [False, True], ids=["plain", "stream"])
def test_a_call_that_waited_is_reserved_and_charged_once(world, is_async, stream):
    world.answers = [_refused(), _refused(), _answered(stream=stream)]
    world.call(is_async, stream=stream)
    assert len(world.sends) == 3
    row = _only_row(world)
    assert (row.state, row.gateway_request_id) == ("LINKED", "gw-answered")

    tenant = (world.organization, world.workspace)
    receipt = record(tenant, row.pk, request_id="gw-answered", model=MODEL)
    for _delivery in range(2):
        run_record(tenant, receipt)
    row.refresh_from_db()
    assert row.state == "CLOSED_SETTLED"
    spends = ManagedCreditEntry.objects.filter(organization=world.organization)
    assert spends.count() == 1


@pytest.mark.parametrize("is_async", [False, True], ids=["sync", "async"])
def test_a_call_refused_to_the_end_is_closed_free(world, is_async):
    world.answers = [_refused() for _ in range(20)]
    with pytest.raises(mr.InsufficientCreditError):
        world.call(is_async)
    assert len(world.sends) == 3
    row = _only_row(world)
    assert (row.state, row.gateway_request_id) == ("CLOSED_REFUSED", "")
    assert not ManagedCreditEntry.objects.filter(
        organization=world.organization
    ).exists()


@pytest.mark.parametrize("is_async", [False, True], ids=["sync", "async"])
def test_an_answer_lost_after_a_wait_stays_open(world, is_async):
    world.answers = [_refused(), httpx.ReadTimeout("lost")]
    with pytest.raises(mr.ModelRouteError):
        world.call(is_async)
    assert len(world.sends) == 2
    assert _only_row(world).state == "UNKNOWN"
