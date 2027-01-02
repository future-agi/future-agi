"""Bound MCP content without dropping rows or invalidating pagination cursors."""

from __future__ import annotations

import json
import time
from typing import Any

MAX_RESPONSE_BYTES = 64 * 1024
MAX_BLOB_STRING_CHARS = 2000
BLOB_FIELDS = frozenset(
    {
        "input",
        "output",
        "metadata",
        "messages",
        "content",
        "transcript",
        "transcripts",
        "prompt_config",
        "prompt_config_snapshot",
        "error_message",
        "configuration",
        "config",
        "graph",
        "evaluation_results",
    }
)
_ENCODER = json.JSONEncoder(default=str, ensure_ascii=False)
PAGINATION_FIELDS = frozenset(
    {"next", "previous", "next_cursor", "cursor", "prev_cursor"}
)


class ResponseTooLargeError(ValueError):
    pass


def _path_text(path: tuple | None) -> str:
    """``/results/0/input`` from the linked ``(parent, key)`` pairs of a walk.

    A walk keeps pairs because building a text for every node copies long keys
    once per value below them.
    """
    keys = []
    while path is not None:
        path, key = path
        keys.append(f"/{key}")
    return "".join(reversed(keys))


def bounded_response(data: Any, *, whole_text: bool = False) -> Any:
    """Keep complete pages; preview long blob strings and reject oversized results.

    ``whole_text`` keeps every string as it is, for tools that open one text to be
    read or edited, such as a prompt: a shortened one could be saved back.
    """
    truncated: list[str] = []
    visited = 0
    characters = 0

    def visit(
        value: Any, path: tuple | None, blob: bool = False, depth: int = 0
    ) -> Any:
        nonlocal visited, characters
        if path is not None and isinstance(path[1], str):
            characters += len(path[1])
        visited += 1
        # Each JSON node costs at least one byte; stop before copying a huge
        # collection or recursing through arbitrarily nested stored content.
        if visited > MAX_RESPONSE_BYTES or depth > 100:
            raise ResponseTooLargeError(
                "Response exceeds the MCP complexity limit. Request a smaller page or narrower filters."
            )
        if isinstance(value, dict):
            return {
                key: visit(
                    child,
                    (path, key),
                    key not in PAGINATION_FIELDS and (blob or key in BLOB_FIELDS),
                    depth + 1,
                )
                for key, child in value.items()
            }
        if isinstance(value, list | tuple):
            return [
                visit(child, (path, index), blob, depth + 1)
                for index, child in enumerate(value)
            ]
        if (
            isinstance(value, str)
            and blob
            and not whole_text
            and len(value) > MAX_BLOB_STRING_CHARS
        ):
            if len(truncated) < 100:
                truncated.append(_path_text(path))
            value = value[:MAX_BLOB_STRING_CHARS] + "… [truncated]"
        if isinstance(value, str | bytes):
            characters += len(value)
        return value

    result = visit(data, None)
    if truncated:
        if not isinstance(result, dict):
            result = {"result": result}
        result["_mcp"] = {
            "truncated": True,
            "fields": truncated,
            "message": "Long content was shortened. Use the API for full content.",
        }
    too_large = ResponseTooLargeError(
        "Response exceeds the MCP size limit. Request a smaller page or narrower filters; use the API for full content."
    )
    # Each character takes at least one byte: a long text need not be encoded.
    if characters > MAX_RESPONSE_BYTES:
        raise too_large
    size = 0
    for chunk in _ENCODER.iterencode(result):
        size += len(chunk.encode("utf-8"))
        if size > MAX_RESPONSE_BYTES:
            raise too_large
    return result


