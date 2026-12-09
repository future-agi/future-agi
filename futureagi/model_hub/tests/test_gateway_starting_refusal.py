"""Verify 503 gateway_starting is recognized as refused before upstream."""

import uuid
from decimal import Decimal
from types import SimpleNamespace

import pytest

from model_hub.services import credit_ledger_port as cl


def _org():
    return SimpleNamespace(id=uuid.uuid4())


def _managed():
    return cl.PayerRoute.managed(provider="openai")


def _envelope(org):
    return cl.build_envelope(
        organization=org,
        workspace=None,
        purpose=cl.PURPOSE_DATASET_RUN_PROMPT,
        source="dataset_run_prompt",
        source_id="rp-1",
        model="gpt-4o",
        row_id="row-1",
        call_ref="col-1",
    )


class _GatewayStartingError(Exception):
    def __init__(self, status, code, *, retry_after=None, headers=None):
        error = {
            "type": "server_error",
            "code": code,
            "message": "The gateway is still starting and has not finished loading API keys yet. Please retry shortly.",
            "param": None,
        }
        super().__init__(f"Error code: {status} - {{'error': {error}}}")
        self.status_code = status
        self.code = code
        self.body = error
        response_headers = (
            {"retry-after": str(retry_after)} if retry_after is not None else {}
        )
        response_headers.update(headers or {})
        self.response = SimpleNamespace(status_code=status, headers=response_headers)


class TestGatewayStartingRefusal:
    def test_gateway_starting_is_in_refused_before_upstream_set(self):
        assert (503, "gateway_starting") in cl.REFUSED_BEFORE_UPSTREAM_STATUS_CODES
        assert "gateway_starting" in cl.REFUSED_BEFORE_UPSTREAM_CODES

    def test_gateway_starting_failure_marks_refused_before_upstream(self):
        call = cl.ManagedCall(_envelope(_org()), _managed())
        cl.note_gateway_failure(
            call, _GatewayStartingError(503, "gateway_starting", retry_after=5)
        )
        assert call.gateway_dispatched is None
        assert call.refused_before_upstream is True

    @pytest.mark.parametrize("status", [500, 502, 401])
    def test_gateway_starting_wrong_status_is_not_refused_before_upstream(self, status):
        call = cl.ManagedCall(_envelope(_org()), _managed())
        cl.note_gateway_failure(call, _GatewayStartingError(status, "gateway_starting"))
        assert call.refused_before_upstream is False

    def test_gateway_starting_dispatched_true_blocks_release(self):
        call = cl.ManagedCall(_envelope(_org()), _managed())
        cl.note_gateway_failure(
            call,
            _GatewayStartingError(
                503,
                "gateway_starting",
                headers={"x-agentcc-dispatched": "true"},
            ),
        )
        assert call.gateway_dispatched is True
        assert call.refused_before_upstream is False

    def test_gateway_starting_releases_hold_without_settling(self):
        org = _org()
        ledger = cl.MockCreditLedger(default_balance=Decimal("1"))
        meter = cl.CallMeter(
            organization=org,
            workspace=None,
            route=_managed(),
            envelope=_envelope(org),
        )
        err = _GatewayStartingError(503, "gateway_starting", retry_after=5)

        with cl.use_credit_ledger(ledger):
            with pytest.raises(cl.ManagedCreditRefusal) as caught:
                with meter.metered(amount_estimate="0.10") as call:
                    cl.require_managed_hold(model_name="gpt-4o")
                    cl.note_gateway_failure(call, err)
                    raise err

        assert [entry[0] for entry in ledger.calls] == ["hold", "release"]
        assert call.status == "released_refused"
        assert caught.value.charged is False
        assert ledger.balance_of(org) == Decimal("1")
        assert ledger.held_of(org) == Decimal("0")
