"""No change without a record: what the turns of a chat have started.

Before a tool that changes something runs, it is written down with the chat. The entry
leaves only in the transaction that saves the reply which tells of the call. So a
change is known in the next turn too when the worker died, the database was away or a
second message came while the first was still at work.

One whose outcome nobody knows stays longer, marked as told: an exact repeat needs a yes.
It ends when the user has said that yes and the call has run again.

Kept under a key of its own in ``Conversation.metadata``. Two turns can work on one chat,
so nobody stores the whole metadata from a copy: ``change_key`` is the way to write it.
Loaded by v2 runs, and by the chat socket when it saves a reply.
"""

from __future__ import annotations

import math
import re
import uuid
from collections.abc import Callable, Iterable
from datetime import UTC, datetime, timedelta
from typing import Any

import structlog
from django.apps import apps
from django.db import DatabaseError, transaction

from ee.falcon_ai.chat_metadata import change_stored_metadata

logger = structlog.get_logger(__name__)

CHANGES_KEY = "falcon_changes"
MAX_CHANGES = 50
MAX_AGE = timedelta(days=7)
# Of the arguments of one call, as text.
MAX_VALUE_CHARS = 200
MAX_VALUES = 20
MAX_TOLD_CHARS = 300  # of one entry in the note that the next turn reads
MAX_NOTE_CHARS = 6_000  # of all of them
# How often the entry of a call is tried before the call is given up, and the pauses.
# A connection that died with the database fails once more after it is back.
WRITE_PAUSES = (0.0, 0.2, 0.8)

NOT_RECORDED = (
    "Not run, nothing was changed: this chat could not write down the change before it "
    "is made. Try again in a moment, or tell the user."
)
_TITLE = (
    "## Changes of this chat that no saved reply tells of\n"
    "Earlier messages of this chat started them. Their reply was lost, or is still being "
    "written. Each of them may have been made: check the current state before you do one "
    "of them again."
)
_UUID = re.compile(r"[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}")


# ── Text that Postgres takes ──


def savable(value: Any) -> Any:
    """The same value, as Postgres can store it. Nothing else about it changes.

    PostgreSQL takes no NUL, no half of a character and no NaN, in a text or anywhere in
    a JSON value, and one of them would lose the whole reply.
    """
    if isinstance(value, str):
        return whole_text(value.replace("\0", "") if "\0" in value else value)
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, dict):
        kept: dict[Any, Any] = {}
        for key, item in value.items():
            name = savable(key)
            while name is not key and name != key and (name in kept or name in value):
                # Two names became the same. No field may get lost.
                name += "\ufffd"
            kept[name] = savable(item)
        return kept
    if isinstance(value, (list, tuple)):
        return [savable(item) for item in value]
    return value


def whole_text(text: str) -> str:
    """``text`` with the two halves of a character joined where a stream was cut
    between them, and U+FFFD for a half that stands alone."""
    if text.isascii():
        return text
    try:
        text.encode("utf-8")
    except UnicodeEncodeError:
        return text.encode("utf-16-le", "surrogatepass").decode("utf-16-le", "replace")
    return text


# ── One key of the metadata ──


def change_key(conversation_id: Any, key: str, change: Callable[[Any], Any]) -> Any:
    """Let ``change`` make a new value of one key from the stored one, and return it. None
    takes the key away. See ``change_stored_metadata``."""

    def edit(metadata: dict[str, Any]) -> Any:
        value = change(metadata.pop(key, None))
        if value is not None:
            metadata[key] = value
        return value

    value, _ = change_stored_metadata(conversation_id, edit)
    return value


# ── The entries in the metadata ──


def _entries(metadata: Any) -> list[dict[str, Any]]:
    stored = metadata.get(CHANGES_KEY) if isinstance(metadata, dict) else None
    if not isinstance(stored, list):
        return []
    return [entry for entry in stored if isinstance(entry, dict) and entry.get("id")]


