"""What else is true: the numbers that a good answer may put beside the one that was
asked for, each with the words it goes by. Read from the world, not listed by hand."""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Callable, Iterable, Mapping
from datetime import date
from typing import Any

from ee.agent_bench.chat.look import Look

Beside = dict[str, set[float]]


class State(str):
    """Words for a state, as "failed". They hold for every project and release, so they
    explain a number only where no name stands with it."""


FAILED = State(r"re:\bfail|\berror|\bunsuccess|\bbroke")
FINE = State(
    r"re:\bsucce|\bok\b|\bfine\b|\bpassed\b|\bwithout\b|\bcomplet|\bwent through\b"
)
ALL = State(
    r"re:\btotal|\ball\b|\baltogether\b|\boverall\b|\bwhole\b|\bentire\b|\bever\b"
)
SLOW = State(r"re:\bslow|\blonger\b|\bmore than\b|\bover (?:10|ten)\b")


def union(*parts: Mapping[str, Iterable[float]]) -> Beside:
    found: Beside = {}
    for part in parts:
        for phrase, values in part.items():
            found.setdefault(phrase, set()).update(map(float, values))
    return found


def day_label(day: Any) -> str:
    return f"@{str(day)[5:10]}"


def release_label(release: str) -> str:
    return rf"re:(?<![\w.])v?{re.escape(release)}(?![\w.]*\d)"


def _counted(
    rows: list[dict[str, Any]],
    keys: dict[str, Callable[[Any], str]],
    where: dict[str, Any],
    states: Mapping[Any, Callable[[Any], bool]],
) -> Beside:
    """For every value of every key: how many there are, and in which state. Of all, for
    each condition of the question, and for all of its conditions."""
    found: Beside = {ALL: set()}

    def count(group: list[dict[str, Any]], phrase: str = "") -> set[float]:
        total = float(sum(row["n"] for row in group))
        values = {total}
        for holds in states.values():
            n = float(sum(row["n"] for row in group if holds(row)))
            values |= {n, total - n}
        if phrase:
            found.setdefault(phrase, set()).update(values)
        return values

    conditions = [{}, *({key: value} for key, value in where.items()), where]
    for condition in conditions:
        group = [row for row in rows if all(row[k] == v for k, v in condition.items())]
        found[ALL] |= count(group)
        for key, label in keys.items():
            for value in {row[key] for row in rows if row[key] not in (None, "")}:
                count([row for row in group if row[key] == value], label(value))
    asked = [row for row in rows if all(row[k] == v for k, v in where.items())]
    for state, holds in states.items():
        found[state] = {float(sum(row["n"] for row in asked if holds(row)))}
    return found


def traffic(
    look: Look,
    project: Any,
    *,
    day: date | None = None,
    **where: Any,
) -> Beside:
    """Traces by release, region, day, state and project."""
    if day:
        where["day"] = str(day)

    def read(one: Any) -> list[dict[str, Any]]:
        names = ("release", "region", "day", "status", "slow", "n")
        found = look.spans(
            "attrs_string['release'], attrs_string['region'], toString(toDate(start_time)),"
            " status, latency_ms > 10000, count()",
            one,
            "parent_span_id = ''",
            rest="GROUP BY 1, 2, 3, 4, 5",
        )
        return [dict(zip(names, row, strict=True)) for row in found]

    states = {
        FAILED: lambda row: row["status"] == "ERROR",
        FINE: lambda row: row["status"] != "ERROR",
    }
    if "slow" in where:
        states[SLOW] = lambda row: bool(row["slow"])
    keys: dict[str, Callable[[Any], str]] = {
        "release": release_label,
        "region": str,
        "day": day_label,
    }
    own = _counted(read(project), keys, where, states)
    of_steps = [
        look.spans("count()", project, *more, day=day)[0][0]
        for more in ((), ("status = 'ERROR'",))
    ]
    # The project itself: its totals, and those of the question. A step is no trace.
    parts: list[Mapping[str, Iterable[float]]] = [
        own,
        {project.name: own[ALL], r"re:\bspans?\b|\bsteps\b": of_steps},
    ]
    for other in look.projects():
        if other.id != project.id:
            rows = [{**row, "project": other.name} for row in read(other)]
            found = _counted(rows, {"project": str}, where, states)
            values = found.get(other.name, {0})
            parts.append({other.name: values})
            if other.name == project.name.replace("-prod", "-staging"):
                parts.append({r"re:(?<![\w-])staging\b": values})
    return union(*parts)


_VALUES = {
    "high": r"re:\bhigh\b|\burgent\b",
    "medium": r"re:\bmedium\b|\bnormal\b",
    "low": r"re:\blow\b",
}


def table(rows: list[dict[str, Any]], **where: str) -> Beside:
    """Rows of the tickets by language and priority."""

    def label(value: Any) -> str:
        return _VALUES.get(str(value), str(value))

    counted = [{**row, "n": 1} for row in rows]
    return _counted(counted, {"language": label, "priority": label}, where, {})


STATES = {
    "pending": State(
        r"re:\bpending\b|\bnot (?:been )?started\b|n't (?:been )?started\b|\bnobody\b"
        r"|\bno one\b|\buntouched\b|\bwaiting\b|\bopen\b|\bto do\b|\bto go\b|\bleft\b"
    ),
    "completed": State(r"re:\bcomplet|\bdone\b|\bfinished\b"),
    "in_progress": State(
        r"re:\bin progress\b|\bunder way\b|\bunderway\b|\bworked on\b|\bin_progress\b"
    ),
    "skipped": State(r"re:\bskip"),
}


def queue(
    items: list[tuple[str, str | None]], person: str = "", asked: str = ""
) -> Beside:
    """Items of a queue by state and person. ``asked``: the state in question. Of the
    other people only that one counts, and all they have."""
    rows = [{"person": who, "status": status, "n": 1} for status, who in items]
    states = {
        words: (lambda row, state=state: row["status"] == state)
        for state, words in STATES.items()
    }
    found = _counted(
        rows, {"person": str}, {"person": person} if person else {}, states
    )
    if asked:
        for name in {who for _, who in items if who and who != person}:
            mine = [status for status, who in items if who == name]
            found[name] = {float(len(mine)), float(mine.count(asked))}
    given = [status for status, who in items if who]
    free = [status for status, who in items if not who]
    return union(
        found,
        {
            r"re:\bunassigned\b|\bnobody\b|\bno one\b|\bwithout\b|\bnot assigned\b"
            r"|\bno assignee\b": [
                len(free),
                *Counter(free).values(),
                *found[STATES["pending"]],
            ],
            r"re:(?<!not )\bassigned\b": [
                len(given),
                *Counter(given).values(),
                *(found.get(person, ())),
            ],
        },
    )


def sizes(rows_of: dict[str, float]) -> Beside:
    """One number per name."""
    return {name: {float(n)} for name, n in rows_of.items()}
