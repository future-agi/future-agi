"""Real ManagedCall + reservation lifecycle at sync/async raw SDK boundaries."""

from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest
from asgiref.sync import async_to_sync, sync_to_async

from accounts.models import User
from accounts.models.organization import Organization
from accounts.models.workspace import Workspace
from ee.usage.models import ManagedReservation, ManagedSettlementReceipt
from ee.usage.models.managed_credits import ManagedCreditAccount, ManagedCreditEntry
from ee.usage.services import managed_settlement as ms
from ee.usage.services.gateway_metered_ledger import (
    GatewayMeteredLedger,
    close_from_receipt,
)
from ee.usage.services.managed_routing import CloudGatewayRouting

pytestmark = pytest.mark.django_db(transaction=True)
UNKNOWN_COPY = "This call may have been charged; its outcome is being checked"


def _cl():
    return pytest.importorskip("model_hub.services.credit_ledger_port")


def _mr():
    return pytest.importorskip("model_hub.services.model_route")


def _route_support():
    return pytest.importorskip("model_hub.tests.test_model_route_support")


@pytest.fixture(autouse=True)
def _require_optional_modules():
    _cl()
    _mr()
    _route_support()


@pytest.fixture
def transport(monkeypatch):
    cl = _cl()
    mr = _mr()
    chat_response = _route_support().chat_response
    # Hosted: the request's organization is billed. A self-hosted install
    # bills only its credential's bound organization (see
    # test_managed_routing_org_claim.py).
    monkeypatch.setenv("AGENTCC_DEPLOYMENT_PROFILE", "hosted")
    org = Organization.objects.create(name="Transport lifecycle test")
    user = User.objects.create(
        email=f"{uuid4().hex}@example.invalid", name="Test owner"
    )
    ws = Workspace.no_workspace_objects.create(
        organization=org, created_by=user, name="Transport workspace"
    )
    ledger = GatewayMeteredLedger()
    monkeypatch.setattr(cl, "get_credit_ledger", lambda: ledger)
    monkeypatch.setattr(cl, "_SAFETY", cl._MeterSafety())
    mark_sent = Mock(wraps=ledger.mark_sent)
    link = Mock(wraps=ledger.link_response)
    monkeypatch.setattr(ledger, "mark_sent", mark_sent)
    monkeypatch.setattr(ledger, "link_response", link)
    monkeypatch.setattr(mr.time, "sleep", Mock())
    monkeypatch.setattr(mr.asyncio, "sleep", AsyncMock())
    fixture = SimpleNamespace(
        ledger=ledger,
        mark_sent=mark_sent,
        link=link,
        outcomes=[],
        sends=[],
        call=None,
        completed=chat_response(),
        chunks=[],
        first_byte=None,
        read_second=False,
        drained_spends=0,
    )
    fixture.headers = {"x-agentcc-request-id": "gw-transport", "x-agentcc-cost": "0.12"}

    class Stream:
        def __iter__(self):
            for chunk in fixture.chunks:
                if isinstance(chunk, BaseException):
                    raise chunk
                yield chunk

        def __aiter__(self):
            async def chunks():
                for chunk in fixture.chunks:
                    if isinstance(chunk, BaseException):
                        raise chunk
                    yield chunk

            return chunks()

    def create(**kwargs):
        fixture.call = cl.current_managed_call()
        row = ManagedReservation.objects.get(pk=fixture.call.hold_id)
        fixture.sends.append((dict(kwargs), row.state))
        if fixture.outcomes:
            outcome = fixture.outcomes.pop(0)
            if isinstance(outcome, BaseException):
                raise outcome
            return outcome
        value = Stream() if kwargs.get("stream") else fixture.completed
        return SimpleNamespace(headers=dict(fixture.headers), parse=lambda: value)

    async def acreate(**kwargs):
        return await sync_to_async(create, thread_sensitive=True)(**kwargs)

    class Port(CloudGatewayRouting):
        def before_send(self):
            pass

        def client(self, *, is_async):
            return SimpleNamespace(
                max_retries=0,
                chat=SimpleNamespace(
                    completions=SimpleNamespace(
                        with_raw_response=SimpleNamespace(
                            create=acreate if is_async else create
                        )
                    )
                ),
            )

    binding = mr.ManagedRouteBinding(
        organization_id=str(org.pk),
        workspace_id=str(ws.pk),
        model_name="test/model",
        provider="openai",
        operation=mr.OP_RUN_PROMPT,
        port=Port(),
    )
    meter = cl.CallMeter(
        organization=org,
        workspace=ws,
        route=cl.PayerRoute.managed(route=binding),
        envelope=cl.BillingEnvelope(
            organization_id=str(org.pk),
            workspace_id=str(ws.pk),
            purpose="dataset_run_prompt",
            source="test",
            source_id="transport",
            model="test/model",
        ),
    )

    def snapshot():
        row = ManagedReservation.objects.get(pk=fixture.call.hold_id)
        return row.state, row.gateway_request_id, row.billed_cost_hint

    async def arun(stream):
        async with meter.ametered(
            amount_estimate="0.01", dispatch_id="transport"
        ) as call:
            fixture.call = call
            result = await mr._managed_chat_completion_async_held(
                binding,
                {"messages": [{"role": "user", "content": "hello"}], "stream": stream},
            )
            if stream:
                fixture.before_byte = await sync_to_async(
                    snapshot, thread_sensitive=True
                )()
                first = await result.__anext__()
                fixture.first_byte = await sync_to_async(
                    snapshot, thread_sensitive=True
                )()
                fixture.first_chunk = first
                if fixture.read_second:
                    await result.__anext__()
                # Deliberately leave a second chunk unread. Linking must precede
                # meter finalization and cannot require complete consumption.
            return result

    def run(is_async, *, stream=False, deadline_monotonic=None):
        if is_async:
            return async_to_sync(arun)(stream)
        with meter.metered(amount_estimate="0.01", dispatch_id="transport") as call:
            fixture.call = call
            result = mr._managed_chat_completion_held(
                binding,
                {"messages": [{"role": "user", "content": "hello"}], "stream": stream},
                deadline_monotonic=deadline_monotonic,
            )
            if stream:
                fixture.before_byte = snapshot()
                fixture.first_chunk = next(result)
                fixture.first_byte = snapshot()
                if fixture.read_second:
                    next(result)
            return result

    async def arun_public(request):
        result = await mr.managed_chat_completion_async(binding, request)
        if request["stream"]:
            chunks = []
            async for chunk in result:
                chunks.append(chunk)
                fixture.first_chunk = chunks[0]
                fixture.first_byte = await sync_to_async(
                    snapshot, thread_sensitive=True
                )()
            return chunks
        return result

    def run_public(is_async, *, stream=False):
        # No outer meter: exercise the public wrapper's own error finalization.
        assert cl.current_managed_call() is None
        request = {"messages": [{"role": "user", "content": "hello"}], "stream": stream}
        if is_async:
            return async_to_sync(arun_public)(request)
        result = mr.managed_chat_completion(binding, request)
        if stream:
            chunks = []
            for chunk in result:
                chunks.append(chunk)
                fixture.first_chunk = chunks[0]
                fixture.first_byte = snapshot()
            return chunks
        return result

    fixture.run, fixture.snapshot, fixture.run_public = run, snapshot, run_public
    yield fixture
    # Transport never writes money. Only tests explicitly draining a spend may
    # finish with an account/debit, and redelivery must not add another entry.
    assert (
        ManagedCreditEntry.objects.filter(organization=org).count()
        == fixture.drained_spends
    )
    assert (
        ManagedCreditAccount.objects.filter(organization=org).count()
        == fixture.drained_spends
    )


