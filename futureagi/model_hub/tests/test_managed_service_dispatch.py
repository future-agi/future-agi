"""F-1 send boundary: one claim, no SDK retries, bounded same-key 409 retry.

The hold is a spy; the real routing preparation and send path run. Lifecycle
and durable reservation transitions belong to the F-23 ledger suite.
"""

import importlib
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from unittest.mock import call as mock_call

import pytest

from model_hub.services import credit_ledger_port as ledger
from model_hub.services import model_route as mr
from model_hub.tests.test_model_route_support import chat_response, gateway_refusal

pytestmark = pytest.mark.requires_ee


@pytest.fixture
def dispatch(monkeypatch):
    # Hosted: the binding's organization is billed. A self-hosted install
    # bills only its credential's bound organization (ee/usage tests).
    monkeypatch.setenv("AGENTCC_DEPLOYMENT_PROFILE", "hosted")
    routing = importlib.import_module("ee.usage.services.managed_routing")
    calls, options, outcomes = [], [], []
    completed = chat_response()
    raw = SimpleNamespace(
        headers={"x-agentcc-request-id": "gateway-response"}, parse=lambda: completed
    )

    def create(**kwargs):
        calls.append(dict(kwargs))
        outcome = outcomes.pop(0) if outcomes else raw
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    async def acreate(**kwargs):
        return create(**kwargs)

    def client(is_async):
        result = SimpleNamespace(
            chat=SimpleNamespace(
                completions=SimpleNamespace(
                    with_raw_response=SimpleNamespace(
                        create=acreate if is_async else create
                    )
                )
            )
        )

        def with_options(**kwargs):
            options.append(kwargs)
            return result

        result.with_options = with_options
        return result

    clients = {False: client(False), True: client(True)}

    class Port(routing.CloudGatewayRouting):
        def before_send(self):
            access()

        def client(self, *, is_async):
            return clients[is_async]

        def request_headers(self, route):
            return {
                **super().request_headers(route),
                "x-org-id": "port-other-org",
                "X-WORKSPACE-ID": "port-other-workspace",
                " X-Org-Id ": "port-spaced-org",
                "X-Request-Id": "port-other-request",
            }

    access = Mock()
    port = Port()
    binding = mr.ManagedRouteBinding(
        organization_id="binding-org",
        workspace_id="binding-workspace",
        model_name="model-a",
        provider="openai",
        operation=mr.OP_RUN_PROMPT,
        port=port,
    )
    call = ledger.ManagedCall(
        ledger.BillingEnvelope(
            organization_id="binding-org",
            workspace_id="binding-workspace",
            purpose="dataset_run_prompt",
            source="test",
            source_id="dispatch",
            model="model-a",
        ),
        ledger.PayerRoute.managed(route=binding),
    )
    call.request_id = "dispatch-request"
    call.observe = Mock()
    claim = Mock(return_value=call)
    success, failure = Mock(), Mock()
    monkeypatch.setattr(ledger, "current_managed_call", lambda: call)
    monkeypatch.setattr(ledger, "require_managed_hold", claim)
    monkeypatch.setattr(ledger, "note_gateway_response", success)
    monkeypatch.setattr(ledger, "note_gateway_failure", failure)
    sleep = Mock()
    async_sleep = AsyncMock()
    monkeypatch.setattr(mr.time, "sleep", sleep)
    import asyncio

    monkeypatch.setattr(asyncio, "sleep", async_sleep)
    return SimpleNamespace(
        binding=binding,
        request={"messages": [{"role": "user", "content": "hello"}]},
        calls=calls,
        options=options,
        outcomes=outcomes,
        raw=raw,
        completed=completed,
        call=call,
        claim=claim,
        success=success,
        failure=failure,
        sleep=sleep,
        async_sleep=async_sleep,
        access=access,
        clients=clients,
    )


