"""The shared LLM class prices each call's usage once, when the call happens.

The running usage is never priced again: a call keeps the rate in force when
it happened, and the model it ran on.
"""

import threading
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from agentic_eval.core.llm import llm as llm_module
from agentic_eval.core_evals.fi_utils.token_count_helper import calculate_total_cost
from agentic_eval.core_evals.run_prompt import model_pricing

MODEL = "gemini/gemini-3.7-flash"
OTHER_MODEL = "gpt-4o-mini"
DECEMBER = datetime(2026, 12, 31, 23, 59, tzinfo=UTC)
JANUARY = datetime(2027, 1, 1, 0, 1, tzinfo=UTC)
FIRST = {"prompt_tokens": 1_000_000, "completion_tokens": 200_000}
SECOND = {"prompt_tokens": 300_000, "completion_tokens": 400_000}


def _llm():
    llm = llm_module.LLM.__new__(llm_module.LLM)
    llm.model_name = MODEL
    llm.is_judge = False
    llm.cost = {"total_cost": 0, "prompt_cost": 0, "completion_cost": 0}
    llm.token_usage = {"total_tokens": 0, "prompt_tokens": 0, "completion_tokens": 0}
    return llm


def _response(tokens):
    usage = SimpleNamespace(
        total_tokens=tokens["prompt_tokens"] + tokens["completion_tokens"], **tokens
    )
    return SimpleNamespace(usage=usage, _hidden_params={})


def _price(model, tokens, at):
    return calculate_total_cost(model, dict(tokens), at=at)["total_cost"]


@pytest.fixture(autouse=True)
def prices_follow_the_schedule(settings):
    """Cloud holds the prices of 2026 for these charges until somebody decides
    otherwise. Which instant decides is only seen where nothing is held."""
    settings.PLATFORM_AI_PRICES_AT = None


@pytest.fixture
def clock(monkeypatch):
    now = {"at": DECEMBER}
    monkeypatch.setattr(model_pricing, "_utcnow", lambda: now["at"])
    return now


def _call(llm, tokens, *, stream=False, model_name=None):
    response = _response(tokens)
    if stream:
        llm._record_call(response, cost_response=None)
    else:
        llm._record_call(response, model_name=model_name)


@pytest.mark.parametrize("stream", [False, True], ids=["response", "stream"])
def test_calls_either_side_of_a_price_change_keep_their_own_rates(clock, stream):
    llm = _llm()
    _call(llm, FIRST, stream=stream)
    clock["at"] = JANUARY
    _call(llm, SECOND, stream=stream)

    assert llm.cost["total_cost"] == pytest.approx(
        _price(MODEL, FIRST, DECEMBER) + _price(MODEL, SECOND, JANUARY)
    )
    assert _price(MODEL, FIRST, DECEMBER) != _price(MODEL, FIRST, JANUARY)


def test_a_judge_sharing_the_counters_prices_only_its_own_call(clock):
    llm = _llm()
    _call(llm, FIRST)
    clock["at"] = JANUARY
    _call(llm.as_judge(), SECOND)

    assert llm.cost["total_cost"] == pytest.approx(
        _price(MODEL, FIRST, DECEMBER) + _price(MODEL, SECOND, JANUARY)
    )


def test_each_call_is_priced_at_the_model_it_ran_on(clock):
    llm = _llm()
    _call(llm, FIRST, model_name=OTHER_MODEL)
    _call(llm, SECOND)

    assert llm.cost["total_cost"] == pytest.approx(
        _price(OTHER_MODEL, FIRST, DECEMBER) + _price(MODEL, SECOND, DECEMBER)
    )
    assert _price(OTHER_MODEL, FIRST, DECEMBER) != _price(MODEL, FIRST, DECEMBER)
    assert llm.cost["prompt_cost"] + llm.cost["completion_cost"] == pytest.approx(
        llm.cost["total_cost"]
    )


def test_a_judge_made_before_the_first_call_prices_only_its_own_call(clock):
    llm = _llm()
    judge = llm.as_judge()
    _call(llm, FIRST)
    _call(judge, SECOND)

    assert llm.cost["total_cost"] == pytest.approx(
        _price(MODEL, FIRST, DECEMBER) + _price(MODEL, SECOND, DECEMBER)
    )