# A read that is too large is shortened, never refused: an agent that only has
# MCP cannot "use the API". Text goes first, then rows, so an answer keeps as
# many records as it can.
_TEXT_STEPS = (2000, 1000, 500, 250)
_PAGE_SIZE_ARGUMENTS = ("page_size", "limit")
_NEXT_PAGE_FIELDS = (
    "next",
    "next_cursor",
    "next_arguments",
    "next_page_index",
    "next_offset",
    "next_page",
)
# These hold for one page size only: with another one the server refuses the
# cursor, and the page number means other rows. An offset stays right.
_PAGE_POSITION_ARGUMENTS = ("cursor", "page", "page_number", "current_page_index")
# The end of a conversation or an event log is where it failed.
_KEEP_THE_END = frozenset(
    {"messages", "transcript", "transcripts", "turns", "events", "chat_history"}
)
_MAX_LIST_ITEMS = 2000
# A page has at most 100 rows: this is 100 columns with ten values per cell. The
# largest page of the tests (an SQL result of 100 rows) has 4,240 values.
_MAX_NODES = 100_000
# As deep as bounded_response goes.
_MAX_DEPTH = 100
# Keys, cursors and other text that shortening keeps; more is not worth encoding.
_MAX_CHARACTERS = 20_000_000
# One limit for the copy, the sizing and all rounds of an answer.
_MAX_SECONDS = 2.0
_NODES_PER_CLOCK_CHECK = 256
_TOO_LARGE = (
    "Response exceeds the MCP size limit. Request a smaller page or narrower filters."
)


def _size(value: Any) -> int:
    return len(_ENCODER.encode(value).encode("utf-8"))


def _length(value: Any) -> int:
    """How much work a value that is not an object or a list is to encode."""
    if isinstance(value, str):
        return len(value)
    if isinstance(value, bytes):
        # A byte is written with up to five characters.
        return len(value) * 5
    if isinstance(value, int) and value.bit_length() > 64:
        # The time to write a long number grows faster than its digits.
        return value.bit_length()
    return 0


def _cut_text(value: str, limit: int) -> str:
    """The start and the end of a long text: errors are often at the end."""
    tail = limit // 4
    left_out = len(value) - limit
    return f"{value[: limit - tail]}… [{left_out} characters left out] …{value[-tail:]}"


