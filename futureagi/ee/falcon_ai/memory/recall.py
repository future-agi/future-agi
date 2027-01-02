"""Which workspace memories a chat turn reads.

Never less than the old loop shows: its newest twenty are read by its own code, with its
own patience, and stand in the prompt as ever. On top of them come memories that a person
asked to save and memories that fit the message. Only this second part has a time limit.
Whatever goes wrong in it, the turn has what it has today.
"""

from __future__ import annotations

import asyncio
import json
import time
from collections.abc import Awaitable, Callable
from functools import partial
from operator import itemgetter
from typing import Any, Literal

import structlog
from channels.db import database_sync_to_async
from django.conf import settings

from ee.agent_runtime.contracts import Recall
from ee.falcon_ai.memory.store import newest_memories, shown_today
from ee.falcon_ai.memory.words import ranked_by_words
from ee.falcon_ai.prompt_builder import (
    MAX_MEMORY_SECTION_CHARS,
    MAX_MEMORY_VALUE_CHARS,
    MEMORY_BLOCK_CLOSE,
    MEMORY_BLOCK_NOTICE,
    MEMORY_BLOCK_OPEN,
    _memory_text,
)

logger = structlog.get_logger(__name__)

# The IDs of the memories that fit the question, best first.
Rank = Callable[[str, list[dict[str, Any]]], Awaitable[list[str]]]

# ``PromptBuilder`` shows no more than 20 memories, and has these lines around them.
_SHOWN = 20
_BLOCK_CHARS = len(
    "\n".join([MEMORY_BLOCK_NOTICE, MEMORY_BLOCK_OPEN, "", MEMORY_BLOCK_CLOSE])
)

# What may come on top: so many characters, memories of a person, and matching ones.
MORE_CHARS = 6_000
_ASKED = 5
_MATCHED = 10
# For all of that, the wait for the database included. Postgres ends the read itself.
_MORE_SECONDS = 3.0
_READ_SECONDS = 1.5
# All chats of a process share one database thread. Who has waited so long for it does
# not read any more, so that the line gets shorter when many start together.
_PATIENCE_SECONDS = 1.0
# A word that more memories than this share have does not choose one of them.
_COMMON = 0.25

# The newest ones that take part in a ranking.
_RANKED = 1_000
# Of a longer message its start and its end, because the question may be in either.
_QUERY_CHARS = 20_000
# What one request to the engine may hold. It has a few fields of its own around the
# records.
_ENGINE_QUERY_CHARS = 4_000
_RANK_BYTES = 512 * 1024 - 2_048
_RECORD_CHARS = 200 + len(": ") + MAX_MEMORY_VALUE_CHARS
_as_json = json.JSONEncoder(ensure_ascii=False).encode


async def recall(
    tool_context: Any,
    query: str,
    char_budget: int,
    *,
    use_omega: bool,
    more_chars: int = MORE_CHARS,
) -> Recall:
    """What the old loop shows within ``char_budget``, and more within ``more_chars``.

    With ``use_omega`` and the setting ``OMEGA_ENGINE_MEMORY``, the memory child of the
    engine finds what fits the message. It is off by default: ``recall_check`` finds no
    gain in it. Never raises.
    """
    try:
        today = await shown_today(tool_context)
    except Exception as exc:  # noqa: BLE001 - see the module text
        logger.warning("falcon_memories_not_loaded", error=type(exc).__name__)
        return Recall([], "recency")
    if not today:
        return Recall([], "all")
    asked = time.monotonic()

    def read() -> list[dict[str, Any]]:
        if time.monotonic() - asked > _PATIENCE_SECONDS:
            raise TimeoutError
        return newest_memories(tool_context, _RANKED, _READ_SECONDS)

    try:
        async with asyncio.timeout(_MORE_SECONDS):
            rows = await database_sync_to_async(read)()
    except Exception as exc:  # noqa: BLE001 - see the module text
        _by_recency(type(exc).__name__, len(today))
        return await choose([], query, char_budget, today=today)
    until = asked + _MORE_SECONDS
    rank: Rank = partial(by_words, until=until)
    ranked_by: Literal["words", "engine"] = "words"
    if use_omega and getattr(settings, "OMEGA_ENGINE_MEMORY", False) is True:
        rank, ranked_by = by_engine, "engine"
    return await choose(
        rows, query, char_budget, rank, until, ranked_by, more_chars, today
    )


