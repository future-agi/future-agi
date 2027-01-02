"""The report: how good each arm is, and whether the rule lets it replace another.

    python -m ee.agent_bench.report --cases <file> --results <file> [--out <folder>]

Every number is made from the cases and the results file. A run that failed on its
way to the model is counted nowhere but in its own line. A run that ended without a
verdict is a wrong one. For sealed cases only totals per stratum are made.
"""

from __future__ import annotations

import argparse
import json
import os
from collections import Counter, defaultdict
from collections.abc import Callable, Iterable, Sequence
from pathlib import Path
from typing import Any

from ee.agent_bench import rule, stats
from ee.agent_bench.cases import (
    ARMS,
    BadResults,
    answer_label,
    check_results,
    is_right,
    is_sealed,
    load_cases,
    load_results,
    truth_label,
)
from ee.agent_bench.recorder import DEFAULT_MODEL, full_price_usd, price_of
from ee.agent_bench.runner import REHEARSAL, is_counted

__all__ = ["build_report", "load_cases", "load_results", "main", "render"]

# Which arm is measured against which. A2 answers to A1: only then is its gain its own.
OLDER = {"A1": "A0", "A2": "A1"}
# Where there is something to find. The rest asks for one look, or for taste.
EVIDENCE = ("agent_trajectory", "deep_evidence", "grounding")
CONSTRUCTED = "deep_evidence"
# Shown beside the total. The rule never sees them: they are no second way to pass.
PARTS: dict[str, tuple[str, Callable[[str], bool]]] = {
    "evidence": ("with evidence to find", lambda s: s in EVIDENCE),
    "evidence_without_constructed": (
        "with evidence to find, without the ones we made",
        lambda s: s in EVIDENCE and s != CONSTRUCTED,
    ),
    "without_constructed": ("all without the ones we made", lambda s: s != CONSTRUCTED),
}
NO_ANSWER = "(none)"

Line = dict[str, Any]
Case = dict[str, Any]


def _label(case: Case, answer: Any) -> str | None:
    choices = case["inputs"].get("choices") or ()
    return answer_label(case["truth"], answer, choices)


def _parts(cases: Sequence[Case]) -> dict[str, list[Case]]:
    parts = {
        name: [case for case in cases if belongs(case["stratum"])]
        for name, (_, belongs) in PARTS.items()
        if all(case["kind"] == "judge" for case in cases)
    }
    # A part that is the whole set would only say everything twice.
    return {name: part for name, part in parts.items() if 0 < len(part) < len(cases)}


def _check(cases: list[Case], results: list[Line]) -> None:
    check_results(results, cases)
    builds = {line["build"] for line in results}
    if len(builds) > 1:
        raise BadResults(f"runs of several builds: {sorted(builds)}")
    if len(models := {_model(line) for line in results}) > 1:
        raise BadResults(f"runs of several models: {sorted(models)}")


def _model(line: Line) -> str:
    """Older results do not say it: there was only one."""
    return str(line.get("model", DEFAULT_MODEL))


def _full_price(line: Line) -> float:
    return full_price_usd(line["usage"], _model(line))


def _is_rehearsal(build: str) -> bool:
    return build.startswith(REHEARSAL)


def _final(results: Iterable[Line]) -> dict[tuple[str, str, int], Line]:
    """The one attempt that counts for each case, arm and repeat."""
    final: dict[tuple[str, str, int], Line] = {}
    for line in sorted(results, key=lambda line: line["attempt"]):
        if is_counted(line):
            final.setdefault((line["case_id"], line["arm"], line["repeat"]), line)
    return final


def _share(hits: float, n: float) -> float | None:
    return hits / n if n else None


def _constant_baseline(cases: Sequence[Case]) -> float | None:
    """The best that one fixed answer per kind of question can reach."""
    kinds: defaultdict[Any, list[Case]] = defaultdict(list)
    for case in cases:
        truth = case["truth"]
        if truth["type"] == "solved":
            return None
        kinds[truth["type"], case["stratum"]].append(case)
    hits = 0
    for (kind, _), group in kinds.items():
        fixed: list[Any]
        if kind == "score":
            steps = max(case["truth"]["levels"] for case in group) - 1
            fixed = [step / steps for step in range(steps + 1)]
        else:
            # Each answer once: with every case's own this took minutes.
            fixed = list(
                {truth_label(c["truth"]): c["truth"]["value"] for c in group}.values()
            )
        hits += max(
            sum(is_right(case["truth"], answer) for case in group) for answer in fixed
        )
    return _share(hits, len(cases))


