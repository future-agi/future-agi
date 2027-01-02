"""Cases and results on disk, and when an answer is right. See FORMAT.md."""

from __future__ import annotations

import hashlib
import json
import os
import sys
from collections.abc import Iterable, Mapping, Sequence
from itertools import combinations
from pathlib import Path
from typing import Any

ARMS = ("A0", "A1", "A2")
OUTPUT_TYPES = {"Pass/Fail": "pass_fail", "score": "score", "choices": "choice"}
SEALED_DIR = "AGENT_BENCH_SEALED_DIR"
_WORDS = {
    **dict.fromkeys(("pass", "passed", "true", "yes"), "pass"),
    **dict.fromkeys(("fail", "failed", "false", "no"), "fail"),
}


# What the runner writes, see FORMAT.md, section 2.
RESULT_FIELDS = frozenset(
    "run_id case_id case_sha kind stratum arm repeat attempt status answer correct "
    "error seconds held_seconds deadline usage engine facts build finished_at".split()
)
_RESULT_TYPES: dict[str, type | tuple[type, ...]] = {
    **dict.fromkeys(("run_id", "case_id", "case_sha", "kind", "stratum"), str),
    **dict.fromkeys(("arm", "status", "build"), str),
    "deadline": bool,
    "usage": dict,
    "facts": dict,
    "engine": (dict, type(None)),
}
# What `correct` can be for each way a run can end.
_CORRECT = {
    "ok": (True, False),
    "no_answer": (False,),
    "transport": (None,),
    "not_measured": (None,),
}
LOOK_FIELDS = frozenset(
    "before before_correct said said_correct asked_for_more refuted full_price_usd "
    "cost_usd".split()
)
MAX_NUMBER = 99  # of a repeat or an attempt. More is a damaged line, not patience


class BadCase(ValueError):
    pass


class BadResults(ValueError):
    """A results file that is not what the runner writes. The message names the file
    and the line, never the case: the file can be a sealed one."""


def _need(ok: Any, case_id: Any, what: str) -> None:
    if not ok:
        raise BadCase(f"{case_id}: {what}")


def check_case(case: dict[str, Any]) -> None:
    """Every field of FORMAT.md, section 1. A bad case stops the run before it costs."""
    name = case.get("id")
    kind = case.get("kind")
    _need(kind in ("judge", "chat"), name, "kind is judge or chat")
    _need(isinstance(name, str) and name.startswith(f"{kind}-"), name, "bad id")
    _need(isinstance(case.get("stratum"), str) and case["stratum"], name, "no stratum")
    _need(isinstance(case.get("licence"), str) and case["licence"], name, "no licence")
    _need(isinstance(case.get("inputs"), dict), name, "inputs is no object")
    _need(isinstance(case.get("truth"), dict), name, "truth is no object")
    truth: dict[str, Any] = case["truth"]
    known = {"id", "kind", "stratum", "inputs", "truth", "licence"}
    extra = set(case) - known - {"group", "source", "note"}
    _need(not extra, name, f"unknown fields {sorted(extra)}")
    if kind == "chat":
        _need(truth.get("type") == "solved", name, "the truth of a chat is `solved`")
        return

    inputs = case["inputs"]
    output_type = inputs.get("output_type")
    _need(output_type in OUTPUT_TYPES, name, f"output_type {output_type!r}")
    _need(truth.get("type") == OUTPUT_TYPES[output_type], name, "truth of another type")
    prompt = inputs.get("rule_prompt")
    _need(isinstance(prompt, str) and prompt.strip(), name, "no rule_prompt")
    values, media = inputs.get("values"), inputs.get("media") or {}
    _need(isinstance(values, dict), name, "values is no object")
    _need(all(isinstance(v, str) for v in values.values()), name, "a value is no text")
    for place in (*values, *media):
        _need(
            "{{" + place + "}}" in prompt, name, f"{{{{{place}}}}} is not in the prompt"
        )
    value = truth.get("value")
    if truth["type"] == "pass_fail":
        _need(value in ("Pass", "Fail"), name, f"truth {value!r}")
    elif truth["type"] == "score":
        _need(isinstance(value, (int, float)) and 0 <= value <= 1, name, "bad score")
        _need(truth.get("tolerance", -1) >= 0, name, "no tolerance")
        _need(truth.get("levels", 0) >= 2, name, "no levels")
    else:
        choices = inputs.get("choices") or []
        _need(len(choices) >= 2, name, "fewer than two choices")
        _need(
            not any(_same_choice(a, b) for a, b in combinations(choices, 2)),
            name,
            "two choices are the same for the product",
        )
        right: list[str] = value or []
        _need(right and set(right) <= set(choices), name, "the truth is no choice")
        _need(len(right) == 1 or inputs.get("multi_choice"), name, "several answers")


