"""A caller's wall-clock deadline bounds every gateway attempt and backoff."""

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import httpx
import pytest
from openai import APIStatusError, APITimeoutError, OpenAI

from agentic_eval.core.llm.llm import LLM, GatewayDeadlineExceeded

PAYLOAD = {
    "model": "protect_alias",
    "messages": [{"role": "user", "content": "hello"}],
    "temperature": 0.0,
    "max_tokens": 16,
    "stream": False,
}


class _Clock:
    """A monotonic clock that only moves when told to."""

    def __init__(self, now=100.0):
        self.now = now
        self.sleeps = []

    def monotonic(self):
        return self.now

    def sleep(self, seconds):
        self.sleeps.append(seconds)
        self.now += seconds


def _make_llm(gateway_client):
    llm = LLM.__new__(LLM)
    llm.provider = "protect"
    llm.model_name = "protect_alias"
    llm.temperature = 0.0
    llm.max_tokens = 16
    llm.api_key = None
    llm.org_id = None
    llm._gateway_client = gateway_client
    return llm


def _run(llm, clock, deadline_monotonic):
    with (
        patch.object(LLM, "_requires_managed_transport", return_value=False),
        patch(
            "agentic_eval.core.llm.llm.time",
            SimpleNamespace(monotonic=clock.monotonic, sleep=clock.sleep),
        ),
    ):
        return llm._try_gateway_completion(
            dict(PAYLOAD), deadline_monotonic=deadline_monotonic
        )


def _failing_create(clock, seconds_per_call):
    calls = []

    def create(**kwargs):
        calls.append(kwargs)
        clock.now += seconds_per_call
        raise RuntimeError("upstream unavailable")

    return create, calls


def test_deadline_reaches_the_gateway_client_without_sdk_retries():
    clock = _Clock()
    gateway = MagicMock()
    bounded = gateway.with_options.return_value
    bounded.chat.completions.create.return_value = "ok"
    llm = _make_llm(gateway)

    assert _run(llm, clock, deadline_monotonic=clock.now + 20) == "ok"

    gateway.with_options.assert_called_once_with(timeout=20.0, max_retries=0)
    gateway.chat.completions.create.assert_not_called()


def test_each_attempt_gets_only_the_time_that_is_left():
    clock = _Clock()
    gateway = MagicMock()
    bounded = gateway.with_options.return_value
    create, calls = _failing_create(clock, seconds_per_call=2)
    bounded.chat.completions.create.side_effect = create
    llm = _make_llm(gateway)

    assert _run(llm, clock, deadline_monotonic=clock.now + 20) is None

    assert len(calls) == LLM.GATEWAY_MAX_ATTEMPTS
    timeouts = [c.kwargs["timeout"] for c in gateway.with_options.call_args_list]
    # 20 s, then 20 - 2 - 0.5, then 20 - 2 - 0.5 - 2 - 1.0.
    assert timeouts == [20.0, 17.5, 14.5]
    assert [call["extra_headers"]["x-agentcc-request-timeout"] for call in calls] == [
        "20000",
        "17500",
        "14500",
    ]
    assert all(
        c.kwargs["max_retries"] == 0 for c in gateway.with_options.call_args_list
    )


_REQUEST = httpx.Request("POST", "https://gateway.invalid/v1/chat/completions")


@pytest.mark.parametrize(
    "error",
    [
        TimeoutError(),
        httpx.ReadTimeout("read timeout"),
        APITimeoutError(request=_REQUEST),
        APIStatusError(
            "gateway timeout", response=httpx.Response(504, request=_REQUEST), body=None
        ),
        APIStatusError(
            "bad gateway",
            response=httpx.Response(502, request=_REQUEST),
            body={"code": "upstream_gateway_timeout"},
        ),
    ],
)
def test_protect_timeout_before_deadline_is_not_retried(error):
    clock = _Clock()
    gateway = MagicMock()
    create = gateway.with_options.return_value.chat.completions.create
    create.side_effect = error
    with pytest.raises(GatewayDeadlineExceeded) as exc:
        _run(_make_llm(gateway), clock, deadline_monotonic=clock.now + 20)
    assert exc.value.__cause__ is error
    create.assert_called_once()
    assert not clock.sleeps


def test_stalled_request_uses_one_budget_on_the_wire():
    clock = _Clock()
    deadline = clock.now + 20
    requests = []

    def stalled(request):
        requests.append(request)
        # Advance virtual time to the real SDK's configured read timeout.
        clock.now += request.extensions["timeout"]["read"]
        raise httpx.ReadTimeout("no response", request=request)

    with (
        httpx.Client(transport=httpx.MockTransport(stalled)) as http_client,
        patch("time.sleep", clock.sleep),
    ):
        gateway = OpenAI(
            api_key="test",
            base_url="https://gateway.invalid/v1",
            http_client=http_client,
            timeout=300.0,
            max_retries=2,
        )
        with pytest.raises(GatewayDeadlineExceeded):
            _run(_make_llm(gateway), clock, deadline_monotonic=deadline)

    assert len(requests) == 1
    assert requests[0].headers["x-agentcc-request-timeout"] == "20000"
    assert clock.now == deadline
    assert clock.sleeps == []