@pytest.mark.parametrize("is_async", [False, True])
@pytest.mark.parametrize(
    "code", ["idempotency_stream_not_replayable", "idempotency_response_not_replayable"]
)
@pytest.mark.parametrize("public", [False, True])
def test_g3_nonreplayable_keeps_dispatch_evidence_and_waits_for_receipt(
    transport, monkeypatch, is_async, code, public
):
    cl = _cl()
    mr = _mr()
    gateway_refusal = _route_support().gateway_refusal
    transport.outcomes.append(
        gateway_refusal(
            409,
            code,
            headers={
                "x-agentcc-dispatched": "true",
                "x-agentcc-idempotent-replay": "true",
                "x-agentcc-charge-known": "false",
                "x-agentcc-charge-billable": "true",
                "x-agentcc-request-id": "gw-replay-response",
                "Retry-After": "1",
            },
        )
    )
    release = Mock(wraps=transport.ledger.release)
    monkeypatch.setattr(transport.ledger, "release", release)
    error_type = (
        mr.ModelRouteError if public else cl.ManagedOutcomePendingReconcileError
    )
    with pytest.raises(error_type, match=UNKNOWN_COPY) as refused:
        (transport.run_public if public else transport.run)(is_async)
    assert refused.value.charged is None
    assert refused.value.retryable is False
    assert len(transport.sends) == 1
    mr.time.sleep.assert_not_called()
    mr.asyncio.sleep.assert_not_called()
    release.assert_not_called()
    assert transport.call.gateway_dispatched is True
    assert transport.call.gateway_idempotency_pending is True
    assert transport.call.refused_before_upstream is False
    assert transport.snapshot() == ("UNKNOWN", "", None)
    row = ManagedReservation.objects.get(pk=transport.call.hold_id)
    receipt = ManagedSettlementReceipt.objects.create(
        organization_id=row.organization_id,
        workspace_id=row.workspace_id,
        gateway_request_id="gw-original-execution",
        dispatch_id=row.dispatch_id,
        kind="spend",
        amount_micros=12000,
    )
    assert close_from_receipt(receipt) == 1
    assert close_from_receipt(receipt) == 0
    assert transport.snapshot()[0] == "CLOSED_SETTLED"