@pytest.mark.parametrize("is_async", [False, True])
@pytest.mark.asyncio
async def test_a9_binding_is_the_only_source_of_org_and_workspace(dispatch, is_async):
    request = {
        **dispatch.request,
        "organization_id": "body-org",
        "workspace_id": "body-workspace",
        "X-Org-Id": "body-header-org",
        "X-Workspace-Id": "body-header-workspace",
        "extra_headers": {
            "X-Org-Id": "user-org",
            "X-Workspace-Id": "user-workspace",
            "Idempotency-Key": "user-key",
        },
        "headers": {"X-Org-Id": "user-org"},
        "extra_query": {"org_id": "query-org", "workspace_id": "query-workspace"},
        "extra_body": {"org_id": "extra-org", "workspace_id": "extra-workspace"},
    }
    if is_async:
        result = await mr._managed_chat_completion_async_held(dispatch.binding, request)
    else:
        result = mr._managed_chat_completion_held(dispatch.binding, request)
    assert result is dispatch.completed
    assert len(dispatch.calls) == 1
    sent = dispatch.calls[0]
    assert set(sent) == {"model", "messages", "extra_headers"}
    assert sent["extra_headers"] == {
        "X-Org-Id": "binding-org",
        "X-Workspace-Id": "binding-workspace",
        "x-agentcc-request-id": "dispatch-request",
        "x-agentcc-billing-mode": "managed",
        "Idempotency-Key": "dsx:dispatch-request",
    }
    assert dispatch.options == [{"max_retries": 0}]


@pytest.mark.parametrize("is_async", [False, True])
@pytest.mark.asyncio
async def test_409_retries_once_after_wait_with_same_key_and_single_claim(
    dispatch, is_async
):
    first = gateway_refusal(
        409, "idempotency_in_progress", headers={"Retry-After": "0.5"}
    )
    dispatch.outcomes.append(first)
    if is_async:
        result = await mr._managed_chat_completion_async_held(
            dispatch.binding, dispatch.request
        )
        dispatch.async_sleep.assert_awaited_once_with(0.5)
        dispatch.sleep.assert_not_called()
    else:
        result = mr._managed_chat_completion_held(dispatch.binding, dispatch.request)
        dispatch.sleep.assert_called_once_with(0.5)
    assert result is dispatch.completed
    assert len(dispatch.calls) == 2
    assert dispatch.calls[0] == dispatch.calls[1]
    assert (
        dispatch.calls[0]["extra_headers"]["Idempotency-Key"] == "dsx:dispatch-request"
    )
    assert all(option["max_retries"] == 0 for option in dispatch.options)
    dispatch.claim.assert_called_once()
    dispatch.success.assert_called_once_with(dispatch.call, dispatch.raw)
    dispatch.failure.assert_called_once_with(dispatch.call, first)
    assert dispatch.access.call_count >= 3  # preparation, authorization, retry


@pytest.mark.parametrize("is_async", [False, True])
@pytest.mark.asyncio
async def test_second_409_is_not_retried_or_mistaken_for_a_refund(dispatch, is_async):
    error = gateway_refusal(
        409, "idempotency_in_progress", headers={"Retry-After": "1"}
    )
    dispatch.outcomes.extend([error, error])
    with pytest.raises(mr.ModelRouteError):
        if is_async:
            await mr._managed_chat_completion_async_held(
                dispatch.binding, dispatch.request
            )
        else:
            mr._managed_chat_completion_held(dispatch.binding, dispatch.request)
    assert len(dispatch.calls) == 2
    assert dispatch.failure.call_args_list == [
        mock_call(dispatch.call, error),
        mock_call(dispatch.call, error),
    ]
    dispatch.success.assert_not_called()
    dispatch.claim.assert_called_once()


@pytest.mark.parametrize("is_async", [False, True])
@pytest.mark.parametrize(
    "status,code,wait",
    [
        (409, "idempotency_in_progress", None),
        (409, "idempotency_in_progress", "0"),
        (409, "idempotency_in_progress", "-1"),
        (409, "idempotency_in_progress", "1.01"),
        (409, "idempotency_in_progress", "nan"),
        (409, "idempotency_in_progress", "tomorrow"),
        (409, "other", "1"),
        (422, "idempotency_key_reused", "1"),
        (503, "managed_billing_unavailable", "1"),
    ],
)
@pytest.mark.asyncio
async def test_only_exact_409_with_bounded_valid_wait_retries(
    dispatch, is_async, status, code, wait
):
    error = gateway_refusal(
        status, code, headers={} if wait is None else {"Retry-After": wait}
    )
    dispatch.outcomes.append(error)
    with pytest.raises(mr.ModelRouteError):
        if is_async:
            await mr._managed_chat_completion_async_held(
                dispatch.binding, dispatch.request
            )
        else:
            mr._managed_chat_completion_held(dispatch.binding, dispatch.request)
    assert len(dispatch.calls) == 1
    dispatch.sleep.assert_not_called()
    dispatch.async_sleep.assert_not_called()
    dispatch.failure.assert_called_once_with(dispatch.call, error)


