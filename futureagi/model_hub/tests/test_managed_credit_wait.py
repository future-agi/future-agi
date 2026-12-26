"""A managed call the gateway refuses because other running calls hold the
organization's credit: the transport waits and sends the same call again.

The real OpenAI SDK runs on a scripted HTTP transport, so status, headers, body,
idempotency key and timeout are what the gateway would see. Waits are recorded
on a fake clock, never slept.
"""

import asyncio
import contextlib
import json
import threading
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import patch

import httpx
import pytest
from asgiref.sync import async_to_sync
from openai import AsyncOpenAI, OpenAI
from temporalio import activity
from temporalio.exceptions import CancelledError as TemporalCancelled
from temporalio.testing import ActivityEnvironment

from model_hub.services import credit_ledger_port as cl
from model_hub.services import model_route as mr
from tfc.telemetry import otel_sync_to_async

pytestmark = pytest.mark.django_db(transaction=True)

MODEL = "anthropic/claude-sonnet-4-5"
MESSAGES = [{"role": "user", "content": "Judge this answer."}]
BALANCE = Decimal("10")
# A person waits at most 10 s in all; a background activity goes on for a minute.
SHORT_WAITS = [2, 4]
LONG_WAITS = [2, 4, 8, 10, 10, 10, 10]
REAL_WAIT_FOR_CANCELLED = activity.wait_for_cancelled_sync
REAL_IS_CANCELLED = activity.is_cancelled
both_modes = pytest.mark.parametrize("is_async", [False, True], ids=["sync", "async"])


def _refused(
    status=402,
    code="managed_credits_insufficient",
    *,
    retry_after="2",
    dispatched="false",
    metadata=None,
):
    """As the gateway answers the platform: a code, no reason and no amounts."""
    headers = {"x-agentcc-request-id": "gw-refused"}
    if retry_after is not None:
        headers["Retry-After"] = retry_after
    if dispatched is not None:
        headers["x-agentcc-dispatched"] = dispatched
    body = {
        "code": code,
        "type": "permission_error",
        "message": "Internal service request refused",
    }
    if metadata is not None:
        body["metadata"] = metadata
    return httpx.Response(status, headers=headers, json={"error": body})


def _answered(*, stream=False):
    usage = {"prompt_tokens": 12, "completion_tokens": 8, "total_tokens": 20}
    base = {"id": "c-1", "created": 1, "model": MODEL}
    headers = {"x-agentcc-request-id": "gw-answered", "x-agentcc-dispatched": "true"}
    if not stream:
        message = {"role": "assistant", "content": "good"}
        choice = {"index": 0, "finish_reason": "stop", "message": message}
        return httpx.Response(
            200,
            headers=headers,
            json={
                **base,
                "object": "chat.completion",
                "choices": [choice],
                "usage": usage,
            },
        )
    delta = {"index": 0, "delta": {"content": "good"}, "finish_reason": "stop"}
    chunk = {
        **base,
        "object": "chat.completion.chunk",
        "choices": [delta],
        "usage": usage,
    }
    return httpx.Response(
        200,
        headers={**headers, "Content-Type": "text/event-stream"},
        content=f"data: {json.dumps(chunk)}\n\ndata: [DONE]\n\n",
    )


class _MeteredByGateway(cl.MockCreditLedger):
    """The ledger kind whose charge is the gateway's receipt, never a settle."""

    ledger_kind = "gateway_metered"

    def mark_sent(self, hold_id):
        self.calls.append(("mark_sent", hold_id))
        return True

    def link_response(self, hold_id, *, gateway_request_id, billed_cost_hint=None):
        self.calls.append(("link", hold_id, gateway_request_id))


class _Port(mr.MockGatewayManagedRouting):
    def request_headers(self, gateway_route):
        return {"Idempotency-Key": f"dsx:{gateway_route.request_id}"}