@pytest.mark.parametrize("is_async", [False, True])
@pytest.mark.parametrize("attestation", [None, "false"])
def test_g3_unavailable_retries_once_with_same_key_and_sent_fence(
    transport, is_async, attestation
):
    gateway_refusal = _route_support().gateway_refusal
    headers = {"Retry-After": "0.5"}
    if attestation is not None:
        headers["x-agentcc-dispatched"] = attestation
    transport.outcomes.append(
        gateway_refusal(503, "idempotency_unavailable", headers=headers)
    )
    assert transport.run(is_async) is transport.completed
    assert len(transport.sends) == 2
    assert transport.sends[0] == transport.sends[1]
    assert (
        transport.sends[0][0]["extra_headers"]["Idempotency-Key"]
        == transport.call.idempotency_key
    )
    assert transport.sends[0][1] == "SENT"
    transport.mark_sent.assert_called_once_with(transport.call.hold_id)
    assert transport.snapshot() == ("LINKED", "gw-transport", Decimal("0.12"))


@pytest.mark.parametrize("is_async", [False, True])
@pytest.mark.parametrize(
    "case",
    [
        "repeated",
        "auth_refusal",
        "timeout",
        "missing_wait",
        "long_wait",
        "invalid_wait",
        "dispatched",
        "malformed",
    ],
)
def test_g3_unavailable_unresolved_never_closes_uncharged(
    transport, monkeypatch, is_async, case
):
    cl = _cl()
    gateway_refusal = _route_support().gateway_refusal
    headers = {
        "Retry-After": "1",
        "x-agentcc-dispatched": "false",
        "x-agentcc-request-id": "gw-unavailable",
    }
    retried = case in ("repeated", "auth_refusal", "timeout")
    if case == "missing_wait":
        headers.pop("Retry-After")
    elif case == "long_wait":
        headers["Retry-After"] = "1.01"
    elif case == "invalid_wait":
        headers["Retry-After"] = "NaN"
    elif case in ("dispatched", "malformed"):
        headers["x-agentcc-dispatched"] = "true" if case == "dispatched" else "garbage"
    transport.outcomes.append(
        gateway_refusal(503, "idempotency_unavailable", headers=headers)
    )
    if case == "repeated":
        transport.outcomes.append(
            gateway_refusal(503, "idempotency_unavailable", headers=headers)
        )
    elif case == "auth_refusal":
        transport.outcomes.append(
            gateway_refusal(
                401, "invalid_api_key", headers={"x-agentcc-dispatched": "false"}
            )
        )
    elif case == "timeout":
        transport.outcomes.append(TimeoutError("retry outcome unknown"))
    release = Mock(wraps=transport.ledger.release)
    monkeypatch.setattr(transport.ledger, "release", release)
    with pytest.raises(
        cl.ManagedOutcomePendingReconcileError, match=UNKNOWN_COPY
    ) as refused:
        transport.run(is_async)
    assert len(transport.sends) == (2 if retried else 1)
    assert transport.snapshot() == ("UNKNOWN", "", None)
    assert transport.call.gateway_idempotency_pending is True
    assert transport.call.refused_before_upstream is False
    assert refused.value.charged is None
    assert refused.value.retryable is False
    release.assert_not_called()
    transport.mark_sent.assert_called_once()


@pytest.mark.parametrize("is_async", [False, True])
@pytest.mark.parametrize("code", ["idempotency_key_required", "invalid_json"])
@pytest.mark.parametrize("attestation", ["false", None, "true", "garbage"])
def test_g3_request_bug_alerts_and_requires_false_dispatch_to_close(
    transport, monkeypatch, is_async, code, attestation
):
    from tfc.utils.error_codes import get_error_message

    cl = _cl()
    mr = _mr()
    gateway_refusal = _route_support().gateway_refusal
    headers = {"Retry-After": "1"}
    if attestation is not None:
        headers["x-agentcc-dispatched"] = attestation
    transport.outcomes.append(gateway_refusal(400, code, headers=headers))
    alert = Mock()
    monkeypatch.setattr(cl.logger, "error", alert)
    with pytest.raises(mr.ModelRouteError) as refused:
        transport.run_public(is_async)
    assert len(transport.sends) == 1
    assert refused.value.retryable is False
    assert any(
        item.args[0] == "managed_gateway_request_bug"
        and item.kwargs.get("code") == code
        for item in alert.call_args_list
    )
    if attestation == "false":
        assert transport.snapshot()[0] == "CLOSED_REFUSED"
        assert transport.call.refused_before_upstream is True
        assert refused.value.charged is False
        assert str(refused.value) == get_error_message("MANAGED_REFUSAL_UNKNOWN")
    else:
        assert transport.snapshot()[0] == "UNKNOWN"
        assert transport.call.refused_before_upstream is False
        assert refused.value.charged is None
        assert str(refused.value) == UNKNOWN_COPY


