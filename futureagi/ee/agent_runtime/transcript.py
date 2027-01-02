"""What the model has read in one v2 run, in order. Nothing is ever rewritten.

prefix (system prompt, history, user message, media), then replies, step results
and the host's notes. Every model call sends all of it. The only change an entry
can go through is that an old tool result becomes its receipt, once.

Loaded by v2 runs only.
"""

from __future__ import annotations

import json
from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import Any

from ee.falcon_ai.context_manager import MEDIA_PART_TOKENS, ContextManager

NOT_RUN = "Not run."


def _tokens(text: str) -> int:
    return int(len(text) / ContextManager.CHARS_PER_TOKEN)


def content_tokens(content: Any) -> int:
    """Estimate for a text or a list of parts; media has a fixed cost."""
    if not content:
        return 0
    if isinstance(content, str):
        return _tokens(content)
    total = 0
    for part in content if isinstance(content, list) else [content]:
        kind = part.get("type") if isinstance(part, dict) else None
        if kind in MEDIA_PART_TOKENS:
            total += MEDIA_PART_TOKENS[kind]
        elif kind == "text":
            total += _tokens(part.get("text") or "")
        else:
            total += _tokens(json.dumps(part, default=str))
    return total


def message_tokens(message: dict[str, Any]) -> int:
    """Everything the provider reads: the text, but also the arguments of tool
    calls, thinking blocks and whatever else a reply carries."""
    rest = {
        key: value for key, value in message.items() if key not in ("role", "content")
    }
    return content_tokens(message.get("content")) + (
        _tokens(json.dumps(rest, default=str)) if rest else 0
    )


def schema_tokens(tools: list[dict[str, Any]] | None) -> int:
    return _tokens(json.dumps(tools, default=str)) if tools else 0


@dataclass
class _Entry:
    message: dict[str, Any]
    step: int = 0  # the reply whose tool calls this answers; 0 for anything else
    receipt: str | None = None  # what stands here after trimming
    handle: str | None = None  # of the stored result this entry shows
    same_as: str | None = None  # an earlier handle this entry only points at
    tokens: int = field(init=False)

    def __post_init__(self) -> None:
        self.tokens = message_tokens(self.message)

    def show(self, text: str) -> None:
        self.message = {**self.message, "content": text}
        self.tokens = message_tokens(self.message)


class Transcript:
    def __init__(self, prefix: Iterable[dict[str, Any]]):
        self._prefix = [dict(message) for message in prefix]
        self.prefix_tokens = sum(message_tokens(message) for message in self._prefix)
        self._entries: list[_Entry] = []
        self._newest_step = 0
        self._open: list[_Entry] = []  # answers of the newest step, in call order
        self.trimmed = 0

    @property
    def entry_tokens(self) -> int:
        """Tokens of everything after the prefix."""
        return sum(entry.tokens for entry in self._entries)

    def messages(self) -> list[dict[str, Any]]:
        return [
            *(dict(message) for message in self._prefix),
            *(dict(entry.message) for entry in self._entries),
        ]

    # ── Adding ──

    def add_reply(
        self,
        call: int,
        text: str,
        tool_calls: Iterable[dict[str, Any]] = (),
        extra: dict[str, Any] | None = None,
    ) -> None:
        """A reply goes back as it came: raw argument strings, provider IDs and
        fields we do not know. Its tool calls get their answers from ``answer``."""
        # Some upstreams reject trailing whitespace in history.
        message: dict[str, Any] = {
            "role": "assistant",
            "content": text.rstrip() or None,
            **(extra or {}),
        }
        calls = list(tool_calls)
        if calls:
            message["tool_calls"] = calls
        self._entries.append(_Entry(message))
        if not calls:
            return
        # Until it is answered each call has a placeholder: providers refuse a
        # history in which a tool call has no result.
        self._newest_step = call
        self._open = [
            _Entry(
                {"role": "tool", "tool_call_id": tc.get("id", ""), "content": NOT_RUN},
                step=call,
            )
            for tc in calls
        ]
        self._entries.extend(self._open)

    def answer(
        self,
        position: int,
        text: str,
        *,
        receipt: str | None = None,
        handle: str | None = None,
        same_as: str | None = None,
    ) -> None:
        """The result of tool call number ``position`` (from 0) of the newest step."""
        entry = self._open[position]
        entry.show(text)
        entry.receipt, entry.handle, entry.same_as = receipt, handle, same_as

    def add_note(self, text: str) -> None:
        """Something the host says: a request for the final answer, a repair."""
        self._entries.append(_Entry({"role": "user", "content": text}))

    # ── Trimming ──

    def shows(self, handle: str) -> bool:
        """Whether the model still reads this result, and not just its receipt."""
        return any(
            entry.handle == handle and entry.receipt is not None
            for entry in self._entries
        )

    def trim(self, max_tokens: int) -> None:
        """Turn the oldest results into receipts until ``max_tokens`` are used.

        The newest step stays whole, with the results it points at. Replies and
        notes stay always. A receipt has no receipt of its own, so it is final.
        """
        used = self.entry_tokens
        wanted = {entry.same_as for entry in self._open if entry.same_as}
        for entry in self._entries:
            if used <= max_tokens:
                return
            if (
                entry.receipt is None
                or entry.step == self._newest_step
                or entry.handle in wanted
            ):
                continue
            before = entry.tokens
            entry.show(entry.receipt)
            entry.receipt = None
            used += entry.tokens - before
            self.trimmed += 1
