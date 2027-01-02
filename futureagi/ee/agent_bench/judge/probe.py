"""Does the paid route take what the arms send? A few requests before the whole run.

    python -m ee.agent_bench.judge.run --probe

One case with a PDF, one with an image and one of plain text go through the real
evaluator as arm A1, so the requests are those of the run, temperature included. Then the
same request goes out once more in another form:

- without its file: a file that arrives costs tokens, one that is dropped on the way
  does not, whatever the status says;
- the plain one unchanged: does the route report tokens from its cache;
- after a refusal without the temperature, and without the file: which one it was.

It costs a few cents. ``DOLLARS`` is a hard limit over all probes with one ledger
(``purse.py``).
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

import httpx

from ee.agent_bench.purse import CappedRecorder
from ee.agent_bench.recorder import DUMMY_KEY, ROUTE, Call, Recorder
from ee.evals.localizer.agentcc_transport import gateway_tls_verify

DOLLARS = 0.50
ARM = "A1"
# Enough tokens to be kept by a cache: the least is 512 for this model.
PLAIN_CHARACTERS = (6_000, 12_000)
MOST_REPLY = 4_000  # an arm allows 16,384
SHORT_REPLY = 1_000  # the second requests are made for their input
MEDIA_PARTS = ("file", "image_url", "image", "document")

Case = dict[str, Any]


def _shorter(body: dict[str, Any], most: int) -> dict[str, int]:
    """The limit of the reply, under the name that the request has for it."""
    names = ("max_tokens", "max_completion_tokens")
    return {k: min(body[k], most) for k in names if isinstance(body.get(k), int)}


class ProbeRecorder(CappedRecorder):
    """Every reply is kept short, or the highest price of the first requests alone would
    use up the limit. Nothing else in them differs from those of a run."""

    def begin(self, run_id: str, body: dict[str, Any]) -> Call | None:
        body = {**body, **_shorter(body, MOST_REPLY)}
        return super().begin(run_id, body)


def choose(cases: Sequence[Case]) -> dict[str, Case]:
    """The smallest PDF, the smallest image, and a plain text of middle length."""
    from ee.agent_bench.judge.cache import cache_folder

    def size(case: Case) -> int:
        return sum(
            (cache_folder() / name).stat().st_size
            for name in case["inputs"]["media"].values()
        )

    def with_media(pdf: bool) -> list[Case]:
        return [
            case
            for case in cases
            if (names := (case["inputs"].get("media") or {}).values())
            and all((Path(name).suffix.lower() == ".pdf") == pdf for name in names)
        ]

    least, most = PLAIN_CHARACTERS
    plain = [
        case
        for case in cases
        if not case["inputs"].get("media")
        and not case["inputs"].get("trace")
        and least <= sum(map(len, case["inputs"]["values"].values())) <= most
    ]
    found = {"PDF": with_media(True), "image": with_media(False), "plain": plain}
    if empty := [kind for kind, group in found.items() if not group]:
        raise ValueError(f"The set has no case for: {', '.join(empty)}.")
    return {
        kind: group[0] if kind == "plain" else min(group, key=size)
        for kind, group in found.items()
    }


def _without_media(request: dict[str, Any]) -> dict[str, Any]:
    messages = [
        {
            **message,
            "content": [
                part for part in message["content"] if part["type"] not in MEDIA_PARTS
            ],
        }
        if isinstance(message.get("content"), list)
        else message
        for message in request["messages"]
    ]
    return {**request, "messages": messages}


def _again(tape: Any, request: dict[str, Any]) -> Call:
    """The same request in another form, on the same way as the arm's."""
    limit = _shorter(request, SHORT_REPLY) or {"max_tokens": SHORT_REPLY}
    before = len(tape.calls)
    try:
        httpx.post(
            tape.base_url + ROUTE,
            json={**request, **limit},
            headers={"authorization": f"Bearer {DUMMY_KEY}"},
            timeout=300,
            trust_env=False,
            verify=gateway_tls_verify(),
        )
    except httpx.TransportError:
        pass  # the call says so
    tape.settle()
    tape._recorder.raise_if_halted()
    call: Call = tape.calls[before]
    return call


def _word(call: Call) -> str:
    return "taken" if call.error is None else f"refused ({call.error})"


def probe(
    cases: Sequence[Case],
    recorder: Recorder,
    run_case: Callable[[Case, str, Any], Any],
    say: Callable[[str], None] = print,
) -> bool:
    """Tells what the route does with each kind. True when it takes all of them."""
    good = True
    for kind, case in choose(cases).items():
        tape = recorder.open_run(f"{case['id']}.{ARM}.probe")
        outcome = run_case(case, ARM, tape)
        tape.settle()
        recorder.raise_if_halted()
        if not tape.calls:
            say(f"{kind}: no request was made ({outcome.error})")
            good = False
            continue
        call = tape.calls[0]
        request = call.request
        temperature = request.get("temperature", "none")
        say(
            f"{kind} ({case['id']}): {_word(call)}, temperature {temperature}, "
            f"{call.usage.get('input_tokens', 0)} input and "
            f"{call.usage.get('output_tokens', 0)} output tokens, answer "
            f"{outcome.answer!r}, "
            + (outcome.error or ("right" if outcome.correct else "not right"))
        )
        if kind != "plain" and not outcome.facts["evidence_was_sent"]:
            say(f"  the {kind} was not in the request: a fault of this build")
            good = False
        elif call.error is not None:
            good = False
            bare = {k: v for k, v in request.items() if k != "temperature"}
            say(f"  without the temperature: {_word(_again(tape, bare))}")
            if kind != "plain":
                say(
                    f"  without the {kind}: {_word(_again(tape, _without_media(request)))}"
                )
        elif kind == "plain":
            second = _again(tape, request)
            cached = second.usage.get("cached_tokens", 0)
            say(
                f"  the same request again: {_word(second)}, {cached} of "
                f"{second.usage.get('input_tokens', 0)} input tokens from the cache"
                + ("" if cached else ": the route reports no cached tokens")
            )
        else:
            other = _again(tape, _without_media(request))
            more = call.usage["input_tokens"] - other.usage.get("input_tokens", 0)
            seen = other.error is None and more > 0
            say(
                f"  without the {kind}: {_word(other)}, {more} input tokens fewer"
                + ("" if seen else f": the {kind} seems to be dropped on the way")
            )
            good = good and seen
        recorder.forget(tape)
    return good