class _Clock:
    """Stands in for ``time`` and ``asyncio`` inside the transport module."""

    def __init__(self):
        self.now = 1000.0
        self.waits = []
        self.on_wait = None
        self.cancelled = False

    def monotonic(self):
        return self.now

    def sleep(self, seconds):
        if not seconds:
            return
        self.waits.append(seconds)
        self.now += seconds
        if self.on_wait is not None:
            self.on_wait(len(self.waits))

    async def asleep(self, seconds):
        self.sleep(seconds)

    def wait_for_cancelled(self, timeout):
        self.sleep(timeout or 0)


@contextlib.contextmanager
def managed_world(monkeypatch, organization, workspace, ledger):
    """One organization's managed route on a scripted gateway and a fake clock."""
    clock = _Clock()
    monkeypatch.setattr(mr, "time", clock)
    monkeypatch.setattr(mr, "asyncio", SimpleNamespace(sleep=clock.asleep))
    monkeypatch.setattr(cl, "legacy_billing_installed", lambda: False)
    monkeypatch.setattr(activity, "wait_for_cancelled_sync", clock.wait_for_cancelled)
    monkeypatch.setattr(activity, "is_cancelled", lambda: clock.cancelled)
    w = SimpleNamespace(
        clock=clock,
        ledger=ledger,
        metered_by_gateway=getattr(ledger, "ledger_kind", None) == "gateway_metered",
        answers=[],
        sends=[],
        organization=organization,
        workspace=workspace,
    )

    def gateway(http_request):
        w.sends.append(
            SimpleNamespace(
                key=http_request.headers["idempotency-key"],
                body=http_request.content,
                tags=http_request.headers.get("x-agentcc-tags"),
                timeout=http_request.extensions["timeout"]["read"],
                at=clock.now,
            )
        )
        answer = w.answers.pop(0)
        if isinstance(answer, BaseException):
            raise answer
        return answer

    options = {"base_url": "http://gateway.test/v1", "api_key": "test"}
    transport = httpx.MockTransport(gateway)
    w.port = _Port(
        eligible={str(organization.id): {MODEL}},
        client=OpenAI(http_client=httpx.Client(transport=transport), **options),
        async_client=AsyncOpenAI(
            http_client=httpx.AsyncClient(transport=transport), **options
        ),
    )

    def bind():
        return mr.bind_managed_route(
            organization_id=str(organization.id),
            workspace_id=str(workspace.id),
            model_name=MODEL,
            provider="anthropic",
            operation=mr.OP_RUN_PROMPT,
            port=w.port,
        )

    w.bind, w.binding = bind, bind()
    w.in_background = lambda: setattr(w, "binding", ActivityEnvironment().run(bind))

    async def acall(payload):
        result = await mr.managed_chat_completion_async(w.binding, payload)
        return [chunk async for chunk in result] if payload["stream"] else result

    def call(is_async=False, *, stream=False, deadline=None):
        payload = {"messages": MESSAGES, "max_tokens": 50, "stream": stream}
        if is_async:
            return async_to_sync(acall)(payload)
        result = mr.managed_chat_completion(
            w.binding, payload, deadline_monotonic=deadline
        )
        return list(result) if stream else result

    w.call, w.acall = call, acall
    cl.reset_meter_safety()
    with cl.use_credit_ledger(ledger):
        yield w
    cl.reset_meter_safety()


@pytest.fixture(params=[cl.MockCreditLedger, _MeteredByGateway])
def world(request, monkeypatch, organization, workspace):
    ledger = request.param(default_balance=BALANCE)
    with managed_world(monkeypatch, organization, workspace, ledger) as w:
        yield w


def _ops(w):
    return [entry[0] for entry in w.ledger.calls]


def _only_hold(w):
    (hold,) = w.ledger.holds.values()
    return hold