def _quality(cases: Sequence[Case], lines: dict[str, Line]) -> dict[str, Any]:
    """One arm on these cases, main runs only."""
    # Pure arithmetic, but its package needs Django to be set up.
    from model_hub.utils.agreement import agreement_summary

    done = [(case, lines[case["id"]]) for case in cases if case["id"] in lines]
    n = len(done)
    right = sum(line["correct"] for _, line in done)
    out: dict[str, Any] = {
        "cases": len(cases),
        "finished": n,
        "right": right,
        "accuracy": _share(right, n),
        "interval": stats.wilson(right, n),
        "no_answer": sum(line["status"] == "no_answer" for _, line in done),
        "constant_answer": _constant_baseline([case for case, _ in done]),
    }
    judged = [(c, line) for c, line in done if c["truth"]["type"] != "solved"]
    pairs = [
        (_label(c, line["answer"]) or NO_ANSWER, truth_label(c["truth"]))
        for c, line in judged
    ]
    if pairs:
        out["kappa"] = agreement_summary(pairs)["cohens_kappa"]  # type: ignore[arg-type]
    for name, true, given in (
        ("false_pass", "fail", "pass"),
        ("false_fail", "pass", "fail"),
    ):
        of_truth = [
            _label(c, line["answer"]) == given
            for c, line in judged
            if c["truth"]["type"] == "pass_fail" and truth_label(c["truth"]) == true
        ]
        out[name] = {"n": len(of_truth), "wrong": sum(of_truth)}
    scores = [
        (float(line["answer"]), c["truth"]["value"], c, line)
        for c, line in judged
        if c["truth"]["type"] == "score" and line["answer"] is not None
    ]
    if scores:
        got, wanted = [s[0] for s in scores], [s[1] for s in scores]
        out["score"] = {
            "n": len(scores),
            "rank_correlation": stats.spearman(got, wanted),
            "mean_error": sum(abs(a - b) for a, b in zip(got, wanted, strict=True))
            / len(scores),
            "exact_level": sum(
                _label(c, line["answer"]) == truth_label(c["truth"])
                for _, _, c, line in scores
            )
            / len(scores),
        }
    return out


def _costs(lines: Sequence[Line]) -> dict[str, Any]:
    """``cost``: all input at the full price, which the rule reads. ``cached_cost``: the
    tokens that came from the cache at their own price, to stand beside it."""
    cost = [_full_price(line) for line in lines]
    cached = [line["usage"]["cost_usd"] for line in lines]
    seconds = [line["seconds"] for line in lines]
    total: Counter[str] = Counter()
    for line in lines:
        total.update(
            {k: v for k, v in line["usage"].items() if isinstance(v, (int, float))}
        )
    return {
        "cost_median": stats.percentile(cost, 0.5),
        "cost_p95": stats.percentile(cost, 0.95),
        # The mean, not the median: that is what 1,000 evals add up to.
        "cost_per_1000": sum(cost) / len(cost) * 1000 if cost else None,
        "cached_cost_median": stats.percentile(cached, 0.5),
        "cached_cost_p95": stats.percentile(cached, 0.95),
        "cached_cost_per_1000": sum(cached) / len(cached) * 1000 if cached else None,
        "cached_share": _share(
            total.get("cached_tokens", 0), total.get("input_tokens", 0)
        ),
        "seconds_median": stats.percentile(seconds, 0.5),
        "seconds_p95": stats.percentile(seconds, 0.95),
        "held_seconds_max": max((line["held_seconds"] for line in lines), default=0),
        "deadline": sum(line["deadline"] for line in lines),
        "totals": dict(total),
    }


def _engine_facts(finished: Sequence[Line], final: Sequence[Line]) -> dict[str, Any]:
    """Takeovers over every finished attempt; the rest over the runs that count."""
    engines = [line.get("engine") or {} for line in final]
    takeovers = Counter(
        str(line["engine"]["takeover"].get("code"))
        for line in finished
        if (line.get("engine") or {}).get("takeover")
    )
    return {
        "attempts": len(finished),
        "takeovers": sum(takeovers.values()),
        "takeover_codes": dict(takeovers),
        "repairs": sum(engine.get("repairs") or 0 for engine in engines),
        "finish": dict(Counter(e["finish"] for e in engines if e.get("finish"))),
    }


