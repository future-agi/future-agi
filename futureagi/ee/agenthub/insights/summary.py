"""Executive summary for an Insights report.

The thinking model sees only computed statistics and numbered example units
(each with a quote from its conversation), writes a few findings with
citations, and picks highlighted examples. Every number in a finding
(headline, detail and action, citations aside) is then checked against the
statistics, or, in a sentence of the detail that cites an example, against
that example's words. A finding with a number in neither is dropped rather
than shown; what its category counts takes its place when no other finding
tells of it. A finding and a highlight carry the quotes of the examples they
cite, each found verbatim in its example's text when the example was read.
What a finding or a highlight says of an example is checked afterwards,
against the example's whole text (``statements``).
"""

from __future__ import annotations

import math
import re

from ee.agenthub.insights.llm import THINKING, THINKING_TOKENS, Spend, chat_json

MAX_POINTS = 5
MAX_HIGHLIGHTS = 6
EXAMPLES_PER_CATEGORY = 2
MAX_FINDING_QUOTES = 3
EXAMPLE_QUOTE_CHARS = 200
# The status of the categories that hold what fitted none: they are the run's,
# and are never saved on its report as something to sort into.
UNMATCHED = "unmatched"
# A highlight card's title, as the design writes one: six words at most
# ("Offer repeated, cancel ignored"), the full title in its tooltip.
SHORT_TITLE_WORDS = 6

# A finding's headline, as the design writes it: the number first, then what
# happened, short enough to scan ("13 of 24 (54%) · ignored the request").
HEADLINE_RULE = (
    "number first, at most 10 words: '<n> of <N> (<p>%) · <what happened>', "
    "where n of N are the units of one category and p is n over N, e.g. "
    "'13 of 24 (54%) · ignored the request'"
)

UNIT_WORDS = {
    "traces": "requests",
    "sessions": "conversations",
    "users": "users",
    "calls": "calls",
}

_SYSTEM = (
    "You write the executive summary of a product analytics report about an AI "
    "agent's production traffic. Be concrete and useful to the team that owns the "
    "agent: what is happening, what is going wrong, what to do. Use only numbers "
    "that appear in the statistics, written exactly as given. Cite examples as #n. "
    "Never include personal data. Reply with JSON only."
)


def whole_pct(value: float) -> int:
    """A share in whole percents, half a point up, as the page writes it
    (``formatPercent``): Python's own rounding takes 12.5 down to 12."""
    return math.floor(value * 100 + 0.5)


def _pct(value: float) -> str:
    return f"{whole_pct(value)}%"


_SHARE_OF = re.compile(r"(\d[\d,]*) of (\d[\d,]*) \((\d+)%\)")


def as_shown(text: str) -> str:
    """A claim's "13 of 104 (12%)" with the percent the page gives that share,
    so a half is not one number in the words and the next in the table. Only a
    share rounded the other way is rewritten: a percent that is not that
    share's is the writer's, for the number check to judge."""

    def shown(match: re.Match[str]) -> str:
        part, whole, said = (int(g.replace(",", "")) for g in match.groups())
        if not whole or abs(100 * part / whole - said) > 0.5 + 1e-9:
            return match[0]
        return f"{match[1]} of {match[2]} ({whole_pct(part / whole)}%)"

    return _SHARE_OF.sub(shown, text)


# The outcome counts a number-first headline can lead with: how many of a
# category's units ended unresolved (or abandoned), or had an agent failure.
_OUTCOME_COUNTS = (
    ("unresolved_rate", "unresolved or abandoned"),
    ("failure_rate", "with an agent failure"),
)


def _rate_counts(stats: dict) -> list[tuple[int, str]]:
    count = stats.get("count") or 0
    return [
        (round(float(stats[key]) * count), words)
        for key, words in _OUTCOME_COUNTS
        if count and stats.get(key)
    ]


def _outcome_counts(stats: dict, totals: dict) -> str:
    """The category line's outcome counts ("Of them: 13 unresolved or
    abandoned, 9 with an agent failure."), or nothing when it has neither. A
    rate that is 100% for the whole report (each unit of one on failures holds
    a failure) says nothing of a category, so its count is not given."""
    telling = {k: v for k, v in stats.items() if k == "count" or totals.get(k) != 1}
    parts = [f"{n} {words}" for n, words in _rate_counts(telling)]
    return f" Of them: {', '.join(parts)}." if parts else ""