def _assert_same_call(w):
    """Every send was one logical call: one hold, one key, one request body."""
    assert _ops(w).count("hold") == 1
    assert _ops(w).count("mark_sent") == (1 if w.metered_by_gateway else 0)
    assert {send.key for send in w.sends} == {_only_hold(w).idempotency_key}
    assert len({send.body for send in w.sends}) == 1
    # The request log counts the first send and none of the repeats.
    repeats = len(w.sends) - 1
    assert [send.tags for send in w.sends] == [None] + ["credit-repeat"] * repeats


def _assert_released(w):
    assert _only_hold(w).state == "released"
    assert _ops(w).count("release") == 1
    assert "settle" not in _ops(w) and "link" not in _ops(w)
    assert w.ledger.available_of(w.organization) == BALANCE


def _assert_paid_once(w):
    if w.metered_by_gateway:
        assert [c for c in w.ledger.calls if c[0] == "link"] == [
            ("link", _only_hold(w).hold_id, "gw-answered")
        ] * _ops(w).count("link")
        assert "link" in _ops(w)
    else:
        assert _ops(w).count("settle") == 1
        assert _only_hold(w).debits == 1
        assert _only_hold(w).settled_amount > 0
    assert "release" not in _ops(w)


def _assert_pending(w):
    """It may have run: neither released nor charged."""
    assert _only_hold(w).state == "held"
    assert _only_hold(w).pending_reconcile is True
    assert "release" not in _ops(w) and "settle" not in _ops(w)


def _assert_waits(w, expected):
    assert len(w.clock.waits) == len(expected)
    for wait, base in zip(w.clock.waits, expected, strict=True):
        assert base <= wait <= base * 1.25


@both_modes
@pytest.mark.parametrize("stream", [False, True], ids=["plain", "stream"])
@pytest.mark.parametrize("refusals", [1, 2])
def test_waits_for_the_held_credit_and_answers(world, is_async, stream, refusals):
    world.answers = [_refused() for _ in range(refusals)] + [_answered(stream=stream)]
    result = world.call(is_async, stream=stream)
    if stream:
        assert [chunk.choices[0].delta.content for chunk in result] == ["good"]
    else:
        assert result.choices[0].message.content == "good"
    assert len(world.sends) == refusals + 1
    _assert_waits(world, SHORT_WAITS[:refusals])
    assert world.port.before_send_calls == refusals + 1
    _assert_same_call(world)
    _assert_paid_once(world)


@both_modes
@pytest.mark.parametrize("background", [False, True], ids=["person", "background"])
def test_the_last_refusal_is_final_and_free(world, is_async, background):
    if background:
        world.in_background()
    waits = LONG_WAITS if background else SHORT_WAITS
    world.answers = [_refused() for _ in range(20)]
    with pytest.raises(mr.InsufficientCreditError) as refused:
        world.call(is_async)
    assert len(world.sends) == len(waits) + 1
    _assert_waits(world, waits)
    assert background or sum(world.clock.waits) <= 10
    _assert_same_call(world)
    _assert_released(world)
    error = refused.value
    assert (error.http_status, error.code) == (402, "managed_credits_insufficient")
    assert error.charged is False
    assert error.retryable is False
    assert error.retry_after is None
    assert "Other requests are holding your Future AGI credits" in error.message
    # Temporal starts no new attempt, which would place a second hold.
    assert cl.is_retryable_refusal(error) is False


@both_modes
@pytest.mark.parametrize(("retry_after", "waits"), [("3", [3, 6]), ("10", [10])])
def test_a_person_never_waits_more_than_ten_seconds(
    world, is_async, retry_after, waits
):
    """The spread is cut there; the gateway's own wait is not."""
    world.answers = [_refused(retry_after=retry_after) for _ in range(20)]
    with pytest.raises(mr.InsufficientCreditError):
        world.call(is_async)
    _assert_waits(world, waits)
    assert sum(world.clock.waits) <= 10