@pytest.mark.parametrize("is_async", [False, True])
@pytest.mark.parametrize("dispatch_header", ["true", "TRUE", "garbage", "true, false"])
def test_first_409_execution_or_malformed_evidence_never_retries_or_releases(
    transport, is_async, dispatch_header
):
    cl = _cl()
    gateway_refusal = _route_support().gateway_refusal
    first = gateway_refusal(
        409,
        "idempotency_in_progress",
        headers={"Retry-After": "0.5", "x-agentcc-dispatched": dispatch_header},
    )
    later = gateway_refusal(
        402, "managed_credits_exhausted", headers={"x-agentcc-dispatched": "false"}
    )
    transport.outcomes.extend([first, later])
    with pytest.raises(
        cl.ManagedOutcomePendingReconcileError, match=UNKNOWN_COPY
    ) as refused:
        transport.run(is_async)
    assert len(transport.sends) == 1
    assert transport.sends[0][1] == "SENT"
    assert transport.outcomes == [later]
    assert transport.snapshot()[0] == "UNKNOWN"
    assert transport.call.status == "pending_reconcile"
    assert transport.call.gateway_dispatch_header_seen
    assert transport.call.refused_before_upstream is False
    assert refused.value.charged is None
    assert refused.value.retryable is False
    transport.link.assert_not_called()
    # Even a late, contradictory observation cannot convert this call to a refund.
    cl.note_gateway_failure(transport.call, later)
    assert transport.call.gateway_dispatch_conflict
    assert transport.call.refused_before_upstream is False


@pytest.mark.parametrize("is_async", [False, True])
def test_ordinary_409_keeps_one_sent_fence_and_identical_key(transport, is_async):
    gateway_refusal = _route_support().gateway_refusal
    transport.outcomes.append(
        gateway_refusal(409, "idempotency_in_progress", headers={"Retry-After": "0.5"})
    )
    assert transport.run(is_async) is transport.completed
    assert len(transport.sends) == 2
    assert transport.sends[0] == transport.sends[1]
    assert transport.sends[0][1] == "SENT"
    assert (
        transport.sends[0][0]["extra_headers"]["Idempotency-Key"]
        == transport.call.idempotency_key
    )
    transport.mark_sent.assert_called_once_with(transport.call.hold_id)
    assert transport.snapshot() == ("LINKED", "gw-transport", Decimal("0.12"))


@pytest.mark.parametrize("is_async", [False, True])
@pytest.mark.parametrize("confirmation", [False, None, 1, "true", "lost-ack"])
def test_send_fence_requires_literal_true(transport, is_async, confirmation):
    cl = _cl()
    if confirmation == "lost-ack":

        def lost_ack(hold_id):
            GatewayMeteredLedger.mark_sent(transport.ledger, hold_id)
            raise RuntimeError("fixture lost acknowledgement")

        transport.mark_sent.side_effect = lost_ack
    else:
        transport.mark_sent.return_value = confirmation
    with pytest.raises(cl.ManagedOutcomePendingReconcileError, match=UNKNOWN_COPY):
        transport.run(is_async)
    assert transport.sends == []
    transport.mark_sent.assert_called_once_with(transport.call.hold_id)
    assert transport.snapshot()[0] == "UNKNOWN"
    transport.link.assert_not_called()


@pytest.mark.parametrize("is_async", [False, True])
@pytest.mark.parametrize(
    "header,expected",
    [
        ("0.123456", Decimal("0.123456")),
        ("0", Decimal("0")),
        (None, None),
        ("NaN", None),
        ("Infinity", None),
        ("-0.1", None),
        ("1000000000000", None),
        ("not-money", None),
    ],
)
def test_nonstream_raw_cost_is_only_a_validated_hint(
    transport, is_async, header, expected
):
    transport.headers.pop("x-agentcc-cost")
    if header is not None:
        transport.headers["x-agentcc-cost"] = header
    assert transport.run(is_async) is transport.completed
    assert transport.call.gateway_billed_cost_hint == expected
    assert transport.snapshot() == ("LINKED", "gw-transport", expected)
    assert transport.sends[0][1] == "SENT"
    transport.link.assert_called_once_with(
        transport.call.hold_id,
        gateway_request_id="gw-transport",
        billed_cost_hint=expected,
    )


@pytest.mark.parametrize("is_async", [False, True])
def test_stream_links_at_first_byte_without_a_final_cost(transport, is_async):
    transport.chunks = [object(), object()]
    transport.run(is_async, stream=True)
    assert transport.before_byte == ("SENT", "", None)
    assert transport.first_byte == ("LINKED", "gw-transport", None)
    assert transport.first_chunk is transport.chunks[0]
    assert transport.call.gateway_billed_cost_hint is None
    assert all(
        c.kwargs["billed_cost_hint"] is None for c in transport.link.call_args_list
    )
    transport.mark_sent.assert_called_once_with(transport.call.hold_id)


