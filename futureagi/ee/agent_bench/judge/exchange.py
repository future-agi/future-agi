"""Which cases stay after blind readers have read them, and what takes the place of the
others. The same for the development set and for a sealed one.

    python -m ee.agent_bench.judge.exchange --cases <set> --spares <files> --key <files>
        --answers <files> --out <new set>

A case stays when no reader is against its label and not all of its readers call it
unclear. It leaves otherwise, and a case of the same source, stratum and label that was
read as well and stays takes its place. A label is never turned round. Nothing is written
as long as one place is empty.

Key: JSON, the name that the readers saw to ``{"case_id", "case_sha"}``. Answers: JSONL,
``{"id", "answer", "clear", "reason"}``, each file with one reading of a case at most.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
from collections import Counter, defaultdict
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ee.agent_bench.cases import (
    answer_label,
    fingerprint,
    is_right,
    load_cases,
    truth_label,
)

Case = dict[str, Any]
Kind = tuple[str, str, tuple[str, ...]]  # source, stratum, labels

# So many readers a case needs. The other strata ask for taste and keep the labels that
# people gave.
READINGS_NEEDED = {
    **dict.fromkeys(("agent_trajectory", "deep_evidence", "grounding"), 2),
    **dict.fromkeys(("image_claims", "content_safety", "correct_answer_choice"), 1),
}
# Two cases that make sense only together. They stay or leave together.
IN_PAIRS = ("deep_evidence", "correct_answer_choice")


class BadReadings(ValueError):
    """Answers that cannot be counted as they are."""


@dataclass(frozen=True)
class Reading:
    right: bool  # the reader gave the answer of the label
    clear: bool


def stays(readings: Sequence[Reading]) -> bool:
    return all(one.right for one in readings) and any(one.clear for one in readings)


def _is_read(case: Case, readings: Mapping[str, list[Reading]]) -> bool:
    return len(readings.get(case["id"], ())) >= READINGS_NEEDED.get(case["stratum"], 0)


def may_stay(case: Case, readings: Mapping[str, list[Reading]]) -> bool:
    """For a case that was read by as many as it needs."""
    of_case = readings.get(case["id"], [])
    return stays(of_case) if of_case else case["stratum"] not in READINGS_NEEDED


def load_readings(
    keys: Iterable[Path], answers: Iterable[Path], cases: Iterable[Case]
) -> dict[str, list[Reading]]:
    """The readings of each case by its ID. Whatever does not fit is a fault: an answer
    that is dropped in silence can decide whether a case stays."""
    case_of = {case["id"]: case for case in cases}
    named: dict[str, Case] = {}
    for path in keys:
        for name, entry in json.loads(path.read_text(encoding="utf-8")).items():
            case = case_of.get(entry["case_id"])
            if name in named or case is None:
                raise BadReadings(f"{path}: {name} is there twice or has no case")
            if entry["case_sha"] != fingerprint(case):
                raise BadReadings(f"{path}: {name} is not the case that was read")
            named[name] = case
    readings: defaultdict[str, list[Reading]] = defaultdict(list)
    for path in answers:
        seen: set[str] = set()
        for number, text in enumerate(path.read_text(encoding="utf-8").split("\n"), 1):
            if not text.strip():
                continue
            place = f"{path}:{number}"
            line = json.loads(text)
            name, answer, clear = (line.get(k) for k in ("id", "answer", "clear"))
            if name not in named:
                raise BadReadings(f"{place}: there is no case {name}")
            if name in seen:
                raise BadReadings(f"{place}: {name} was read before in this file")
            seen.add(name)
            case = named[name]
            choices = case["inputs"].get("choices") or ("Pass", "Fail")
            given = answer_label(case["truth"], answer, choices)
            if given not in {
                answer_label(case["truth"], choice, choices) for choice in choices
            }:
                raise BadReadings(f"{place}: {name} cannot be answered with {answer!r}")
            if not isinstance(clear, bool):
                raise BadReadings(f"{place}: `clear` of {name} is not true or false")
            readings[case["id"]].append(Reading(is_right(case["truth"], answer), clear))
    return dict(readings)


def _units(cases: Iterable[Case]) -> list[list[Case]]:
    """Single cases, and pairs where a stratum comes in pairs."""
    units: dict[str, list[Case]] = {}
    for case in cases:
        together = case["stratum"] in IN_PAIRS and case.get("group")
        units.setdefault(together or case["id"], []).append(case)
    return list(units.values())


def _kind(unit: list[Case]) -> Kind:
    labels = tuple(sorted(str(truth_label(case["truth"])) for case in unit))
    return unit[0]["source"]["name"], unit[0]["stratum"], labels


def _document(case: Case) -> tuple[str, str]:
    return case["source"]["name"], case["source"]["ref"]


def _alike(one: Case, other: Case) -> bool:
    """The same task too, where a source has several. Wished for, not needed."""
    return bool(
        (one.get("note") or {}).get("task_type")
        == (other.get("note") or {}).get("task_type")
    )


@dataclass(frozen=True)
class Exchange:
    cases: list[Case]  # the new set; the old one as long as something is missing
    moved: list[tuple[Case, Case]]  # (left, took its place)
    missing: Counter[Kind]


def exchange(
    cases: Sequence[Case],
    spares: Sequence[Case],
    readings: Mapping[str, list[Reading]],
) -> Exchange:
    if unread := [case for case in cases if not _is_read(case, readings)]:
        strata = ", ".join(sorted({case["stratum"] for case in unread}))
        raise BadReadings(f"{len(unread)} cases of {strata} lack a reader")
    leaving = [
        unit
        for unit in _units(cases)
        if not all(may_stay(case, readings) for case in unit)
    ]
    gone = {case["id"] for unit in leaving for case in unit}
    staying = {_document(case) for case in cases if case["id"] not in gone}
    offers: defaultdict[Kind, list[list[Case]]] = defaultdict(list)
    for unit in _units(spares):
        if (
            # A case that was read and leaves does not come back either.
            all(
                case["stratum"] in READINGS_NEEDED
                and _is_read(case, readings)
                and may_stay(case, readings)
                for case in unit
            )
            and _document(unit[0]) not in staying
        ):
            offers[_kind(unit)].append(unit)

    # One case per document. Two runs of one task of tau2 would be one case counted
    # twice, so a task that only one label can use has to be kept for it.
    place_of: dict[tuple[str, str], int] = {}  # document -> number of the empty place
    taken: dict[int, list[Case]] = {}

    def fill(place: int, tried: set[tuple[str, str]], alike: bool) -> bool:
        found = offers[_kind(leaving[place])]
        # A free one first: nobody has to move for it.
        for unit in sorted(found, key=lambda unit: _document(unit[0]) in place_of):
            document = _document(unit[0])
            if document in tried or (alike and not _alike(leaving[place][0], unit[0])):
                continue
            tried.add(document)
            if document not in place_of or fill(place_of[document], tried, alike):
                place_of[document] = place
                taken[place] = unit
                return True
        return False

    # First as many as possible with the same task, then the rest with any.
    for alike in (True, False):
        for place in range(len(leaving)):
            if place not in taken:
                fill(place, set(), alike)

    missing = Counter(
        _kind(unit) for place, unit in enumerate(leaving) if place not in taken
    )
    moved = []
    for place, unit in sorted(taken.items()):
        by_label = {truth_label(case["truth"]): case for case in unit}
        moved += [(old, by_label[truth_label(old["truth"])]) for old in leaving[place]]
    if missing:
        return Exchange(list(cases), moved, missing)
    new_of = {old["id"]: {**new, "id": old["id"]} for old, new in moved}
    return Exchange([new_of.get(case["id"], case) for case in cases], moved, missing)


def table(
    cases: Sequence[Case], spares: Sequence[Case], readings: dict[str, list[Reading]]
) -> list[str]:
    """What the readers found, by source and label, for SOURCES.md."""
    rows: defaultdict[tuple[str, str, str], Counter[str]] = defaultdict(Counter)
    for place, group in (("set", cases), ("spare", spares)):
        for case in group:
            of_case = readings.get(case["id"])
            if not of_case:
                continue
            row = rows[case["source"]["name"], str(truth_label(case["truth"])), place]
            row["read"] += 1
            row["against"] += any(not one.right for one in of_case)
            row["all against"] += all(not one.right for one in of_case)
            row["leave"] += not stays(of_case)
    names = ("read", "leave", "against", "all against")
    return [
        "| Source | Label | In the | Read | Leave | A reader against | All against |",
        "|" + "---|" * 7,
        *(
            f"| {' | '.join(key)} | {' | '.join(str(row[name]) for name in names)} |"
            for key, row in sorted(rows.items())
        ),
    ]


def main(arguments: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n\n")[0])
    parser.add_argument("--cases", type=Path, required=True)
    for name in ("--spares", "--key", "--answers"):
        parser.add_argument(name, type=Path, nargs="+", required=True)
    parser.add_argument("--out", type=Path, required=True)
    options = parser.parse_args(arguments)
    cases, spares = load_cases(options.cases), load_cases(*options.spares)
    try:
        readings = load_readings(options.key, options.answers, [*cases, *spares])
        done = exchange(cases, spares, readings)
    except BadReadings as fault:
        parser.error(str(fault))
    print("\n".join(table(cases, spares, readings)))  # noqa: T201 - a command line tool
    print(f"\n{len(done.moved)} cases exchanged, {sum(done.missing.values())} missing")  # noqa: T201 - a command line tool
    if done.missing:
        for (source, stratum, labels), count in sorted(done.missing.items()):
            print(f"  {count} of {source}, {stratum}, {' + '.join(labels)}")  # noqa: T201 - a command line tool
        print("No set was written.", file=sys.stderr)  # noqa: T201 - a command line tool
        return 1
    text = "".join(json.dumps(case, ensure_ascii=False) + "\n" for case in done.cases)
    options.out.write_text(text, encoding="utf-8")
    load_cases(options.out)
    print(f"{options.out}: {len(done.cases)} cases")  # noqa: T201 - a command line tool
    print("sha256", hashlib.sha256(text.encode()).hexdigest())  # noqa: T201 - a command line tool
    return 0


if __name__ == "__main__":
    sys.exit(main())