def model_list(value) -> list:
    """A list the model wrote, or nothing when it wrote something else."""
    return value if isinstance(value, list) else []


def short_title(value) -> str:
    """A highlight's card title as the model wrote it, or "" when it wrote
    none or one longer than SHORT_TITLE_WORDS words (the card then cuts the
    full title itself)."""
    words = str(value or "").split()
    return " ".join(words) if 0 < len(words) <= SHORT_TITLE_WORDS else ""


# Where a sentence of an action written as plain text ends and the next starts:
# not after "e.g.", "i.e.", "vs." or an initial ("U.S.").
_NEXT_FIX = re.compile(
    r"(?<=[.!?])(?<!\be\.g\.)(?<!\bi\.e\.)(?<!\bvs\.)(?<!\b[A-Z]\.)\s+(?=[A-Z])"
)


def action_text(action, said: str) -> str:
    """A finding's action in words: its fixes, each on a line of its own that
    ends with the examples that call for it ("Check sources (#2, #5)."), so
    that the check of the examples can tell whose fix goes with one that falls
    (``statements``, which joins them). Only examples the finding itself cites
    in what is ``said`` count, when it cites any: each one more is a
    conversation to check. Of an action written as plain text each sentence is
    taken for a fix."""
    if not isinstance(action, list):
        return _NEXT_FIX.sub("\n", " ".join(str(action or "").split()))
    cited = re.findall(r"#(\d+)", said)
    sentences = []
    for entry in action:
        entry = entry if isinstance(entry, dict) else {"fix": entry}
        fix = " ".join(str(entry.get("fix") or "").replace(";", ",").split())
        fix = fix.rstrip(" .,")
        answers = re.findall(
            r"\d+", " ".join(map(str, model_list(entry.get("answers"))))
        )
        numbers = [f"#{n}" for n in answers if not cited or n in cited]
        called_for = f" ({', '.join(numbers)})" if numbers else ""
        if fix:
            sentences.append(f"{fix[0].upper()}{fix[1:]}{called_for}.")
    return "\n".join(sentences)


def _notable_text(note: dict) -> str:
    if note["kind"] == "rate":
        return (
            f"{_pct(note['value'])} {note['label']} vs {_pct(note['rest'])} elsewhere"
        )
    if note["metric"] == "latency_ms":
        return f"median latency {note['value'] / 1000:.1f}s vs {note['rest'] / 1000:.1f}s elsewhere"
    return f"{note['label']} {note['value']:.1f} vs {note['rest']:.1f} elsewhere"


def allowed_numbers(result: dict) -> set[str]:
    """Every number the report's statistics hold, as a claim may write it.
    Rates may also be written as percentages; other decimals (a cost of 0.42,
    a sentiment of 3.2) only as themselves, so they never vouch for "42"."""
    numbers: set[str] = set()

    def add(value, *, rate: bool = False):
        if value is None:
            return
        if isinstance(value, float):
            texts = [f"{value:.1f}", f"{value:.2f}", f"{round(value)}"]
            if rate:
                # Half a point may be written up (as the page does) or down.
                texts += [f"{value * 100:.0f}", f"{value * 100:.1f}"]
                texts.append(str(whole_pct(value)))
            for text in texts:
                numbers.add(text.rstrip("0").rstrip(".") if "." in text else text)
        else:
            numbers.add(str(value))

    def add_stats(stats: dict):
        for key in ("count", "users", "sessions", "turns"):
            add(stats.get(key))
        for key in (
            "share",
            "failure_rate",
            "unresolved_rate",
            "error_rate",
            "top_user_share",
        ):
            if stats.get(key) is not None:
                add(float(stats[key]), rate=True)
        # The counts behind the outcome rates, as the category lines give them.
        for n, _ in _rate_counts(stats):
            add(n)
        for key in ("sentiment", "cost"):
            if stats.get(key) is not None:
                add(float(stats[key]))
        if stats.get("latency_ms"):
            add(stats["latency_ms"])
            add(stats["latency_ms"] / 1000)
        for bound in stats.get("share_ci") or []:
            add(float(bound), rate=True)
        for count in (stats.get("outcomes") or {}).values():
            add(count)
            if stats.get("count"):
                add(count / stats["count"], rate=True)
        for attribute in (stats.get("attributes") or {}).values():
            if attribute.get("rate") is not None:
                add(float(attribute["rate"]), rate=True)
            if attribute.get("mean") is not None:
                add(float(attribute["mean"]))
            add(attribute.get("n"))
            for top in attribute.get("top") or []:
                add(top.get("count"))

    totals = result["totals"]
    add_stats(totals)
    for key in ("population_size", "sample_size", "excluded", "failed"):
        add(result.get(key))
    for category in result["categories"]:
        add_stats(category["stats"])
        for note in category.get("notable", []):
            is_rate = note.get("kind") == "rate"
            add(float(note["value"]), rate=is_rate)
            add(float(note["rest"]), rate=is_rate)
            add(float(note["lift"]))
            if note["metric"] == "latency_ms":
                add(note["value"] / 1000)
                add(note["rest"] / 1000)
    return numbers


