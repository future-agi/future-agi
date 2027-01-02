"""How often a chat turn gets the memory it needs, and by which way to choose.

    cd futureagi
    OMEGA_ENGINE_NODE=/path/to/node \\
    OMEGA_ENGINE_BUNDLE=$PWD/omega-engine/dist/engine.mjs \\
    python -m ee.falcon_ai.memory.recall_check

It asks the questions of ``fixtures`` and lets ``recall``'s own rule choose:

- newest 20: what a chat shows today, and what each other way has as well
- random order: what chance finds on top of it
- textbook words: BM25, to see whether our own rule is a good one
- words: ``recall`` as it is shipped
- engine: ``recall`` with ``OMEGA_ENGINE_MEMORY``, in the real memory child

A memory counts as found only when it stands whole in the prompt that
``PromptBuilderV2`` writes. No model and no database are needed.

Questions in the memory's own words and questions in other words are reported apart. A
word ranking is good at the first kind, so one total would only tell how many of them
there are. The first kind is also asked inside of longer messages.

Exit code 1: "words" does not even clearly find more than the newest twenty and a random
order when the question has the memory's own words, or there is no engine to compare.
"""

from __future__ import annotations

import asyncio
import logging
import math
import os
import random
import re
import sys
import time
from collections import Counter
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field, replace
from functools import lru_cache
from html import escape
from statistics import mean, median
from typing import Any

import structlog

from ee.agent_runtime.contracts import EngineFault, Recall
from ee.falcon_ai.memory.fixtures import LONGER, MEMORIES, QUESTIONS, Question
from ee.falcon_ai.memory.recall import Rank, by_engine, by_words, choose
from ee.falcon_ai.prompt_builder import MAX_MEMORY_SECTION_CHARS
from ee.falcon_ai.prompt_builder_v2 import PromptBuilderV2

ASKED = [question for question in QUESTIONS if question.needs]
NOT_NEEDED = [question for question in QUESTIONS if not question.needs]
RANDOM_ORDERS = 5
# A difference that chance alone explains less often than this is a clear one.
CLEAR = 0.05
# After three starts in a minute the engine client pauses for another minute.
_START_SECONDS = 90.0
_TRIES = 5


class NoEngine(Exception):
    """The measurement cannot be made. The text says what to do."""


@dataclass(frozen=True)
class Arm:
    """How one way to choose did, question by question."""

    found: list[float]  # share of the tries in which every needed memory was there
    # Place in the whole order at which all needed memories have been named, from 1.
    places: list[float]
    seconds: list[float] = field(default_factory=list, compare=False)  # of one choice

    def rate(self) -> float:
        return mean(self.found)

    def only(self, wanted: Callable[[Question], bool]) -> Arm:
        kept = [at for at, question in enumerate(ASKED) if wanted(question)]
        columns = (self.found, self.places, self.seconds)
        return Arm(*([column[at] for at in kept] for column in columns))


# The two kinds of questions that are reported apart.
GROUPS: dict[str, Callable[[Question], bool]] = {
    "In the memory's own words": lambda question: question.kind == "same",
    "In other words": lambda question: question.kind != "same",
}


def in_prompt(result: Recall) -> set[str]:
    """The IDs of the memories that the model can read from beginning to end."""
    more = result.more()
    text = PromptBuilderV2()._memories(result.entries, MAX_MEMORY_SECTION_CHARS, more)
    return {
        entry["id"]
        for entry in (*result.entries, *more)
        if f"- {entry['key']}: {escape(entry['value'], quote=False)}\n" in text
    }


async def measure(
    rank: Rank | None, questions: list[Question] = ASKED, tries: int = 1
) -> Arm:
    found, places, seconds = [], [], []
    for question in questions:
        hits, last = 0, 0
        begin = time.perf_counter()
        for _ in range(tries):
            named: list[str] = []
            faults: list[Exception] = []

            async def kept(query, rows, named=named, faults=faults):
                assert rank is not None
                try:
                    named += await rank(query, rows)
                except Exception as exc:
                    faults.append(exc)
                    raise
                return named

            result = await choose(
                MEMORIES,
                question.text,
                MAX_MEMORY_SECTION_CHARS,
                kept if rank else None,
            )
            if faults:
                # recall() goes on with the newest. Here that would be a false result.
                raise faults[0]
            hits += set(question.needs) <= in_prompt(result)
            order = list(dict.fromkeys([*named, *(row["id"] for row in MEMORIES)]))
            last += max(order.index(needed) + 1 for needed in question.needs)
        found.append(hits / tries)
        places.append(last / tries)
        seconds.append((time.perf_counter() - begin) / tries)
    return Arm(found, places, seconds)


