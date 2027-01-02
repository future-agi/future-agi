"""The limit in dollars. A script stands in the place of the model, and the price of what
it was really asked is counted there, not in the ledger."""

import base64
import fcntl
import json
import os
import signal
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import httpx
import pytest

from ee.agent_bench import purse as purse_module
from ee.agent_bench.judge.deep import pdf_of
from ee.agent_bench.purse import (
    MOST_IMAGE,
    MOST_IMAGE_OF,
    BadLedger,
    CappedRecorder,
    Purse,
    ledger_beside,
    most_usd,
    paid_usd,
)
from ee.agent_bench.recorder import (
    DUMMY_KEY,
    HALTED_STATUS,
    MODEL,
    PRICES,
    ROUTE,
    Call,
)
from ee.agent_bench.scripted import Reply, ScriptedModel, tokens_of

ROOT = Path(__file__).resolve().parents[3]
BODY = {
    "model": MODEL,
    "max_tokens": 1_000,
    "messages": [{"role": "user", "content": "Say ok. " * 50}],
}
REPLY = "ok " * 700  # 700 tokens, less than the request allows
MOST = most_usd(BODY)


def price(request, text=REPLY):
    """What the script reports for a call: tokens of 3 characters, $4 and $20."""
    out = int(len(text + "[]") / 3)
    return (tokens_of(request) * 4 + out * 20) / 1e6


@pytest.fixture
def ledger(tmp_path):
    return tmp_path / "run.spent.jsonl"


def capped(model, ledger, dollars, **options):
    return CappedRecorder(
        dollars=dollars,
        ledger=ledger,
        upstream=model.address,
        name_runs=True,
        **{"per_minute": 1_000_000, **options},
    )


def ask(tape, body=BODY):
    return httpx.post(
        tape.base_url + ROUTE,
        json=body,
        headers={"authorization": f"Bearer {DUMMY_KEY}"},
        timeout=30,
    ).status_code


def booked(ledger):
    return sum(json.loads(line)["usd"] for line in ledger.read_text().splitlines())


# ── The limit ──


@pytest.mark.parametrize("workers", [1, 2, 8])
def test_the_limit_is_never_passed_however_many_ask_at_once(ledger, workers):
    dollars = 0.3
    highest = []

    def slow(run_id, request):
        time.sleep(0.01)
        return Reply(REPLY)

    with (
        ScriptedModel(slow) as model,
        capped(model, ledger, dollars, max_in_flight=8) as relay,
    ):

        def one(number):
            tape = relay.open_run(f"r{number}")
            while ask(tape) == 200:
                highest.append(relay.spent)

        with ThreadPoolExecutor(workers) as pool:
            list(pool.map(one, range(workers)))
        assert relay.halted == "dollar_limit"
        spent = relay.spent
    really = sum(map(price, model.requests))
    assert spent == pytest.approx(really) == pytest.approx(booked(ledger))
    # It stops only when the next one could pass the limit with none under way.
    assert max(highest) <= dollars and dollars - MOST < really <= dollars


def test_a_request_that_was_booked_goes_out_and_the_next_one_waits_for_it(ledger):
    """Money for one at a time. The second one neither stops the first nor is lost."""
    arrived, go_on = threading.Event(), threading.Event()

    def slow(run_id, request):
        arrived.set()
        go_on.wait(10)
        return Reply(REPLY)

    with ScriptedModel(slow) as model:
        with capped(model, ledger, MOST * 1.9) as relay:
            tapes = [relay.open_run(name) for name in "ab"]
            with ThreadPoolExecutor(2) as pool:
                first = pool.submit(ask, tapes[0])
                assert arrived.wait(10)
                second = pool.submit(ask, tapes[1])
                time.sleep(0.2)
                assert (len(model.requests), relay.halted) == (1, None)
                go_on.set()
                assert (first.result(), second.result()) == (200, 200)
            tapes[1].settle()
            # The time that it waited for money is not the time of the arm.
            assert tapes[1].held_seconds >= 0.15 > tapes[1].calls[0].seconds


