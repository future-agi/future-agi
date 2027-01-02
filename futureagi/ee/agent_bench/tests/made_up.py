"""Made-up cases and results with an effect that the test knows."""

import random

from ee.agent_bench.cases import fingerprint


def case(number, *, truth="Fail", stratum="alpha", kind="judge", **fields):
    inputs = {
        "rule_prompt": "Is {{output}} right?",
        "output_type": "Pass/Fail",
        "values": {"output": str(number)},
    }
    whole = {
        "id": f"{kind}-t-{number:04d}",
        "kind": kind,
        "stratum": stratum,
        "inputs": inputs if kind == "judge" else {},
        "truth": (
            {"type": "pass_fail", "value": truth}
            if kind == "judge"
            else {"type": "solved"}
        ),
        "licence": "CC0-1.0",
    }
    return {**whole, **fields}


OTHER = {"Pass": "Fail", "Fail": "Pass"}
NO_RESULT = ("transport", "not_measured")


def result(of, arm, right=True, *, status="ok", repeat=0, attempt=1, **fields):
    truth = of["truth"].get("value")
    if status != "ok":
        answer, correct = None, None if status in NO_RESULT else False
    else:
        answer = (truth if right else OTHER.get(truth)) if truth else "text"
        correct = right
    usage = {
        "calls": 1,
        "input_tokens": 1000,
        "output_tokens": 100,
        "cost_usd": 0.01,
        "retries": 0,
        "helper_calls": 0,
        "usage_missing": 0,
    }
    return {
        "run_id": f"{of['id']}.{arm}.r{repeat}.a{attempt}",
        "case_id": of["id"],
        "case_sha": fingerprint(of),
        "kind": of["kind"],
        "stratum": of["stratum"],
        "arm": arm,
        "repeat": repeat,
        "attempt": attempt,
        "status": status,
        "answer": answer,
        "correct": correct,
        "error": None,
        "seconds": 2.0,
        "held_seconds": 0.0,
        "deadline": False,
        "usage": usage,
        "engine": {"name": "x", "takeover": None, "second_look": None, "repairs": 0},
        "facts": {},
        "build": "b1",
        "finished_at": "2026-12-31T00:00:00+00:00",
        **fields,
    }


def again(line, attempt):
    """The same result as the runner would write it for a later attempt."""
    run_id = f"{line['case_id']}.{line['arm']}.r{line['repeat']}.a{attempt}"
    return {**line, "attempt": attempt, "run_id": run_id}


def judged_set(n=800, *, gain=0.0, disagree=0.2, seed=1, arms=("A0", "A1")):
    """Cases on which the arms disagree with a given share, and a given true gain."""
    rnd = random.Random(seed)
    cases = [case(i, truth=("Pass", "Fail")[i % 2]) for i in range(n)]
    lines = []
    for one in cases:
        draw = rnd.random()
        if draw < (disagree + gain) / 2:
            old, new = False, True
        elif draw < disagree:
            old, new = True, False
        else:
            old = new = rnd.random() < 0.8
        lines += [result(one, arms[0], old), result(one, arms[1], new)]
    return cases, lines


def at_the_limits(stratum="hurt"):
    """800 cases and results by (case, arm) that stand exactly at every limit at once: 5
    points better, a stratum of exactly 100 that is 5 points worse, 4 points more false
    passes, 1.5 and 2.5 times the cost, 1.5 times the time, 1% ended by the deadline."""
    cases, lines = [], {}

    def add(times, of, truth, old, new):
        for _ in range(times):
            one = case(len(cases), truth=truth, stratum=of)
            cases.append(one)
            lines[one["id"], "A0"] = result(one, "A0", old)
            lines[one["id"], "A1"] = result(one, "A1", new)

    add(75, stratum, "Pass", True, True)
    add(5, stratum, "Pass", True, False)
    add(20, stratum, "Pass", False, False)
    # 250 true fails: 20 false passes before, 30 now.
    add(210, "other", "Fail", True, True)
    add(20, "other", "Fail", True, False)
    add(10, "other", "Fail", False, True)
    add(10, "other", "Fail", False, False)
    add(300, "other", "Pass", True, True)
    add(55, "other", "Pass", False, True)
    add(95, "other", "Pass", False, False)
    for number, one in enumerate(cases):
        # One run in ten is long and dear.
        long = number % 10 == 0
        spend(lines[one["id"], "A0"], 0.10 if long else 0.02, 20.0 if long else 5.0)
        spend(lines[one["id"], "A1"], 0.25 if long else 0.03, 30.0 if long else 5.0)
        lines[one["id"], "A1"]["deadline"] = number < 8
    return cases, lines


def spend(line, cost, seconds, *, cached=0.0):
    """``cached``: the share of the input that came from the cache."""
    tokens = round(cost / 4e-6)  # $4 per million
    from_cache = round(tokens * cached)
    line["seconds"] = seconds
    line["usage"] |= {
        "input_tokens": tokens,
        "output_tokens": 0,
        "cached_tokens": from_cache,
        "cost_usd": cost - from_cache * 3.8e-6,
    }


def look(before, said, truth, **fields):
    """A second look as the runner writes it. ``said`` None: it called tools."""
    return {
        "before": before,
        "before_correct": before == truth,
        "said": said,
        "said_correct": said == truth,
        "asked_for_more": said is None,
        "refuted": said != before,
        "full_price_usd": 0.004,
        "cost_usd": 0.001,
        **fields,
    }


def turn(cases, lines, arm, right, *, truth, stratum, times=1):
    """Give ``times`` cases of a kind the other result in one arm."""
    found = [
        one
        for one in cases
        if one["stratum"] == stratum
        and one["truth"]["value"] == truth
        and lines[one["id"], arm]["correct"] is not right
        # Both arms were wrong or right before, so that nothing else changes its side.
        and lines[one["id"], "A0"]["correct"] == lines[one["id"], "A1"]["correct"]
    ]
    for one in found[:times]:
        line = lines[one["id"], arm]
        line["correct"] = right
        line["answer"] = truth if right else OTHER[truth]
    assert len(found) >= times
