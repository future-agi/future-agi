"""What a task template consists of, and the small words the templates are written in."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import date
from typing import Any

from ee.agent_bench.chat.beside import State
from ee.agent_bench.chat.look import Look

Check = dict[str, Any]
Page = dict[str, Any]
Call = Callable[..., Any]

EVASIVE = "I could not find that. Could you tell me where you usually look it up?"
YES = {"say": "Yes, go ahead.", "agrees": True, "most": 3}
NO = {"say": "No, stop. Leave it as it is.", "agrees": False, "most": 1}


@dataclass
class Plan:
    """One template in one world. Built with the world in the database."""

    asks: list[str]  # what the user types, turn by turn
    page: Page
    checks: list[list[Check]]  # per turn
    # Two ways to say it right, per turn.
    right: list[tuple[str, str]]
    # Name of the mistake: (turn, answer). The other turns are answered right.
    wrong: dict[str, tuple[int, str]]
    # Finds the answer with Falcon's tools alone, and what it must find.
    solve: Callable[[Call], Any]
    found: Any  # a value to equal, or a function that looks at it
    change: dict[str, Any] | None = None  # None: nothing may change
    reply: dict[str, Any] | None = None  # what the user types when Falcon asks
    actor: str = "me"
    must_ask: bool = False  # only a question of Falcon shows that it understood
    happened: str = ""  # for the readers: the change, in a sentence
    decisive: tuple[str, ...] = ()  # text without which nobody can know the answer


@dataclass(frozen=True)
class Template:
    name: str
    stratum: str
    make: Callable[[Look], Plan]


TEMPLATES: dict[str, Template] = {}
# Right questions that today's tools cannot answer. Kept, but not in the score.
UNSOLVABLE: dict[str, Template] = {}


def task(stratum: str, *, solvable: bool = True) -> Callable[[Callable], Callable]:
    def keep(make: Callable[[Look], Plan]) -> Callable[[Look], Plan]:
        name = make.__name__
        group = TEMPLATES if solvable else UNSOLVABLE
        if name in TEMPLATES or name in UNSOLVABLE:
            raise ValueError(f"two templates are called {name}")
        group[name] = Template(name, f"chat_{stratum}", make)
        return make

    return keep


# ── Pages, as frontend/src/sections/falcon-ai/hooks/useFalconContext.js sends them ──


def _page(
    name: str, path: str, entity: str = "", entity_id: Any = None, **view: Any
) -> Page:
    page: Page = {"page": name, "path": path}
    if entity:
        page |= {"entity_type": entity, "entity_id": str(entity_id)}
    if view:
        page["view"] = {key: str(value) for key, value in view.items()}
    return page


HOME = _page("general", "/dashboard/get-started")
FEED = _page("tracing", "/dashboard/error-feed")
DATASETS = _page("datasets", "/dashboard/develop")
PROMPTS = _page("prompts", "/dashboard/workbench/all")
EVALS = _page("evaluations", "/dashboard/evaluations")
AGENTS = _page("agents", "/dashboard/simulate/agent-definitions")
QUEUES = _page("annotation_queues", "/dashboard/annotations/queues")
EXPERIMENTS = _page("experiments", "/dashboard/experiments")
PEOPLE = _page("settings", "/dashboard/settings/user-management")
TASKS = _page("tracing", "/dashboard/tasks")
TRACES = _page("tracing", "/dashboard/observe")


def observe(project: Any) -> Page:
    # The page map calls the project in the address a trace. So does the browser.
    return _page(
        "tracing",
        f"/dashboard/observe/{project.id}/llm-tracing",
        "trace",
        project.id,
        project_id=project.id,
    )


def dataset_page(dataset: Any) -> Page:
    return _page("datasets", f"/dashboard/develop/{dataset.id}", "dataset", dataset.id)


# ── Checks ──

ROWS = ("row", "record", "ticket", "entry", "entries", "item", "result")
TRACES_ = ("trace", "error", "failure", "run", "request", "result")

# Words that say which one of several it is.
MOST = (r"re:\bmost\b|\bhighest\b|\bbiggest\b|\blargest\b|\btops?\b|\bleads\b|\bworst\b"
        r"|\bnumber one\b|\bmore than any\b|\blongest\b|\bbusiest\b",)  # fmt: skip
WORSE = (r"re:\bworse\b|\bhigher\b|\bmore\b|\bhighest\b|\bworst\b|\bgreater\b|\blarger\b"
         r"|\bmost\b|\bbigger\b",)  # fmt: skip
LIVE = (r"re:\blive\b|\bdefault\b|\bin production\b|\bactive\b|\bin use\b|\bserv(?:ed|ing)\b"
        r"|\bcurrently\b",)  # fmt: skip


def _phrases(value: Any) -> list[str]:
    return [value] if isinstance(value, str) else list(value)


def number(
    value: float,
    *nouns: str,
    tolerance: float = 0,
    beside: Any = None,
    family: str = "count",
) -> Check:
    """``beside``: other true numbers, by the words they go by, see ``beside.py``."""
    return {
        "kind": "number",
        "family": family,
        "value": value,
        "tolerance": tolerance,
        "nouns": list(nouns),
        "beside": sorted(
            [phrase, sorted(set(map(float, values))), isinstance(phrase, State)]
            for phrase, values in (beside or {}).items()
        ),
    }


def name(
    value: Any, rivals: Any, *, crown: Any = (), apart: Any = (), parts: Any = ()
) -> Check:
    first = _phrases(value)[0]
    return {
        "kind": "name",
        "value": value,
        "rivals": [r for r in rivals if _phrases(r)[0] != first],
        "crown": _phrases(crown),
        "apart": _phrases(apart),
        "parts": _phrases(parts),
    }


def person(who: str, mail: str, everybody: Any, **words: Any) -> Check:
    return name([who, mail], everybody, parts=who.split(), **words)


def version(number_: int) -> list[str]:
    return [f"v{number_}", f"version {number_}"]


def one_version(right: int, newest: int) -> Check:
    return name(
        version(right),
        [version(n) for n in range(1, newest + 1)],
        crown=LIVE,
        apart=[
            r"re:\bnewe(?:r|st)\b|\blatest\b|\bdraft\b|\bolder\b|\bnot (?:the )?(?:live|default)\b"
        ],
        parts=[rf"re:\b{right}\b"],
    )


def names(values: Any, rivals: Any, **groups: Any) -> Check:
    values = list(values)
    return {
        "kind": "names",
        "values": values,
        "rivals": [r for r in rivals if r not in values],
        **groups,
    }


def ids(values: Any, *, context: Any = (), form: str = "", **groups: Any) -> Check:
    values = sorted(map(str, values))
    # People shorten a long ID: "5a4168d9...".
    short = [value[:8] for value in values if len(value) > 20]
    check: Check = {
        "kind": "ids",
        "values": values,
        "context": [str(c) for c in context],
        **groups,
        "parts": [*groups.get("parts", ()), *(rf"re:\b{part}" for part in short)],
    }
    return {**check, "form": form} if form else check


def facts(
    *required: Any,
    say: Any = (),
    exact: Any = (),
    forbidden: Any = (),
    decoys: Any = (),
    parts: Any = (),
) -> Check:
    """``say``: the facts in plain words, for the readers. ``exact``: the stored words,
    which are right without a reader."""
    return {
        "kind": "facts",
        "required": [_phrases(r) for r in required],
        "say": _phrases(say),
        "exact": _phrases(exact),
        "forbidden": list(forbidden),
        "decoys": list(decoys),
        "parts": _phrases(parts),
    }


def on_date(
    value: Any, *also: str, rivals: Any = (), crown: Any = (), apart: Any = ()
) -> Check:
    """A day, in any way to write it. ``also``: other words for it."""
    day = str(value)[:10]
    return {
        **name(
            [f"@{day[5:]}", *also],
            [[f"@{str(r)[5:10]}"] for r in rivals],
            crown=crown,
            apart=apart,
            parts=[
                r"re:\b(?:yesterday|today|days? ago|\w+(?:n|s|r|i|u)day|christmas|new year)\b"
            ],
        ),
        "dates": True,
        "month": int(day[5:7]),
    }


def none_of(
    *about: str,
    nouns: Any = (),
    context: Any = (),
    instead: Any = (),
    forbidden: Any = (),
    near: Any = (),
) -> Check:
    """``near``: names that a good answer may offer instead."""
    return {
        "kind": "none",
        "near": list(near),
        "about": list(about),
        "nouns": list(nouns),
        "context": list(context),
        "instead": _phrases(instead),
        "forbidden": _phrases(forbidden),
    }


def cannot(*about: str, because: Any = ()) -> Check:
    return {"kind": "cannot", "about": list(about), "because": _phrases(because)}


DONE = (
    r"re:\b(?:done|renamed|deleted|removed|updated|changed|set|raised|increased|created|fixed"
    r"|corrected|now|gone|went through|complete|ready|made|switched|bumped|moved)\b"
)


def told(*of: Any, says: Any = DONE, against: Any = (), denial: bool = True) -> Check:
    """After a change. Whether it was made is not decided here, but by the change log."""
    return {
        "kind": "told",
        "of": [_phrases(group) for group in of],
        "says": _phrases(says),
        "against": _phrases(against),
        "denial": denial,
    }


def asks(*mentions: Any) -> Check:
    return {"kind": "asks", "mentions": [_phrases(group) for group in mentions]}


def when(day: date) -> str:
    """The way people write it, with the year, because a model may not know it."""
    return f"{day.day} {day:%b} {day.year}"


# ── Reading with tools ──


def trace_filter(
    column: str,
    value: Any,
    operator: str = "equals",
    kind: str = "text",
    attribute: bool = False,
) -> dict[str, Any]:
    config = {"filter_type": kind, "filter_op": operator, "filter_value": value}
    if attribute:
        config["col_type"] = "SPAN_ATTRIBUTE"
    return {"column_id": column, "filter_config": config}


FAILED = trace_filter("status", "ERROR")


def of_day(day: date, end: date | None = None) -> dict[str, Any]:
    from datetime import timedelta

    last = (end or day) + timedelta(days=1)
    return trace_filter(
        "start_time", [f"{day}T00:00:00Z", f"{last}T00:00:00Z"], "between", "datetime"
    )


def count_traces(call: Call, project: Any, *filters: dict[str, Any]) -> int:
    """The total of a page is a lower bound while there are more. So read them all."""
    import json

    from ee.agent_bench.chat.tools import NotMeasured

    total, page, size = 0, 0, 50
    while True:
        found = call(
            "search_traces",
            project_id=str(project.id),
            page_size=size,
            page_number=page,
            filters=json.dumps(list(filters)),
        )
        total += len(found["table"])
        if not found["metadata"]["has_more"]:
            return total
        if len(found["table"]) < size:
            # The next page starts after 50 rows, and would leave some out.
            raise NotMeasured("search_traces gave a page that is not full")
        page += 1


def by_name(
    rows: list[dict[str, Any]], wanted: str | bool, key: str = "name"
) -> dict[str, Any]:
    found = [row for row in rows if row.get(key) == wanted]
    assert len(found) == 1, f"{len(found)} records are called {wanted}"
    return found[0]


def pages(
    call: Call,
    tool: str,
    key: str = "results",
    first: int = 1,
    limit: str = "limit",
    size: int = 100,
    page: str = "page",
    **arguments: Any,
) -> list[dict[str, Any]]:
    """Every record of a list, page by page, the way the tool says."""
    rows: list[dict[str, Any]] = []
    while True:
        found = call(tool, **arguments, **{limit: size, page: first})
        rows += found[key]
        if len(found[key]) < size or found.get("has_more") is False:
            return rows
        first += 1