def _look(cases: Sequence[Case], lines: dict[str, Line]) -> dict[str, Any] | None:
    """What the second look did to these cases, and what it cost. The same run before and
    after it, so no luck of another run is in it."""
    did: Counter[str] = Counter()
    full = cached = whole_run = 0.0
    for case in cases:
        line = lines.get(case["id"])
        look = ((line or {}).get("engine") or {}).get("second_look")
        if line is None or not look:
            continue
        did["made"] += 1
        did["first_right"] += look["before_correct"]
        did["last_right"] += line["correct"]
        whole_run += _full_price(line)
        full += look["full_price_usd"]
        cached += look["cost_usd"]
        first = _label(case, look["before"])
        if look["asked_for_more"]:
            did["asked_for_more"] += 1
        elif look["said"] is None:
            did["said_nothing"] += 1
        elif look["refuted"]:
            did["said_another"] += 1
            did["said_another_right"] += look["said_correct"]
        else:
            did["said_the_same"] += 1
        if first != _label(case, line["answer"]):
            did["changed"] += 1
        elif look["refuted"]:
            did["kept_after_all"] += 1
        if look["before_correct"] != line["correct"]:
            did["to_right" if line["correct"] else "to_wrong"] += 1
    if not did["made"]:
        return None
    won = did["to_right"] - did["to_wrong"]
    names = "first_right last_right said_the_same said_another said_another_right "
    names += "asked_for_more said_nothing changed kept_after_all to_right to_wrong"
    return {
        "made": did["made"],
        **{name: int(did[name]) for name in names.split()},
        "p": stats.mcnemar_exact(did["to_wrong"], did["to_right"]),
        "share_of_cost": _share(full, whole_run),
        "cost_per_1000": full / did["made"] * 1000,
        "cached_cost_per_1000": cached / did["made"] * 1000,
        "cost_per_verdict_won": full / won if won > 0 else None,
    }


def _looks(cases: Sequence[Case], lines: dict[str, Line]) -> dict[str, Any]:
    groups: dict[str, list[Case]] = {"all": list(cases), **_parts(cases)}
    for name in sorted({case["stratum"] for case in cases}):
        groups[name] = [case for case in cases if case["stratum"] == name]
    found = {name: _look(group, lines) for name, group in groups.items()}
    return {name: look for name, look in found.items() if look}


def _stability(
    cases: Sequence[Case], final: dict[tuple[str, str, int], Line], arm: str
) -> dict[str, Any] | None:
    """How often the same question gets another answer."""
    flips = all_right = n = runs = 0
    runs_of: defaultdict[str, list[Line]] = defaultdict(list)
    for (name, of_arm, _), line in final.items():
        if of_arm == arm:
            runs_of[name].append(line)
    for case in cases:
        lines = runs_of[case["id"]]
        if len(lines) < 2:
            continue
        n += 1
        runs += len(lines)
        if case["truth"]["type"] == "solved":
            answers = {str(line["correct"]) for line in lines}
        else:
            answers = {_label(case, line["answer"]) or NO_ANSWER for line in lines}
        flips += len(answers) > 1
        all_right += all(line["correct"] for line in lines)
    if not n:
        return None
    return {
        "cases": n,
        "runs": runs,
        "flip_rate": flips / n,
        "right_every_time": all_right / n,
    }


def _facts(lines: Sequence[Line]) -> dict[str, dict[str, float]]:
    found: defaultdict[str, dict[str, float]] = defaultdict(
        lambda: {"sum": 0, "runs": 0}
    )
    for line in lines:
        for name, value in (line.get("facts") or {}).items():
            if isinstance(value, (int, float)):
                found[name]["sum"] += value
                found[name]["runs"] += 1
    return dict(found)


def _arm(
    cases: Sequence[Case], results: Sequence[Line], final: dict, arm: str
) -> dict[str, Any]:
    ids = {case["id"] for case in cases}
    of_arm = [r for r in results if r["arm"] == arm and r["case_id"] in ids]
    lines = {
        name: line
        for (name, of, repeat), line in final.items()
        if of == arm and repeat == 0 and name in ids
    }
    by_stratum: defaultdict[str, list[Case]] = defaultdict(list)
    for case in cases:
        by_stratum[case["stratum"]].append(case)
    finished = [line for line in of_arm if line["status"] != "transport"]
    cut = [x for x in of_arm if x["status"] == "not_measured" and x["repeat"] == 0]
    main = [lines[case["id"]] for case in cases if case["id"] in lines]
    return {
        **_quality(cases, lines),
        **_costs(main),
        "engine": _engine_facts(finished, main),
        "second_look": _looks(cases, lines),
        "stability": _stability(cases, final, arm),
        "facts": _facts(main),
        "transport_failures": len(of_arm) - len(finished),
        "not_measured": {
            "cases": len({line["case_id"] for line in cut} - set(lines)),
            "runs": len(cut),
        },
        "errors": dict(Counter(x["error"] for x in main if x["error"])),
        "strata": {
            name: _quality(group, lines) for name, group in sorted(by_stratum.items())
        },
        "parts": {name: _quality(part, lines) for name, part in _parts(cases).items()},
    }