class _Shortener:
    def __init__(self, data: Any, limit: int):
        self.limit = limit
        self.deadline = time.monotonic() + _MAX_SECONDS
        self.nodes = 0
        self.steps = 0
        self.characters = 0
        self.longest = 0
        self.weights: dict[int, int] = {}
        self.has_lists = True
        self.lists: dict[str, dict[str, Any]] = {}
        self.text: list[str] = []
        # Every text step cuts this copy, so that it counts all that is left out.
        self.source = self.data = self._copy(data, None, 0)

    def _check_time(self) -> None:
        if time.monotonic() > self.deadline:
            raise ResponseTooLargeError(_TOO_LARGE)

    def _tick(self) -> None:
        """One step of a walk; the clock is read every few hundred steps."""
        self.steps += 1
        if self.steps % _NODES_PER_CLOCK_CHECK == 0:
            self._check_time()

    def _copy(self, value: Any, path: tuple | None, depth: int) -> Any:
        self._tick()
        self.nodes += 1
        if self.nodes > _MAX_NODES or depth > _MAX_DEPTH:
            raise ResponseTooLargeError(_TOO_LARGE)
        if isinstance(value, dict):
            copy = {}
            for key, child in value.items():
                name = str(key)
                self.characters += len(name)
                copy[name] = self._copy(child, (path, name), depth + 1)
            return copy
        if isinstance(value, list | tuple):
            if len(value) > _MAX_LIST_ITEMS:
                value = self._keep(_path_text(path), value, _MAX_LIST_ITEMS)
            return [
                self._copy(child, (path, index), depth + 1)
                for index, child in enumerate(value)
            ]
        length = _length(value)
        self.characters += length
        self.longest = max(self.longest, length)
        return value

    def _keep(self, path: str, items: Any, count: int) -> Any:
        """The items of a list that stay, and a note of how many there were."""
        noted = self.lists.get(path)
        total = noted["total"] if noted else len(items)
        from_end = 0
        if path.rsplit("/", 1)[-1] in _KEEP_THE_END:
            from_end = max(1, count * 3 // 4) if count > 1 else 1
        first = count - from_end
        note: dict[str, Any] = {"path": path or "/", "kept": count, "total": total}
        if from_end:
            note["which"] = f"first {first} and last {from_end}"
            kept = items[:first] + items[len(items) - from_end :]
        else:
            kept = items[:count]
        self.lists[path] = note
        return kept

    def _trim_text(self, limit: int) -> None:
        self.text = []
        self.characters = 0

        def visit(value: Any, path: tuple | None, key: str = "") -> Any:
            self._tick()
            if isinstance(value, dict):
                self.characters += sum(map(len, value))
                return {k: visit(v, (path, k), k) for k, v in value.items()}
            if isinstance(value, list):
                return [visit(v, (path, i), key) for i, v in enumerate(value)]
            if (
                isinstance(value, str)
                and len(value) > limit
                and key not in PAGINATION_FIELDS
            ):
                if len(self.text) < 20:
                    self.text.append(_path_text(path))
                value = _cut_text(value, limit)
            self.characters += _length(value)
            return value

        self.data = visit(self.source, None)

    def _weigh(self, value: Any) -> int:
        """About the size of ``value``; each object and list is added up once."""
        self._tick()
        if not isinstance(value, dict | list):
            return _size(value)
        weight = self.weights.get(id(value))
        if weight is None:
            weight = 2
            if isinstance(value, dict):
                for key, child in value.items():
                    weight += len(key) + 4 + self._weigh(child)
            else:
                for child in value:
                    weight += 2 + self._weigh(child)
            self.weights[id(value)] = weight
        return weight

    def _replace(self, path: tuple | None, old: Any, new: Any) -> None:
        """Put ``new`` where ``old`` is and correct the weights above it."""
        old_weight = self._weigh(old)
        # ``new`` can have the address of an object that is gone.
        self.weights.pop(id(new), None)
        change = self._weigh(new) - old_weight
        keys = []
        while path is not None:
            path, key = path
            keys.append(key)
        if not keys:
            self.data = new
            return
        parent = self.data
        for key in reversed(keys[1:]):
            self.weights[id(parent)] += change
            parent = parent[key]
        self.weights[id(parent)] += change
        parent[keys[0]] = new

    def _largest(self, size: int) -> tuple[tuple | None, Any] | None:
        """The largest list with more than one item, else a large object field.

        A field that holds most of the answer is only its wrapper, so the largest
        field below that share goes instead.
        """
        best: tuple[int, tuple | None, Any] | None = None
        wrapper = size * 6 // 10

        def is_list(value: Any, parent: Any, weight: int) -> bool:
            return isinstance(value, list) and len(value) > 1

        def is_field(value: Any, parent: Any, weight: int) -> bool:
            return isinstance(parent, dict) and 200 < weight <= wrapper

        def search(value: Any, path: tuple | None, parent: Any, wanted: Any) -> None:
            nonlocal best
            if not isinstance(value, dict | list):
                return
            self._tick()
            weight = self._weigh(value)
            # Whatever is inside a value weighs less than the value.
            if best is not None and weight <= best[0]:
                return
            if wanted(value, parent, weight):
                best = (weight, path, value)
            elif isinstance(value, dict):
                for key, child in value.items():
                    search(child, (path, key), value, wanted)
            else:
                for index, child in enumerate(value):
                    search(child, (path, index), value, wanted)

        if self.has_lists:
            search(self.data, None, None, is_list)
            # Shortening never makes a new list of several items.
            self.has_lists = best is not None
        if best is None:
            search(self.data, None, None, is_field)
        return best[1:] if best is not None else None

    def fit(self) -> Any:
        # Room for the note itself.
        room = self.limit - 2500
        # Encoding is one step in which the clock cannot be read, so a value with
        # too many characters is not encoded.
        size = self.characters
        if size <= _MAX_CHARACTERS:
            size = _size(self.data)
        for step in _TEXT_STEPS:
            if size <= room:
                break
            if self.longest <= step:
                continue
            self._trim_text(step)
            size = self.characters
            if size <= _MAX_CHARACTERS:
                size = _size(self.data)
        if self.characters > _MAX_CHARACTERS:
            raise ResponseTooLargeError(_TOO_LARGE)
        for _ in range(200):
            self._check_time()
            if size <= room:
                return self.data
            found = self._largest(size)
            if found is None:
                break
            path, value = found
            old_size = _size(value)
            if isinstance(value, list) and len(value) > 1:
                spare = size - room
                count = len(value)
                # Never drop more than needed; the loop runs again if rows vary.
                average = max(1, old_size // count)
                count = max(1, min(count - 1, count - spare // average))
                kept = self._keep(_path_text(path), value, count)
            else:
                kept = f"[left out: {old_size} bytes]"
                name = _path_text(path)
                self.lists[name] = {"path": name, "kept": 0, "total": 1}
            self._replace(path, value, kept)
            size += _size(kept) - old_size
        if size <= room:
            return self.data
        raise ResponseTooLargeError(_TOO_LARGE)


def shortened_response(
    data: Any,
    *,
    arguments: dict[str, Any] | None = None,
    parameters: Any = (),
    limit: int = MAX_RESPONSE_BYTES,
) -> Any:
    """``data`` made to fit, with ``_mcp`` saying what is missing and how to get it.

    ``parameters`` are the inputs the tool accepts, with their schemas. When rows of a page had to go,
    the pointer to the next page goes too (following it would skip those rows)
    and ``_mcp.retry_arguments`` holds the same call with a page size that fits.
    """
    shortener = _Shortener(data, limit)
    result = shortener.fit()
    if not isinstance(result, dict):
        result = {"result": result}
    note: dict[str, Any] = {"truncated": True}
    advice = []
    if shortener.text:
        note["shortened_text"] = shortener.text
        advice.append(
            "Long text was shortened in the middle. Do not save such a text back: "
            "the missing part would be lost."
        )
    left_out = sorted(
        shortener.lists.values(), key=lambda item: item["path"].count("/")
    )
    if left_out:
        note["left_out"] = left_out[:20]
        # The columns of a dataset come whole on every page, so a smaller page or
        # another one does not bring those that are missing.
        rows = next(
            (item for item in left_out if item["path"] != "/column_config"),
            left_out[0],
        )
        advice.append(f"{rows['path']} holds {rows['kept']} of {rows['total']} items.")
        size_argument = next(
            (name for name in _PAGE_SIZE_ARGUMENTS if name in parameters), None
        )
        sent = arguments or {}
        paged = size_argument and rows["path"] != "/column_config"
        if paged and rows["kept"] and rows["path"].count("/") <= 2:
            _drop_next_page(result, rows["path"])
            fits = min(rows["kept"], _largest_page(parameters, size_argument))
            note["retry_arguments"] = {
                **{k: v for k, v in sent.items() if k not in _PAGE_POSITION_ARGUMENTS},
                size_argument: fits,
            }
            advice.append(
                "The rest of this page is missing here. To read every item, repeat "
                f"the call with _mcp.retry_arguments ({size_argument}={fits}) and "
                "page on from there."
            )
            if any(sent.get(name) for name in _PAGE_POSITION_ARGUMENTS):
                advice.append(
                    "That starts again from the first page, because a cursor or a "
                    "page number holds for one page size only."
                )
        else:
            advice.append("Narrow the call or open single records to see the rest.")
    note["message"] = " ".join(advice)
    result["_mcp"] = note
    return result


def _largest_page(parameters: Any, name: str | None) -> int:
    schema = parameters.get(name) if isinstance(parameters, dict) else None
    maximum = schema.get("maximum") if isinstance(schema, dict) else None
    return maximum if isinstance(maximum, int) else _MAX_LIST_ITEMS


def _drop_next_page(result: dict[str, Any], path: str) -> None:
    """Take out the pointer to the page after a list that was cut.

    It is in an object that holds the list, or in the one next to the list that
    describes the page. The fields of another list stay.
    """
    *parents, name = path.strip("/").split("/")
    holders = [result]
    for key in parents:
        inner = holders[-1].get(key)
        if not isinstance(inner, dict):
            break
        holders.append(inner)
    own = any(f"{name}_has_more" in holder for holder in holders)
    prefix = f"{name}_" if own else ""
    for holder in holders:
        beside = [
            value
            for key, value in holder.items()
            if isinstance(value, dict)
            # The metadata of a page can hold a list of its own, such as errors.
            and (
                key == "metadata"
                or not any(isinstance(item, list) for item in value.values())
            )
        ]
        for value in (holder, *beside):
            had_next = [
                value.pop(f"{prefix}{field}", None) for field in _NEXT_PAGE_FIELDS
            ]
            if any(item is not None for item in had_next) or (
                f"{prefix}has_more" in value
            ):
                value[f"{prefix}has_more"] = True