def test_a_managed_route_llm_and_its_judge_price_each_call_once(clock, monkeypatch):
    from model_hub.services import model_route

    monkeypatch.setattr(model_route, "is_managed_route_binding", lambda route: True)
    route = SimpleNamespace(mode="managed", organization_id="org", workspace_id="ws")
    llm = llm_module.LLM(provider="gemini", model_name=MODEL, model_route=route)
    assert llm._managed_route_active()

    judge = llm.as_judge()
    _call(llm, FIRST)
    clock["at"] = JANUARY
    _call(judge, SECOND)

    assert llm.cost["total_cost"] == pytest.approx(
        _price(MODEL, FIRST, DECEMBER) + _price(MODEL, SECOND, JANUARY)
    )


class _PauseOnce(dict):
    """A dict that, read or written at ``method`` by the armed thread, stops
    there until the other call finishes (or a second passes, if a lock holds
    the other call back)."""

    def __init__(self, data, method):
        super().__init__(data)
        self.method = method
        self.armed = None
        self.paused = threading.Event()
        self.other_done = threading.Event()

    def _maybe_pause(self, name):
        if name == self.method and threading.get_ident() == self.armed:
            self.armed = None
            self.paused.set()
            self.other_done.wait(timeout=1)

    def items(self):
        snapshot = list(super().items())
        self._maybe_pause("items")
        return snapshot

    def __setitem__(self, key, value):
        if key == "total_cost":
            self._maybe_pause("setitem")
        super().__setitem__(key, value)


def _race(llm, watched):
    """The first call is stopped inside its pricing at the watched dict; a
    judge sharing the counters makes the second call there."""
    llm._priced_usage = {}  # shared by the judge whatever as_judge does
    judge = llm.as_judge()
    first = _response(FIRST)

    def first_pricing():
        watched.armed = threading.get_ident()
        llm._record_call(first)

    def second_call():
        _call(judge, SECOND)
        watched.other_done.set()

    a = threading.Thread(target=first_pricing)
    a.start()
    assert watched.paused.wait(timeout=5)
    b = threading.Thread(target=second_call)
    b.start()
    a.join(timeout=10)
    b.join(timeout=10)
    assert not a.is_alive() and not b.is_alive()


def test_a_call_counted_while_another_is_being_priced_is_billed_once(clock):
    llm = _llm()
    llm.token_usage = _PauseOnce(llm.token_usage, "items")
    _race(llm, llm.token_usage)

    assert llm.cost["total_cost"] == pytest.approx(
        _price(MODEL, FIRST, DECEMBER) + _price(MODEL, SECOND, DECEMBER)
    )


def test_a_cost_added_while_another_is_being_added_is_kept(clock):
    llm = _llm()
    llm.cost = _PauseOnce(llm.cost, "setitem")
    _race(llm, llm.cost)

    assert llm.cost["total_cost"] == pytest.approx(
        _price(MODEL, FIRST, DECEMBER) + _price(MODEL, SECOND, DECEMBER)
    )


class _RunOnFirstRelease:
    """The accounting lock, running ``between`` once, right after its first
    release: where another thread can get the lock between two sections."""

    def __init__(self, between):
        self.lock = threading.Lock()
        self.between = between

    def __enter__(self):
        return self.lock.__enter__()

    def __exit__(self, *exc):
        self.lock.__exit__(*exc)
        between, self.between = self.between, None
        if between:
            between()
        return False


def _answer(tokens):
    response = _response(tokens)
    response.choices = [
        SimpleNamespace(message=SimpleNamespace(content="ok"), finish_reason="stop")
    ]
    return response


def test_a_call_recorded_between_another_calls_count_and_price_keeps_each_rate(clock):
    # The second call runs, on a judge sharing the counters and after the
    # price change, the first time the first call lets go of the lock. If
    # counting and pricing were two sections, it would price the first call's
    # tokens too, at January's rate.
    llm = _llm()
    llm._usage_lock = _RunOnFirstRelease(lambda: second_call())
    judge = llm.as_judge()  # shares the lock above

    def second_call():
        clock["at"] = JANUARY
        judge._managed_route_content(_answer(SECOND))

    llm._managed_route_content(_answer(FIRST))

    assert llm.cost["total_cost"] == pytest.approx(
        _price(MODEL, FIRST, DECEMBER) + _price(MODEL, SECOND, JANUARY)
    )