# ── The other ways to choose ──────────────────────────────────────────────────


def random_order(seed: int = 7) -> Rank:
    source = random.Random(seed)

    async def rank(query: str, rows: list[dict[str, Any]]) -> list[str]:
        return source.sample([row["id"] for row in rows], len(rows))

    return rank


@lru_cache(maxsize=2_000)
def _words(text: str) -> Counter[str]:
    return Counter(re.findall(r"\w+", text.lower().replace("_", " ")))


async def textbook(query: str, rows: list[dict[str, Any]]) -> list[str]:
    """BM25 over whole words and the whole message."""
    texts = {row["id"]: _words(f"{row['key']} {row['value']}") for row in rows}
    average = mean(words.total() for words in texts.values())
    holding = Counter(word for words in texts.values() for word in words)
    scores: dict[str, float] = {}
    for id_, words in texts.items():
        length = 0.25 + 0.75 * words.total() / average
        for word in _words(query).keys() & words.keys():
            rare = math.log(
                1 + (len(texts) - holding[word] + 0.5) / (holding[word] + 0.5)
            )
            weight = rare * words[word] * 2.2 / (words[word] + 1.2 * length)
            scores[id_] = scores.get(id_, 0.0) + weight
    return sorted(scores, key=scores.__getitem__, reverse=True)


async def engine(query: str, rows: list[dict[str, Any]]) -> list[str]:
    code = ""
    for _ in range(_TRIES):
        try:
            return await by_engine(query, rows)
        except EngineFault as fault:
            code = fault.code
        # On a busy machine one ranking may take longer than a turn would wait.
        await wait_for_engine()
    raise NoEngine(f"The engine stopped answering: {code}.")


async def wait_for_engine(seconds: float = _START_SECONDS) -> None:
    """Its first start may take longer than the two seconds a turn waits for it."""
    from ee.agent_runtime.omega_driver import rank_memories
    from ee.agent_runtime.process import engine_files

    if engine_files() is None:
        raise NoEngine(
            "There is no engine. Set OMEGA_ENGINE_NODE to a Node 26 program and "
            "OMEGA_ENGINE_BUNDLE to the built futureagi/omega-engine/dist/engine.mjs."
        )
    until = time.monotonic() + seconds
    record = {"id": "a", "text": "a", "updated_at": "2026-12-31T00:00:00+00:00"}
    while True:
        try:
            await rank_memories("a", [record], 1)
            return
        except EngineFault as fault:
            if time.monotonic() >= until:
                raise NoEngine(
                    f"The engine does not start: {fault.code}. OMEGA_ENGINE_NODE and "
                    "OMEGA_ENGINE_BUNDLE must name a Node 26 program and a built bundle."
                ) from None
        await asyncio.sleep(1.0)


# ── The result ────────────────────────────────────────────────────────────────


def chance(one: Arm, other: Arm) -> float:
    """Exact McNemar test: how often chance alone gives a difference this large."""
    better = sum(a > b for a, b in zip(one.found, other.found, strict=True))
    worse = sum(a < b for a, b in zip(one.found, other.found, strict=True))
    tail = sum(math.comb(better + worse, k) for k in range(min(better, worse) + 1))
    return min(1.0, tail / 2.0 ** (better + worse - 1))


def luck(one: Arm, rate: float) -> float:
    """How often a way that finds ``rate`` of them finds as many as ``one`` did."""
    asked, hits = len(one.found), round(sum(one.found))
    return sum(
        math.comb(asked, k) * rate**k * (1 - rate) ** (asked - k)
        for k in range(hits, asked + 1)
    )


def table(arms: dict[str, Arm], wanted: Callable[[Question], bool]) -> str:
    kinds = list(dict.fromkeys(question.kind for question in ASKED if wanted(question)))
    lines = [f"{'':20}{'found':>14}{'mean place':>12}{'median':>8}{'ms':>6}"]
    for name, whole in arms.items():
        arm = whole.only(wanted)
        line = (
            f"{name:20}{sum(arm.found):>5.3g}/{len(arm.found)} {arm.rate():>5.0%}"
            f"{mean(arm.places):>12.0f}{median(arm.places):>8.0f}"
            f"{median(arm.seconds) * 1_000:>6.0f}"
        )
        if len(kinds) > 1:
            parts = []
            for kind in kinds:

                def asked_so(question: Question, kind: str = kind) -> bool:
                    return question.kind == kind

                hits = whole.only(asked_so)
                parts.append(f"{kind} {sum(hits.found):.2g}/{len(hits.found)}")
            line += "   " + ", ".join(parts)
        lines.append(line)
    return "\n".join(lines)