@pytest.mark.parametrize("is_async", [False, True])
def test_first_byte_link_outage_preserves_output_and_reconcile_obligation(
    transport, is_async
):
    transport.chunks = [object()]
    transport.link.side_effect = RuntimeError("fixture storage unavailable")
    transport.run(is_async, stream=True)
    assert transport.first_chunk is transport.chunks[0]
    assert transport.first_byte[0] == "UNKNOWN"
    assert transport.snapshot()[0] == "UNKNOWN"


@pytest.mark.parametrize("is_async", [False, True])
def test_transport_timeout_has_unknown_copy_without_retry_or_refund(
    transport, is_async
):
    cl = _cl()
    transport.outcomes.append(TimeoutError("fixture transport failure"))
    with pytest.raises(
        cl.ManagedOutcomePendingReconcileError, match=UNKNOWN_COPY
    ) as refused:
        transport.run(is_async)
    assert len(transport.sends) == 1
    assert transport.snapshot()[0] == "UNKNOWN"
    assert transport.call.refused_before_upstream is False
    assert refused.value.charged is None
    assert refused.value.retryable is False


@pytest.mark.parametrize("is_async", [False, True])
@pytest.mark.parametrize("attestation", [None, "false"])
def test_timeout_after_retry_does_not_reuse_first_attempt_refusal(
    transport, is_async, attestation
):
    cl = _cl()
    gateway_refusal = _route_support().gateway_refusal
    headers = {"Retry-After": "0.5"}
    if attestation is not None:
        headers["x-agentcc-dispatched"] = attestation
    transport.outcomes.extend(
        [
            gateway_refusal(409, "idempotency_in_progress", headers=headers),
            TimeoutError("retry outcome unknown"),
        ]
    )
    with pytest.raises(cl.ManagedOutcomePendingReconcileError, match=UNKNOWN_COPY):
        transport.run(is_async)
    assert len(transport.sends) == 2
    assert transport.snapshot()[0] == "UNKNOWN"
    assert transport.call.refused_before_upstream is False
    transport.mark_sent.assert_called_once()


@pytest.mark.parametrize("is_async", [False, True])
def test_retry_cannot_borrow_first_409_response_identity(transport, is_async):
    cl = _cl()
    gateway_refusal = _route_support().gateway_refusal
    transport.outcomes.append(
        gateway_refusal(
            409,
            "idempotency_in_progress",
            headers={
                "Retry-After": "0.5",
                "x-agentcc-request-id": "gw-in-progress-response",
            },
        )
    )
    transport.headers.pop("x-agentcc-request-id")
    with pytest.raises(cl.ManagedOutcomePendingReconcileError, match=UNKNOWN_COPY):
        transport.run(is_async)
    assert len(transport.sends) == 2
    assert transport.call.gateway_request_id is None
    assert transport.snapshot()[0] == "UNKNOWN"
    transport.link.assert_not_called()


@pytest.mark.parametrize("is_async", [False, True])
def test_stream_failure_after_first_byte_stays_unknown_not_uncharged(
    transport, is_async
):
    cl = _cl()
    mr = _mr()
    transport.chunks = [object(), TimeoutError("partial stream lost")]
    transport.read_second = True
    with pytest.raises(
        cl.ManagedOutcomePendingReconcileError, match=UNKNOWN_COPY
    ) as refused:
        transport.run(is_async, stream=True)
    assert transport.first_byte == ("LINKED", "gw-transport", None)
    assert transport.snapshot()[0] == "UNKNOWN"
    assert len(transport.sends) == 1
    assert refused.value.charged is None
    assert (
        mr.managed_route_failure(refused.value).response_body()["message"]
        == UNKNOWN_COPY
    )


@pytest.mark.parametrize("is_async", [False, True])
def test_trusted_refusal_still_closes_without_unknown_copy(transport, is_async):
    cl = _cl()
    gateway_refusal = _route_support().gateway_refusal
    transport.outcomes.append(
        gateway_refusal(
            402, "managed_credits_exhausted", headers={"x-agentcc-dispatched": "false"}
        )
    )
    with pytest.raises(cl.ManagedCreditRefusal) as refused:
        transport.run(is_async)
    assert transport.snapshot()[0] == "CLOSED_REFUSED"
    assert transport.call.refused_before_upstream is True
    assert refused.value.charged is False
    assert UNKNOWN_COPY not in str(refused.value)
    transport.link.assert_not_called()