def _started(entry: dict[str, Any]) -> datetime | None:
    try:
        started = datetime.fromisoformat(str(entry.get("started_at")))
    except ValueError:
        return None
    return started if started.tzinfo else started.replace(tzinfo=UTC)


def _worth_keeping(entries: list[dict[str, Any]]) -> list[dict[str, Any]]:
    oldest = datetime.now(UTC) - MAX_AGE
    recent = [e for e in entries if (_started(e) or oldest) > oldest]
    return recent[-MAX_CHANGES:]


def open_changes(metadata: Any) -> list[dict[str, Any]]:
    """What earlier or parallel turns started and no saved reply tells of."""
    return _worth_keeping(_entries(metadata))


def with_changes_of(
    row: Any,
    updated: dict[str, Any] | None,
    run: str,
    record: ChangeRecord | None = None,
) -> Any:
    """The metadata to save with the reply of ``run``, or None if it stays as it is.

    ``row`` is what the locked row holds, ``updated`` what this turn wants to store. The
    entries of this turn go, because its reply tells of the calls. Those of others stay,
    also where ``updated`` was copied before they came. ``record`` knows which of this
    turn ended with an unknown outcome, and which older ones ran again on a yes.
    """
    before = _entries(row)
    after = [entry for entry in before if entry.get("run") != run]
    if record is not None:
        after = record.after_reply(after)
    after = _worth_keeping(after)
    if updated is None and after == before:
        return None
    if updated is None:
        updated = dict(row) if isinstance(row, dict) else {}
    updated = {key: value for key, value in updated.items() if key != CHANGES_KEY}
    return {**updated, CHANGES_KEY: after} if after else updated


# ── One turn ──


