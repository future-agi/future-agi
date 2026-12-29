"""What differs between the two groups a report compares.

A report from a change explanation compares two groups of its units: the
ones that ran a prompt version (or a model) against the ones that ran another
(``scope["compare"]["split"]``, each unit's group fixed when it was sampled,
``metrics["group"]``), or the days after a change against the days before
(each group's ``window``, by when a unit started).

The stage has three parts, so each can be checked on its own:

- ``measure`` counts, in code: each category's share of either group, and
  inside a category each outcome rate of either group, each difference with a
  Fisher exact test, Benjamini-Hochberg corrected over all of them. The
  largest that hold (``notable``) become the differences, a category or its
  subcategory for one fact, each with evidence from both groups:
  units of the group the difference is about that show it, and units of the
  other group that don't.
- ``write`` asks the thinking model once to say each difference in plain
  words. Its request is one JSON object that already holds a statement per
  difference written from the numbers, which the model rewrites. A model that
  only repeats its request (the E2E stack's mock model echoes it) gives those
  statements back.
- ``verified_statements`` keeps a statement only when it is about a measured
  difference, its headline is a finding's few words (``HEADLINE_WORDS``),
  every number in it is one of that difference's (or in the groups' and
  categories' names), and it cites units of both groups from that
  difference's evidence (one group's when the other has none).

Without a model (the agent engine, or a model that fails), the statements
written from the numbers stand: ``status`` says which.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime

import structlog
from scipy.stats import fisher_exact

from ee.agenthub.insights.llm import THINKING, InsightModelError, Spend, chat_json
from ee.agenthub.insights.stats import Q_THRESHOLD, benjamini_hochberg
from ee.agenthub.insights.summary import _NUMBER, _pct, verified

logger = structlog.get_logger(__name__)

GROUPS = ("a", "b")
# Differences said, at most, and the smallest that is said at all.
MAX_DIFFERENCES = 5
MIN_POINTS = 0.05
# Units cited from each group for a difference.
EVIDENCE = 2
# A rate inside a category is compared only when both groups have this many
# units there.
MIN_RATE_UNITS = 5
EXCERPT_CHARS = 500
# Outcome rates compared inside a category: (words, whether a unit counts).
RATES = {
    "unresolved": (
        "end unresolved",
        lambda u: (u.get("facets") or {}).get("outcome") in ("unresolved", "abandoned"),
    ),
    "failure": (
        "have an agent failure",
        lambda u: bool((u.get("facets") or {}).get("failure_present")),
    ),
    "escalated": (
        "are escalated",
        lambda u: (u.get("facets") or {}).get("outcome") == "escalated",
    ),
}
# Each rate in a headline's few words: "Refund status unresolved".
RATE_NOUNS = {
    "unresolved": "unresolved",
    "failure": "failures",
    "escalated": "escalated",
}
# A headline's words at most, as a report's finding headline reads
# ("<n> of <N> (<p>%) · <what>", the summary's HEADLINE_RULE), and the words
# left for <what> once the first group's count and the second's share
# ("vs 17%") are said.
HEADLINE_WORDS = 10
WHAT_WORDS = HEADLINE_WORDS - 7
UNIT_WORDS = {"traces": "traces", "sessions": "sessions", "users": "users"}
# The stage's outcome: the model said the differences, the numbers did, or
# there was no difference to say.
WRITTEN, MEASURED, EMPTY = "written", "measured", "empty"

_SYSTEM = (
    "You compare two groups of an AI agent's production traffic. The request is "
    "a JSON object: the two groups, the measured differences between them, "
    "example units from both groups (keyed by their id) and a draft statement "
    "per difference. Rewrite each draft so a product team reads, in plain "
    "words, what the first group's units do differently from the second's. Use "
    "only the numbers in that difference, written exactly as given. Keep each "
    f"headline at most {HEADLINE_WORDS} words and number first, as the draft "
    "is: '<n> of <N> (<p>%) · <what> vs <q>%'; the detail names both groups. "
    "Cite units by id: refs_a from the first group's "
    "evidence, refs_b from the second's, at least one from each group that has "
    "evidence. Reply with JSON only, in the draft's shape: "
    '{"statements": [{"difference_id", "headline", "detail", "refs_a", '
    '"refs_b"}]}.'
)


def unit_group(metrics) -> str | None:
    """The group a unit was sampled into, or None."""
    group = (metrics or {}).get("group") if isinstance(metrics, dict) else None
    return group if group in GROUPS else None


def group_metrics(group) -> dict:
    """A unit's metrics entry for its group: empty without one."""
    return {"group": group} if group in GROUPS else {}