def test_a_restart_goes_on_with_what_is_left(ledger):
    asked = 0
    for dollars in (0.1, 0.1, 0.2):
        with ScriptedModel(lambda *_: Reply(REPLY)) as model:
            with capped(model, ledger, dollars) as relay:
                tape = relay.open_run("r")
                while ask(tape) == 200:
                    pass
        asked += len(model.requests)
        assert booked(ledger) == pytest.approx(asked * price(BODY))
        assert booked(ledger) <= dollars < booked(ledger) + MOST
    assert len(model.requests) > 1  # the second time none, the third time with more


def test_a_limit_below_one_request_sends_nothing(ledger):
    with ScriptedModel(lambda *_: Reply(REPLY)) as model:
        with capped(model, ledger, MOST * 0.99) as relay:
            assert ask(relay.open_run("r")) == HALTED_STATUS
            assert (relay.halted, relay.spent) == ("dollar_limit", 0)
    assert model.requests == []


@pytest.mark.parametrize("dollars", [0, -1, float("nan")])
def test_what_is_no_limit_is_refused(ledger, dollars):
    with pytest.raises(ValueError, match="is none"):
        Purse(dollars, ledger)


# ── Another process, and one that is killed ──

CHILD = """
import sys, httpx, json
from pathlib import Path
from ee.agent_bench.purse import CappedRecorder
from ee.agent_bench.recorder import ROUTE
address, ledger, dollars, body = sys.argv[1:]
with CappedRecorder(dollars=float(dollars), ledger=Path(ledger), upstream=address,
                    name_runs=True, per_minute=1_000_000) as relay:
    tape = relay.open_run("r")
    print("ready", flush=True)
    sys.stdin.readline()
    while httpx.post(tape.base_url + ROUTE, json=json.loads(body), timeout=60).status_code == 200:
        pass
    print(relay.halted)
"""


def child(model, ledger, dollars):
    started = subprocess.Popen(
        [
            sys.executable,
            "-c",
            CHILD,
            model.address,
            str(ledger),
            str(dollars),
            json.dumps(BODY),
        ],
        cwd=ROOT,
        env={**os.environ, "PYTHONPATH": str(ROOT)},
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
    )
    assert started.stdout.readline() == "ready\n"
    return started


def test_two_processes_on_one_ledger_keep_one_limit(ledger):
    dollars = 0.4

    def slow(run_id, request):
        time.sleep(0.005)
        return Reply(REPLY)

    with ScriptedModel(slow) as model:
        both = [child(model, ledger, dollars) for _ in range(2)]
        for one in both:
            one.stdin.write("go\n")
            one.stdin.flush()
        ends = [one.communicate(timeout=60)[0] for one in both]
    assert ends == ["dollar_limit\n"] * 2
    really = sum(map(price, model.requests))
    assert booked(ledger) == pytest.approx(really)
    assert dollars - 2 * MOST <= really <= dollars


def test_nobody_books_while_another_one_does(ledger):
    purse = Purse(1.0, ledger)
    with ledger.open("a+b") as other:
        fcntl.flock(other, fcntl.LOCK_EX)
        booking = threading.Thread(target=purse.book, args=(0.7,))
        booking.start()
        booking.join(0.3)
        assert booking.is_alive() and ledger.read_bytes() == b""
        # What the other one has booked in the meantime counts.
        other.write(b'{"usd": 0.5}\n')
    booking.join(10)
    assert not booking.is_alive() and purse.spent == 0.5