def _gain(
    cases: Sequence[Case], old: dict[str, Line], new: dict[str, Line]
) -> dict[str, Any]:
    both = [case for case in cases if case["id"] in old and case["id"] in new]
    gains = [
        int(new[case["id"]]["correct"]) - int(old[case["id"]]["correct"])
        for case in both
    ]
    only_old, only_new = gains.count(-1), gains.count(1)
    return {
        "pairs": len(both),
        "gain": sum(gains) / len(both) if both else None,
        "interval": stats.group_interval(
            gains, [case.get("group") or case["id"] for case in both]
        ),
        "only_old_right": only_old,
        "only_new_right": only_new,
        "p": stats.mcnemar_exact(only_old, only_new),
    }


def _compare(
    kind: str,
    cases: Sequence[Case],
    final: dict,
    arms: dict[str, dict[str, Any]],
    old_arm: str,
    new_arm: str,
    *,
    sealed: bool,
) -> dict[str, Any]:
    old, new = (
        {n: line for (n, of, r), line in final.items() if of == arm and r == 0}
        for arm in (old_arm, new_arm)
    )
    both = [case for case in cases if case["id"] in old and case["id"] in new]
    whole = _gain(cases, old, new)
    old_part, new_part = _quality(both, old), _quality(both, new)
    old_cost, new_cost = (
        _costs([side[case["id"]] for case in both]) for side in (old, new)
    )
    strata = {}
    for name in sorted({case["stratum"] for case in cases}):
        group = [case for case in cases if case["stratum"] == name]
        part = _gain(group, old, new)
        # In points of the whole set, so that the lines add up to the gain.
        part["share_of_gain"] = (
            (part["only_new_right"] - part["only_old_right"]) / len(both)
            if both
            else None
        )
        strata[name] = part
    unknown_cost = any(
        cost["totals"].get("usage_missing") for cost in (old_cost, new_cost)
    )

    def pair(cost: dict[str, Any]) -> tuple[float, float] | None:
        if unknown_cost or cost["cost_median"] is None:
            return None
        return cost["cost_median"], cost["cost_p95"]

    def ratio(name: str) -> float | None:
        old_one, new_one = old_cost[name], new_cost[name]
        return None if unknown_cost or not old_one else new_one / old_one

    engine = arms[new_arm]["engine"]
    more = []
    if kind == "chat":
        from ee.agent_bench.chat.decision import limits

        more = limits(cases, old, new)
    elif rehearsed := sum(_is_rehearsal(line["build"]) for line in new.values()):
        found = f"{rehearsed} runs without one"
        more = [rule.Check("made with a model", "every run", found, holds=False)]
    decision = rule.decide(
        rule.Counts(
            kind=kind,
            cases=len(cases),
            pairs=len(both),
            old_right=old_part["right"],
            new_right=new_part["right"],
            only_old=whole["only_old_right"],
            only_new=whole["only_new_right"],
            interval=whole["interval"],
            true_fails=new_part["false_pass"]["n"],
            old_false_pass=old_part["false_pass"]["wrong"],
            new_false_pass=new_part["false_pass"]["wrong"],
            old_no_answer=old_part["no_answer"],
            new_no_answer=new_part["no_answer"],
            strata={
                name: (
                    part["pairs"],
                    sum(old[c["id"]]["correct"] for c in both if c["stratum"] == name),
                    sum(new[c["id"]]["correct"] for c in both if c["stratum"] == name),
                )
                for name, part in strata.items()
            },
            old_cost=pair(old_cost),
            new_cost=pair(new_cost),
            old_time_p95=old_cost["seconds_p95"],
            new_time_p95=new_cost["seconds_p95"],
            new_deadline=new_cost["deadline"],
            new_runs=engine["attempts"],
            new_takeovers=engine["takeovers"],
        ),
        more,
    )
    if kind == "chat":
        from ee.agent_bench.chat.decision import result_of

        decision = result_of(decision)
    missing = len(cases) - len(both)
    out = {
        "old": old_arm,
        "new": new_arm,
        **whole,
        "missing_pairs": missing,
        # If every case that is missing had been right in the old arm only.
        "worst_gain": (sum_gain(whole) - missing) / len(cases) if cases else None,
        "strata": strata,
        "parts": {name: _gain(part, old, new) for name, part in _parts(cases).items()},
        "cost_with_cache": {
            "median": ratio("cached_cost_median"),
            "p95": ratio("cached_cost_p95"),
            "old_share": old_cost["cached_share"],
            "new_share": new_cost["cached_share"],
        },
        "decision": decision.result,
        "checks": [vars(check) for check in decision.checks],
        "gate": (
            rule.gate_to_sealed(decision, len(cases))
            if new_arm == "A2" and not sealed and not more
            else None
        ),
    }
    if not sealed:
        out["disagreements"] = [
            {
                "case_id": case["id"],
                "stratum": case["stratum"],
                "right_in": new_arm if new[case["id"]]["correct"] else old_arm,
            }
            for case in both
            if old[case["id"]]["correct"] != new[case["id"]]["correct"]
        ]
    return out