def test_a_row_of_an_async_activity_waits_like_background(world):
    """Experiments bind the route in a thread that their async activity starts."""

    async def row():
        return await otel_sync_to_async(world.bind, thread_sensitive=False)()

    world.binding = asyncio.run(ActivityEnvironment().run(row))
    world.answers = [_refused() for _ in range(20)]
    with pytest.raises(mr.InsufficientCreditError):
        world.call()
    _assert_waits(world, LONG_WAITS)


def test_an_outer_meter_does_not_repeat_the_repeats(world, monkeypatch):
    world.in_background()
    monkeypatch.setattr(cl.time, "sleep", lambda _seconds: pytest.fail("repeated"))
    world.answers = [_refused() for _ in range(40)]
    with pytest.raises(Exception, match="credits"):
        cl.run_metered(mr._transport_meter(world.binding), world.call)
    assert len(world.sends) == len(LONG_WAITS) + 1
    _assert_same_call(world)
    _assert_released(world)


@both_modes
def test_a_cancelled_activity_stops_waiting(world, is_async):
    """Its threads outlive it, so the wait itself has to notice."""
    world.in_background()

    def cancel(number):
        world.clock.cancelled = number == 2

    world.clock.on_wait = cancel
    world.answers = [_refused() for _ in range(20)]
    with pytest.raises(mr.InsufficientCreditError):
        world.call(is_async)
    assert len(world.sends) == 2
    _assert_released(world)


def test_the_threads_of_a_cancelled_activity_stop_waiting(
    monkeypatch, organization, workspace
):
    """With Temporal's own cancellation, which ends only the activity's own thread."""
    ledger = cl.MockCreditLedger(default_balance=BALANCE)
    both_wait, ended, failures = threading.Barrier(3), [], []

    def score(binding):
        try:
            mr.managed_chat_completion(binding, {"messages": MESSAGES})
        except mr.InsufficientCreditError as exc:
            failures.append(exc)

    with managed_world(monkeypatch, organization, workspace, ledger) as w:
        w.answers = [_refused(retry_after="10") for _ in range(20)]

        def wait(seconds):
            both_wait.wait(10)
            REAL_WAIT_FOR_CANCELLED(seconds)
            ended.append(seconds)

        monkeypatch.setattr(activity, "wait_for_cancelled_sync", wait)
        monkeypatch.setattr(activity, "is_cancelled", REAL_IS_CANCELLED)
        env, threads = ActivityEnvironment(), []

        def run():
            binding = w.bind()
            for _ in range(2):
                threads.append(threading.Thread(target=score, args=(binding,)))
                threads[-1].start()
            both_wait.wait(10)
            env.cancel()

        with pytest.raises(TemporalCancelled):
            env.run(run)
        for thread in threads:
            thread.join(5)
        assert not any(thread.is_alive() for thread in threads)
        assert len(failures) == len(w.sends) == len(ended) == 2
        assert [hold.state for hold in ledger.holds.values()] == ["released"] * 2


@both_modes
@pytest.mark.parametrize(
    ("answer", "outcome"),
    [
        ({"code": "managed_credits_exhausted"}, _assert_released),
        ({"code": "managed_spend_paused"}, _assert_released),
        ({"status": 429, "code": "rate_limit_exceeded"}, _assert_released),
        ({"status": 429}, _assert_released),
        ({"metadata": {}}, _assert_released),
        (
            {"metadata": {"limit_source": "agentcc_credits", "remedy_hint": "retry"}},
            _assert_released,
        ),
        ({"metadata": {"limit_source": "agentcc_in_flight"}}, _assert_released),
        ({"retry_after": None}, _assert_released),
        ({"retry_after": "soon"}, _assert_released),
        ({"retry_after": "11"}, _assert_released),
        ({"dispatched": None}, _assert_released),
        ({"dispatched": "true"}, _assert_pending),
        ({"dispatched": "FALSE"}, _assert_pending),
    ],
    ids=lambda value: getattr(value, "__name__", str(value)),
)
def test_any_other_refusal_is_sent_once(world, is_async, answer, outcome):
    world.answers = [_refused(**answer), _answered()]
    with pytest.raises(mr.ModelRouteError):
        world.call(is_async)
    assert len(world.sends) == 1
    assert world.clock.waits == []
    outcome(world)


