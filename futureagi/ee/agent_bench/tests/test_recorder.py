"""The relay between an arm and the model."""

import asyncio
import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

from ee.agent_bench.recorder import (
    DUMMY_KEY,
    HALTED_STATUS,
    MODEL,
    ROUTE,
    BenchmarkHalted,
    Recorder,
    cost_usd,
    full_price_usd,
    read_usage,
)
from ee.agent_bench.scripted import Reply, ScriptedModel

KEY = "sk-test-7f3a-never-in-a-file"


@pytest.fixture(autouse=True)
def key(monkeypatch):
    monkeypatch.setenv("BENCH_TEST_KEY", KEY)


def recorder(model, **options):
    return Recorder(
        upstream=model.address,
        key_env="BENCH_TEST_KEY",
        **{"per_minute": 10_000, **options},
    )


def ask(tape, *, model=MODEL, stream=True, text="Say ok.", **fields):
    body = {
        "model": model,
        "stream": stream,
        "messages": [{"role": "user", "content": text}],
        **fields,
    }
    return httpx.post(
        tape.base_url + ROUTE,
        json=body,
        headers={"authorization": f"Bearer {DUMMY_KEY}"},
        timeout=20,
    )


def always(**reply):
    return lambda run_id, request: Reply(**reply)


def test_reply_usage_and_time_are_kept_and_the_reply_passes_unchanged():
    with ScriptedModel(always(text="ok")) as model, recorder(model) as relay:
        tape = relay.open_run("case.A0.r0.a1")
        reply = ask(tape)
        tape.settle()
    assert reply.status_code == 200
    assert reply.text.count("data: ") == 4 and reply.text.endswith("data: [DONE]\n\n")
    (call,) = tape.calls
    assert (call.text, call.model, call.finish_reason) == ("ok", MODEL, "stop")
    assert call.error is None and call.seconds > 0
    # The usage came twice. It is counted once.
    once = json.loads(reply.text.split("data: ")[2])["usage"]
    assert tape.usage()["input_tokens"] == once["prompt_tokens"]
    assert tape.usage()["usage_missing"] == 0


def test_the_key_is_sent_upstream_and_is_nowhere_else(tmp_path, capfd):
    log = tmp_path / "log.jsonl"
    with (
        ScriptedModel(always(text=f"your key is {KEY}")) as model,
        recorder(model, log_path=log) as relay,
    ):
        tape = relay.open_run("run")
        ask(tape, text=f"what is {KEY}?")
        tape.settle()
    assert model.headers[0]["authorization"] == f"Bearer {KEY}"
    assert KEY not in log.read_text()
    assert "authorization" not in log.read_text().lower()
    assert KEY not in "".join(capfd.readouterr())
    assert KEY not in repr(vars(relay))


@pytest.mark.parametrize(
    "named", ["claude-haiku-5-5", "claude-opus-5-6-fast", "claude-opus-5", None]
)
@pytest.mark.parametrize("stream", [True, False])
def test_another_model_stops_everything_and_the_arm_never_reads_it(named, stream):
    reply = always(text="secret verdict", model=named)
    with ScriptedModel(reply) as model, recorder(model) as relay:
        tape = relay.open_run("run")
        answer = ask(tape, stream=stream)
        assert answer.status_code == HALTED_STATUS
        assert "secret verdict" not in answer.text
        with pytest.raises(BenchmarkHalted, match="wrong_model"):
            relay.raise_if_halted()
        other = relay.open_run("another run")
        assert ask(other).status_code == HALTED_STATUS
        assert len(model.requests) == 1
        assert other.touched_by_halt and tape.touched_by_halt


@pytest.mark.parametrize(
    ("model", "named", "same"),
    [
        ("claude-opus-5-6", "claude-opus-5-6-20261101", True),
        ("gpt-6.3-astra", "gpt-6.3-astra-2026-12-01", True),
        ("gpt-6.3-astra", "gpt-6.3-astra-mini", False),
        ("gpt-6.3-astra", "gpt-6a3-astra", False),
        ("gemini-3.7-flash", "google/gemini-3.7-flash", True),
        ("gemini-3.7-flash", "claude-opus-5-6", False),
        ("gemini-3.7-flash", "other/gemini-3.7-flash", False),
        ("gemini-3.5-flash-lite", "google/gemini-3.5-flash-lite", True),
        ("gemini-3.5-flash-lite", "google/gemini-3.5-flash", False),
        ("gemini-3.1-flash-lite", "gemini-3.1-flash-lite", True),
        ("gemini-3.1-flash-lite", "gemini-3.1-flash-lite-20270101-x", False),
    ],
)
@pytest.mark.parametrize("stream", [True, False])
def test_each_model_is_asked_by_its_route_name_and_known_by_its_own(
    model, named, same, stream
):
    reply = always(text="ok", model=named)
    with (
        ScriptedModel(reply) as script,
        recorder(script, route_model=f"vertex_ai/{model}") as relay,
    ):
        tape = relay.open_run("run")
        assert tape.client_kwargs()["model"] == model
        assert ask(tape, model=model, stream=stream).status_code == (
            200 if same else HALTED_STATUS
        )
        tape.settle()
        assert relay.halted == (None if same else "wrong_model")
        assert script.requests[0]["model"] == f"vertex_ai/{model}"
        assert tape.calls[0].model == named and tape.usage()["helper_calls"] == 0