def _time(value):
    if not value:
        return None
    try:
        moment = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return moment if moment.tzinfo else moment.replace(tzinfo=UTC)


def _window(group: dict):
    window = group.get("window") or []
    if len(window) != 2:
        return None
    start, end = _time(window[0]), _time(window[1])
    return (start, end) if start and end and start < end else None


def compare_of(scope) -> dict | None:
    """The groups a report's scope compares: ``{a, b, split?}``, each group
    ``{label, window?}``; None when it compares nothing."""
    compare = (scope or {}).get("compare") if isinstance(scope, dict) else None
    if not isinstance(compare, dict):
        return None
    groups = {}
    for name in GROUPS:
        group = compare.get(name)
        if not isinstance(group, dict) or not str(group.get("label") or "").strip():
            return None
        groups[name] = {
            "label": str(group["label"]).strip()[:80],
            **({"window": list(group["window"])} if _window(group) else {}),
        }
    split = compare.get("split")
    if isinstance(split, dict) and split.get("lane") and split.get("value"):
        groups["split"] = {"lane": str(split["lane"]), "value": str(split["value"])}
    elif not all(_window(groups[name]) for name in GROUPS):
        return None
    return groups


def member(unit: dict, compared: dict) -> str | None:
    """The group of an analysed unit: the one it was sampled into, else (for
    groups by days only) the one whose days hold its start."""
    tagged = unit_group(unit.get("metrics"))
    if tagged or compared.get("split"):
        return tagged
    started = _time(unit.get("time"))
    if started is None:
        return None
    for name in GROUPS:
        window = _window(compared[name])
        if window and window[0] <= started < window[1]:
            return name
    return None


def _p(k_a: int, n_a: int, k_b: int, n_b: int) -> float:
    return float(fisher_exact([[k_a, n_a - k_a], [k_b, n_b - k_b]]).pvalue)


def _side(k: int, n: int) -> dict:
    return {"k": k, "n": n, "value": round(k / n, 4) if n else 0.0}


def unit_ref(unit: dict) -> str:
    """How a statement cites a unit: its id in the traffic (the trace,
    session or user), which the report's example panel opens."""
    return str(unit.get("unit_id") or unit["key"])


def _keys(units: list[dict]) -> list[str]:
    return [unit_ref(u) for u in units[:EVIDENCE]]