async def choose(
    rows: list[dict[str, Any]],
    query: str,
    char_budget: int,
    rank: Rank | None = None,
    until: float | None = None,
    ranked_by: Literal["words", "engine"] = "words",
    more_chars: int = MORE_CHARS,
    today: list[dict[str, Any]] | None = None,
) -> Recall:
    """The rule of ``recall`` for memories already read, newest first. Without ``rank``
    it is what the old loop shows."""
    # By name, which only one memory of a workspace has: the read of the old loop
    # brings no IDs.
    by_name = {str(row["key"]): row for row in rows}
    first = (rows if today is None else today)[:_SHOWN]
    whole, cut = _as_today(first, char_budget, by_name)
    seen = {entry["key"] for entry in whole}
    rest = [row for row in rows if str(row["key"]) not in seen]
    asked: list[dict[str, str]] = []
    matched: list[dict[str, str]] = []

    def result(ranked_by: Literal["all", "words", "engine", "recency"]) -> Recall:
        shown = [*whole, *cut]
        names = [entry["key"] for entry in (*shown, *asked, *matched)]
        asked_for = [name for name in names if _is_asked(by_name.get(name, {}))]
        return Recall(shown, ranked_by, asked, matched, asked_for)

    is_all = len(first) < _SHOWN or (rows and not rest)
    if len(whole) == len(first) and is_all:
        return result("all")
    if rank is None:
        return result("recency")
    ids: list[str] = []
    try:
        seconds = None if until is None else until - time.monotonic()
        async with asyncio.timeout(seconds):
            ids = await rank(_both_ends(str(query or "")), rows)
        # The engine is not trusted: an ID that is not ours, or one it names twice, is
        # not there to take, and then the whole answer counts for nothing.
        by_id = {str(row["id"]): row for row in rows}
        best = [by_id.pop(id_) for id_ in ids]
        reason = "no_match"
    except Exception as exc:  # noqa: BLE001 - any fault means recency
        best, reason = [], getattr(exc, "code", type(exc).__name__)
    if not best:
        _by_recency(reason, len(rows))
    by_a_person = sorted(
        filter(_is_asked, rest), key=itemgetter("updated_at"), reverse=True
    )
    asked, matched = _fill(
        by_a_person,
        [row for row in best if str(row["key"]) not in seen],
        min(more_chars, MORE_CHARS),
    )
    if any(entry["key"] == cut[0]["key"] for entry in (*asked, *matched) if cut):
        cut = []  # It stands there whole now, so its beginning is not needed.
    return result(ranked_by if best else "recency")


async def by_words(
    query: str, rows: list[dict[str, Any]], *, until: float | None = None
) -> list[str]:
    """The rule of ``search_memory``. In a thread, because all chats of a process share
    one event loop, and a thousand long memories take a while."""
    texts = [(str(row["id"]), f"{row['key']}: {row['value']}") for row in rows]
    rank = partial(ranked_by_words, common=_COMMON)
    return await asyncio.to_thread(rank, query, texts, until)


async def by_engine(query: str, rows: list[dict[str, Any]]) -> list[str]:
    """Omega's ranking, in the memory child of the engine."""
    # Imported here: without the setting nothing of the engine is touched.
    from ee.agent_runtime.omega_driver import rank_memories

    # Half of an emoji, as a browser may cut it, cannot be sent.
    query = query[:_ENGINE_QUERY_CHARS].encode("utf-8", "replace").decode()
    records = _records(rows, query)
    return await rank_memories(query, records, len(records))


def _by_recency(reason: str, memories: int) -> None:
    """``ranked_by`` cannot tell a fault from a question without a match. This can."""
    logger.info("falcon_memory_by_recency", reason=reason, memories=memories)


def _both_ends(query: str) -> str:
    if len(query) <= _QUERY_CHARS:
        return query
    return f"{query[: _QUERY_CHARS // 2]} {query[-_QUERY_CHARS // 2 :]}"


def _is_asked(row: dict[str, Any]) -> bool:
    return row.get("source") == "user"


def _entry(row: dict[str, Any]) -> dict[str, str]:
    return {name: str(row.get(name, "")) for name in ("id", "key", "value")}


def _chars(entry: dict[str, str]) -> int:
    """Characters of the line ``- key: value`` in the prompt, escaped, with its end."""
    return len(_memory_text(entry["key"])) + len(_memory_text(entry["value"])) + 5


def _as_today(
    rows: list[dict[str, Any]], char_budget: int, by_name: dict[str, dict[str, Any]]
) -> tuple[list[dict[str, str]], list[dict[str, str]]]:
    """What ``PromptBuilder`` shows of the newest: the whole ones, and the one of which
    it shows the beginning, if there is one."""
    room = min(char_budget, MAX_MEMORY_SECTION_CHARS) - _BLOCK_CHARS
    whole: list[dict[str, str]] = []
    for row in rows[:_SHOWN]:
        entry = _entry(row)
        entry["id"] = str(by_name.get(entry["key"], entry)["id"])
        chars = _chars(entry)
        if chars > room:
            beginning = room - len(_memory_text(entry["key"])) - 8 > 16
            return whole, [entry] * beginning
        whole.append(entry)
        room -= chars
    return whole, []


def _fill(
    by_a_person: list[dict[str, Any]], best: list[dict[str, Any]], room: int
) -> tuple[list[dict[str, str]], list[dict[str, str]]]:
    """As many of both as fit whole, each one once. The first of each kind goes before
    the others, so that long ones of one kind cannot take the place of both."""
    asked: list[dict[str, str]] = []
    matched: list[dict[str, str]] = []
    taken = set()
    for chosen, most, rows in (
        (asked, 1, by_a_person),
        (matched, 1, best),
        (asked, _ASKED, by_a_person),
        (matched, _MATCHED, best),
    ):
        for row in rows:
            if len(chosen) == most:
                break
            if row["id"] in taken or len(row["key"]) + len(row["value"]) + 5 > room:
                continue
            entry = _entry(row)
            if (chars := _chars(entry)) <= room:
                chosen.append(entry)
                taken.add(row["id"])
                room -= chars
    return asked, matched


def _records(rows: list[dict[str, Any]], query: str) -> list[dict[str, str]]:
    """The newest memories as the engine reads them, as many as one request may hold."""
    left = _RANK_BYTES - len(_as_json(query).encode())
    records = []
    for row in rows[:_RANKED]:
        record = {
            "id": str(row["id"]),
            # Longer ones are older than today's limit. Their start has to do.
            "text": f"{row['key']}: {row['value']}"[:_RECORD_CHARS],
            "updated_at": row["updated_at"].isoformat(),
        }
        left -= len(_as_json(record).encode()) + 1
        if left < 0:
            break
        records.append(record)
    return records