def _read(path: str | Path) -> list[dict[str, Any]]:
    with Path(path).open(encoding="utf-8") as lines:
        return [json.loads(line) for line in lines if line.strip()]


def load_cases(*paths: str | Path) -> list[dict[str, Any]]:
    cases = [case for path in paths for case in _read(path)]
    seen: set[str] = set()
    for case in cases:
        check_case(case)
        _need(case["id"] not in seen, case["id"], "used twice")
        seen.add(case["id"])
    return cases


def _is_number(value: Any, least: float = 0, most: float = float("inf")) -> bool:
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and least <= value <= most
        and value != float("inf")
    )


def _fault_of(line: Any, case: dict[str, Any] | None, cases_known: bool) -> str | None:
    """What is wrong with one result, or None."""
    if not isinstance(line, dict):
        return "this is no object"
    if missing := RESULT_FIELDS - set(line):
        return f"the fields {sorted(missing)} are missing"
    for name, kinds in _RESULT_TYPES.items():
        if not isinstance(line[name], kinds):
            return f"{name} is of the wrong type"
    arm, repeat, attempt = line["arm"], line["repeat"], line["attempt"]
    if arm not in ARMS:
        return f"there is no arm {arm!r}, only {', '.join(ARMS)}"
    if not (isinstance(repeat, int) and _is_number(repeat, 0, MAX_NUMBER)):
        return f"repeat {repeat!r} is no whole number from 0 to {MAX_NUMBER}"
    if not (isinstance(attempt, int) and _is_number(attempt, 1, MAX_NUMBER)):
        return f"attempt {attempt!r} is no whole number from 1 to {MAX_NUMBER}"
    if line["run_id"] != f"{line['case_id']}.{arm}.r{repeat}.a{attempt}":
        return "run_id does not fit case_id, arm, repeat and attempt"
    status = line["status"]
    if status not in _CORRECT:
        return f"there is no status {status!r}"
    if not any(line["correct"] is value for value in _CORRECT[status]):
        return f"correct is {line['correct']!r}, which does not fit {status}"
    if (line["answer"] is None) == (status == "ok"):
        return f"the answer does not fit {status}"
    spent = (line["seconds"], line["held_seconds"], *line["usage"].values())
    if "cost_usd" not in line["usage"] or not all(map(_is_number, spent)):
        return "a time, a cost or a count of tokens is no number from 0 up"
    look = (line["engine"] or {}).get("second_look")
    if look is not None and (
        not isinstance(look, dict) or (absent := LOOK_FIELDS - set(look))
    ):
        return f"the second look has no {sorted(absent) if look else 'fields'}"
    if not cases_known:
        return None
    if case is None:
        return "there is no case for it"
    if line["case_sha"] != fingerprint(case):
        return "the case has changed since the run"
    if (line["kind"], line["stratum"]) != (case["kind"], case["stratum"]):
        return "kind or stratum is not the one of the case"
    if case["truth"]["type"] != "solved" and status == "ok":
        # The stored flag is a convenience. The case decides.
        if line["correct"] != is_right(case["truth"], line["answer"]):
            return "correct does not fit the answer"
    return None


def check_results(
    lines: Sequence[Any],
    cases: Iterable[dict[str, Any]] | None = None,
    places: Sequence[str] | None = None,
) -> None:
    """Refuse everything that the runner would not have written. A benchmark that
    leaves out what it does not understand can be made to say anything."""
    known: Mapping[str, dict[str, Any]] = {case["id"]: case for case in cases or ()}
    first: dict[str, str] = {}
    for number, line in enumerate(lines, 1):
        place = places[number - 1] if places else f"result {number}"
        # As text, because a damaged line can hold anything there.
        case = known.get(str(line.get("case_id"))) if isinstance(line, dict) else None
        if fault := _fault_of(line, case, cases is not None):
            raise BadResults(f"{place}: {fault}")
        if line["run_id"] in first:
            raise BadResults(f"{place}: the same run is in {first[line['run_id']]}")
        first[line["run_id"]] = place


