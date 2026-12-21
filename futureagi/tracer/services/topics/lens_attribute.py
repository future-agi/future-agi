"""A grouping split by one attribute's values (New grouping's attribute picks).

A grouping made from an attribute ("Repo language · 4 values") puts every
unit in the group of its stored value, as Split by reads it: no model reads
anything. Its groups are the attribute's most held values among the newest
units Topics read; a unit with another value, or none, goes to Other. The
value is read from the unit's stored attributes (the fact's ``attrs``) the
way a split reads it (``split._read_value``), so skill file-read evidence is
never read back, and one normaliser (``value_text``) gives both a group's
name and each unit's label, which a list grouping sorts by.

The grouping is stored as a list lens whose labels are the values, with
``attribute`` naming the key.
"""

from __future__ import annotations

from collections import Counter, defaultdict
from typing import Any

from tracer.services.topics import split, store

# The units a preview reads, and whose values name a new grouping's groups:
# the newest the grouping's first sort reads too (``discover.SAMPLE_SIZE``),
# so each group it keeps has units to make its topic from.
SAMPLE = 500
# Groups a grouping keeps at most; the rest of its values go to Other.
MAX_VALUES = 10
# A group's name is at most this long (a list lens's label).
LABEL_CHARS = 60
OTHER = "Other"
# The units Show examples reads its examples from, before units opening with
# words already listed are left out (the design draws from 80 rows); More
# examples pages through what is left.
EXAMPLE_POOL = 40


def readable(key) -> bool:
    """Whether a grouping may be split by the attribute ``key``: one Split
    by can split (not an id, a list, a date or free text) whose values are
    read back (never skill file-read evidence)."""
    if not isinstance(key, str) or not key.strip():
        return False
    ok, _ = split.eligible({"key": key, "type": "attribute"})
    return ok


def value_text(attrs, key: str) -> str | None:
    """A unit's value of ``key`` as a group name: as a split reads it, as
    text with its spaces collapsed, at most LABEL_CHARS long; None when the
    unit holds no value."""
    read = split._read_spec({"key": key, "type": "attribute"})
    if not read.keys:
        return None
    stored = attrs if isinstance(attrs, dict) else {}
    value = split._read_value(read, [stored.get(k) for k in read.keys])
    if value is None:
        return None
    text = " ".join(str(split._text(value) or "").split())[:LABEL_CHARS].strip()
    return text or None


def label_of(attrs, key: str, labels) -> str:
    """The group a unit goes to: its value when that is one of the
    grouping's ``labels`` (whatever its case), else Other."""
    text = value_text(attrs, key)
    if text is None:
        return OTHER
    folded = text.casefold()
    for label in labels or []:
        if str(label).casefold() == folded:
            return str(label)
    return OTHER


def _newest(project, *, unit: str, window, limit: int):
    """(unit id, outcome, attrs) of the newest ``limit`` units read."""
    facts = store.facts(project, unit=unit, window=window).order_by("-started_at")
    return list(facts.values_list("unit_id", "outcome", "attrs")[:limit])


def _top(texts, limit: int = MAX_VALUES) -> list[str]:
    """The most held values, most first (ties by name), at most ``limit``.
    Values that differ only in case are one group, named as most units
    spell it (the newest first on a tie); a value that reads Other is Other
    already."""
    counts: Counter = Counter()
    spelled: dict[str, Counter] = defaultdict(Counter)
    for text in texts:
        if not text or text.casefold() == OTHER.casefold():
            continue
        counts[text.casefold()] += 1
        spelled[text.casefold()][text] += 1
    ordered = sorted(counts.items(), key=lambda item: (-item[1], item[0]))
    return [spelled[folded].most_common(1)[0][0] for folded, _ in ordered[:limit]]


def values(project, *, unit: str, key: str, window) -> list[str]:
    """The groups a new grouping split by ``key`` makes: its most held
    values among the newest SAMPLE units read, the groups its preview
    showed."""
    rows = _newest(project, unit=unit, window=window, limit=SAMPLE)
    return _top(value_text(attrs, key) for _, _, attrs in rows)