@pytest.mark.parametrize("is_async", [False, True])
@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("public", [False, True])
def test_false_attested_409_then_headerless_success_is_delivered_and_linked(
    transport, is_async, stream, public
):
    gateway_refusal = _route_support().gateway_refusal
    transport.outcomes.append(
        gateway_refusal(
            409,
            "idempotency_in_progress",
            headers={
                "Retry-After": "0.5",
                "x-agentcc-dispatched": "false",
                "x-agentcc-request-id": "gw-first-attempt",
            },
        )
    )
    transport.chunks = [object()]
    result = (transport.run_public if public else transport.run)(
        is_async, stream=stream
    )
    if stream:
        assert transport.first_chunk is transport.chunks[0]
        assert transport.first_byte == ("LINKED", "gw-transport", None)
        if public:
            assert result == transport.chunks
    else:
        assert result is transport.completed
    assert len(transport.sends) == 2
    assert transport.sends[0] == transport.sends[1]
    assert transport.sends[0][1] == "SENT"
    assert (
        transport.sends[0][0]["extra_headers"]["Idempotency-Key"]
        == transport.call.idempotency_key
    )
    transport.mark_sent.assert_called_once_with(transport.call.hold_id)
    assert transport.snapshot() == (
        "LINKED",
        "gw-transport",
        None if stream else Decimal("0.12"),
    )
    assert transport.call.gateway_dispatched is None
    assert transport.call.refused_before_upstream is False
    assert transport.call._gateway_prior_dispatch_attestations == (
        frozenset({"false"}),
    )


@pytest.mark.parametrize("is_async", [False, True])
@pytest.mark.parametrize("public", [False, True])
@pytest.mark.parametrize("attestation", [None, "false"])
@pytest.mark.parametrize(
    "kind,terminal", [("spend", "CLOSED_SETTLED"), ("void", "CLOSED_VOID")]
)
def test_retry_auth_refusal_keeps_keyed_execution_unknown_until_real_drain(
    transport,
    monkeypatch,
    is_async,
    public,
    attestation,
    kind,
    terminal,
):
    cl = _cl()
    mr = _mr()
    gateway_refusal = _route_support().gateway_refusal
    headers = {"Retry-After": "0.5", "x-agentcc-request-id": "gw-pending-attempt"}
    if attestation is not None:
        headers["x-agentcc-dispatched"] = attestation
    transport.outcomes.extend(
        [
            gateway_refusal(409, "idempotency_in_progress", headers=headers),
            # Authentication precedes idempotency lookup: this attests only that
            # the retry was refused, not that the existing execution was uncharged.
            gateway_refusal(
                401,
                "invalid_api_key",
                headers={
                    "x-agentcc-dispatched": "false",
                    "x-agentcc-request-id": "gw-auth-refusal",
                },
            ),
        ]
    )
    release = Mock(wraps=transport.ledger.release)
    monkeypatch.setattr(transport.ledger, "release", release)
    error_type = (
        mr.ModelRouteError if public else cl.ManagedOutcomePendingReconcileError
    )
    with pytest.raises(error_type, match=UNKNOWN_COPY) as refused:
        (transport.run_public if public else transport.run)(is_async)
    assert refused.value.charged is None
    assert refused.value.retryable is False
    if public:
        assert refused.value.response_body()["message"] == UNKNOWN_COPY
    assert len(transport.sends) == 2
    assert transport.sends[0] == transport.sends[1]
    assert all(state == "SENT" for _, state in transport.sends)
    assert (
        transport.sends[0][0]["extra_headers"]["Idempotency-Key"]
        == transport.call.idempotency_key
    )
    transport.mark_sent.assert_called_once_with(transport.call.hold_id)
    release.assert_not_called()
    transport.link.assert_not_called()
    assert transport.call.gateway_idempotency_pending is True
    assert transport.call.refused_before_upstream is False
    assert transport.call.gateway_request_id is None
    assert transport.call.status == "pending_reconcile"
    assert transport.snapshot() == ("UNKNOWN", "", None)
    row = ManagedReservation.objects.get(pk=transport.call.hold_id)
    assert not ManagedCreditEntry.objects.filter(
        organization_id=row.organization_id
    ).exists()
    assert not ManagedCreditAccount.objects.filter(
        organization_id=row.organization_id
    ).exists()
    assert not ManagedSettlementReceipt.objects.filter(
        organization_id=row.organization_id
    ).exists()

    # Exercise validation, spend/void persistence, correlation and closure in
    # the real drain. Creating a receipt and calling close_from_receipt directly
    # would miss the refusal-ID conflict that previously dead-lettered this.
    org_id = str(row.organization_id)
    fields = {
        "v": "1",
        "kind": kind,
        "org_id": org_id,
        "workspace_id": str(row.workspace_id),
        "request_origin": "fa_internal_service",
        "request_id": "gw-real-execution",
        "idempotency_key": row.dispatch_id,
        "billed_micros": "12000" if kind == "spend" else "0",
        "markup_bps": "500",
        "model": "test/model",
    }
    client = Mock()

    def ack(*args):
        row.refresh_from_db()
        assert row.state == terminal
        assert row.gateway_request_id == "gw-real-execution"
        assert row.receipt_id is not None

    client.xack.side_effect = ack
    drain = ms._Run(client, deadline=float("inf"))
    drain._handle(org_id, "1-0", fields)
    drain._handle(org_id, "1-0", fields)
    assert drain.counts.dead == 0
    assert drain.counts.settled == (1 if kind == "spend" else 0)
    assert drain.counts.redelivered == (1 if kind == "spend" else 0)
    assert drain.counts.voids == (2 if kind == "void" else 0)
    assert client.xack.call_count == 2
    client.pipeline.assert_not_called()
    receipt = ManagedSettlementReceipt.objects.get(organization_id=row.organization_id)
    assert receipt.pk == row.receipt_id
    assert receipt.gateway_request_id == "gw-real-execution"
    assert receipt.dispatch_id == row.dispatch_id
    assert receipt.workspace_id == row.workspace_id
    assert receipt.kind == kind
    assert receipt.amount_micros == (12000 if kind == "spend" else 0)
    if kind == "spend":
        entry = ManagedCreditEntry.objects.get(organization_id=row.organization_id)
        assert entry.pk == receipt.entry_id
        assert entry.request_id == "gw-real-execution"
        assert entry.workspace_id == row.workspace_id
        assert entry.amount_micros == -12000
        transport.drained_spends = 1
    else:
        assert receipt.entry_id is None
    # Neither late UNKNOWN bookkeeping nor replay may reopen a closed receipt.
    transport.ledger.mark_pending_hold(row.pk)
    assert transport.snapshot() == (terminal, "gw-real-execution", None)