async def longer_messages(shapes: Iterable[str] = LONGER) -> str:
    """How many are still found when the question is a part of a longer message."""
    own = [question for question in ASKED if question.kind == "same"]
    lines = [f"The same {len(own)} questions in longer messages, found:"]
    lines.append(f"{'':28}{'textbook words':>16}{'words':>8}")
    for shape in shapes:
        asked = [
            replace(question, text=LONGER[shape](question.text)) for question in own
        ]
        found = [
            sum((await measure(rank, asked)).found) for rank in (textbook, by_words)
        ]
        lines.append(f"{shape:28}{found[0]:>16.0f}{found[1]:>8.0f}")
    return "\n".join(lines)


def is_clearly_better(one: Arm, today: Arm, by_chance: Arm) -> bool:
    return (
        one.rate() > max(today.rate(), by_chance.rate())
        and chance(one, today) < CLEAR
        and luck(one, by_chance.rate()) < CLEAR
    )


def verdict(name: str, ours: Arm, today: Arm, by_chance: Arm) -> str:
    clear = is_clearly_better(ours, today, by_chance)
    return (
        f'"{name}" is {"" if clear else "NOT "}clearly better than the newest 20 and a '
        f"random order: {sum(ours.found):.3g} of {len(ours.found)}, the newest 20 "
        f"{sum(today.found):.3g} (p = {chance(ours, today):.2g}), a random order "
        f"{sum(by_chance.found):.3g} (p = {luck(ours, by_chance.rate()):.2g})."
    )


def comparison(name: str, ours: Arm, other: str, theirs: Arm) -> str:
    p = chance(ours, theirs)
    if p >= CLEAR:
        said = "NOT better than"
    else:
        said = "clearly better than" if ours.rate() > theirs.rate() else "WORSE than"
    return (
        f'"{name}" is {said} "{other}": {sum(ours.found):.3g} against '
        f"{sum(theirs.found):.3g} (p = {p:.2g})."
    )


async def main() -> int:
    arms = {
        "newest 20": await measure(None),
        "random order": await measure(random_order(), tries=RANDOM_ORDERS),
        "textbook words": await measure(textbook),
        "words": await measure(by_words),
    }
    missing = ""
    try:
        await wait_for_engine()
        arms["engine"] = await measure(engine)
    except NoEngine as problem:
        missing = f"recall_check: the engine is not in the table. {problem}"
    sizes = [len(memory["value"]) for memory in MEMORIES]
    newest = await choose(MEMORIES, "", MAX_MEMORY_SECTION_CHARS)
    print(  # noqa: T201 - a command line tool
        f"{len(MEMORIES)} memories of {min(sizes)} to {max(sizes)} characters, "
        f"{mean(sizes):.0f} on average. The prompt holds {len(in_prompt(newest))} of "
        "the newest whole."
    )
    passed = True
    for title, wanted in GROUPS.items():
        some = {name: arm.only(wanted) for name, arm in arms.items()}
        today, by_chance, words = (
            some[name] for name in ("newest 20", "random order", "words")
        )
        print(f"\n{title}: {len(words.found)} questions\n{table(arms, wanted)}")  # noqa: T201 - a command line tool
        print(verdict("words", words, today, by_chance))  # noqa: T201 - a command line tool
        print(comparison("words", words, "textbook words", some["textbook words"]))  # noqa: T201 - a command line tool
        if "engine" in some:
            print(comparison("engine", some["engine"], "words", words))  # noqa: T201 - a command line tool
        if title == "In the memory's own words":
            passed = is_clearly_better(words, today, by_chance)
    print(f"\n{await longer_messages()}")  # noqa: T201 - a command line tool
    ranked = [
        (await choose(MEMORIES, question.text, MAX_MEMORY_SECTION_CHARS, by_words))
        for question in NOT_NEEDED
    ]
    print(  # noqa: T201 - a command line tool
        f"\n{len(NOT_NEEDED)} more questions need no memory. "
        f"{sum(result.ranked_by == 'words' for result in ranked)} of them share a word "
        "with one and get a ranking all the same."
    )
    if missing:
        print(missing, file=sys.stderr)  # noqa: T201 - a command line tool
    return 0 if passed and not missing else 1


if __name__ == "__main__":
    os.environ.setdefault("DJANGO_SETTINGS_MODULE", "tfc.settings.settings")
    # The table alone: no line for every question without a match.
    structlog.configure(
        wrapper_class=structlog.make_filtering_bound_logger(logging.WARNING)
    )
    sys.exit(asyncio.run(main()))