def sum_gain(gain: dict[str, Any]) -> int:
    return int(gain["only_new_right"] - gain["only_old_right"])


def _both_orders(cases: Sequence[Case], lines: dict[str, Line]) -> dict | None:
    """Pairs shown in both orders: does the judge pick a side or a position?"""
    groups: defaultdict[str, list[tuple[str | None, bool]]] = defaultdict(list)
    for case in cases:
        if (case.get("note") or {}).get("both_orders") and case["id"] in lines:
            line = lines[case["id"]]
            answer = _label(case, line["answer"])
            groups[case["group"]].append((answer, line["correct"]))
    pairs = [group for group in groups.values() if len(group) == 2]
    if not pairs:
        return None
    return {
        "pairs": len(pairs),
        "same_position": sum(a == b for (a, _), (b, _) in pairs),
        "both_right": sum(a and b for (_, a), (_, b) in pairs),
    }


def build_report(
    cases: list[Case], results: list[Line], *, sealed: bool = False
) -> dict[str, Any]:
    _check(cases, results)
    final = _final(results)
    present = [arm for arm in ARMS if any(line["arm"] == arm for line in results)]
    kinds = {}
    for kind in ("judge", "chat"):
        of_kind = [case for case in cases if case["kind"] == kind]
        if not of_kind:
            continue
        arms = {arm: _arm(of_kind, results, final, arm) for arm in present}
        for arm in present:
            lines = {n: x for (n, of, r), x in final.items() if of == arm and r == 0}
            arms[arm]["both_orders"] = _both_orders(of_kind, lines)
        kinds[kind] = {
            "cases": len(of_kind),
            "arms": arms,
            "comparisons": [
                _compare(kind, of_kind, final, arms, OLDER[arm], arm, sealed=sealed)
                for arm in present
                if OLDER.get(arm) in present
                # The second look is for judges only: in a chat, A2 is A1.
                and not (kind == "chat" and arm == "A2")
            ],
        }
    return {
        "sealed": sealed,
        "build": sorted({line["build"] for line in results}),
        "model": next(iter(map(_model, results)), DEFAULT_MODEL),
        "rule_sha256": rule.rule_sha256(),
        "kinds": kinds,
    }


# ── Markdown ──

WHAT_JUDGE_CASES_SHOW = (
    "The set holds cases on which a careful reading of all the evidence gives the label; "
    "Claude models did the reading. So it measures whether an arm gets to the evidence "
    "and reads it, not whether a model judges like the people who made the labels. And "
    "it is no fair comparison of Claude with other models, only of arms on one model."
)
GATE_WORDS = {
    "go": "goes to the sealed set: 3 points or more",
    "stop": "does not go to the sealed set, and it ends here",
    "more": "needs 200 more development cases of the same strata, between 1 and 3 "
    "points. Over all 400 it then has to gain 3 points",
}

RESULT_WORDS = {
    "replace": "replaces {old}: every limit holds",
    "keep": "does not replace {old}",
    "not_shown": "is not shown to be better than {old}: fewer than 10 points",
    "below_limit": "is better than {old}, but below the limit: 5 to 10 points. The owner "
    "decides",
    "tie": "is a tie with {old} (within 3 points)",
    "void": "is void: too many runs were finished by the Python loop",
    "not_decided": "is not decided: see the limit that does not hold",
}


def _percent(value: float | None, digits: int = 1) -> str:
    return "-" if value is None else f"{value * 100:.{digits}f}%"


def _between(interval: Sequence[float] | None, form: Callable[[float], str]) -> str:
    return "-" if interval is None else f"{form(interval[0])} to {form(interval[1])}"


def _points(value: float | None) -> str:
    return "-" if value is None else f"{value * 100:+.1f}"


def _number(value: float | None, digits: int = 2) -> str:
    return "-" if value is None else f"{value:.{digits}f}"