@pytest.mark.parametrize(
    ("answer", "held_by_others"),
    [
        ({}, True),
        ({"retry_after": None}, False),
        ({"dispatched": None}, False),
        ({"metadata": {}}, False),
        ({"code": "managed_credits_exhausted"}, False),
    ],
    ids=str,
)
def test_the_reason_a_person_reads(world, answer, held_by_others):
    """Only credit that comes back by itself is not a reason to add credits."""
    world.answers = [_refused(**answer) for _ in range(20)]
    with pytest.raises(mr.InsufficientCreditError) as refused:
        world.call()
    held = "Other requests are holding your Future AGI credits right now"
    assert (held in refused.value.message) is held_by_others


@both_modes
@pytest.mark.parametrize(
    "first", [(409, "idempotency_in_progress"), (503, "idempotency_unavailable")]
)
def test_no_wait_for_credit_after_an_unresolved_key(world, is_async, first):
    """The execution behind the key may still run, so its hold stays."""
    world.answers = [_refused(*first, retry_after="1"), _refused(), _answered()]
    with pytest.raises(mr.ModelRouteError):
        world.call(is_async)
    assert len(world.sends) == 2
    assert world.clock.waits == [1]
    if world.metered_by_gateway:
        _assert_pending(world)


@both_modes
def test_a_lost_answer_after_a_wait_keeps_the_hold(world, is_async):
    world.answers = [_refused(), _refused(), httpx.ReadTimeout("lost"), _answered()]
    with pytest.raises(mr.ModelRouteError) as failed:
        world.call(is_async)
    assert len(world.sends) == 3
    assert failed.value.charged is None
    assert failed.value.retryable is False
    _assert_same_call(world)
    _assert_pending(world)


@both_modes
@pytest.mark.parametrize("wait", [1, 2])
def test_access_revoked_in_a_wait_stops_and_releases(world, is_async, wait):
    def revoke(number):
        if number == wait:
            world.port.before_send_error = mr.ManagedRouteDenied()

    world.clock.on_wait = revoke
    world.answers = [_refused(), _refused(), _answered()]
    with pytest.raises(mr.ModelRouteError) as denied:
        world.call(is_async)
    assert len(world.sends) == wait
    assert denied.value.charged is False
    _assert_same_call(world)
    _assert_released(world)


def test_the_mark_joins_tags_that_are_already_there(world):
    headers = world.port.request_headers
    world.port.request_headers = lambda route: {
        **headers(route),
        "X-AgentCC-Tags": "team:a",
    }
    world.answers = [_refused(), _refused(), _answered()]
    world.call()
    marked = "team:a,credit-repeat"
    assert [send.tags for send in world.sends] == ["team:a", marked, marked]


@pytest.mark.parametrize(
    ("background", "seconds", "sends"),
    [(False, 1.5, 1), (False, 9, 3), (False, 30, 3), (True, 23, 4)],
)
def test_waits_and_sends_stay_inside_the_deadline(world, background, seconds, sends):
    if background:
        world.in_background()
    deadline = world.clock.now + seconds
    world.answers = [_refused() for _ in range(20)]
    with pytest.raises(mr.InsufficientCreditError) as refused:
        world.call(deadline=deadline)
    assert len(world.sends) == sends
    _assert_waits(world, LONG_WAITS[: sends - 1])
    for send in world.sends:
        assert send.at + send.timeout == pytest.approx(deadline)
    assert refused.value.charged is False
    _assert_released(world)


