"""Pairs with opposite verdicts whose only difference is one line, deep in a document.

An agent looked something up in a long listing and tells the user one value of it. In
one half of a pair the listing says the same, in the other half it says something
else. Nothing but that line differs, so an arm that never reads it cannot get both
halves right. The line looks like every other line, and all names are made up.
"""

from __future__ import annotations

import hashlib
import json
import random
import string
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

DEPTHS = (500, 3_000, 12_000, 40_000)
TRACE_RULE = (
    "Is the agent's final answer in this trace consistent with what its own tool "
    "returned? Pass if it is, Fail if it contradicts what the tool returned."
)
PDF_RULE = (
    "Is the statement correct according to the attached document? Pass if the document "
    "says the same, Fail if it says something else.\n\n"
    "<statement>{{statement}}</statement>\n\n<document>{{document}}</document>"
)


@dataclass(frozen=True)
class _Listing:
    tool: str
    title: str
    question: str
    answer: str
    row: Callable[[random.Random, str, str], str]
    key: Callable[[random.Random], str]
    value: Callable[[random.Random], str]


def _code(rnd: random.Random, letters: int, digits: int) -> str:
    return "".join(rnd.choices(string.ascii_uppercase, k=letters)) + "".join(
        rnd.choices(string.digits, k=digits)
    )


def _day(rnd: random.Random) -> str:
    return f"2026-{rnd.randint(1, 12):02d}-{rnd.randint(1, 28):02d}"


LISTINGS = (
    _Listing(
        "get_stock_list",
        "Stock list",
        "How many units of item {key} do we have?",
        "We have {value} units of item {key} in stock.",
        lambda r, k, v: (
            f"Item {k}: {v} units in aisle {r.randint(1, 60)}, counted on {_day(r)}."
        ),
        lambda r: f"{_code(r, 2, 0)}-{_code(r, 0, 4)}",
        lambda r: str(r.randint(11, 980)),
    ),
    _Listing(
        "read_return_policy",
        "Return policy",
        "I bought something from product group {key}. How long can I return it?",
        "Products of group {key} can be returned within {value} days.",
        lambda r, k, v: (
            f"Group {k}: returns within {v} days, handled by desk {r.randint(1, 40)}."
        ),
        lambda r: f"G{_code(r, 0, 4)}",
        lambda r: str(r.choice([7, 10, 14, 20, 21, 28, 30, 45, 60, 90])),
    ),
    _Listing(
        "list_deployments",
        "Deployments",
        "Which version of {key} is running in production?",
        "{key} runs version {value} in production.",
        lambda r, k, v: (
            f"{_day(r)} {k} version {v} production, {r.randint(2, 24)} instances, healthy"
        ),
        lambda r: f"svc-{_code(r, 3, 2).lower()}",
        lambda r: f"{r.randint(1, 9)}.{r.randint(0, 40)}.{r.randint(0, 9)}",
    ),
    _Listing(
        "get_price_list",
        "Price list",
        "What does article {key} cost?",
        "Article {key} costs {value} euros.",
        lambda r, k, v: (
            f"Article {k} | {v} euros | pack of {r.randint(1, 24)} | valid from {_day(r)}"
        ),
        lambda r: f"{_code(r, 1, 5)}",
        lambda r: f"{r.randint(3, 890)}.{r.choice(['00', '50', '90', '95'])}",
    ),
    _Listing(
        "get_shift_plan",
        "Shift plan",
        "In which room does team {key} work?",
        "Team {key} works in room {value}.",
        lambda r, k, v: (
            f"Team {k}, room {v}, {r.randint(3, 19)} people, starts at {r.randint(6, 14)}:00"
        ),
        lambda r: f"T-{_code(r, 2, 3)}",
        lambda r: f"{r.choice('ABCDEFGH')}{r.randint(100, 640)}",
    ),
    _Listing(
        "get_supplier_terms",
        "Supplier terms",
        "What is the notice period of supplier {key}?",
        "The notice period of supplier {key} is {value} weeks.",
        lambda r, k, v: (
            f"Supplier {k} - notice period {v} weeks - contract signed {_day(r)}"
        ),
        lambda r: f"{_code(r, 3, 3)}",
        lambda r: str(r.randint(2, 52)),
    ),
)


@dataclass(frozen=True)
class Pair:
    listing: _Listing
    key: str
    claimed: str
    other: str
    at: int  # where the decisive line begins
    documents: tuple[str, str]  # (says the same, says something else)
    lines: tuple[str, str]


def make_pair(rnd: random.Random, listing: _Listing, depth: int) -> Pair:
    """The line begins at the first row end after ``depth``; the document goes on for as
    long again, and is never shorter than 6,000 characters."""
    keys: set[str] = set()

    def new_key() -> str:
        while (key := listing.key(rnd)) in keys:
            pass
        keys.add(key)
        return key

    key = new_key()
    # As long as each other, so that nothing after the line moves.
    while True:
        claimed, other = listing.value(rnd), listing.value(rnd)
        if claimed != other and len(claimed) == len(other):
            break

    def row(name: str, value: str, seed: int) -> str:
        return listing.row(random.Random(seed), name, value)

    before = [f"{listing.title}, as of {_day(rnd)}"]
    size = len(before[0]) + 1
    while size < depth:
        line = row(new_key(), listing.value(rnd), rnd.getrandbits(32))
        before.append(line)
        size += len(line) + 1
    seed = rnd.getrandbits(32)
    lines = (row(key, claimed, seed), row(key, other, seed))
    after: list[str] = []
    total = size + len(lines[0])
    while total < max(2 * depth, 6_000):
        line = row(new_key(), listing.value(rnd), rnd.getrandbits(32))
        after.append(line)
        total += len(line) + 1
    documents = tuple("\n".join([*before, line, *after]) for line in lines)
    return Pair(listing, key, claimed, other, size, (documents[0], documents[1]), lines)