def _table(head: Sequence[str], rows: Iterable[Sequence[Any]]) -> list[str]:
    return [
        "| " + " | ".join(head) + " |",
        "|" + "---|" * len(head),
        *("| " + " | ".join(str(cell) for cell in row) + " |" for row in rows),
        "",
    ]


def _of(part: dict[str, int]) -> str:
    return (
        f"{_percent(_share(part['wrong'], part['n']))} ({part['wrong']} of {part['n']})"
    )


def _render_arms(arms: dict[str, dict[str, Any]], kind: str) -> list[str]:
    names = list(arms)
    rows: list[tuple[str, Callable[[dict[str, Any]], str]]] = [
        ("cases finished", lambda a: f"{a['finished']} of {a['cases']}"),
        ("right", lambda a: f"{_percent(a['accuracy'])} ({a['right']})"),
        ("95% interval", lambda a: _between(a["interval"], _percent)),
        ("without an answer", lambda a: str(a["no_answer"])),
    ]
    if kind == "judge":
        rows += [
            ("best constant answer", lambda a: _percent(a["constant_answer"])),
            ("false pass, of true fails", lambda a: _of(a["false_pass"])),
            ("false fail, of true passes", lambda a: _of(a["false_fail"])),
            (
                "scores: rank correlation, mean error, exact level",
                lambda a: (
                    f"{_number(a['score']['rank_correlation'])}, "
                    f"{_number(a['score']['mean_error'])}, "
                    f"{_percent(a['score']['exact_level'])}"
                    if a.get("score")
                    else "-"
                ),
            ),
        ]
    rows += [
        (
            "answer changed over repeats",
            lambda a: (
                f"{_percent(a['stability']['flip_rate'])} of {a['stability']['cases']}"
                if a["stability"]
                else "not measured"
            ),
        ),
        (
            "right in every repeat",
            lambda a: (
                _percent(a["stability"]["right_every_time"]) if a["stability"] else "-"
            ),
        ),
        (
            "cost, all input at the full price: median and 95th percentile",
            lambda a: f"${_number(a['cost_median'], 4)}, ${_number(a['cost_p95'], 4)}",
        ),
        ("cost per 1,000", lambda a: f"${_number(a['cost_per_1000'])}"),
        (
            "cost, cached tokens at their price: median and 95th percentile",
            lambda a: (
                f"${_number(a['cached_cost_median'], 4)}, "
                f"${_number(a['cached_cost_p95'], 4)}"
            ),
        ),
        (
            "cost per 1,000, cached tokens at their price",
            lambda a: f"${_number(a['cached_cost_per_1000'])}",
        ),
        (
            "input from the cache, as the route reports it",
            lambda a: _percent(a["cached_share"]),
        ),
        (
            "seconds, median and 95th percentile",
            lambda a: (
                f"{_number(a['seconds_median'], 1)}, {_number(a['seconds_p95'], 1)}"
            ),
        ),
        ("ended by the deadline", lambda a: str(a["deadline"])),
        (
            "model calls per run",
            lambda a: _number(_share(a["totals"].get("calls", 0), a["finished"]), 1),
        ),
        (
            "finished by the Python loop",
            lambda a: f"{a['engine']['takeovers']} of {a['engine']['attempts']}",
        ),
        ("repairs", lambda a: str(a["engine"]["repairs"])),
    ]
    if kind == "judge":
        rows += [
            (
                "same position chosen in both orders",
                lambda a: (
                    f"{a['both_orders']['same_position']} of {a['both_orders']['pairs']}"
                    if a["both_orders"]
                    else "-"
                ),
            ),
        ]
    rows += [
        (
            "requests lost on the way (not in any number above)",
            lambda a: str(a["transport_failures"]),
        ),
        (
            "cases not measured: our machine gave only a part of the data "
            "(not in any number above)",
            lambda a: (
                f"{a['not_measured']['cases']}, after {a['not_measured']['runs']} runs"
            ),
        ),
        (
            "helper calls, forced to the same model",
            lambda a: str(a["totals"].get("helper_calls", 0)),
        ),
        ("replies without usage", lambda a: str(a["totals"].get("usage_missing", 0))),
    ]
    out = _table(
        ["", *names], [(name, *(f(arms[a]) for a in names)) for name, f in rows]
    )
    facts = sorted({name for arm in arms.values() for name in arm["facts"]})
    if facts:
        out += _table(
            ["counted in the runs", *names],
            [
                (
                    name,
                    *(
                        f"{arms[a]['facts'][name]['sum']:g} in {arms[a]['facts'][name]['runs']} runs"
                        if name in arms[a]["facts"]
                        else "-"
                        for a in names
                    ),
                )
                for name in facts
            ],
        )
    return out


