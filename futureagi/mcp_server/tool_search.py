"""Find catalog tools by what a person wants to do.

The tool list a client gets by default is short (see ``surface.py``). Every other
tool is found here, by words, and then run by name. Plain word matching with a few
synonyms: no model call, no network, the same answer every time.

No Django import, so the benchmark can score the exact code that ships.
"""

from __future__ import annotations

import math
import re
from collections import Counter
from collections.abc import Collection, Iterable, Mapping
from typing import Any

DEFAULT_LIMIT = 6
MAX_LIMIT = 10
MAX_QUERY_CHARS = 400

_WORD = re.compile(r"[a-z0-9]+")
_STOP = frozenset(
    "a an and are as at be by can do does for from get give have how i in into is it "
    "its let list me my of on or our please show so some that the their them then "
    "there this those to us use using want was we what when where which who why will "
    "with you your tool tools futureagi future agi".split()
)
# What people say -> the word the catalog uses. Both are searched.
_SYNONYMS: Mapping[str, tuple[str, ...]] = {
    "bug": ("error",),
    "issue": ("error", "cluster"),
    "failure": ("error", "failed"),
    "crash": ("error",),
    "price": ("cost",),
    "spend": ("cost", "usage"),
    "money": ("cost",),
    "bill": ("usage", "cost"),
    "billing": ("usage", "cost"),
    "conversation": ("session",),
    "chat": ("session",),
    "log": ("request", "trace"),
    "metric": ("dashboard", "evaluation"),
    "chart": ("widget", "dashboard"),
    "graph": ("widget", "dashboard"),
    "judge": ("eval", "evaluation"),
    "evaluator": ("eval", "template"),
    "scorer": ("eval", "template"),
    "score": ("eval", "evaluation"),
    "test": ("scenario", "run"),
    "env": ("environment",),
    "simulate": ("simulation", "run", "environment"),
    "persona": ("actor",),
    "label": ("annotation",),
    "labeling": ("annotation",),
    "review": ("annotation", "queue"),
    "table": ("dataset",),
    "csv": ("dataset",),
    "remove": ("delete",),
    "stop": ("pause", "cancel"),
    "fix": ("epoch", "failures"),
    "alarm": ("alert",),
    "monitor": ("alert", "task"),
    "proxy": ("gateway",),
    "guard": ("guardrail",),
    "repo": ("source", "repository"),
}
_FIELD_WEIGHTS = (
    ("name", 6.0),
    ("keywords", 5.0),
    ("group", 2.0),
    ("description", 2.0),
    ("params", 0.7),
)


def _stem(word: str) -> str:
    for suffix, keep in (
        ("ies", "y"),
        ("sses", "ss"),
        ("ing", ""),
        ("ed", ""),
        ("s", ""),
    ):
        if (
            word.endswith(suffix)
            and len(word) - len(suffix) >= 3
            and not word.endswith("ss")
        ):
            return word[: -len(suffix)] + keep
    return word


def _words(text: str) -> list[str]:
    return [_stem(word) for word in _WORD.findall(text.lower()) if word not in _STOP]


# Normalize both lists like the query. "Evaluate" and "evaluating" stem differently.
_TRIALS = frozenset(
    _words("evaluate evaluating evaluated evaluation test testing tested")
)
_NOT_TRIALS = frozenset(
    _words(
        "cost usage token latency spend spent price pricing "
        "key provider gateway guardrail connection"
    )
)


def access_of(tool: Mapping[str, Any]) -> str:
    """``read``, ``write`` or ``destructive``, from the tool's own hints."""
    hints = tool.get("annotations") or {}
    if hints.get("readOnlyHint"):
        return "read"
    return "destructive" if hints.get("destructiveHint") else "write"


def _fields(tool: Mapping[str, Any]) -> dict[str, list[str]]:
    schema = tool.get("inputSchema") or {}
    return {
        "name": _words(str(tool["name"]).replace("_", " ")),
        "keywords": _words(" ".join(tool.get("keywords") or ())),
        "group": _words(str(tool.get("group", "")).replace("_", " ")),
        "description": _words(str(tool.get("description", ""))),
        "params": _words(" ".join(schema.get("properties", {})).replace("_", " ")),
    }