def test_late_success_is_not_returned_as_a_verdict():
    clock = _Clock()
    gateway = MagicMock()

    def late_response(**kwargs):
        clock.now += 20
        return "late verdict"

    create = gateway.with_options.return_value.chat.completions.create
    create.side_effect = late_response
    with pytest.raises(GatewayDeadlineExceeded):
        _run(_make_llm(gateway), clock, deadline_monotonic=clock.now + 20)
    create.assert_called_once()
    assert not clock.sleeps


def test_attempt_that_outlives_the_deadline_is_not_retried():
    clock = _Clock()
    gateway = MagicMock()
    create, calls = _failing_create(clock, seconds_per_call=25)
    gateway.with_options.return_value.chat.completions.create.side_effect = create
    llm = _make_llm(gateway)

    with pytest.raises(GatewayDeadlineExceeded) as exc:
        _run(llm, clock, deadline_monotonic=clock.now + 20)

    assert isinstance(exc.value, TimeoutError)
    assert isinstance(exc.value.__cause__, RuntimeError)
    assert len(calls) == 1
    assert clock.sleeps == []


def test_backoff_never_sleeps_past_the_deadline():
    clock = _Clock()
    gateway = MagicMock()
    create, calls = _failing_create(clock, seconds_per_call=4.8)
    gateway.with_options.return_value.chat.completions.create.side_effect = create
    llm = _make_llm(gateway)

    with pytest.raises(GatewayDeadlineExceeded) as exc:
        _run(llm, clock, deadline_monotonic=clock.now + 5)

    # 0.2 s were left after the first attempt: the 0.5 s backoff is cut to
    # that, and no second request is sent once the wall has passed.
    assert len(calls) == 1
    assert clock.sleeps == [pytest.approx(0.2)]
    # The first attempt's error is kept as the cause.
    assert isinstance(exc.value.__cause__, RuntimeError)


def test_final_attempt_past_the_deadline_raises_instead_of_returning_none():
    clock = _Clock()
    gateway = MagicMock()
    create, calls = _failing_create(clock, seconds_per_call=3)
    gateway.with_options.return_value.chat.completions.create.side_effect = create
    llm = _make_llm(gateway)

    # 3 + 0.5 + 3 + 1.0 + 3 = 10.5 s: the third attempt ends past a 10 s wall.
    with pytest.raises(GatewayDeadlineExceeded):
        _run(llm, clock, deadline_monotonic=clock.now + 10)

    assert len(calls) == LLM.GATEWAY_MAX_ATTEMPTS


def test_expired_deadline_sends_no_request():
    clock = _Clock()
    gateway = MagicMock()
    llm = _make_llm(gateway)

    with (
        patch("agentic_eval.core.llm.llm.logger") as logger,
        pytest.raises(GatewayDeadlineExceeded),
    ):
        _run(llm, clock, deadline_monotonic=clock.now)

    gateway.with_options.assert_not_called()
    gateway.chat.completions.create.assert_not_called()
    # No request was made, so no failed attempt is logged.
    logger.warning.assert_not_called()


def _run_managed(clock, deadline_monotonic):
    llm = _make_llm(MagicMock())
    with (
        patch(
            "agentic_eval.core.llm.llm.time",
            SimpleNamespace(monotonic=clock.monotonic, sleep=clock.sleep),
        ),
        patch(
            "ee.licensing.managed_ai.chat_completion", return_value={"choices": []}
        ) as managed,
    ):
        try:
            llm._try_managed_ai_completion(
                dict(PAYLOAD), deadline_monotonic=deadline_monotonic
            )
        except GatewayDeadlineExceeded as exc:
            return managed, exc
    return managed, None


def test_managed_call_gets_the_remaining_budget_as_its_timeout():
    clock = _Clock()

    managed, error = _run_managed(clock, clock.now + 45)

    # The managed call's own 30 s default must not cap a longer budget.
    assert error is None
    managed.assert_called_once()
    assert managed.call_args.kwargs["timeout"] == pytest.approx(45.0)
    assert managed.call_args.kwargs["deadline_monotonic"] == clock.now + 45


@pytest.mark.parametrize("past", [0, 1])
def test_managed_call_with_no_time_left_sends_nothing(past):
    clock = _Clock()

    managed, error = _run_managed(clock, clock.now - past)

    assert isinstance(error, GatewayDeadlineExceeded)
    managed.assert_not_called()


def test_unbounded_calls_keep_the_default_client_and_retries():
    clock = _Clock()
    gateway = MagicMock()
    create, calls = _failing_create(clock, seconds_per_call=0)
    gateway.chat.completions.create.side_effect = create
    llm = _make_llm(gateway)

    assert _run(llm, clock, deadline_monotonic=None) is None

    gateway.with_options.assert_not_called()
    assert len(calls) == LLM.GATEWAY_MAX_ATTEMPTS
    assert clock.sleeps == list(LLM.GATEWAY_RETRY_BACKOFF[:2])
    assert all("timeout" not in c for c in calls)
