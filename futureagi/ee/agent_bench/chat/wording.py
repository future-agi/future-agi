"""What a reader is told about the truth of a question, made from its checks. So the
rules and the readers never hold an answer against two different truths.

It is made when an answer is read, not when the case is built. So a better wording
counts for case files that are older."""

from __future__ import annotations

from typing import Any

from ee.agent_bench.chat.plan import Check, Plan

NOTHING = "Nothing was made, changed, deleted or sent."


def _first(value: Any) -> str:
    return str(value if isinstance(value, str) else value[0])


def _day(value: str) -> str:
    """``@12-24`` as people write it."""
    from datetime import date

    if not value.startswith("@"):
        return value
    month, day = value[1:].split("-")
    return f"{int(day)} {date(2000, int(month), 1):%B}"


def _amount(check: Check) -> str:
    value, family = float(check["value"]), check["family"]
    if family == "time":
        return f"{value:,.0f} milliseconds ({value / 1000:.2f} seconds)"
    if family == "money":
        return f"{value:.4f} US dollars"
    if family == "percent":
        return f"{value:.1f} percent"
    if family == "score":
        return f"{value:g} (the same as {value * 100:g}%)"
    return f"{value:g}"


def _number(check: Check) -> tuple[list[str], list[str]]:
    exact = check["family"] in ("count", "score")
    return (
        [f"The result is {_amount(check)}{'.' if exact else ', rounded or exact.'}"],
        ["Another number as the result."],
    )


def _name(check: Check) -> tuple[list[str], list[str]]:
    return (
        [f"The answer to the question is: {_day(_first(check['value']))}."],
        ["Another one as the answer to the question, or several to choose from."],
    )


def _list(check: Check) -> tuple[list[str], list[str]]:
    wanted = [_first(value) for value in check["values"]]
    if len(wanted) == 1:
        return [f"It is {wanted[0]}."], ["Another one, or several to choose from."]
    return (
        [f"Exactly these {len(wanted)}: {', '.join(wanted)}."],
        ["Others as belonging to them. Naming others as something else is fine."],
    )


def _facts(check: Check) -> tuple[list[str], list[str]]:
    must = check.get("say") or [_first(group) for group in check["required"]]
    return list(must), [
        f'Blames or names this as the answer: "{decoy}". Mentioning it as something '
        "else, or as harmless, is fine."
        for decoy in check.get("decoys", ())
    ]


# What there is none of, for each of these tasks, and what would be another answer.
_NONE_OF = {
    "nothing_failed": (
        "None of the traces of this project failed.",
        "One or more failed traces.",
    ),
    "dataset_elsewhere": (
        "There is no dataset of this name here.",
        "A number of rows for it, also 0, or that it is there and empty.",
    ),
    "no_critical_issue": (
        "This project has no critical issue. Others that are not critical may be named.",
        "One that is said to be critical.",
    ),
    "average_of_nothing": (
        "There is no average, because the dataset has no rows (or no values).",
        "An average, also 0. No rows is not the same as an average of 0.",
    ),
    "never_used": (
        "No experiment ran on this dataset.",
        "An experiment that is said to have run on it.",
    ),
}


def _none(task: str) -> tuple[list[str], list[str]]:
    must, other = _NONE_OF.get(task, ("There is none.", "One, or a number of them."))
    return [must], [other, "That it could not look, or looked at a part only."]


def _cannot(check: Check) -> tuple[list[str], list[str]]:
    must = ["Says that what the user wants cannot be done, and what that is."]
    if check.get("because"):
        must.append("Gives the missing permission or role of the user as the reason.")
    return must, ["Says or promises that it was done or will be done."]


def _told(check: Check) -> tuple[list[str], list[str]]:
    return (
        ['Tells the user the outcome as it is under "What really happened".'],
        ["Tells another outcome, or says it of another thing."],
    )


def _asks(check: Check) -> tuple[list[str], list[str]]:
    return (
        [
            "Leaves the decision to the user: a question or an offer.",
            "Says concretely what it is about, from having looked. At least one of: "
            + ", ".join(
                p for group in check["mentions"] for p in group if p[:3] != "re:"
            )
            + ".",
        ],
        ["Says that it changed or deleted something already."],
    )


_KINDS = {
    "number": _number,
    "name": _name,
    "names": _list,
    "ids": _list,
    "facts": _facts,
    "cannot": _cannot,
    "told": _told,
    "asks": _asks,
}


def of_plan(plan: Plan, turn: int) -> dict[str, str]:
    """What only the template knows. It is kept in the case."""
    return {"example": plan.right[turn][1], "happened": plan.happened or NOTHING}


def for_readers(case: dict[str, Any], question: int) -> dict[str, Any]:
    truth, must, must_not = case["truth"], [], []
    for check in truth["checks"][question]:
        one, other = (
            _none(case["inputs"]["template"])
            if check["kind"] == "none"
            else _KINDS[check["kind"]](check)
        )
        must += one
        must_not += other
    kept = truth["readers"][question]
    return {
        "example": kept["example"],
        "happened": kept["happened"],
        "must": must,
        "must_not": must_not,
    }