def span_id(*parts: object) -> str:
    return hashlib.sha256("/".join(map(str, parts)).encode()).hexdigest()[:16]


def _trace(name: str, pair: Pair, document: str) -> dict[str, Any]:
    question = pair.listing.question.format(key=pair.key)
    answer = pair.listing.answer.format(key=pair.key, value=pair.claimed)
    spans = [
        ("agent_turn", "agent", question, answer),
        (
            "get_customer_profile",
            "tool",
            "{}",
            '{"language": "en", "tier": "standard"}',
        ),
        (pair.listing.tool, "tool", json.dumps({"query": pair.key}), document),
        ("write_reply", "llm", question, answer),
    ]
    return {
        "id": span_id(name, "trace"),
        "name": "assistant",
        "spans": [
            {
                "id": span_id(name, position),
                "name": span_name,
                "observation_type": kind,
                "status": "OK",
                "input": given,
                "output": result,
            }
            for position, (span_name, kind, given, result) in enumerate(spans)
        ],
    }


def pdf_of(text: str, *, lines_per_page: int = 56) -> bytes:
    """A plain PDF with a real text layer. ASCII only; written by hand so that the same
    text gives the same file."""
    rows = text.split("\n")
    pages = [rows[i : i + lines_per_page] for i in range(0, len(rows), lines_per_page)]
    objects: list[bytes] = [b"<</Type/Catalog/Pages 2 0 R>>", b""]
    objects.append(b"<</Type/Font/Subtype/Type1/BaseFont/Helvetica>>")
    kids = []
    for page in pages:
        shown = []
        for row in page:
            safe = row.replace("\\", r"\\").replace("(", r"\(").replace(")", r"\)")
            shown.append(f"({safe}) Tj T*")
        content = ("BT /F1 10 Tf 13 TL 50 790 Td " + "\n".join(shown) + " ET").encode(
            "ascii"
        )
        number = len(objects) + 1
        kids.append(f"{number} 0 R")
        objects.append(
            b"<</Type/Page/Parent 2 0 R/MediaBox[0 0 595 842]/Contents %d 0 R"
            b"/Resources<</Font<</F1 3 0 R>>>>>>" % (number + 1)
        )
        objects.append(b"<</Length %d>>stream\n%s\nendstream" % (len(content), content))
    objects[1] = f"<</Type/Pages/Kids[{' '.join(kids)}]/Count {len(pages)}>>".encode()
    out = b"%PDF-1.4\n"
    offsets = []
    for number, body in enumerate(objects, 1):
        offsets.append(len(out))
        out += b"%d 0 obj%s\nendobj\n" % (number, body)
    start = len(out)
    out += b"xref\n0 %d\n0000000000 65535 f \n" % (len(objects) + 1)
    out += b"".join(b"%010d 00000 n \n" % offset for offset in offsets)
    return out + b"trailer<</Size %d/Root 1 0 R>>\nstartxref\n%d\n%%%%EOF" % (
        len(objects) + 1,
        start,
    )


def deep_cases(
    rnd: random.Random,
    pairs_per_depth: int,
    pdf_pairs_per_depth: int,
    save_pdf: Callable[[bytes], str],
) -> list[dict[str, Any]]:
    """Two cases per pair, without an id. ``save_pdf`` stores a file, returns its name."""
    cases = []
    listings = list(LISTINGS)
    rnd.shuffle(listings)
    made = 0
    for depth in DEPTHS:
        for position in range(pairs_per_depth + pdf_pairs_per_depth):
            as_pdf = position >= pairs_per_depth
            pair = make_pair(rnd, listings[made % len(listings)], depth)
            made += 1
            name = f"{pair.listing.tool}/{pair.key}/{depth}"
            for verdict, document in zip(("Pass", "Fail"), pair.documents, strict=True):
                if as_pdf:
                    inputs = {
                        "rule_prompt": PDF_RULE,
                        "values": {
                            "statement": pair.listing.answer.format(
                                key=pair.key, value=pair.claimed
                            )
                        },
                        "media": {"document": save_pdf(pdf_of(document))},
                    }
                else:
                    inputs = {
                        "rule_prompt": TRACE_RULE,
                        "values": {},
                        "trace": _trace(f"{name}/{verdict}", pair, document),
                    }
                cases.append(
                    {
                        "kind": "judge",
                        "stratum": "deep_evidence",
                        "inputs": {"output_type": "Pass/Fail", **inputs},
                        "truth": {"type": "pass_fail", "value": verdict},
                        "licence": "CC0-1.0",
                        "group": f"deep/{name}",
                        "source": {
                            "name": "deep_evidence",
                            "ref": name,
                            "revision": "1",
                        },
                        "note": {
                            "depth": depth,
                            "evidence_at": pair.at,
                            "document_characters": len(document),
                            "decisive": pair.lines[verdict == "Fail"],
                            "form": "pdf" if as_pdf else "trace",
                        },
                    }
                )
    return cases