def test_a_hard_kill_in_the_middle_of_a_request_forgets_nothing(ledger):
    arrived, go_on = threading.Event(), threading.Event()

    def hang(run_id, request):
        if len(model.requests) == 3:
            arrived.set()
            go_on.wait(30)
        return Reply(REPLY)

    with ScriptedModel(hang) as model:
        killed = child(model, ledger, 1.0)
        killed.stdin.write("go\n")
        killed.stdin.flush()
        assert arrived.wait(30)
        killed.send_signal(signal.SIGKILL)
        assert killed.wait(10) == -signal.SIGKILL
        go_on.set()
        killed.stdin.close()
        killed.stdout.close()
        # Two calls are back. The third may have cost all that it could.
        assert booked(ledger) == pytest.approx(2 * price(BODY) + MOST)
        with capped(model, ledger, 0.2) as relay:
            assert relay.spent == pytest.approx(2 * price(BODY) + MOST)
            tape = relay.open_run("again")
            while ask(tape) == 200:
                pass
    really = sum(map(price, model.requests))
    assert really <= booked(ledger) <= 0.2


# ── A price that is not known ──


@pytest.mark.parametrize(
    "change",
    [
        {"max_tokens": None},
        {"max_tokens": 0},
        {
            "messages": [
                {
                    "role": "user",
                    "content": "data:application/pdf;base64,"
                    + base64.b64encode(b"%PDF-1.7 packed" * 40).decode(),
                }
            ]
        },
    ],
)
def test_a_request_without_a_known_price_is_not_sent(ledger, change):
    body = {**BODY, **change}
    assert most_usd(body) is None
    with ScriptedModel(lambda *_: Reply(REPLY)) as model:
        with capped(model, ledger, 100.0) as relay:
            tape = relay.open_run("r")
            assert ask(tape, body) == HALTED_STATUS
            assert (relay.halted, relay.spent) == ("price_unknown", 0)
            assert tape.touched_by_halt
    assert model.requests == []


def test_a_reply_that_does_not_say_what_it_used_stops_everything(ledger):
    with ScriptedModel(lambda *_: Reply(REPLY, usage=False)) as model:
        with capped(model, ledger, 100.0) as relay:
            tape = relay.open_run("r")
            assert ask(tape) == 200
            tape.settle()
            assert relay.halted == "price_unknown"
            assert relay.spent == pytest.approx(MOST)
            # So the runner does not book the run, and makes it again later.
            assert tape.touched_by_halt
            assert ask(relay.open_run("next")) == HALTED_STATUS
    assert len(model.requests) == 1


@pytest.mark.parametrize(
    ("fields", "usd"),
    [
        ({"usage": {"input_tokens": 1000, "output_tokens": 100}}, 0.006),
        ({"usage": {"input_tokens": 1000, "output_tokens": 0}, "text": ""}, 0.004),
        # A route that reports zeros reports nothing.
        ({"usage": {"input_tokens": 0, "output_tokens": 0}}, None),
        ({"usage": {"input_tokens": 1000, "output_tokens": 0}}, None),
        ({"usage": {}}, None),
        # Another model has another price.
        (
            {
                "usage": {"input_tokens": 1000, "output_tokens": 100},
                "error": "wrong_model",
            },
            None,
        ),
        ({"usage": {}, "error": "timed_out"}, None),
        ({"usage": {}, "status": 400, "error": "status_400"}, 0.0),
        ({"usage": {}, "status": 0, "error": "no_connection"}, 0.0),
    ],
)
def test_what_a_call_has_cost(fields, usd):
    call = Call(1, {}, MODEL, status=200)
    call.text = "ok"
    for name, value in fields.items():
        setattr(call, name, value)
    assert paid_usd(call) == (None if usd is None else pytest.approx(usd))


def test_a_lost_reply_counts_at_its_highest_price_and_does_not_stop(ledger):
    with ScriptedModel(lambda *_: Reply(REPLY, cut=True)) as model:
        with capped(model, ledger, 100.0) as relay:
            tape = relay.open_run("r")
            with pytest.raises(httpx.TransportError):
                ask(tape, {**BODY, "stream": True})
            tape.settle()
            assert relay.halted is None
            assert relay.spent == pytest.approx(most_usd({**BODY, "stream": True}))