def _score(
    indexed: list[tuple[Mapping[str, Any], dict[str, list[str]]]],
    seen_in: Mapping[str, int],
    query: str,
) -> list[tuple[float, Mapping[str, Any]]]:
    wanted: dict[str, float] = {}
    spoken: set[str] = set()
    for raw in _WORD.findall(query.lower()):
        if raw in _STOP:
            continue
        stem = _stem(raw)
        wanted[stem] = 1.0
        spoken.add(stem)
        for other in _SYNONYMS.get(raw, ()) or _SYNONYMS.get(stem, ()):
            wanted.setdefault(_stem(other), 0.4)
    # A test project or a provider connection check can also mention a model.
    if "model" in spoken and spoken & _TRIALS and spoken.isdisjoint(_NOT_TRIALS):
        wanted.setdefault("experiment", 0.6)
    total = len(indexed) or 1
    scored = []
    for tool, fields in indexed:
        score = 0.0
        for word, strength in wanted.items():
            best = 0.0
            for field, weight in _FIELD_WEIGHTS:
                count = fields[field].count(word)
                if count:
                    best += weight * (1 + 0.3 * math.log(count))
            if best:
                score += strength * best * math.log(1 + total / seen_in[word])
        if score:
            # "list dashboards" is list_dashboards, not create_dashboard_widget: a name
            # with nothing left unsaid beats a longer one that shares the same words.
            name = set(fields["name"])
            said = len(name & spoken)
            score *= 1 + 1.2 * (said / len(name)) * (said / max(1, len(spoken)))
            scored.append((score, tool))
    scored.sort(key=lambda item: (-item[0], item[1]["name"]))
    return scored


def rank(
    tools: Iterable[Mapping[str, Any]], query: str
) -> list[tuple[float, Mapping[str, Any]]]:
    """The tools that match ``query``, best first. An exact tool name always wins."""
    query = query[:MAX_QUERY_CHARS]
    indexed = [(tool, _fields(tool)) for tool in tools]
    seen_in = Counter(
        word
        for _, fields in indexed
        for word in {w for words in fields.values() for w in words}
    )
    named = set(re.findall(r"[a-z0-9_]+", query.lower()))
    exact = [(1000.0, tool) for tool, _ in indexed if tool["name"] in named]
    return exact + [
        found
        for found in _score(indexed, seen_in, query)
        if found[1]["name"] not in named
    ]


def _first_sentence(text: str) -> str:
    sentence = re.split(r"(?<=[.!?])\s", str(text).strip(), maxsplit=1)[0]
    return sentence if len(sentence) <= 160 else sentence[:157] + "..."


def _source_of_ids(
    tool: Mapping[str, Any], catalog: Iterable[Mapping[str, Any]]
) -> Mapping[str, Any] | None:
    """The first list tool that the text or the inputs of ``tool`` name."""
    text = f"{tool.get('inputSchema') or {}} {tool.get('description', '')}"
    by_name = {other["name"]: other for other in catalog if other is not tool}
    for name in re.findall(r"\blist_[a-z_]+", text):
        if name in by_name:
            return by_name[name]
    return None


def search_tools(
    tools: Iterable[Mapping[str, Any]],
    query: str = "",
    group: str | None = None,
    limit: int | None = None,
    listed: Collection[str] = frozenset(),
) -> dict[str, Any]:
    """The answer of the ``search_tools`` MCP tool.

    ``listed``: the tools the caller already sees in its own list.
    """
    everything = catalog = list(tools)
    groups = Counter(str(tool.get("group")) for tool in catalog)
    if group:
        catalog = [tool for tool in catalog if tool.get("group") == group]
    count = max(1, min(int(limit or DEFAULT_LIMIT), MAX_LIMIT))
    matches = [tool for _, tool in rank(catalog, query)] if query.strip() else catalog
    if query.strip() and matches and count > 1:
        # A match often needs an ID that only a list tool gives, and people do not
        # mention that step. The last place goes to it, unless it is there or listed.
        # Not when the query names the tool in that place: it was asked for.
        named = set(re.findall(r"[a-z0-9_]+", query[:MAX_QUERY_CHARS].lower()))
        last_is_named = len(matches) >= count and matches[count - 1]["name"] in named
        source = _source_of_ids(matches[0], everything)
        if (
            source
            and not last_is_named
            and source["name"] not in listed
            and source not in matches[: count - 1]
        ):
            rest = [tool for tool in matches if tool is not source]
            matches = [*rest[: count - 1], source, *rest[count - 1 :]]
    answer: dict[str, Any] = {
        "tools": [
            {
                "name": tool["name"],
                "group": tool.get("group"),
                "access": access_of(tool),
                "run_with": "run_read_tool"
                if access_of(tool) == "read"
                else "run_write_tool",
                "description": tool["description"],
                "input_schema": tool["inputSchema"],
            }
            for tool in matches[:count]
        ],
        "total_matches": len(matches),
    }
    if len(matches) > count:
        # Enough to notice a better match without paying for its schema. A group
        # without a query is a list of its tools, so it names all of them.
        last = count + 12 if query.strip() else len(matches)
        answer["more"] = {
            tool["name"]: _first_sentence(tool["description"])
            for tool in matches[count:last]
        }
    if not matches:
        answer["groups"] = dict(sorted(groups.items()))
        answer["hint"] = (
            "Nothing matched. Try other words, or pass one of these groups without a query."
        )
    return answer