def measure(units: list[dict], categories: list[dict], compared: dict) -> dict:
    """Each group's size, each category's share of either group (``rows``,
    largest difference first) and the differences worth saying
    (``differences``), each with its evidence from both groups."""
    sides: dict[str, list[dict]] = {name: [] for name in GROUPS}
    for unit in units:
        name = member(unit, compared)
        if name:
            sides[name].append(unit)
    n_a, n_b = len(sides["a"]), len(sides["b"])
    groups = {
        name: {"label": compared[name]["label"], "n": len(sides[name])}
        for name in GROUPS
    }
    if not n_a or not n_b:
        return {"groups": groups, "rows": [], "differences": []}
    rows: list[dict] = []
    tests: list[dict] = []
    for category in categories:
        cid = str(category.get("id") or "")
        if not cid:
            continue
        inside = {
            name: [
                u
                for u in sides[name]
                if cid in (u.get("category_id"), u.get("sub_category_id"))
            ]
            for name in GROUPS
        }
        k_a, k_b = len(inside["a"]), len(inside["b"])
        if not (k_a or k_b):
            continue
        name = category.get("name") or "Unnamed"
        row = {
            "id": cid,
            "name": name,
            "parent_id": category.get("parent_id"),
            "a": _side(k_a, n_a),
            "b": _side(k_b, n_b),
            "delta": round(k_a / n_a - k_b / n_b, 4),
        }
        rows.append(row)
        # The group the share is about cites its units in the category; the
        # other group cites its own there too, when it has any.
        more, less = ("a", "b") if k_a >= k_b else ("b", "a")
        tests.append(
            {
                "id": f"share:{cid}",
                "kind": "share",
                "category_id": cid,
                "category": name,
                "a": row["a"],
                "b": row["b"],
                "delta": row["delta"],
                "p": _p(k_a, n_a, k_b, n_b),
                "evidence": {more: _keys(inside[more]), less: _keys(inside[less])},
            }
        )
        if k_a < MIN_RATE_UNITS or k_b < MIN_RATE_UNITS:
            continue
        for rate, (words, counts) in RATES.items():
            hit = {g: [u for u in inside[g] if counts(u)] for g in GROUPS}
            miss = {g: [u for u in inside[g] if not counts(u)] for g in GROUPS}
            h_a, h_b = len(hit["a"]), len(hit["b"])
            if not (h_a or h_b):
                continue
            delta = h_a / k_a - h_b / k_b
            worse = "a" if delta >= 0 else "b"
            better = "b" if worse == "a" else "a"
            tests.append(
                {
                    "id": f"{rate}:{cid}",
                    "kind": "rate",
                    "rate": rate,
                    "words": words,
                    "category_id": cid,
                    "category": name,
                    "a": _side(h_a, k_a),
                    "b": _side(h_b, k_b),
                    "delta": round(delta, 4),
                    "p": _p(h_a, k_a, h_b, k_b),
                    # Units that show the rate in the group with more of it,
                    # and units that don't in the other.
                    "evidence": {
                        worse: _keys(hit[worse]),
                        better: _keys(miss[better]),
                    },
                }
            )
    adjusted = benjamini_hochberg([t["p"] for t in tests]) if tests else []
    for test, q in zip(tests, adjusted, strict=True):
        test["q"] = round(float(q), 4)
        test["notable"] = q < Q_THRESHOLD
    # A gap chance alone gives is no difference: 2 of 10 against 22 of 30 can
    # be the same agent. It stays out of the statements; the shares show it.
    held = [t for t in tests if t["notable"] and abs(t["delta"]) >= MIN_POINTS]
    held = _once(sorted(held, key=lambda t: (t["p"], t["id"])), rows)
    held.sort(key=lambda t: (-abs(t["delta"]), t["id"]))
    for test in held:
        del test["p"]
    rows.sort(key=lambda r: (-abs(r["delta"]), r["name"]))
    return {"groups": groups, "rows": rows, "differences": held[:MAX_DIFFERENCES]}


def _once(differences: list[dict], rows: list[dict]) -> list[dict]:
    """``differences``, the surest first, with one fact told once: a
    subcategory's units are its category's too, so when the same share or rate
    moved the same way in both only the surer one stays. That is the
    subcategory when it carries the change alone, else the category. A
    subcategory's says which category it is in (``parent``)."""
    by_id = {row["id"]: row for row in rows}
    kept: list[dict] = []
    seen: set[tuple] = set()
    for d in differences:
        cid, what = d["category_id"], (d.get("rate") or d["kind"], d["delta"] > 0)
        parent = by_id[cid]["parent_id"]
        children = {row["id"] for row in rows if row["parent_id"] == cid}
        if any((what, kin) in seen for kin in {parent, *children}):
            continue
        seen.add((what, cid))
        named = by_id.get(parent)
        kept.append({**d, "parent": named["name"]} if named else d)
    return kept