def test_no_call_site_counts_and_prices_in_two_steps():
    import ast
    from pathlib import Path

    # Counting and pricing outside _record_call would run outside its lock.
    root = Path(llm_module.__file__).parent
    steps = ("_count_usage", "_price_new_usage")
    calls = {step: [] for step in steps}
    for name in ("llm.py", "platform_model.py", "direct_metering.py"):
        source = (root / name).read_text()
        assert "_update_token_usage(" not in source, name
        assert "_update_cost(" not in source, name
        tree = ast.parse(source)
        for function in ast.walk(tree):
            if not isinstance(function, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            for node in ast.walk(function):
                if (
                    isinstance(node, ast.Call)
                    and isinstance(node.func, ast.Attribute)
                    and node.func.attr in steps
                ):
                    calls[node.func.attr].append((name, function.name))
    for step in steps:
        # ast.walk reaches a nested call from each enclosing function too, so
        # a call inside a function nested in _record_call shows up twice.
        assert calls[step] == [("llm.py", "_record_call")], step


# Once a call's price is unknown, the object's cost stays unknown whatever
# comes after it, so billing flags it instead of charging part of it.

UNKNOWN_MODEL = "unknown-vendor/custom-unlisted-model-999"
NONE = {"prompt_tokens": 0, "completion_tokens": 0}


def _priced_by_its_response(llm, tokens, cost):
    response = _response(tokens)
    response._hidden_params = {"response_cost": cost}
    llm._record_call(response, model_name=UNKNOWN_MODEL)


def _assert_unknown(cost):
    assert cost["total_cost"] is None
    assert cost["prompt_cost"] is None
    assert cost["completion_cost"] is None
    assert cost["pricing_source"] == "unknown"


def test_a_priced_call_after_an_unknown_one_keeps_the_cost_unknown(clock):
    llm = _llm()
    _call(llm, FIRST, model_name=UNKNOWN_MODEL)
    _call(llm, SECOND)

    _assert_unknown(llm.cost)
    assert llm.token_usage["prompt_tokens"] == (
        FIRST["prompt_tokens"] + SECOND["prompt_tokens"]
    )


def test_a_response_priced_call_after_an_unknown_one_keeps_the_cost_unknown(clock):
    llm = _llm()
    _call(llm, FIRST, model_name=UNKNOWN_MODEL)
    _priced_by_its_response(llm, SECOND, 0.0125)

    _assert_unknown(llm.cost)


def test_a_priced_call_with_no_usage_after_an_unknown_one_keeps_it_unknown(clock):
    llm = _llm()
    _call(llm, FIRST, model_name=UNKNOWN_MODEL)
    _call(llm, NONE)

    _assert_unknown(llm.cost)


@pytest.mark.parametrize("unknown_on", ["parent", "judge"])
def test_an_unknown_call_on_a_judge_or_its_parent_marks_both(clock, unknown_on):
    llm = _llm()
    judge = llm.as_judge()
    first, second = (llm, judge) if unknown_on == "parent" else (judge, llm)
    _call(first, FIRST, model_name=UNKNOWN_MODEL)
    _call(second, SECOND)

    _assert_unknown(llm.cost)
    _assert_unknown(judge.cost)


# Pins, green before the rule: they hold as they did.


def test_an_unknown_call_after_a_priced_one_makes_the_cost_unknown(clock):
    llm = _llm()
    _call(llm, FIRST)
    _call(llm, SECOND, model_name=UNKNOWN_MODEL)

    _assert_unknown(llm.cost)


def test_a_lone_unknown_call_with_no_usage_is_unknown(clock):
    llm = _llm()
    _call(llm, NONE, model_name=UNKNOWN_MODEL)

    _assert_unknown(llm.cost)


def test_the_platform_model_fallback_records_the_call_it_made(clock, monkeypatch):
    # The gateway gives no answer, so the platform model calls the provider
    # itself; that call's usage is counted and priced on the LLM it built.
    # LLM has no _call_llm_through_gateway (dev's mypy baseline records it), so
    # today the call raises before this; the test supplies one to reach it.
    from agentic_eval.core.llm import platform_model
    from model_hub.utils import model_endpoints

    recorded = []
    record = llm_module.LLM._record_call

    def spy(self, response, *args, **kwargs):
        recorded.append((self, response))
        return record(self, response, *args, **kwargs)

    response = _response(FIRST)
    response.choices = [SimpleNamespace(message=SimpleNamespace(content="ok"))]
    monkeypatch.setattr(llm_module.LLM, "_record_call", spy)
    monkeypatch.setattr(
        llm_module.LLM,
        "_call_llm_through_gateway",
        lambda self, *a, **k: None,
        raising=False,
    )
    monkeypatch.setattr(
        llm_module.LLM, "_requires_managed_transport", lambda self, model: False
    )

    def bare_llm(*, model_name, **kwargs):
        # No provider credentials: the call itself is faked below.
        llm = _llm()
        llm.model_name, llm.max_tokens = model_name, 1000
        return llm

    monkeypatch.setattr(platform_model, "LLM", bare_llm)
    monkeypatch.setattr(
        model_endpoints, "guarded_completion", lambda **kwargs: response, raising=False
    )
    feature = next(iter(platform_model.PLATFORM_MODELS))

    content = platform_model.call_platform_model(
        feature, [{"role": "user", "content": "hi"}]
    )

    assert content == "ok"
    assert [seen for _, seen in recorded] == [response]
    assert recorded[0][0].token_usage["prompt_tokens"] == FIRST["prompt_tokens"]


@pytest.mark.asyncio
async def test_a_streamed_call_is_not_priced_from_its_last_chunk(clock, monkeypatch):
    # The last chunk carries the usage; a cost on it is not the call's cost.
    # An unpriced model shows which source the price came from.
    usage = SimpleNamespace(
        total_tokens=FIRST["prompt_tokens"] + FIRST["completion_tokens"], **FIRST
    )
    chunks = [
        SimpleNamespace(
            choices=[SimpleNamespace(delta=SimpleNamespace(content="ok"))],
            usage=None,
            _hidden_params={},
        ),
        SimpleNamespace(choices=[], usage=usage, _hidden_params={"response_cost": 0.5}),
    ]

    async def stream():
        for chunk in chunks:
            yield chunk

    async def acompletion(**kwargs):
        return stream()

    monkeypatch.setattr(llm_module.litellm, "acompletion", acompletion)
    llm = llm_module.LLM(
        provider="openrouter", model_name=UNKNOWN_MODEL, api_key="sk-test-only"
    )

    content = await llm._get_completion_content_async(
        messages=[{"role": "user", "content": "hi"}],
        streaming=True,
        ws_manager=AsyncMock(),
    )

    assert content == "ok"
    assert llm.token_usage["prompt_tokens"] == FIRST["prompt_tokens"]
    _assert_unknown(llm.cost)


def test_a_sync_streamed_call_is_not_priced_from_its_last_chunk(clock, monkeypatch):
    # As the async stream: the last chunk carries the usage, and a cost on it
    # is not the call's cost.
    usage = SimpleNamespace(
        total_tokens=FIRST["prompt_tokens"] + FIRST["completion_tokens"], **FIRST
    )
    chunks = [
        SimpleNamespace(
            choices=[SimpleNamespace(delta=SimpleNamespace(content="ok"))],
            usage=None,
            _hidden_params={},
        ),
        SimpleNamespace(choices=[], usage=usage, _hidden_params={"response_cost": 0.5}),
    ]
    monkeypatch.setattr(llm_module.litellm, "completion", lambda **kwargs: iter(chunks))
    monkeypatch.setattr(llm_module, "call_websocket", lambda *args, **kwargs: None)
    llm = llm_module.LLM(
        provider="openrouter", model_name=UNKNOWN_MODEL, api_key="sk-test-only"
    )

    content = llm._get_completion_content(
        messages=[{"role": "user", "content": "hi"}], streaming=True
    )

    assert content == "ok"
    assert llm.token_usage["prompt_tokens"] == FIRST["prompt_tokens"]
    _assert_unknown(llm.cost)
