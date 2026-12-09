"""Gateway-priced success does not depend on local pricing or settle a wallet."""

from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from model_hub.services import credit_ledger_port as cl
from model_hub.services import model_route as mr
from model_hub.tests.test_model_route_support import gateway_refusal

UNKNOWN_COPY = "This call may have been charged; its outcome is being checked"


def session(*, gateway=True, request_id="gw-response", cost=None, output=True):
    ledger = Mock()
    ledger.ledger_kind = "gateway_metered" if gateway else "legacy"
    ledger.link_response.return_value = True
    ledger.idempotent_settle = False
    ledger.settle.return_value = True
    call = SimpleNamespace(
        dispatched=True,
        gateway_request_id=request_id,
        gateway_dispatch_conflict=False,
        gateway_dispatched=None,
        output_seen=output,
        refused_before_upstream=False,
        hold_id="reservation",
        request_id="client-request",
        status="held",
        envelope=SimpleNamespace(purpose="run_prompt"),
        gateway_billed_cost_hint=cost,
        settlement_amount=Mock(return_value=(None, None)),
        note_dispatch_contradiction=Mock(),
        actual_amount=None,
        cost_source=None,
    )
    result = cl._HoldSession(
        None, messages=None, max_tokens=None, amount_estimate=None, dispatch_id=None
    )
    result.ledger, result.call, result.org_id = ledger, call, "org"
    return result, ledger, call


@pytest.mark.parametrize(
    "case,cost",
    [
        ("unpriced", None),
        ("zero-local", None),
        ("priced-header", Decimal("0.12")),
        ("stream", None),
    ],
)
def test_gateway_success_delivers_without_local_pricing(case, cost):
    held, ledger, call = session(cost=cost, output=case != "stream")
    if case == "zero-local":
        call.settlement_amount.return_value = (Decimal("0"), "provider_usage")
    assert held.succeed() is call
    ledger.link_response.assert_called_once_with(
        "reservation", gateway_request_id="gw-response", billed_cost_hint=cost
    )
    ledger.settle.assert_not_called()
    call.settlement_amount.assert_not_called()
    assert call.status == "linked"
    assert call.actual_amount is None


def test_gateway_missing_response_identity_is_unknown_with_user_copy():
    held, ledger, call = session(request_id=None)
    with pytest.raises(cl.ManagedOutcomePendingReconcileError, match=UNKNOWN_COPY):
        held.succeed()
    ledger.mark_pending_hold.assert_called_once_with(
        "reservation", gateway_request_id=None
    )
    ledger.link_response.assert_not_called()
    ledger.settle.assert_not_called()
    assert call.status == "pending_reconcile"


def test_gateway_link_failure_does_not_discard_valid_paid_response():
    held, ledger, call = session()
    ledger.link_response.side_effect = RuntimeError("storage unavailable")
    assert held.succeed() is call
    ledger.mark_pending_hold.assert_called_once()
    ledger.settle.assert_not_called()


def test_gateway_drain_before_link_is_deliverable():
    held, ledger, call = session()
    ledger.link_response.return_value = False
    assert held.succeed() is call
    ledger.settle.assert_not_called()


def test_legacy_unpriced_success_still_refuses():
    held, ledger, call = session(gateway=False)
    with pytest.raises(cl.ManagedOutcomePendingReconcileError):
        held.succeed()
    ledger.link_response.assert_not_called()
    call.settlement_amount.assert_called_once()


def test_gateway_refusal_evidence_stays_independent_of_delivery():
    held, ledger, call = session(output=False)
    call.refused_before_upstream = True
    call.gateway_dispatched = False
    with pytest.raises(cl.ManagedCallRefusedError):
        held.succeed()
    ledger.release.assert_called_once_with("reservation")
    ledger.link_response.assert_not_called()
    ledger.settle.assert_not_called()


@pytest.mark.parametrize(
    "status,code", [(409, "idempotency_in_progress"), (422, "idempotency_key_reused")]
)
@pytest.mark.parametrize("attestation", [None, "false"])
def test_legacy_idempotency_refusals_keep_existing_release_semantics(
    status, code, attestation
):
    held, ledger, _ = session(gateway=False, output=False)
    call = cl.ManagedCall(
        cl.BillingEnvelope(
            organization_id="org",
            workspace_id="workspace",
            purpose="dataset_run_prompt",
            source="test",
            source_id="legacy-refusal",
            model="test/model",
        ),
        None,
    )
    call._ledger = ledger
    call.dispatched = True
    call.hold_id = "reservation"
    held.call = call
    headers = {} if attestation is None else {"x-agentcc-dispatched": attestation}
    cl.note_gateway_failure(call, gateway_refusal(status, code, headers=headers))
    held.fail()
    assert call.status == "released_refused"
    ledger.release.assert_called_once_with("reservation")
    ledger.mark_pending_hold.assert_not_called()


def test_legacy_standalone_pending_copy_keeps_hold_cap():
    held, ledger, call = session(gateway=False)
    call._ledger = ledger
    call.status = "pending_reconcile"
    error = mr.managed_route_failure(cl.ManagedOutcomePendingReconcileError())
    final = mr._charged_failure(error, [call])
    assert (
        final.response_body()["message"]
        == cl.ManagedOutcomePendingReconcileError.default_message
    )
    assert "up to the held amount" in str(final)
    assert UNKNOWN_COPY not in str(final)