def _count(side: dict) -> str:
    """``"10 of 12 (83%)"``: a group's count, its total and the share."""
    return f"{side['k']} of {side['n']} ({_pct(side['value'])})"


def _cut(name: str, words: int) -> str:
    """``name`` in at most ``words`` words (one at least), cut with "…"."""
    parts = name.split()
    words = max(words, 1)
    return name if len(parts) <= words else " ".join(parts[:words]) + "…"


def draft(differences: list[dict], groups: dict, unit: str) -> list[dict]:
    """A statement per difference, written from its numbers alone. Its
    headline is a finding's few words (``HEADLINE_WORDS``) and leads with the
    first group's number, as a report's finding does ("<n> of <N> (<p>%) ·
    <what>"), then the second group's share; the report's scope names the
    groups, and the detail says it in full."""
    noun = UNIT_WORDS.get(unit, "units")
    a, b = groups["a"]["label"], groups["b"]["label"]
    statements = []
    for d in differences:
        other = f"vs {_pct(d['b']['value'])}"
        where = f"{d['parent']} › {d['category']}" if d.get("parent") else d["category"]
        if d["kind"] == "share":
            what = f"in {_cut(d['category'], WHAT_WORDS - 1)}"
            headline = f"{_count(d['a'])} · {what} {other}"
            detail = (
                f"{d['a']['k']} of {d['a']['n']} {a} {noun} are in "
                f"{where}, against {d['b']['k']} of {d['b']['n']} in {b}."
            )
        else:
            rate = str(RATE_NOUNS.get(str(d.get("rate")), d["words"]))
            room = WHAT_WORDS - len(rate.split())
            what = f"{_cut(d['category'], room)} {rate}"
            headline = f"{_count(d['a'])} · {what} {other}"
            detail = (
                f"In {where}, {d['a']['k']} of {d['a']['n']} {a} {noun} "
                f"{d['words']}, against {d['b']['k']} of {d['b']['n']} in {b}."
            )
        statements.append(
            {
                "difference_id": d["id"],
                "headline": headline,
                "detail": detail,
                "refs_a": list(d["evidence"].get("a") or []),
                "refs_b": list(d["evidence"].get("b") or []),
            }
        )
    return statements


def _allowed(difference: dict, names: list[str]) -> set[str]:
    """The numbers a statement about ``difference`` may write: its counts and
    rates, the points between them, and any number in the groups' or its
    categories' names ("Prompt v2.4")."""
    numbers: set[str] = set()
    for side in (difference["a"], difference["b"]):
        numbers.update({str(side["k"]), str(side["n"])})
        value = float(side["value"]) * 100
        numbers.update({f"{value:.0f}", f"{value:.1f}".rstrip("0").rstrip(".")})
    points = abs(float(difference["delta"])) * 100
    numbers.update({f"{points:.0f}", f"{points:.1f}".rstrip("0").rstrip(".")})
    own = (difference.get("category") or "", difference.get("parent") or "")
    for name in [*names, *own]:
        for found in _NUMBER.findall(str(name)):
            numbers.add(found.replace(",", ""))
    return numbers


def verified_statements(
    statements, differences: list[dict], groups: dict
) -> list[dict]:
    """The statements that may be shown (see the module's ``verified``), in
    the differences' order, one per difference."""
    by_id = {d["id"]: d for d in differences}
    names = [groups["a"]["label"], groups["b"]["label"]]
    kept: dict[str, dict] = {}
    for raw in statements if isinstance(statements, list) else []:
        if not isinstance(raw, dict):
            continue
        difference = by_id.get(str(raw.get("difference_id") or ""))
        if difference is None or difference["id"] in kept:
            continue
        headline = str(raw.get("headline") or "").strip()[:200]
        detail = str(raw.get("detail") or "").strip()[:600]
        # A headline longer than a finding's few words keeps the draft's.
        if not headline or len(headline.split()) > HEADLINE_WORDS:
            continue
        numbers = _allowed(difference, names)
        if not (verified(headline, numbers) and verified(detail, numbers)):
            continue
        refs = {}
        for name in GROUPS:
            allowed = difference["evidence"].get(name) or []
            cited = [
                str(key) for key in raw.get(f"refs_{name}") or [] if str(key) in allowed
            ]
            if allowed and not cited:
                break
            refs[name] = list(dict.fromkeys(cited))
        else:
            kept[difference["id"]] = {
                "difference_id": difference["id"],
                "headline": headline,
                "detail": detail,
                "refs_a": refs["a"],
                "refs_b": refs["b"],
            }
    return [kept[d["id"]] for d in differences if d["id"] in kept]