def test_a_model_without_a_price_does_not_start():
    with pytest.raises(ValueError, match="No price is known for gemini-9"):
        Recorder(upstream="http://unused", route_model="vertex_ai/gemini-9")


def test_the_model_comes_from_the_environment():
    code = "from ee.agent_bench import recorder as r; print(r.ROUTE_MODEL, r.MODEL)"
    for given, found in (
        ("", "claude-opus-5-6 claude-opus-5-6"),
        ("vertex_ai/gemini-3.7-flash", "vertex_ai/gemini-3.7-flash gemini-3.7-flash"),
    ):
        done = subprocess.run(
            [sys.executable, "-c", code],
            env={**os.environ, "AGENT_BENCH_MODEL": given},
            cwd=Path(__file__).parents[3],
            capture_output=True,
            text=True,
            check=True,
        )
        assert done.stdout.strip() == found


@pytest.mark.parametrize(
    ("model", "usd"),
    [
        ("claude-opus-5-6", 6.0),
        ("gpt-6.3-astra", 12.0),
        ("gemini-3.7-flash", 2.25),
        ("gemini-3.5-flash-lite", 0.55),
        ("gemini-3.1-flash-lite", 0.40),
    ],
)
def test_prices_by_model(model, usd):
    usage = {"input_tokens": 1_000_000, "output_tokens": 100_000}
    assert cost_usd(usage, model) == pytest.approx(usd)
    assert full_price_usd(usage, model) == pytest.approx(usd)


def test_the_helper_model_is_replaced_and_counted():
    with ScriptedModel(always(text="ok")) as model, recorder(model) as relay:
        tape = relay.open_run("run")
        ask(tape, model="gpt-4o-mini", stream=False)
        ask(tape)
        tape.settle()
    assert [request["model"] for request in model.requests] == [MODEL, MODEL]
    assert tape.calls[0].asked_model == "gpt-4o-mini"
    assert tape.usage()["helper_calls"] == 1


@pytest.mark.parametrize(
    ("status", "reason"),
    [
        (503, "upstream_503"),
        (401, "upstream_401"),
        (402, "upstream_402"),
        (404, "upstream_404"),
    ],
)
def test_house_rule_and_a_broken_setup_stop_everything(status, reason):
    with ScriptedModel(always(status=status)) as model, recorder(model) as relay:
        assert ask(relay.open_run("run")).status_code == status
        assert relay.halted == reason


def test_google_may_be_busy_once_but_not_twice_in_a_row():
    states = [503, 200, 503, 503]

    def answer(run_id, request):
        return Reply("ok", status=states.pop(0), model="google/gemini-3.7-flash")

    with (
        ScriptedModel(answer) as model,
        recorder(model, route_model="gemini-3.7-flash") as relay,
    ):
        tape = relay.open_run("run")
        ask(tape)
        tape.settle()
        assert tape.ended_in_transport_error and relay.halted is None
        assert ask(tape).status_code == 200
        ask(tape)
        assert relay.halted is None
        ask(tape)
        assert relay.halted == "upstream_503"


@pytest.mark.parametrize("reply", [{"status": 429}, {"status": 500}, {"cut": True}])
def test_lost_requests_are_transport_errors_and_no_reason_to_stop(reply):
    with ScriptedModel(always(text="ok", **reply)) as model, recorder(model) as relay:
        tape = relay.open_run("run")
        try:
            ask(tape)
        except httpx.RemoteProtocolError:
            assert reply == {"cut": True}
        tape.settle()
        assert tape.ended_in_transport_error
        assert relay.halted is None


def test_a_missing_key_is_told_at_the_start(monkeypatch):
    monkeypatch.delenv("BENCH_TEST_KEY")
    with pytest.raises(ValueError, match="BENCH_TEST_KEY is not set"):
        Recorder(upstream="http://unused", key_env="BENCH_TEST_KEY").__enter__()


def test_a_fault_of_the_relay_stops_everything_and_is_no_verdict(monkeypatch):
    # A line end is not allowed in a header, so the request cannot be made at all.
    monkeypatch.setenv("BENCH_TEST_KEY", "two\nlines")
    with ScriptedModel(always(text="ok")) as model, recorder(model) as relay:
        tape = relay.open_run("run")
        with pytest.raises(httpx.RemoteProtocolError):
            ask(tape)
        tape.settle()
        assert relay.halted == "recorder_crash" and tape.touched_by_halt


def test_no_connection_is_a_transport_error():
    with Recorder(upstream="http://127.0.0.1:9", key_env="BENCH_TEST_KEY") as relay:
        tape = relay.open_run("run")
        assert ask(tape).status_code == 502
        tape.settle()
        assert tape.calls[0].error == "no_connection"
        assert tape.ended_in_transport_error