def _result_lines(path: Path) -> list[tuple[str, Any]]:
    """Each line with its place. The last one can be cut when a run was killed."""
    *whole, rest = path.read_bytes().split(b"\n")
    found = []
    for number, text in enumerate([*whole, rest], 1):
        if not text.strip():
            continue
        place = f"{path}:{number}"
        try:
            found.append((place, json.loads(text)))
        except ValueError:
            # A line is written with its end, so only one without it was cut.
            if number <= len(whole):
                raise BadResults(f"{place}: this is no JSON") from None
            print(f"{place}: cut off in the middle, left out", file=sys.stderr)  # noqa: T201 - a command line tool
    return found


def load_results(
    *paths: str | Path, cases: Iterable[dict[str, Any]] | None = None
) -> list[dict[str, Any]]:
    """The checked lines of all files together. With ``cases`` every line must belong
    to one of them."""
    found = [
        entry
        for path in map(Path, paths)
        if path.exists()
        for entry in _result_lines(path)
    ]
    lines = [line for _, line in found]
    check_results(lines, cases, [place for place, _ in found])
    return lines


def mend_end(path: str | Path) -> None:
    """Before a killed run goes on: the next line must not be written onto the rest of
    the one that was cut."""
    path = Path(path)
    if not path.exists() or (body := path.read_bytes()).endswith(b"\n") or not body:
        return
    start = body.rfind(b"\n") + 1
    try:
        json.loads(body[start:])
    except ValueError:
        with path.open("r+b") as file:
            file.truncate(start)
    else:
        with path.open("ab") as file:
            file.write(b"\n")


def append_line(path: str | Path, line: dict[str, Any]) -> None:
    with Path(path).open("a", encoding="utf-8") as out:
        out.write(json.dumps(line, ensure_ascii=False, sort_keys=True) + "\n")


def fingerprint(case: dict[str, Any]) -> str:
    """A result belongs to exactly this case, not to a later one with the same id."""
    text = json.dumps(case, ensure_ascii=False, sort_keys=True)
    return hashlib.sha256(text.encode()).hexdigest()[:12]


# ── Answers ──


def _same_choice(one: Any, other: Any) -> bool:
    """Asked of the function with which the product accepts an answer. What it stores as
    the same choice may not be right here and wrong there."""
    from agentic_eval.core.utils.eval_judge import is_valid_choices_result

    return is_valid_choices_result(one, [other])


def answer_label(
    truth: dict[str, Any], answer: Any, choices: Sequence[str] = ()
) -> str | None:
    """The answer as one word for the agreement tables, None when there is none. A
    choice gets the name it has in ``choices``, however the judge has written it."""
    if answer is None:
        return None
    kind = truth["type"]
    if kind == "pass_fail":
        return _WORDS.get(str(answer).strip().lower())
    if kind == "score":
        score = _number(answer)
        if score is None:
            return None
        steps = truth["levels"] - 1
        # Half a step up, not Python's rounding to the even step.
        return str(int(min(1.0, max(0.0, score)) * steps + 0.5))
    if kind == "choice":
        items = answer if isinstance(answer, (list, tuple, set)) else [answer]
        names = [*choices, *truth["value"]]
        found = {
            next((n for n in names if _same_choice(item, n)), str(item).strip())
            for item in items
        }
        return " + ".join(sorted(found)) or None
    return None


def truth_label(truth: dict[str, Any]) -> str | None:
    return answer_label(truth, truth.get("value"))


def is_right(truth: dict[str, Any], answer: Any) -> bool:
    if truth["type"] == "score":
        score = _number(answer)
        # Without the small margin 0.875 - 0.75 would depend on binary fractions.
        return (
            score is not None
            and abs(score - truth["value"]) <= truth["tolerance"] + 1e-9
        )
    label = answer_label(truth, answer)
    return label is not None and label == truth_label(truth)


def _number(value: Any) -> float | None:
    if isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if number == number and abs(number) != float("inf") else None


# ── The sealed set ──


def is_sealed(path: str | Path) -> bool:
    """Whether a file lies in the sealed folder. Only totals may be shown for it."""
    folder = os.environ.get(SEALED_DIR)
    if not folder:
        return False
    return Path(path).resolve().is_relative_to(Path(folder).resolve())


def shared_sources(
    one: Iterable[dict[str, Any]], other: Iterable[dict[str, Any]]
) -> set[tuple[str, str]]:
    """Sources that both sets use. A sealed set must share none with development."""

    def of(cases: Iterable[dict[str, Any]]) -> set[tuple[str, str]]:
        return {
            (case["source"]["name"], case["source"]["ref"])
            for case in cases
            if case.get("source")
        }

    return of(one) & of(other)