def without_citations(text: str) -> str:
    """Example citations (#3) are not claims, so their digits aren't checked."""
    return re.sub(r"#\d+", "", text)


# A number as a claim writes it: "2,300" is one number, not "2" and "300".
_NUMBER = re.compile(r"\d{1,3}(?:,\d{3})+(?:\.\d+)?|\d+(?:\.\d+)?")


def verified(text: str, numbers: set[str]) -> bool:
    for found in _NUMBER.findall(text):
        found = found.replace(",", "")
        normal = found.rstrip("0").rstrip(".") if "." in found else found
        if normal not in numbers and found not in numbers:
            return False
    return True


def numbers_in(text: str) -> set[str]:
    """The numbers ``text`` holds, as ``verified`` looks them up."""
    found = _NUMBER.findall(without_citations(text))
    return {number.replace(",", "") for number in found}


_SENTENCE = re.compile(r"(?<=[.!?])\s+")


def _verified_detail(detail: str, numbers: set[str], example_lines: list[str]) -> bool:
    """Whether every number in a finding's detail is in the statistics, or in
    the example its sentence cites, as the model was given it: "In #3 it
    promised 300 words" tells what a conversation says, not a count."""
    for sentence in _SENTENCE.split(detail):
        said = [
            example_lines[int(ref) - 1]
            for ref in re.findall(r"#(\d+)", sentence)
            if 0 < int(ref) <= len(example_lines)
        ]
        in_them = {number for line in said for number in numbers_in(line)}
        if not verified(without_citations(sentence), numbers | in_them):
            return False
    return True


def _counted_finding(category: dict, total: int, numbers: set[str], severity) -> dict:
    """What a category's statistics say, in place of a finding about it whose
    numbers did not hold: how many units are in it, and what belongs there."""
    count = category["stats"]["count"]
    share = f" ({_pct(count / total)})" if total else ""
    description = " ".join(str(category.get("description") or "").split())
    return {
        "headline": f"{count} of {total}{share} · {category['name']}",
        "detail": description if verified(description, numbers) else "",
        "action": "",
        "severity": severity,
        "category_ids": [category["id"]],
        "refs": [],
        "evidence": [],
    }


def unit_quote(unit: dict) -> dict | None:
    """The quote that best stands for a unit: the first that shows its
    failure, else its first."""
    evidence = [
        e
        for e in model_list((unit.get("facets") or {}).get("evidence"))
        if isinstance(e, dict) and isinstance(e.get("quote"), str) and e["quote"]
    ]
    showing = [e for e in evidence if str(e.get("supports", "")).startswith("fail")]
    return (showing or evidence or [None])[0]


def _cited_quotes(examples: list[dict], refs: list[int]) -> list[dict]:
    quotes = []
    for ref in refs:
        unit = examples[ref - 1]["unit"]
        quote = unit_quote(unit)
        if quote:
            quotes.append(
                {
                    "unit_id": unit["unit_id"],
                    "quote": quote["quote"],
                    "evidence_id": quote.get("evidence_id"),
                }
            )
    return quotes[:MAX_FINDING_QUOTES]