def _render_strata(arms: dict[str, dict[str, Any]]) -> list[str]:
    names = list(arms)
    head = ["stratum", "cases", "constant answer"]
    head += [f"{a}: right" for a in names] + [f"{a}: kappa" for a in names]
    rows = []
    for stratum in next(iter(arms.values()))["strata"]:
        parts = [arms[a]["strata"][stratum] for a in names]
        rows.append(
            [
                stratum,
                parts[0]["cases"],
                _percent(parts[0]["constant_answer"], 0),
                *(_percent(part["accuracy"]) for part in parts),
                *(_number(part.get("kappa")) for part in parts),
            ]
        )
    return _table(head, rows)


def _render_parts(arms: dict[str, dict[str, Any]]) -> list[str]:
    """Each part of the set as a result of its own, the arms below each other."""
    names = list(arms)
    parts = arms[names[0]]["parts"]
    if not parts:
        return []
    out = [
        "Parts of the set, shown for information. Only the total decides.",
        "",
    ]
    rows = []
    for part in parts:
        for arm in names:
            q = arms[arm]["parts"][part]
            rows.append(
                [
                    f"{PARTS[part][0]} ({q['cases']})" if arm == names[0] else "",
                    arm,
                    f"{_percent(q['accuracy'])} ({q['right']} of {q['finished']})",
                    _between(q["interval"], _percent),
                    _percent(q["constant_answer"], 0),
                    _number(q.get("kappa")),
                    _of(q["false_pass"]),
                    _of(q["false_fail"]),
                    q["no_answer"],
                ]
            )
    head = ["cases", "arm", "right", "95% interval", "constant answer", "kappa"]
    head += ["false pass", "false fail", "without an answer"]
    return out + _table(head, rows)


def _render_look(arm: str, looks: dict[str, dict[str, Any]]) -> list[str]:
    """Whether the second look is worth its price."""
    whole = looks["all"]
    won = whole["to_right"] - whole["to_wrong"]
    price = whole["cost_per_verdict_won"]
    out = [
        f"### What the second look of {arm} does",
        "",
        f"**It turned {whole['to_right']} wrong verdicts right and {whole['to_wrong']} "
        f"right ones wrong, of {whole['made']}: {won:+d}, p = {whole['p']:.3g}. It is "
        f"{_percent(whole['share_of_cost'])} of the cost"
        + (f", ${price:.2f} for each verdict won.**" if price else ".**"),
        "",
    ]
    rows: list[tuple[str, Callable[[dict[str, Any]], Any]]] = [
        ("second looks", lambda q: q["made"]),
        ("right before", lambda q: q["first_right"]),
        ("right after", lambda q: q["last_right"]),
        ("wrong made right", lambda q: q["to_right"]),
        ("right made wrong", lambda q: q["to_wrong"]),
        ("another verdict in the end", lambda q: q["changed"]),
        ("cost per 1,000", lambda q: f"${q['cost_per_1000']:.2f}"),
        ("cached tokens at their price", lambda q: f"${q['cached_cost_per_1000']:.2f}"),
    ]
    out += _table(
        ["cases", *(name for name, _ in rows)],
        [
            (PARTS[name][0] if name in PARTS else name, *(f(q) for _, f in rows))
            for name, q in looks.items()
        ],
    )
    return out + [
        f"What it said itself: the same verdict {whole['said_the_same']}, another one "
        f"{whole['said_another']} ({whole['said_another_right']} of them right), it "
        f"wanted to read more {whole['asked_for_more']}, nothing usable "
        f"{whole['said_nothing']}. The judge went back to its first verdict after a "
        f"doubt {whole['kept_after_all']} times. The price holds the second look and "
        "everything after it.",
        "",
    ]


