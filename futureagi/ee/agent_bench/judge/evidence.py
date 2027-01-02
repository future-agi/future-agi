"""What a judge was shown: did the evidence of a case reach the model, and can the model
tell two cases apart at all?

A run without a model answers both, and a paid run needs that answer first
(``check_rehearsal``). A judge that was never sent the evidence can only guess. A set
with such cases measures luck, whatever the report says about it.
"""

from __future__ import annotations

import base64
import hashlib
import json
import re
from collections import defaultdict
from collections.abc import Iterable, Sequence
from typing import Any

from ee.agent_bench.cases import truth_label
from ee.agent_bench.judge.look import is_second_look
from ee.agent_bench.runner import REHEARSAL, is_counted
from ee.agent_bench.scripted import missing_from, plain, text_of

# Today's judge gets at most this much of one field of a span, and has no way to ask for
# the rest. What lies behind it is a fact about A0, not a fault of the benchmark.
A0_REACH = 4_000
_INPUT_MARK = re.compile(r"--- Input Data ([0-9a-f]{8}) ---")
_RUN_ID = re.compile(r"\b[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}\b")

Case = dict[str, Any]


def _texts(case: Case) -> list[str]:
    """The decisive line where we know it. Else everything that has to be read."""
    trace = case["inputs"].get("trace")
    if not trace:
        return []
    if decisive := (case.get("note") or {}).get("decisive"):
        return [decisive]
    return [span[side] for span in trace["spans"] for side in ("input", "output")]


def _in_reach(case: Case, arm: str) -> list[str]:
    """The part of ``_texts`` that this arm can get to see."""
    if arm != "A0" or not case["inputs"].get("trace"):
        return _texts(case)
    fields = [
        span[side][:A0_REACH]
        for span in case["inputs"]["trace"]["spans"]
        for side in ("input", "output")
    ]
    if decisive := (case.get("note") or {}).get("decisive"):
        return [decisive] if any(decisive in field for field in fields) else []
    return fields


def evidence_facts(case: Case, arm: str, calls: Iterable[Any]) -> dict[str, Any]:
    """For the ``facts`` of a run:

    ``evidence_was_sent``: 1 when all of it was in the requests. Only for cases with a
    file, an image or a trace. ``evidence_missed``: what the arm could have been shown
    and was not, in characters, a file as one. ``shown_sha``: the same for two runs in
    which the model saw the same.
    """
    from ee.agent_bench.judge.cache import cache_folder

    requests = [call.request for call in calls]
    messages = {
        json.dumps(message, ensure_ascii=False, sort_keys=True): message
        for request in requests
        for message in request["messages"]
    }
    shown = "\n".join(plain(text_of(message)) for message in messages.values())
    raw = "\n".join(messages)

    files = [
        base64.b64encode((cache_folder() / name).read_bytes()).decode() not in raw
        for name in (case["inputs"].get("media") or {}).values()
    ]

    def missed(texts: list[str]) -> int:
        return sum(missing_from(plain(text), shown) for text in texts)

    values = missed(list(case["inputs"]["values"].values()))
    facts: dict[str, Any] = {
        "evidence_missed": values + sum(files) + missed(_in_reach(case, arm)),
        "shown_sha": _shown_sha(case, requests),
    }
    if files or case["inputs"].get("trace"):
        facts["evidence_was_sent"] = int(not any(files) and not missed(_texts(case)))
    return facts


def _shown_sha(case: Case, requests: list[dict[str, Any]]) -> str:
    """Of all requests that lead to the verdict, without what only names something: the
    ID of the run, of the trace and of its spans. They differ between two cases that
    the model cannot tell apart. The second look is left out, for it holds the verdict."""
    kept = [
        [request["messages"], request.get("tools"), request.get("response_format")]
        for request in requests
        if not is_second_look(case, request)
    ]
    text = _RUN_ID.sub("<run>", json.dumps(kept, ensure_ascii=False, sort_keys=True))
    # A v2 judge finds another random mark around its inputs in every run.
    if mark := _INPUT_MARK.search(text):
        text = text.replace(mark[1], "<mark>")
    if trace := case["inputs"].get("trace"):
        for name in (trace["id"], *(span["id"] for span in trace["spans"])):
            text = text.replace(name, "<id>")
    return hashlib.sha256(text.encode()).hexdigest()[:16]


class RehearsalFailed(RuntimeError):
    """The set or the build is not ready for a run that costs money."""


def check_rehearsal(
    cases: Sequence[Case],
    lines: Sequence[dict[str, Any]],
    arms: Iterable[str],
    build: str,
    *,
    name_cases: bool = True,
) -> list[str]:
    """Refuse a paid run unless a run without a model over this whole set, on this very
    build, has shown that every arm is sent the evidence it can reach, and that no two
    cases with different right answers look the same to it.

    Returns what is a fact and no fault: evidence that A0 has no way to reach.
    """
    if other := {line["build"] for line in lines} - {REHEARSAL + build}:
        raise RehearsalFailed(
            f"The rehearsal was made on {', '.join(sorted(other))}, this is {build}."
        )
    counted = {
        (line["case_id"], line["arm"]): line
        for line in lines
        if line["repeat"] == 0 and is_counted(line)
    }

    def names(found: list[Case]) -> str:
        strata = ", ".join(sorted({case["stratum"] for case in found}))
        ids = ", ".join(case["id"] for case in found[:12]) if name_cases else ""
        more = f": {ids}{' ...' if len(found) > 12 else ''}" if ids else ""
        return f"{len(found)} cases of {strata}{more}"

    faults, facts = [], []
    for arm in arms:
        line_of = {name: line for (name, of), line in counted.items() if of == arm}
        if absent := [case for case in cases if case["id"] not in line_of]:
            faults.append(f"{arm} has no finished run of {names(absent)}")
        seen = [(c, line_of[c["id"]]) for c in cases if c["id"] in line_of]
        if blank := [c for c, x in seen if "evidence_missed" not in x["facts"]]:
            faults.append(f"{arm}: nobody looked for the evidence in {names(blank)}")
            continue
        missed = [
            case
            for case, line in seen
            if line["facts"]["evidence_missed"]
            # Only A0 has something that it cannot reach.
            or (arm != "A0" and line["facts"].get("evidence_was_sent") == 0)
        ]
        if missed:
            faults.append(f"{arm} was not sent the evidence of {names(missed)}")
        # A loop that is told to finish has no turn left for it.
        blind = [
            case
            for case, line in seen
            if arm == "A2"
            and line["status"] == "ok"
            and not (line["engine"] or {}).get("finish")
            and not (line["engine"] or {}).get("second_look")
        ]
        if blind:
            faults.append(f"A2 took no second look at {names(blind)}")
        beyond = [
            case
            for case, line in seen
            if line["facts"].get("evidence_was_sent") == 0 and case not in missed
        ]
        if beyond:
            facts.append(f"{arm} has no way to reach the evidence of {names(beyond)}")
        alike: defaultdict[str, list[Case]] = defaultdict(list)
        for case, line in seen:
            alike[line["facts"]["shown_sha"]].append(case)
        for same in alike.values():
            if len({truth_label(case["truth"]) for case in same}) < 2:
                continue
            words = f"{arm} is sent the same for {names(same)}, with different labels"
            (facts if all(case in beyond for case in same) else faults).append(words)
    if faults:
        raise RehearsalFailed("\n".join(faults))
    return facts