@pytest.mark.parametrize("is_async", [False, True])
@pytest.mark.parametrize(
    "case", ["exhausted", "missing_wait", "invalid_wait", "key_reused"]
)
@pytest.mark.parametrize(
    "attestation", ["false", None, "true", "garbage", "true, false"]
)
@pytest.mark.parametrize(
    "kind,terminal", [("spend", "CLOSED_SETTLED"), ("void", "CLOSED_VOID")]
)
def test_unresolved_idempotency_never_refunds_and_late_receipt_closes(
    transport,
    monkeypatch,
    is_async,
    case,
    attestation,
    kind,
    terminal,
):
    cl = _cl()
    gateway_refusal = _route_support().gateway_refusal
    headers = {"x-agentcc-request-id": "gw-refusal-attempt"}
    if attestation is not None:
        headers["x-agentcc-dispatched"] = attestation
    if case == "exhausted":
        # The permitted first attempt is unambiguously pre-dispatch. Only the
        # final response varies; none proves the keyed execution is uncharged.
        transport.outcomes.append(
            gateway_refusal(
                409,
                "idempotency_in_progress",
                headers={
                    "Retry-After": "0.5",
                    "x-agentcc-dispatched": "false",
                    "x-agentcc-request-id": "gw-first-attempt",
                },
            )
        )
        headers["Retry-After"] = "0.5"
    elif case == "invalid_wait":
        headers["Retry-After"] = "tomorrow"
    status, code = (
        (422, "idempotency_key_reused")
        if case == "key_reused"
        else (409, "idempotency_in_progress")
    )
    transport.outcomes.append(gateway_refusal(status, code, headers=headers))
    alert = Mock()
    release = Mock(wraps=transport.ledger.release)
    monkeypatch.setattr(cl.logger, "error", alert)
    monkeypatch.setattr(transport.ledger, "release", release)
    with pytest.raises(
        cl.ManagedOutcomePendingReconcileError, match=UNKNOWN_COPY
    ) as refused:
        transport.run(is_async)
    assert len(transport.sends) == (2 if case == "exhausted" else 1)
    assert all(state == "SENT" for _, state in transport.sends)
    transport.mark_sent.assert_called_once()
    release.assert_not_called()
    assert transport.snapshot()[0] == "UNKNOWN"
    assert transport.call.refused_before_upstream is False
    assert refused.value.charged is None
    assert refused.value.retryable is False
    if case == "key_reused":
        assert any(
            item.args[0] == "managed_idempotency_key_reused"
            for item in alert.call_args_list
        )
    # The refusal's HTTP request ID is not the existing execution's ID. The
    # authenticated receipt must correlate by org + dispatch key instead.
    assert transport.snapshot()[1] == ""
    row = ManagedReservation.objects.get(pk=transport.call.hold_id)
    receipt = ManagedSettlementReceipt.objects.create(
        organization_id=row.organization_id,
        workspace_id=row.workspace_id,
        gateway_request_id="gw-existing-execution",
        dispatch_id=row.dispatch_id,
        kind=kind,
        amount_micros=12000 if kind == "spend" else 0,
    )
    assert close_from_receipt(receipt) == 1
    assert close_from_receipt(receipt) == 0
    transport.ledger.mark_pending_hold(row.pk)
    assert transport.snapshot()[0] == terminal