def _render_comparison(c: dict[str, Any]) -> list[str]:
    word = RESULT_WORDS[c["decision"]].format(old=c["old"])
    out = [f"### {c['new']} against {c['old']}", "", f"**{c['new']} {word}.**", ""]
    out += _table(
        ["limit", "allowed", "found", "holds"],
        [
            (k["name"], k["limit"], k["found"], "yes" if k["holds"] else "**no**")
            for k in c["checks"]
        ],
    )
    out += [
        f"- Gain: {_points(c['gain'])} points, 95% interval over groups "
        f"{_between(c['interval'], _points)}. Right in {c['new']} only: "
        f"{c['only_new_right']}, in {c['old']} only: {c['only_old_right']}, "
        f"exact McNemar p = {c['p']:.4g}.",
    ]
    beside = c["cost_with_cache"]
    if beside["median"] is not None:
        out.append(
            f"- The limits of cost take all input at the full price. With cached "
            f"tokens at their price: {_number(beside['median'])} times at the median, "
            f"{_number(beside['p95'])} at the 95th percentile. From the cache came "
            f"{_percent(beside['old_share'])} of the input of {c['old']} and "
            f"{_percent(beside['new_share'])} of {c['new']}."
        )
    if c["missing_pairs"]:
        out.append(
            f"- {c['missing_pairs']} cases have no finished run in one of the arms. If "
            f"all of them had gone against {c['new']}, the gain would be "
            f"{_points(c['worst_gain'])} points."
        )
    if c["gate"] is not None:
        out.append(f"- **Gate: {c['new']} {GATE_WORDS[c['gate']]}.**")
    out += [""]
    if c["parts"]:
        out += _table(
            [
                "part of the set, for information",
                "cases",
                "gain",
                "95% interval over groups",
                f"right in {c['new']} only",
                f"right in {c['old']} only",
                "p",
            ],
            [
                (
                    PARTS[name][0],
                    part["pairs"],
                    _points(part["gain"]),
                    _between(part["interval"], _points),
                    part["only_new_right"],
                    part["only_old_right"],
                    f"{part['p']:.3g}",
                )
                for name, part in c["parts"].items()
            ],
        )
    out += _table(
        ["stratum", "cases", "gain in it", "of the total gain", "p, for information"],
        [
            (
                name,
                part["pairs"],
                _points(part["gain"]),
                _points(part["share_of_gain"]),
                f"{part['p']:.3g}",
            )
            for name, part in c["strata"].items()
        ],
    )
    return out


def render(report: dict[str, Any]) -> str:
    out = [
        "# Agent benchmark report",
        "",
        f"Model {report['model']}, in US dollars per million tokens: "
        + ", ".join(f"{k} {v:g}" for k, v in price_of(report["model"]).items())
        + ".",
        "",
        f"Build {', '.join(report['build'])}. Rule {report['rule_sha256'][:12]}. "
        + ("Sealed set: totals only." if report["sealed"] else "Development set."),
        "",
    ]
    if any(map(_is_rehearsal, report["build"])):
        out += [
            "**A rehearsal: a script answered in the place of the model. This says "
            "nothing about any arm.**",
            "",
        ]
    for kind, part in report["kinds"].items():
        out += [f"## {kind.capitalize()}: {part['cases']} cases", ""]
        if kind == "judge":
            out += [WHAT_JUDGE_CASES_SHOW, ""]
        if part["arms"]:
            out += _render_arms(part["arms"], kind)
            out += _render_strata(part["arms"])
            out += _render_parts(part["arms"])
            for name, arm in part["arms"].items():
                if arm["second_look"]:
                    out += _render_look(name, arm["second_look"])
        for comparison in part["comparisons"]:
            out += _render_comparison(comparison)
    out += [
        "Costs are list prices for the tokens the model provider reported. A result on "
        "one model does not show how another model behaves in production.",
        "",
    ]
    return "\n".join(out)


def main(arguments: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n\n")[0])
    parser.add_argument(
        "--cases",
        type=Path,
        nargs="+",
        help="default: the development set of the judges",
    )
    parser.add_argument("--results", type=Path, nargs="+", required=True)
    parser.add_argument("--out", type=Path)
    options = parser.parse_args(arguments)
    os.environ.setdefault("DJANGO_SETTINGS_MODULE", "tfc.settings.settings")
    import django

    django.setup()
    from ee.agent_bench.judge.cache import set_of_record

    try:
        options.cases = [set_of_record(path) for path in options.cases or [None]]
    except ValueError as fault:
        parser.error(str(fault))
    # Not an option: whoever holds the sealed set cannot forget it.
    sealed = any(map(is_sealed, [*options.cases, *options.results]))
    if absent := [str(path) for path in options.results if not path.exists()]:
        parser.error(f"there is no {', '.join(absent)}")
    cases = load_cases(*options.cases)
    try:
        # Read with the cases, so that a fault is told with its file and line.
        results = load_results(*options.results, cases=cases)
        if not results:
            raise BadResults("no run in the results")
        report = build_report(cases, results, sealed=sealed)
    except BadResults as fault:
        parser.error(str(fault))
    text = render(report)
    if options.out:
        options.out.mkdir(parents=True, exist_ok=True)
        (options.out / "report.md").write_text(text, encoding="utf-8")
        (options.out / "report.json").write_text(json.dumps(report, indent=1))
    print(text)  # noqa: T201 - a command line tool


if __name__ == "__main__":
    main()
