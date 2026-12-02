"""A caller's wall-clock deadline bounds every gateway attempt and backoff."""

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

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
    with patch("agentic_eval.core.llm.llm.LLM._init_client"):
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
        raise RuntimeError("upstream timed out")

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
    assert all(
        c.kwargs["max_retries"] == 0 for c in gateway.with_options.call_args_list
    )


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