@pytest.mark.parametrize(
    "kind,terminal", [("spend", "CLOSED_SETTLED"), ("void", "CLOSED_VOID")]
)
def test_deadline_abandons_false_attested_409_without_closing_refused(
    transport, monkeypatch, kind, terminal
):
    cl = _cl()
    mr = _mr()
    gateway_refusal = _route_support().gateway_refusal
    monkeypatch.setattr(mr.time, "monotonic", Mock(return_value=100.0))
    transport.outcomes.append(
        gateway_refusal(
            409,
            "idempotency_in_progress",
            headers={
                "Retry-After": "1",
                "x-agentcc-dispatched": "false",
                "x-agentcc-request-id": "gw-abandoned-attempt",
            },
        )
    )
    release = Mock(wraps=transport.ledger.release)
    monkeypatch.setattr(transport.ledger, "release", release)
    with pytest.raises(
        cl.ManagedOutcomePendingReconcileError, match=UNKNOWN_COPY
    ) as refused:
        transport.run(False, deadline_monotonic=100.5)
    assert len(transport.sends) == 1
    mr.time.sleep.assert_not_called()
    release.assert_not_called()
    assert refused.value.charged is None
    assert transport.snapshot() == ("UNKNOWN", "", None)
    row = ManagedReservation.objects.get(pk=transport.call.hold_id)
    receipt = ManagedSettlementReceipt.objects.create(
        organization_id=row.organization_id,
        workspace_id=row.workspace_id,
        gateway_request_id="gw-existing-execution",
        dispatch_id=row.dispatch_id,
        kind=kind,
        amount_micros=12000 if kind == "spend" else 0,
    )
    assert close_from_receipt(receipt) == 1
    assert transport.snapshot()[0] == terminal


@pytest.mark.parametrize("is_async", [False, True])
@pytest.mark.parametrize("interruption", ["access", "true", "malformed", "output"])
def test_abandoned_retry_keeps_keyed_outcome_pending_and_evidence_sticky(
    transport, monkeypatch, is_async, interruption
):
    cl = _cl()
    mr = _mr()
    gateway_refusal = _route_support().gateway_refusal
    transport.outcomes.append(
        gateway_refusal(
            409,
            "idempotency_in_progress",
            headers={
                "Retry-After": "0.5",
                "x-agentcc-dispatched": "false",
                "x-agentcc-request-id": "gw-first-attempt",
            },
        )
    )
    release = Mock(wraps=transport.ledger.release)
    monkeypatch.setattr(transport.ledger, "release", release)

    def interrupt(_):
        if interruption == "access":
            monkeypatch.setattr(
                mr, "_before_send", Mock(side_effect=mr.ManagedRouteDenied())
            )
        elif interruption == "output":
            transport.call.observe(response=transport.completed)
        else:
            cl.note_gateway_response(
                transport.call,
                SimpleNamespace(
                    headers={
                        "x-agentcc-dispatched": interruption,
                    }
                ),
            )

    mr.time.sleep.side_effect = interrupt
    mr.asyncio.sleep.side_effect = interrupt
    with pytest.raises(cl.ManagedOutcomePendingReconcileError, match=UNKNOWN_COPY):
        transport.run(is_async)
    assert len(transport.sends) == 1
    release.assert_not_called()
    assert transport.snapshot() == ("UNKNOWN", "", None)
    assert transport.call.refused_before_upstream is False
    assert transport.call._gateway_prior_dispatch_attestations == ()
    assert "false" in transport.call._gateway_dispatch_attestations
    if interruption in ("true", "malformed"):
        assert transport.call.gateway_dispatch_conflict
    if interruption == "output":
        assert transport.call.output_seen


@pytest.mark.parametrize("is_async", [False, True])
@pytest.mark.parametrize("case", ["timeout", "stream_timeout", "partial_stream"])
def test_public_pending_outcome_preserves_c4_copy(transport, is_async, case):
    mr = _mr()
    if case == "partial_stream":
        transport.chunks = [object(), TimeoutError("partial stream lost")]
    else:
        transport.outcomes.append(TimeoutError("transport outcome unknown"))
    with pytest.raises(mr.ModelRouteError) as refused:
        transport.run_public(is_async, stream=case != "timeout")
    assert refused.value.response_body()["message"] == UNKNOWN_COPY
    assert str(refused.value) == UNKNOWN_COPY
    assert "held amount" not in str(refused.value)
    assert "credit hold" not in str(refused.value)
    assert refused.value.charged is None
    assert refused.value.retryable is False
    assert len(transport.sends) == 1
    assert transport.snapshot()[0] == "UNKNOWN"
    if case == "partial_stream":
        assert transport.first_chunk is transport.chunks[0]
        assert transport.first_byte == ("LINKED", "gw-transport", None)