def pick_examples(
    units_by_category: dict[str, list[dict]], categories: list[dict]
) -> list[dict]:
    """Up to two examples from each category, notable categories first."""
    ordered = sorted(
        (c for c in categories if c["level"] == 2 or not c.get("has_children")),
        key=lambda c: (-len(c.get("notable", [])), -c["stats"]["count"]),
    )
    examples = []
    for category in ordered:
        members = [
            u for u in units_by_category.get(category["id"], []) if u.get("summary")
        ]
        members.sort(key=lambda u: u["facets"].get("sentiment") or 3)
        for unit in members[:EXAMPLES_PER_CATEGORY]:
            examples.append({"unit": unit, "category": category})
        if len(examples) >= 16:
            break
    return examples


def _by_users(users: int, wanted: bool) -> str:
    return f", {users} users" if wanted else ""


def _from_users(users: int, wanted: bool) -> str:
    return f" from {users} users" if wanted else ""


def write_summary(
    *,
    question: str,
    unit: str,
    agent_description: str,
    result: dict,
    units_by_category: dict[str, list[dict]],
    spend: Spend,
) -> dict:
    noun = UNIT_WORDS.get(unit, "items")
    # A call has no user: the clause naming users is left out for calls.
    by_users = unit != "calls"
    # What fitted no category has no theme to write of.
    categories = [c for c in result["categories"] if c.get("status") != UNMATCHED]
    tops = [c for c in categories if c["level"] == 1]
    totals = result["totals"]
    lines = []
    for top in sorted(tops, key=lambda c: -c["stats"]["count"]):
        stats = top["stats"]
        line = (
            f"[{top['id']}] {top['name']}: {stats['count']} {noun} ({_pct(stats['share'])})"
            f"{_by_users(stats['users'], by_users)}.{_outcome_counts(stats, totals)} "
            f"{top['description']}"
        )
        for note in top.get("notable", [])[:3]:
            line += f" Notable: {_notable_text(note)}."
        lines.append(line)
        for sub in sorted(
            (c for c in categories if c.get("parent_id") == top["id"]),
            key=lambda c: -c["stats"]["count"],
        ):
            sstats = sub["stats"]
            sline = (
                f"    [{sub['id']}] {sub['name']}: {sstats['count']} {noun} "
                f"({_pct(sstats['share'])}){_by_users(sstats['users'], by_users)}."
                f"{_outcome_counts(sstats, totals)}"
            )
            for note in sub.get("notable", [])[:2]:
                sline += f" Notable: {_notable_text(note)}."
            lines.append(sline)
    examples = pick_examples(units_by_category, categories)
    example_lines = []
    for i, e in enumerate(examples, start=1):
        line = f"#{i} [{e['category']['name']}] {e['unit']['summary']}"
        quote = unit_quote(e["unit"])
        if quote:
            words = " ".join(quote["quote"].split())[:EXAMPLE_QUOTE_CHARS]
            line += f' Quote: "{words}"'
        example_lines.append(line)
    prompt = (
        f"Report question: {question}\nAgent: {agent_description or 'an AI application'}\n"
        f"Analysed {totals['count']} {noun}{_from_users(totals['users'], by_users)} "
        f"(sampled {result.get('sample_size')} of {result.get('population_size')}).\n\n"
        "Categories (id, name, size, notable differences vs everything else):\n"
        + "\n".join(lines)
        + "\n\nExamples:\n"
        + "\n".join(example_lines)
        + '\n\nReturn {"title": "the report question, phrased crisply", '
        f'"findings": [up to {MAX_POINTS} {{"headline": "{HEADLINE_RULE}", '
        '"detail": "one or two sentences on how it '
        'happens, citing examples as #n", "action": [at most 2 {"fix": '
        '"imperative, at most 60 characters", "answers": [the n of each cited '
        "example that calls for it]}], "
        '"severity": "high|medium|low", "category_ids": ["..."]}], '
        f'"highlights": [up to {MAX_HIGHLIGHTS} {{"ref": n, "title": "at most 90 '
        'characters, what happened", "short_title": "the same in at most '
        f'{SHORT_TITLE_WORDS} words, e.g. Offer repeated, cancel ignored", '
        '"reason": "why this example matters, one line"}}]}}. '
        "Lead with the biggest or most actionable finding. Be specific: name the task, tool, "
        "policy or behaviour, never 'some users had issues'. The quotes are copied from the "
        "conversations, on one line: claim only what the examples show, and nothing of "
        "line breaks or indentation."
    )
    raw = chat_json(
        _SYSTEM,
        prompt,
        tier=THINKING,
        max_tokens=2200 + THINKING_TOKENS,
        temperature=0.3,
        spend=spend,
    )
    numbers = allowed_numbers(result)
    by_id = {c["id"]: c for c in categories}
    # Each finding written, or, for one left out, the one its category's
    # numbers make: (its text, the finding, whether it was written).
    points: list[tuple[str, dict, bool]] = []
    dropped = 0
    raw_points = (
        model_list(raw.get("findings") or raw.get("key_points"))
        if isinstance(raw, dict)
        else []
    )
    for point in raw_points:
        if not isinstance(point, dict):
            continue
        headline = " ".join(str(point.get("headline", "")).split())
        detail = " ".join(str(point.get("detail", "")).split())
        if not headline:  # older shape: one "text" field
            headline = " ".join(str(point.get("text", "")).split())
        headline, detail = as_shown(headline), as_shown(detail)
        text = " ".join(p for p in (headline, detail) if p)
        if not text:
            continue
        action = action_text(point.get("action"), text)
        severity = (
            point.get("severity")
            if point.get("severity") in ("high", "medium", "low")
            else "medium"
        )
        category_ids = [
            str(c) for c in model_list(point.get("category_ids")) if str(c) in by_id
        ]
        if not (
            verified(without_citations(f"{headline} {action}"), numbers)
            and _verified_detail(detail, numbers, example_lines)
        ):
            dropped += 1
            if category_ids:
                largest = max(
                    (by_id[c] for c in category_ids), key=lambda c: c["stats"]["count"]
                )
                counted = _counted_finding(largest, totals["count"], numbers, severity)
                points.append((counted["headline"], counted, False))
            continue
        refs = sorted(
            {
                int(r)
                for r in re.findall(r"#(\d+)", f"{text} {action}")
                if 0 < int(r) <= len(examples)
            }
        )
        ref_items = [
            {"ref": r, "unit_id": examples[r - 1]["unit"]["unit_id"]} for r in refs
        ]
        finding = {
            "headline": re.sub(r"\s*\(?#\d+(?:,\s*#\d+)*\)?", "", headline).strip(),
            "detail": detail,
            "action": action,
            "severity": severity,
            "category_ids": category_ids,
            "refs": ref_items,
            "evidence": _cited_quotes(examples, refs),
        }
        points.append((text, finding, True))
        if sum(written for _, _, written in points) >= MAX_POINTS:
            break
    # A category another finding tells of needs no count of its own.
    told = {c for _, f, written in points if written for c in f["category_ids"]}
    kept = []
    for text, finding, written in points:
        if not written:
            if told & set(finding["category_ids"]):
                continue
            told.update(finding["category_ids"])
        kept.append((text, finding))
    findings = [finding for _, finding in kept]
    highlights = []
    for entry in model_list(raw.get("highlights")) if isinstance(raw, dict) else []:
        try:
            ref = int(entry.get("ref"))
        except (TypeError, ValueError, AttributeError):
            continue
        if not 0 < ref <= len(examples):
            continue
        example = examples[ref - 1]
        quote = unit_quote(example["unit"])
        highlights.append(
            {
                "ref": ref,
                "unit_id": example["unit"]["unit_id"],
                "category_id": example["category"]["id"],
                "category_name": example["category"]["name"],
                "summary": example["unit"]["summary"],
                "title": " ".join(str(entry.get("title", "")).split())[:120]
                or example["unit"]["summary"][:90],
                "short_title": short_title(entry.get("short_title")),
                "reason": " ".join(str(entry.get("reason", "")).split())[:240],
                "quote": quote["quote"] if quote else "",
            }
        )
        if len(highlights) >= MAX_HIGHLIGHTS:
            break
    return {
        "title": (
            " ".join(str(raw.get("title", "")).split())[:200]
            if isinstance(raw, dict)
            else ""
        ),
        "key_points": [
            {"text": text, "category_ids": f["category_ids"], "refs": f["refs"]}
            for text, f in kept
        ],
        "findings": findings,
        "highlights": highlights,
        "examples": [
            {
                "ref": i,
                "unit_id": e["unit"]["unit_id"],
                "category_id": e["category"]["id"],
            }
            for i, e in enumerate(examples, start=1)
        ],
        "dropped_points": dropped,
    }