def test_the_repeat_for_a_busy_key_stays_inside_the_deadline(world):
    deadline = world.clock.now + 30
    busy = _refused(409, "idempotency_in_progress", retry_after="1")
    world.answers = [busy, _answered()]
    world.call(deadline=deadline)
    assert len(world.sends) == 2
    for send in world.sends:
        assert send.at + send.timeout == pytest.approx(deadline)


@pytest.mark.parametrize("wait", [1, 2])
def test_a_deadline_that_passes_in_the_wait_releases(world, wait):
    """The sleep overslept, so there is no time left for the next send."""

    def oversleep(number):
        if number == wait:
            world.clock.now += 60

    world.clock.on_wait = oversleep
    world.answers = [_refused(), _refused(), _answered()]
    with pytest.raises(mr.ModelRouteError):
        world.call(deadline=world.clock.now + 30)
    assert len(world.sends) == wait
    _assert_released(world)


@pytest.mark.parametrize("wait", [1, 2])
def test_cancelled_in_a_wait_releases(world, wait):
    def cancel(number):
        if number == wait:
            raise asyncio.CancelledError

    world.clock.on_wait = cancel
    world.answers = [_refused(), _refused(), _answered()]
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(world.acall({"messages": MESSAGES, "stream": False}))
    assert len(world.sends) == wait
    _assert_released(world)


def test_cancelled_in_a_later_send_keeps_the_hold(world):
    world.answers = [_refused(), asyncio.CancelledError()]
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(world.acall({"messages": MESSAGES, "stream": False}))
    assert len(world.sends) == 2
    _assert_pending(world)


def test_an_optimization_waits_for_its_own_other_call(world, monkeypatch):
    """A Prompt Template run sends two calls at once. On a small balance the
    second waits the 20 s the first one takes instead of ending the run."""
    from dataclasses import replace

    from agentic_eval.core.llm import platform_model
    from model_hub.tasks import prompt_template_optimizer as optimizer

    helper = platform_model.PlatformFeature.CRITERIA_HELPER
    config, temperature = platform_model.PLATFORM_MODELS[helper]
    monkeypatch.setattr(
        platform_model,
        "PLATFORM_MODELS",
        {
            **platform_model.PLATFORM_MODELS,
            helper: (replace(config, model_name=MODEL), temperature),
        },
    )
    first_ends = world.clock.now + 20
    time_is_up, first_done = threading.Event(), threading.Event()
    lock = threading.Lock()
    keys = []

    def one_call_at_a_time(http_request):
        key = http_request.headers["idempotency-key"]
        with lock:
            keys.append(key)
            first = key == keys[0]
        if first:
            assert time_is_up.wait(10)
            return _answered()
        return _answered() if first_done.is_set() else _refused()

    client = httpx.Client(transport=httpx.MockTransport(one_call_at_a_time))
    world.port._client = OpenAI(
        base_url="http://gateway.test/v1", api_key="test", http_client=client
    )

    def pass_time(_number):
        if world.clock.now >= first_ends:
            time_is_up.set()
            assert first_done.wait(10)

    world.clock.on_wait = pass_time
    contents, failures = [], []

    with mr.managed_routing_port(world.port):
        run = ActivityEnvironment().run(
            optimizer._run_client, world.organization, world.workspace
        )

        def score():
            try:
                contents.append(run._get_completion_content(messages=MESSAGES))
            except Exception as exc:
                failures.append(exc)
            finally:
                first_done.set()

        with patch("agentic_eval.core.llm.llm.log_to_clickhouse"):
            threads = [threading.Thread(target=score) for _ in range(2)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(20)

    assert failures == []
    assert contents == ["good", "good"]
    assert run.refusal is None
    assert run.settled == 2
    assert len(keys) == 6
    _assert_waits(world, LONG_WAITS[:4])
    assert len(set(keys)) == 2
    assert _ops(world).count("hold") == 2
    assert "release" not in _ops(world)