class ChangeRecord:
    """The changes of one turn: written before they start, and what came of them."""

    def __init__(self, conversation: Any, run: str):
        self.conversation = conversation
        self.run = run
        self._own: dict[str, dict[str, Any]] = {}
        self._repeated: dict[str, frozenset[str]] = {}

    @property
    def is_kept(self) -> bool:
        """Whether there is a chat to write into. A judge has only a stand-in, and runs
        also where Falcon is not installed."""
        if not apps.is_installed("ee.falcon_ai"):
            return False
        from ee.falcon_ai.models import Conversation

        return isinstance(self.conversation, Conversation) and bool(
            self.conversation.pk
        )

    def add(
        self, *, tool: str, digest: str, args: Any, repeats: Iterable[str] = ()
    ) -> str:
        """A new entry, not written yet; returns its ID. ``repeats``: the entries of the
        same call by earlier turns, which end when this one has run."""
        entry_id = uuid.uuid4().hex
        self._repeated[entry_id] = frozenset(repeats)
        self._own[entry_id] = {
            "id": entry_id,
            "run": self.run,
            "tool": tool,
            "args": _short(savable(args)),
            "digest": digest,
            "started_at": datetime.now(UTC).isoformat(timespec="seconds"),
            "outcome": None,
        }
        return entry_id

    def drop(self, entry_ids: Iterable[str]) -> None:
        """Calls that never started."""
        for entry_id in entry_ids:
            if entry_id in self._own:
                self._own[entry_id]["outcome"] = "not_started"

    def note(self, entry_id: str, outcome: str, made: str | None = None) -> str:
        """``done``, ``failed`` or ``unknown``, and the ID of what was made. Returns when
        the call was started."""
        self._own[entry_id]["outcome"] = outcome
        if made and _UUID.fullmatch(made):
            self._own[entry_id]["made"] = made
        return str(self._own[entry_id]["started_at"])

    def write(self) -> bool:
        """Bring the row up to date with the entries of this turn. Runs on a database
        thread. False when it could not be written."""
        try:
            change_key(self.conversation.pk, CHANGES_KEY, self._with_own)
        except DatabaseError as exc:
            logger.warning("falcon_change_not_written", error=type(exc).__name__)
            transaction.get_connection().close_if_unusable_or_obsolete()
            return False
        return True

    def _with_own(self, stored: Any) -> list[dict[str, Any]] | None:
        others = [
            e for e in _entries({CHANGES_KEY: stored}) if e["id"] not in self._own
        ]
        own = [e for e in self._own.values() if e["outcome"] != "not_started"]
        return _worth_keeping(self._without_repeated(others) + own) or None

    def _without_repeated(self, others: list[dict[str, Any]]) -> list[dict[str, Any]]:
        ended = {
            entry_id
            for own_id, entry in self._own.items()
            if entry["outcome"] not in (None, "not_started")
            for entry_id in self._repeated[own_id]
        }
        return [entry for entry in others if entry["id"] not in ended]

    def after_reply(self, others: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """What stays written down once the reply of this turn is saved."""
        for entry in self._own.values():
            # Its call was cut off, and nobody came to say so.
            entry["outcome"] = entry["outcome"] or "unknown"
        unknown = [e for e in self._own.values() if e["outcome"] == "unknown"]
        return self._without_repeated(others) + [{**e, "told": True} for e in unknown]


def _short(value: Any, left: list[int] | None = None) -> Any:
    left = [MAX_VALUES] if left is None else left
    if isinstance(value, (dict, list)) and not value:
        left[0] -= 1
    if isinstance(value, dict):
        kept = {}
        for key, item in value.items():
            if left[0] <= 0:
                break
            kept[str(key)[:MAX_VALUE_CHARS]] = _short(item, left)
        return kept
    if isinstance(value, list):
        return [_short(item, left) for item in value[:MAX_VALUES] if left[0] > 0]
    left[0] -= 1
    if isinstance(value, str) and len(value) > MAX_VALUE_CHARS:
        return value[:MAX_VALUE_CHARS] + "…"
    return value


# ── What the model reads ──


def changes_note(entries: list[dict[str, Any]], typed: str) -> str:
    """What the next turn has to know, as text for the system prompt.

    ``typed`` is what the user wrote in this chat. A name that they did not write is a
    customer's text and could be an instruction, so it stays out: IDs, numbers and their
    own words are enough to look a thing up.
    """
    said = folded(typed)
    lines: list[str] = []
    left = [entry for entry in entries if not entry.get("told")]
    while left:
        if sum(map(len, lines)) > MAX_NOTE_CHARS:
            lines.append(f"- and {len(left)} more, started before these.")
            break
        entry = left.pop()
        args = ", ".join(_told(entry.get("args"), said))
        if len(args) > MAX_TOLD_CHARS:
            args = f"{args[:MAX_TOLD_CHARS]}…"
        outcome = {
            "done": "it was made",
            "failed": "the tool reported an error",
            "unknown": "nobody knows whether it was made",
        }.get(str(entry.get("outcome")), "no outcome is known, it may still be running")
        made = str(entry.get("made") or "")
        lines.append(
            f"- {entry.get('tool')}({args}), started {entry.get('started_at')} by "
            f"message {str(entry.get('run'))[:8]}: {outcome}."
            + (f" Its ID: {made}." if _UUID.fullmatch(made) else "")
        )
    return "\n".join([_TITLE, *lines]) if lines else ""


def told_arguments(args: dict[str, Any], said: str, most: int) -> str:
    """Arguments of an earlier call in at most ``most`` characters, each text that the
    user did not write left out. ``said``: what they wrote, ``folded``."""
    shown = ""
    for part in _told(args, said):
        shown += f", {part}" if shown else part
        if len(shown) >= most:
            break
    return shown[:most]


def folded(text: str) -> str:
    return " ".join(text.casefold().split())


def _told(value: Any, said: str, name: str = "") -> Iterable[str]:
    if isinstance(value, dict):
        for key, item in value.items():
            yield from _told(item, said, str(key))
    elif isinstance(value, list):
        for item in value:
            yield from _told(item, said, name)
    elif value is not None:
        plain = (
            isinstance(value, (bool, int, float))
            or _UUID.fullmatch(str(value))
            or (folded(str(value)) and folded(str(value)) in said)
        )
        shown = str(value) if plain else "(text)"
        yield f"{name}={shown}" if re.fullmatch(r"\w{1,64}", name) else shown