def test_the_highest_price_counts_a_photo_as_a_photo_and_a_pdf_by_its_pages():
    def with_file(kind, body):
        url = f"data:{kind};base64,{base64.b64encode(body).decode()}"
        part = {"type": "image_url", "image_url": {"url": url}}
        if kind == "application/pdf":
            part = {"type": "file", "file": {"file_data": url}}
        return {**BODY, "messages": [{"role": "user", "content": [part]}]}

    photo = with_file("image/jpeg", b"\xff" * 300_000)
    # $5 for each million of input, $20 for the reply.
    assert most_usd(photo) == pytest.approx(0.02 + MOST_IMAGE * 5e-6, rel=0.03)
    link = {"type": "image_url", "image_url": {"url": "https://x.invalid/a.png"}}
    linked = {**BODY, "messages": [{"role": "user", "content": [link]}]}
    assert most_usd(linked) == pytest.approx(most_usd(photo), rel=0.03)

    text = "\n".join(f"Row {n} of a long list" for n in range(150))  # 3 pages
    paper = with_file("application/pdf", pdf_of(text))
    assert most_usd(paper) > 0.02 + 3 * MOST_IMAGE * 5e-6 + len(text) * 5e-6
    for body in (BODY, photo, paper):
        assert tokens_of(body) * 4e-6 + 0.02 < most_usd(body)


@pytest.mark.parametrize(
    ("model", "most"),
    [("gemini-3.7-flash", 0.0075), ("gpt-6.3-astra", 0.04), ("claude-opus-5-6", 0.02)],
)
def test_the_highest_price_is_that_of_the_model(model, most):
    picture = {"type": "image_url", "image_url": {"url": "https://x.invalid/a.png"}}
    body = {
        "max_completion_tokens": 1000,
        "messages": [{"role": "user", "content": [picture]}],
    }
    image = MOST_IMAGE_OF.get(model, MOST_IMAGE) * PRICES[model]["cache_write"] / 1e6
    assert most_usd(body, model) == pytest.approx(most + image, rel=0.05)


# ── The ledger ──


def test_a_line_that_was_cut_is_taken_away(ledger):
    purse = Purse(1.0, ledger)
    assert purse.book(0.25)
    whole = ledger.read_bytes()
    ledger.write_bytes(whole + b'{"usd": 0.')
    # Also seen by one that has read the file before.
    assert purse.spent == Purse(1.0, ledger).spent == 0.25
    assert purse.book(0.25)
    assert ledger.read_bytes() == whole * 2


@pytest.mark.parametrize(
    "line", ['{"seconds": 1}', '{"usd": NaN}', '{"usd": "1"}', "nonsense", "[]", "1"]
)
def test_a_ledger_with_a_line_that_has_no_price_is_refused(ledger, line):
    ledger.write_text(f'{{"usd": 0.1}}\n{line}\n')
    with pytest.raises(BadLedger, match="a line without a price"):
        Purse(1.0, ledger)


def test_a_ledger_that_disappears_stops_the_run(ledger):
    with ScriptedModel(lambda *_: Reply(REPLY)) as model:
        with capped(model, ledger, 100.0) as relay:
            tape = relay.open_run("r")
            assert ask(tape) == 200
            tape.settle()
            ledger.unlink()
            assert ask(tape) == HALTED_STATUS
            assert relay.halted == "bad_ledger"
    assert len(model.requests) == 1


def test_a_booking_is_on_the_disk_before_the_request_goes_out(ledger, monkeypatch):
    order = []
    real = os.fsync
    monkeypatch.setattr(
        purse_module.os, "fsync", lambda file: (order.append("disk"), real(file))[1]
    )

    def answer(run_id, request):
        order.append("model")
        return Reply(REPLY)

    with ScriptedModel(answer) as model, capped(model, ledger, 1.0) as relay:
        tape = relay.open_run("r")
        ask(tape)
        tape.settle()
    assert order == ["disk", "model", "disk"]


def test_the_ledger_lies_beside_the_results():
    results = Path("/x/judge.jsonl")
    assert ledger_beside(results) == Path("/x/judge.spent.jsonl")
    assert ledger_beside(results, ".probe") == Path("/x/judge.probe.spent.jsonl")