def request(
    question: str,
    groups: dict,
    unit: str,
    differences: list[dict],
    statements: list[dict],
    contents: dict[str, str],
) -> str:
    """The model's request: one JSON object, whose ``statements`` are the
    drafts, so a reply that repeats it parses to them."""
    cited = {
        key
        for d in differences
        for name in GROUPS
        for key in d["evidence"].get(name) or []
    }
    return json.dumps(
        {
            "statements": statements,
            "question": question,
            "unit": unit,
            "groups": {
                name: {"label": groups[name]["label"], "units": groups[name]["n"]}
                for name in GROUPS
            },
            "differences": [
                {k: v for k, v in d.items() if k != "notable"} for d in differences
            ],
            "examples": {
                key: (contents.get(key) or "")[:EXCERPT_CHARS] for key in sorted(cited)
            },
        },
        ensure_ascii=False,
    )


def write(
    question: str,
    groups: dict,
    unit: str,
    differences: list[dict],
    statements: list[dict],
    contents: dict[str, str],
    spend: Spend,
) -> list[dict]:
    """The model's rewrites of ``statements`` (the drafts) that pass
    ``verified_statements``. Raises InsightModelError when the model gives
    no usable answer."""
    reply = chat_json(
        _SYSTEM,
        request(question, groups, unit, differences, statements, contents),
        tier=THINKING,
        max_tokens=1600,
        spend=spend,
    )
    return verified_statements(
        reply.get("statements") if isinstance(reply, dict) else None,
        differences,
        groups,
    )


def contrast(
    run,
    result: dict,
    units: list[dict],
    contents: dict[str, str],
    spend: Spend,
    compared: dict,
    *,
    use_model: bool = True,
) -> dict:
    """The run's ``result["contrast"]``: the groups and their sizes, each
    category's share of either group, the differences with their evidence,
    and a statement per difference (``status``: written by the model,
    measured when the numbers alone say it, empty with nothing to compare or
    no difference that holds)."""
    measured = measure(units, result.get("categories") or [], compared)
    groups, differences = measured["groups"], measured["differences"]
    drafts = draft(differences, groups, run.unit)
    written: list[dict] = []
    if differences and use_model:
        # ``contents`` is keyed by unit key; statements cite unit ids.
        texts = {unit_ref(u): contents.get(str(u["key"])) or "" for u in units}
        try:
            written = write(
                (run.settings or {}).get("question") or "",
                groups,
                run.unit,
                differences,
                drafts,
                texts,
                spend,
            )
        except (InsightModelError, ValueError, TypeError, KeyError):
            logger.warning(
                "insight_contrast_unwritten", run_id=str(run.id), exc_info=True
            )
            written = []
    # A difference the model's statements left out (or wrote wrong) keeps
    # its draft.
    by_id = {s["difference_id"]: s for s in written}
    statements = [by_id.get(s["difference_id"], s) for s in drafts]
    status = EMPTY if not differences else WRITTEN if written else MEASURED
    return {
        "groups": groups,
        **({"split": compared["split"]} if compared.get("split") else {}),
        "rows": measured["rows"],
        "differences": differences,
        "statements": statements,
        "status": status,
    }