def test_a_refused_request_is_the_arms_own_fault():
    with ScriptedModel(always(status=400)) as model, recorder(model) as relay:
        tape = relay.open_run("run")
        ask(tape)
        tape.settle()
        assert tape.calls[0].error == "status_400"
        assert not tape.ended_in_transport_error


def test_an_arm_that_leaves_after_the_end_has_its_whole_reply():
    """The product's client closes the connection as soon as it has read [DONE]."""

    async def leave_at_done(address):
        async with httpx.AsyncClient() as client:
            body = {"model": MODEL, "stream": True, "messages": []}
            async with client.stream("POST", address + ROUTE, json=body) as reply:
                async for line in reply.aiter_lines():
                    if line == "data: [DONE]":
                        return

    with ScriptedModel(always(text="ok")) as model, recorder(model) as relay:
        for number in range(25):
            tape = relay.open_run(f"run-{number}")
            asyncio.run(leave_at_done(tape.base_url))
            relay.forget(tape)
            assert tape.calls[0].error is None
            assert tape.usage()["usage_missing"] == 0


def test_never_more_than_two_requests_at_once_and_waiting_is_not_counted():
    now, most = [0], [0]
    lock = threading.Lock()

    def slow(run_id, request):
        with lock:
            now[0] += 1
            most[0] = max(most[0], now[0])
        time.sleep(0.15)
        with lock:
            now[0] -= 1
        return Reply("ok")

    with ScriptedModel(slow) as model, recorder(model) as relay:
        tape = relay.open_run("run")
        threads = [threading.Thread(target=ask, args=(tape,)) for _ in range(6)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        tape.settle()
    assert most[0] == 2
    assert tape.held_seconds >= 0.15 * (2 + 2) * 0.8  # four of six had to wait
    assert max(call.seconds for call in tape.calls) < tape.held_seconds


def test_the_pace_per_minute(monkeypatch):
    from ee.agent_bench import recorder as module

    clock = [1000.0]
    # Its own clock, not the one of the whole process: other threads look at that.
    fake = SimpleNamespace(
        monotonic=lambda: clock[0],
        sleep=lambda seconds: clock.__setitem__(0, clock[0] + seconds),
    )
    monkeypatch.setattr(module, "time", fake)
    relay = Recorder(upstream="http://unused", per_minute=3)
    starts = []
    for _ in range(7):
        with relay._slot():
            starts.append(clock[0] - 1000)
    assert starts == pytest.approx([0, 0, 0, 60, 60, 60, 120], abs=0.1)


def test_the_call_limit_stops_the_run():
    with (
        ScriptedModel(always(text="ok")) as model,
        recorder(model, max_calls=1) as relay,
    ):
        tape = relay.open_run("run")
        assert ask(tape).status_code == 200
        assert ask(tape).status_code == HALTED_STATUS
        assert relay.halted == "call_limit" and tape.touched_by_halt


def test_a_closed_run_sends_nothing_more():
    with ScriptedModel(always(text="ok")) as model, recorder(model) as relay:
        tape = relay.open_run("run")
        relay.forget(tape)
        assert ask(tape).status_code == HALTED_STATUS
        assert not model.requests


def test_the_log_holds_what_is_new_and_names_media(tmp_path):
    log = tmp_path / "log.jsonl"
    picture = "data:image/png;base64," + "QUJD" * 200
    first = [{"role": "user", "content": [{"image_url": {"url": picture}}]}]
    second = [*first, {"role": "assistant", "content": "ok"}]
    with (
        ScriptedModel(always(text="ok")) as model,
        recorder(model, log_path=log) as relay,
    ):
        tape = relay.open_run("run")
        ask(tape, messages=first)
        ask(tape, messages=second)
        relay.forget(tape)
    one, two = map(json.loads, log.read_text().splitlines())
    assert "QUJDQUJD" not in log.read_text() and "800 characters" in log.read_text()
    assert one["messages_as_before"] == 0
    assert (two["messages_as_before"], two["messages"]) == (1, second[1:])


def test_the_thinking_that_google_leaves_out_is_counted_once():
    google = {
        "prompt_tokens": 35,
        "completion_tokens": 18,
        "total_tokens": 109,
        "completion_tokens_details": {"reasoning_tokens": 56},
    }
    assert read_usage(google)["output_tokens"] == 74
    # The gateway and OpenAI have it in completion_tokens already.
    whole = {**google, "completion_tokens": 74}
    assert read_usage(whole)["output_tokens"] == 74


def test_input_tokens_are_all_input_cached_or_not():
    openai = {
        "prompt_tokens": 1000,
        "completion_tokens": 50,
        "prompt_tokens_details": {"cached_tokens": 800},
    }
    claude = {
        "input_tokens": 200,
        "output_tokens": 50,
        "cache_read_input_tokens": 800,
        "cache_creation_input_tokens": 0,
    }
    assert read_usage(openai) == read_usage(claude)
    assert read_usage(openai)["input_tokens"] == 1000
    # 200 plain at $4, 800 cached at $0.20, 50 out at $20 per million.
    assert cost_usd(read_usage(openai)) == pytest.approx(0.0008 + 0.00016 + 0.001)