def groups(
    project,
    *,
    unit: str,
    key: str,
    window,
    lens: str = "preview",
    label: str = "",
    sample: int = SAMPLE,
) -> dict:
    """What a grouping split by ``key`` makes on the newest ``sample`` units
    read, in discovery's shape (``discover.discover``): ``{population,
    sampled, summarised, topics, unit}``, each topic ``{lens, name,
    description, sessions, outcomes, session_ids, subtopics}``, biggest
    first with Other last."""
    rows = _newest(project, unit=unit, window=window, limit=sample)
    texts = {unit_id: value_text(attrs, key) for unit_id, _, attrs in rows}
    kept = _top(texts.values())
    members: dict[str, list[tuple[str, str]]] = {}
    folded = {value.casefold(): value for value in kept}
    for unit_id, outcome, _ in rows:
        text = texts[unit_id]
        name = folded.get(text.casefold(), OTHER) if text else OTHER
        members.setdefault(name, []).append((str(unit_id), str(outcome or "")))
    named = label or split.property_label(key)
    topics: list[dict[str, Any]] = []
    for name in [*kept, OTHER]:
        found = members.get(name)
        if not found:
            continue
        topics.append(
            {
                "lens": lens,
                "name": name,
                "description": (
                    f"{named} is {name}."
                    if name != OTHER
                    else f"Another {named.lower()}, or none."
                ),
                "sessions": len(found),
                "outcomes": dict(Counter(outcome for _, outcome in found if outcome)),
                "session_ids": sorted(unit_id for unit_id, _ in found),
                "subtopics": [],
            }
        )
    topics.sort(key=lambda t: (t["name"] == OTHER, -t["sessions"]))
    return {
        "population": len(rows),
        "sampled": len(rows),
        "summarised": len(rows),
        "topics": topics,
        "unit": unit,
    }


def examples(entry: dict, *, size: int, page: int = 0) -> list[tuple[str, str]]:
    """(unit id, group) of ``size`` units a finished grouping preview put in
    its groups, taken in turn from each group, biggest first, so the
    examples show several groups; ``page`` moves on to the next ones. A unit
    in two groups is taken once, the first time its turn comes."""
    queues = [
        [(str(unit_id), str(topic.get("name") or OTHER)) for unit_id in ids]
        for topic in entry.get("topics") or []
        if (ids := topic.get("session_ids") or [])
    ]
    ordered: list[tuple[str, str]] = []
    taken: set[str] = set()
    depth = max((len(q) for q in queues), default=0)
    for index in range(depth):
        for queue in queues:
            if index < len(queue) and queue[index][0] not in taken:
                taken.add(queue[index][0])
                ordered.append(queue[index])
    return page_of(ordered, size=size, page=page)


def page_of(ordered: list, *, size: int, page: int = 0) -> list:
    """The ``page``-th ``size`` items of ``ordered``, wrapping round to the
    start, never holding one item twice."""
    if not ordered:
        return []
    start = (max(0, int(page)) * size) % len(ordered)
    picked = ordered[start : start + size]
    if len(picked) < size and len(ordered) > len(picked):
        picked += ordered[: min(size - len(picked), start)]
    return picked


def _said(text) -> str:
    return " ".join(str(text or "").split()).casefold()


def distinct(rows: list[dict]) -> list[dict]:
    """Example rows (``{session_id, excerpt, label}``) with no session and no
    opening words shown twice: many units can open with the same words, and
    the design lists each opening once."""
    seen_ids: set[str] = set()
    seen_said: set[str] = set()
    out = []
    for row in rows:
        unit_id, said = str(row.get("session_id") or ""), _said(row.get("excerpt"))
        if unit_id in seen_ids or said in seen_said:
            continue
        seen_ids.add(unit_id)
        seen_said.add(said)
        out.append(row)
    return out