@pytest.mark.parametrize("is_async", [False, True])
@pytest.mark.asyncio
async def test_unknown_transport_outcome_is_never_replayed(dispatch, is_async):
    error = TimeoutError("fixture transport outcome unknown")
    dispatch.outcomes.append(error)
    with pytest.raises(mr.ModelRouteError):
        if is_async:
            await mr._managed_chat_completion_async_held(
                dispatch.binding, dispatch.request
            )
        else:
            mr._managed_chat_completion_held(dispatch.binding, dispatch.request)
    assert len(dispatch.calls) == 1
    dispatch.failure.assert_called_once_with(dispatch.call, error)
    dispatch.sleep.assert_not_called()
    dispatch.async_sleep.assert_not_called()


@pytest.mark.parametrize("is_async", [False, True])
@pytest.mark.asyncio
async def test_claimed_dispatch_cannot_start_again(dispatch, is_async):
    dispatch.call.dispatched = True
    with pytest.raises(ledger.CreditHoldMissingError):
        if is_async:
            await mr._managed_chat_completion_async_held(
                dispatch.binding, dispatch.request
            )
        else:
            mr._managed_chat_completion_held(dispatch.binding, dispatch.request)
    assert dispatch.calls == []
    dispatch.claim.assert_not_called()


def test_deadline_preserves_retry_disable_and_does_not_wait_past_budget(
    dispatch, monkeypatch
):
    monkeypatch.setattr(mr.time, "monotonic", Mock(return_value=100.0))
    error = gateway_refusal(
        409, "idempotency_in_progress", headers={"Retry-After": "1"}
    )
    dispatch.outcomes.append(error)
    with pytest.raises(mr.ModelRouteError):
        mr._managed_chat_completion_held(
            dispatch.binding, dispatch.request, deadline_monotonic=100.5
        )
    assert dispatch.options == [{"max_retries": 0, "timeout": 0.5}]
    assert len(dispatch.calls) == 1
    dispatch.sleep.assert_not_called()


def test_deadline_is_recomputed_before_same_key_retry(dispatch, monkeypatch):
    clock = Mock(return_value=100.0)
    monkeypatch.setattr(mr.time, "monotonic", clock)
    dispatch.outcomes.append(
        gateway_refusal(409, "idempotency_in_progress", headers={"Retry-After": "1"})
    )
    dispatch.sleep.side_effect = lambda _: setattr(clock, "return_value", 101.0)
    result = mr._managed_chat_completion_held(
        dispatch.binding, dispatch.request, deadline_monotonic=102.0
    )
    assert result is dispatch.completed
    assert dispatch.options == [
        {"max_retries": 0, "timeout": 2.0},
        {"max_retries": 0, "timeout": 1.0},
    ]
    assert len(dispatch.calls) == 2


def test_retry_rechecks_access_before_second_send(dispatch):
    first = gateway_refusal(
        409, "idempotency_in_progress", headers={"Retry-After": "1"}
    )
    denial = mr.ManagedRouteDenied()
    dispatch.outcomes.append(first)
    dispatch.sleep.side_effect = lambda _: setattr(
        dispatch.access, "side_effect", denial
    )
    with pytest.raises(mr.ModelRouteError):
        mr._managed_chat_completion_held(dispatch.binding, dispatch.request)
    assert len(dispatch.calls) == 1
    # The routing layer hands the failure handler a detached copy of a refusal, so compare by call,
    # type and code rather than by exception identity.
    failures = dispatch.failure.call_args_list
    assert [c.args[0] for c in failures] == [dispatch.call, dispatch.call]
    assert failures[0].args[1] is first
    assert type(failures[1].args[1]) is type(denial)
    assert failures[1].args[1].code == denial.code
