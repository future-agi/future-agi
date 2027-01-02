"""The tool results of one run: kept whole here, read by the model in parts.

The model sees whole records, the true total and a handle. ``read_result`` gives
the rest exactly as the tool returned it. The arguments of a next page are held
back until the last record of this page was shown, so following them skips
nothing.

Memory only, for one run. ``ToolResult.one_time_display`` never comes here.

A result can be 25 MB from somebody else's server. It is read, compared and
searched in one pass each; what is shown costs the same whatever its size.
"""

from __future__ import annotations

import hashlib
import json
import re
from array import array
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass, field
from functools import cached_property
from itertools import islice
from json.encoder import encode_basestring
from threading import Lock
from typing import Any, ClassVar

from pydantic import BaseModel as PydanticBaseModel
from pydantic import Field

from ai_tools.base import BaseTool, ToolContext, ToolResult
from ee.agent_runtime.contracts import StoredResult
from ee.falcon_ai.toolkit.clean import (
    clean_text,
    clean_value,
    is_clean,
    may_write_unclean,
)
from ee.falcon_ai.toolkit.connectors import is_connector_tool
from ee.falcon_ai.toolkit.facts import has_our_fields, result_facts
from ee.falcon_ai.toolkit.outcomes import says_that_it_failed

READ_TOOL_NAME = "read_result"
DEFAULT_VIEW_CHARS = 12_000
MIN_VIEW_CHARS = 500
MAX_STORED_CHARS = 40_000_000
MAX_RECEIPT_CHARS = 700
# Room kept for the lines around the payload.
_NOTE_ROOM = 420
_MIN_ROOM = 80
_MAX_ROUNDS = 8
_MIN_FIELD_CHARS = 60
_MAX_CUT_NOTES = 4
_MATCH_MARGIN = 200
# Below this level a value that does not fit is shown as the text of its JSON.
_MAX_FIT_DEPTH = 40
# Lists of a result to choose its records from, and dots in one field name.
_MAX_LISTS = 1_000
_MAX_KEY_PARTS = 20
# How much work it may be to take a JSON text apart: a field name counts one, an
# object two and a list four, a million of these at most 0.7 seconds. 25 MB of
# ordinary rows with nested parts are below 4 million. Above it a text stays a text.
_MAX_JSON_WORK = 4_500_000
_LIST_STARTS = (":[", ": [", ",[", ", [", "[[", "[ [")
# Searches that are kept for the run, and the hits of all of them together.
_MAX_SEARCHES = 500
_MAX_HITS = 5_000_000
# What is remembered about the parts of one result.
_MAX_SIZES = 200_000
_MAX_WRITTEN_CHARS = 30_000_000
# A search takes a large result in pieces of this size. Nothing else can run while
# one of them is folded or written, also when the search has a thread of its own.
_PIECE_CHARS = 250_000
_PIECE_RECORDS = 200
# A path up to this length is repeated in a note.
_MAX_PATH_CHARS = 300

# Keys that lead to another page. Shown only once this page has been read.
_CONTINUATION_ORDER = (
    "has_more",
    "next_arguments",
    "next_cursor",
    "nextCursor",
    "next_page_index",
    "next_page",
    "next_offset",
    "more_results_unreachable",
)
_CONTINUATION_KEYS = frozenset(_CONTINUATION_ORDER)
_PAGE_INFO_KEYS = ("metadata", "pagination", "page_info")
_HELD_BACK = '"[shown when the text was read to its end]"'
_JSON_TOKEN = re.compile(r'"[^"\\]*+(?:\\.[^"\\]*+)*+(?:"|\\?\Z)|[{}\[\]:,]', re.S)
_MAX_LINK_TOKENS = 20_000
_MAX_LINKS = 5
_RECORD_KEYS = frozenset({"results", "table", "rows", "items", "records", "data"})
_TOTAL_KEYS = ("total_rows", "total_count", "count", "total", "total_items")

# How a grid draws its columns. Rows are complete without it.
_COLUMN_UI_KEYS = frozenset(
    {
        "is_visible",
        "is_frozen",
        "group_by",
        "choices_map",
        "property_id",
        "property_kind",
        "property_source",
    }
)
_SCORE_COLUMN_GROUPS = frozenset({"Evaluation Metrics", "Annotation Metrics"})

Path = tuple[Any, ...]


_JSON_START = re.compile(r"\s*+[\[{]")
_WRITTEN_DIFFERENTLY = re.compile(r'["\\\x00-\x1f]')
_ENCODER = json.JSONEncoder(ensure_ascii=False, default=str, separators=(",", ":"))


def _compact(value: Any) -> str:
    return _ENCODER.encode(value)


def _key_text(key: Any) -> str:
    """A field name as JSON writes it: names that are no text become one."""
    return key if isinstance(key, str) else _compact({key: 0})[2:-4]


def _compact_in_pieces(value: Any, depth: int = 0) -> str:
    """``_compact(value)``, with a long list written in pieces (``_PIECE_RECORDS``)."""
    if isinstance(value, list) and len(value) > _PIECE_RECORDS:
        starts = range(0, len(value), _PIECE_RECORDS)
        pieces = (_compact(value[at : at + _PIECE_RECORDS])[1:-1] for at in starts)
        return f"[{','.join(pieces)}]"
    if isinstance(value, dict) and depth < 4 and len(value) <= _PIECE_RECORDS:
        fields = (
            f"{_compact(_key_text(key))}:{_compact_in_pieces(item, depth + 1)}"
            for key, item in value.items()
        )
        return f"{{{','.join(fields)}}}"
    return _compact(value)


def _scalar_text(value: Any) -> str:
    """A number, a truth value or anything else that is no text and no container."""
    return str(value) if type(value) is int else _compact(value)


class _Measures:
    """How long the parts of a result are as JSON. Each part is looked at once.

    A part is asked about at every level above it and in every try to make the
    result fit, so the work would grow with the depth times the tries.
    """

    def __init__(self) -> None:
        # By identity, and with the part itself, so that no other can take its place.
        # The last value says whether the size is exact or only a part of it.
        self._sizes: dict[int, tuple[Any, int, bool]] = {}
        self._texts: dict[int, tuple[Any, str]] = {}

    def size(self, value: Any, limit: int) -> int:
        """``len(_compact(value))``, or a number above ``limit`` when it is longer.

        Stops at the limit, so asking whether 25 MB fit into 12,000 characters costs
        12,000 characters.
        """
        total = 0
        # Containers that are open: each with the size before it and what follows it.
        outer: list[tuple[Any, int, Iterator[Any]]] = []
        items: Iterator[Any] = iter((value,))
        while True:
            for item in items:
                if isinstance(item, str):
                    total += len(item) + 2
                    if total <= limit:
                        # Quotes and line breaks take more than one character.
                        total += len(encode_basestring(item)) - len(item) - 2
                elif not isinstance(item, (dict, list, tuple)):
                    total += len(_scalar_text(item))
                elif not item:
                    total += 2
                else:
                    known = self._sizes.get(id(item))
                    if (
                        known is not None
                        and known[0] is item
                        and (known[2] or total + known[1] > limit)
                    ):
                        total += known[1]
                    else:
                        outer.append((item, total, items))
                        total += self._frame(item, limit - total)
                        items = iter(item.values() if isinstance(item, dict) else item)
                        if total <= limit:
                            break
                if total > limit:
                    for part, before, _ in outer:
                        self._note(part, total - before, exact=False)
                    return total
            else:
                if not outer:
                    return total
                part, before, items = outer.pop()
                self._note(part, total - before, exact=True)

    @staticmethod
    def _frame(value: Any, limit: int) -> int:
        """The brackets and commas of a container, and its field names."""
        if not isinstance(value, dict):
            return len(value) + 1
        total = 2 * len(value) + 1
        for key in value:
            if total > limit:
                break
            total += len(encode_basestring(_key_text(key)))
        return total

    def _note(self, part: Any, size: int, *, exact: bool) -> None:
        if len(self._sizes) >= _MAX_SIZES:
            self._sizes.clear()
        self._sizes[id(part)] = (part, size, exact)

    def text(self, value: Any) -> str:
        """``_compact(value)``, written once."""
        known = self._texts.get(id(value))
        if known is None or known[0] is not value:
            known = (value, _compact_in_pieces(value))
            written = sum(len(text) for _, text in list(self._texts.values()))
            if written + len(known[1]) > _MAX_WRITTEN_CHARS:
                self._texts.clear()
            self._texts[id(value)] = known
        return known[1]


def _size_within(value: Any, limit: int) -> int:
    return _Measures().size(value, limit)


# ── What is stored ──


def _is_column_config(value: Any) -> bool:
    return (
        isinstance(value, list)
        and bool(value)
        and all(
            isinstance(item, dict)
            and "id" in item
            and "name" in item
            and "is_visible" in item
            for item in value
        )
    )


def _column_names(columns: list[dict[str, Any]]) -> dict[str, Any]:
    """What the rows cannot say themselves: which name an opaque column ID has."""
    names: dict[str, Any] = {}
    for column in columns:
        column_id = str(column["id"])
        rest = {
            key: item
            for key, item in column.items()
            if key not in _COLUMN_UI_KEYS
            and key != "id"
            and item not in (None, "", [], {})
        }
        if column.get("group_by") in _SCORE_COLUMN_GROUPS:
            names[column_id] = column["name"]
        elif column_id.replace("_", "").isalpha():
            continue  # a plain field such as "latency" names itself
        else:
            names[column_id] = column["name"] if set(rest) <= {"name"} else rest
    return names


def _without_ui(value: Any) -> Any:
    """A copy without the blocks that only tell a grid how to draw itself."""
    if isinstance(value, dict):
        kept = {}
        for key, item in value.items():
            if _is_column_config(item):
                names = _column_names(item)
                if names:
                    kept[key] = names
            else:
                kept[key] = _without_ui(item)
        return kept
    if isinstance(value, (list, tuple)):
        return [_without_ui(item) for item in value]
    return value


def _lists_in(
    value: Any, path: Path = (), depth: int = 0
) -> Iterator[tuple[Path, list]]:
    if isinstance(value, list):
        yield path, value
    elif isinstance(value, dict) and depth < 4:
        for key, item in value.items():
            if isinstance(item, (dict, list)):
                yield from _lists_in(item, (*path, key), depth + 1)


def _records_path(value: Any, measures: _Measures) -> Path | None:
    """Where the records of a result are.

    The next page follows this list, so a larger side list must not win: objects
    go before plain values, and the names our lists use before other names.
    """
    best: tuple[bool, bool] | None = None
    lists: list[tuple[Path, list]] = []
    for path, items in islice(_lists_in(value), _MAX_LISTS):
        if not items and not _says_none(value, path):
            continue
        rank = (
            all(isinstance(item, dict) for item in items),
            not path or path[-1] in _RECORD_KEYS,
        )
        if best is None or rank > best:
            best, lists = rank, []
        if rank == best:
            lists.append((path, items))
    if len(lists) < 2:
        return lists[0][0] if lists else None

    def length(found: tuple[Path, list]) -> tuple[int, int]:
        size = measures.size(found[1], _PIECE_CHARS)
        return min(size, _PIECE_CHARS + 1), len(found[1])

    return max(lists, key=length)[0]


def _says_none(value: Any, path: Path) -> bool:
    """An empty list is the answer only when the page itself counts zero."""
    pages = _page_dicts(value, path)
    return any(_get(value, page).get(key) == 0 for page in pages for key in _TOTAL_KEYS)


def _get(value: Any, path: Path) -> Any:
    for part in path:
        value = value[part]
    return value


def _page_dicts(value: Any, records_path: Path) -> Iterator[Path]:
    """Paths of the objects around the records that may name another page."""
    for depth in range(len(records_path)):
        path = records_path[:depth]
        here = _get(value, path)
        if not isinstance(here, dict):
            return
        yield path
        for key in _PAGE_INFO_KEYS:
            if isinstance(here.get(key), dict):
                yield (*path, key)


def _drop_keys(value: Any, paths: set[Path], here: Path = ()) -> Any:
    """``value`` without the continuation keys of the objects at ``paths``."""
    if not paths or not isinstance(value, dict):
        return value
    kept = dict(value)
    if here in paths:
        for key in _CONTINUATION_KEYS:
            if kept.get(key) is not None:
                del kept[key]
    depth = len(here)
    below = {
        path[depth] for path in paths if len(path) > depth and path[:depth] == here
    }
    for key in below:
        if key in kept:
            kept[key] = _drop_keys(kept[key], paths, (*here, key))
    return kept


def _load_json(text: str) -> Any:
    """The JSON value of a text, or None when reading it as JSON would lose any."""
    if not _JSON_START.match(text):
        return None
    # A "[" can stand in a text as well. A line break in JSON cannot.
    lists = max(
        sum(text.count(start) for start in _LIST_STARTS),
        min(text.count("["), text.count("\n")),
    )
    left = _MAX_JSON_WORK - text.count('":') - 4 * lists
    if left < 0:
        return None

    def unique(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        nonlocal left
        left -= 2
        loaded = dict(pairs)
        if left < 0 or len(loaded) != len(pairs):
            raise ValueError("too many objects, or a name that comes twice")
        return loaded

    try:
        value = json.loads(text, object_pairs_hook=unique)
    except (ValueError, RecursionError):
        return None
    if may_write_unclean(text):
        value = clean_value(value)
    return value if value else None


@dataclass(frozen=True)
class _Link:
    """The value of a field that names the next page, in a text."""

    key: str
    start: int
    end: int


def _links_before_records(text: str) -> list[_Link]:
    """Where a JSON text that stays a text names its next page.

    Looks at the fields around its lists, not at those of a record, and only at the
    beginning of the text: what comes after the records is read after them.
    """
    links: list[_Link] = []
    if not _JSON_START.match(text):
        return links
    open_brackets: list[str] = []
    name = ""
    link: tuple[str, int, int] | None = None  # name, start, depth
    for token in islice(_JSON_TOKEN.finditer(text), _MAX_LINK_TOKENS):
        start, mark = token.start(), text[token.start()]
        if mark == '"':
            name = text[start + 1 : min(token.end() - 1, start + 40)]
        elif mark == ":":
            if link is None and "[" not in open_brackets and name in _CONTINUATION_KEYS:
                link = (name, token.end(), len(open_brackets))
        elif mark in "[{":
            open_brackets.append(mark)
        else:
            if link is not None and len(open_brackets) == link[2]:
                if text[link[1] : start].strip() not in ("null", "false"):
                    links.append(_Link(link[0], link[1], start))
                link = None
            if mark != "," and open_brackets:
                open_brackets.pop()
        if len(links) >= _MAX_LINKS or (mark in "]}" and not open_brackets):
            break
    return links


def _piece(text: str, start: int, end: int, links: Iterable[_Link]) -> str:
    """``text[start:end]`` without the next page. Every other character is exact."""
    parts, at = [], start
    for link in links:
        if link.end > at and link.start < end:
            parts.append(text[at : max(at, link.start)])
            if link.start >= at:
                parts.append(f" {_HELD_BACK}")
            at = min(link.end, end)
    parts.append(text[at:end])
    return "".join(parts)


@dataclass
class _Stored:
    handle: str
    label: str  # tool name, or what else the text is
    args: dict[str, Any]
    value: Any
    chars: int
    digest: str  # of the full result, to notice an unchanged repeat
    from_call: bool = True  # False: an eval input, which no call can bring back
    is_error: bool = False
    own_fields: bool = False  # an answer of our own API, so its field names are ours
    records: Path | None = None
    page_paths: set[Path] = field(default_factory=set)
    continuation: dict[Path, Any] = field(default_factory=dict)
    total: int | None = None
    # The source counted only so far: there are this many, or more.
    total_is_at_least: bool = False
    seen: set[int] = field(default_factory=set)  # records, if it has any
    # A text that names a next page, and how far it was read without a gap.
    links: list[_Link] = field(default_factory=list)
    read_to: int = 0
    measures: _Measures = field(default_factory=_Measures)

    @property
    def is_input(self) -> bool:
        """Whether it is a long input of an evaluation."""
        return not self.from_call and self.label.startswith("input ")

    @property
    def has_next_page(self) -> bool:
        return any(item is not False for item in self.continuation.values())

    @property
    def record_list(self) -> list[Any]:
        return [] if self.records is None else _get(self.value, self.records)

    @property
    def page_was_read(self) -> bool:
        if self.links:
            return self.read_to >= len(self.value)
        count = len(self.record_list)
        return not count or count - 1 in self.seen

    @cached_property
    def open_page(self) -> Any:
        """The value without what leads to another page."""
        return _drop_keys(self.value, self.page_paths)

    def mark_read(self, shown: range) -> None:
        if not isinstance(self.value, str):
            self.seen.update(shown)
        elif shown.start <= self.read_to:
            self.read_to = max(self.read_to, shown.stop)


# ── Fitting a value into a number of characters ──


@dataclass
class _Cut:
    path: Path
    shown: int
    total: int
    unit: str  # "records", "characters" or "fields"
    start: int = 0


def _dotted(path: Path) -> str:
    return ".".join(str(part) for part in path)


def _place(path: Path, max_chars: int = DEFAULT_VIEW_CHARS) -> str:
    """The path as an argument of the call that reads on there."""
    name = _dotted(path)
    if not name:
        return ""
    return (
        f', path="{name}"' if len(name) <= _name_room(max_chars) else ", path=the same"
    )


def _name_room(max_chars: int) -> int:
    """How much of a view may go to one repetition of its path."""
    return min(_MAX_PATH_CHARS, max_chars // 5)


class _NoRoom(Exception):
    """The names of the fields take all the room."""


class _Fitting:
    """The beginning of a value that fits a number of characters.

    ``cuts`` says what is missing. No value is measured further than it could be
    shown.
    """

    def __init__(self, measures: _Measures, path: Path = ()):
        self.cuts: list[_Cut] = []
        self._measures = measures
        self._path = path
        self._deepest = len(path) + _MAX_FIT_DEPTH

    def fit(self, value: Any, budget: int, path: Path, main: Path | None = None) -> Any:
        """``value`` whole when it fits, else its beginning. Nothing is less than empty."""
        if not value or self._measures.size(value, budget) <= budget:
            return value
        if isinstance(value, (list, dict)) and len(path) < self._deepest:
            if isinstance(value, list):
                return self.records(value, budget, path)
            return self._fields(value, budget, path, main)
        if isinstance(value, str):
            return self._text(value, budget, path)
        return self._text(self._measures.text(value), budget, path)

    def _text(self, text: str, budget: int, path: Path) -> str:
        marker = f"… [{len(text)} characters]"
        keep = max(0, min(len(text), budget - len(marker) - 2))
        # Quotes and line breaks take two characters in JSON.
        while keep and len(_compact(text[:keep])) + len(marker) > budget:
            keep = keep * 4 // 5
        self.cuts.append(_Cut(path, keep, len(text), "characters"))
        return text[:keep] + marker

    def records(self, items: list, budget: int, path: Path, start: int = 0) -> list:
        """Whole records from ``start`` on; one too large alone is shortened."""
        shown: list[Any] = []
        left = budget - 2
        for item in islice(items, start, None):
            cost = self._measures.size(item, left) + 1
            if cost > left:
                break
            shown.append(item)
            left -= cost
        if not shown and start < len(items):
            shown = [self.fit(items[start], left, (*path, start))]
        if start or len(shown) < len(items):
            self.cuts.append(_Cut(path, len(shown), len(items), "records", start))
        return shown

    def _fields(self, value: dict, budget: int, path: Path, main: Path | None) -> dict:
        """Small fields whole, large ones shortened. The records get the most room."""
        # A field takes four characters at least, so no more of them can be shown.
        fields = dict(islice(value.items(), max(1, budget // 4 + 1)))
        main_key = main[0] if main else None
        if main_key in value:
            fields[main_key] = value[main_key]
        left = budget - 2
        # Beyond this a field is one of the large ones, however large it is.
        large = max(1_000, 2 * left // len(fields))
        frame, size = {}, {}
        for key, item in fields.items():
            name = _key_text(key)
            # The name with its quotes, the colon and a comma.
            frame[key] = 2 + (len(_compact(name)) if len(name) <= left else len(name))
            size[key] = self._measures.size(item, left if key == main_key else large)
        main_room = 0
        if main_key in fields:
            rest = sum(frame[key] + size[key] for key in fields if key != main_key)
            main_room = min(
                frame[main_key] + size[main_key], max(left * 3 // 4, left - rest)
            )
            left -= main_room
        shown: dict[Any, Any] = {}
        others = sorted(
            (key for key in fields if key != main_key),
            key=lambda key: frame[key] + size[key],
        )
        for position, key in enumerate(others):
            share = left // (len(others) - position)
            if size[key] <= large and frame[key] + size[key] <= share:
                shown[key] = value[key]
                left -= frame[key] + size[key]
            elif share - frame[key] >= _MIN_FIELD_CHARS:
                shown[key] = self.fit(value[key], share - frame[key], (*path, key))
                left -= frame[key] + self._measures.size(shown[key], share)
        if main_key in fields:
            room = main_room + left - frame[main_key]
            shown[main_key] = self.fit(
                value[main_key], room, (*path, main_key), main[1:] if main else None
            )
        if not shown and path == self._path:
            raise _NoRoom
        if len(shown) < len(value):
            self.cuts.append(_Cut(path, len(shown), len(value), "fields"))
        return {key: shown[key] for key in fields if key in shown}


@dataclass
class _Shown:
    text: str  # with its notes
    room: int  # characters of it that the value itself took
    value: Any = ""
    seen: range = range(0)


def _that_fits(
    max_chars: int, show: Callable[[int], _Shown], note_room: int = _NOTE_ROOM
) -> _Shown | None:
    """What ``show`` makes of the room that is left beside its own notes."""
    room = max(_MIN_ROOM, max_chars - note_room)
    used = -1
    for _ in range(_MAX_ROUNDS):
        try:
            shown = show(room)
        except _NoRoom:
            break
        too_much = len(shown.text) - max_chars
        if too_much <= 0:
            return shown
        if shown.room == used:
            # Less room changed nothing, because it was not all used.
            room = min(room, used)
        used = shown.room
        room -= too_much
        if room < _MIN_ROOM:
            break
    return None


# ── Reading ──


class PathError(ValueError):
    """There is nothing to read there. The text tells the model what there is."""


def resolve_path(value: Any, path: str) -> tuple[Path, Any]:
    """Follow ``table.3.input``. A key may hold dots itself (``llm.token_count``)."""
    try:
        return _follow(value, path)
    except PathError:
        if "[" not in path:
            raise
        # ``table[3].input``, unless the brackets were part of a key.
        return _follow(value, path.replace("[", ".").replace("]", ""))


def _follow(value: Any, path: str) -> tuple[Path, Any]:
    parts = [part for part in path.split(".") if part]
    found: list[Any] = []
    while parts:
        if isinstance(value, list):
            index = int(parts[0]) if parts[0].isdecimal() else -1
            if not 0 <= index < len(value):
                raise PathError(
                    f"'{_dotted(tuple(found)) or 'the result'}' is a list with "
                    f"{len(value)} records (0 to {len(value) - 1})"
                )
            found.append(index)
            value = value[index]
            parts = parts[1:]
            continue
        if not isinstance(value, dict):
            raise PathError(f"'{_dotted(tuple(found))}' has nothing below it")
        for length in range(min(len(parts), _MAX_KEY_PARTS), 0, -1):
            key = ".".join(parts[:length])
            if key in value:
                found.append(key)
                value = value[key]
                parts = parts[length:]
                break
        else:
            known = ", ".join(str(key)[:80] for key in islice(value, 20))
            raise PathError(
                f"'{_dotted(tuple(found)) or 'the result'}' has no '{parts[0]}'. "
                f"It has: {known}"
            )
    return tuple(found), value


def _fold(text: str) -> str:
    """A text for comparing in any case, with every character in its place."""
    if len(text) > _PIECE_CHARS and not text.isascii():
        starts = range(0, len(text), _PIECE_CHARS)
        return "".join(_fold(text[at : at + _PIECE_CHARS]) for at in starts)
    folded = text.casefold()
    if len(folded) != len(text):
        # A few letters become two. They match only themselves then.
        longer = {ord(one): "\ufffd" for one in set(text) if len(one.casefold()) != 1}
        folded = text.translate(longer).casefold()
    return folded


def _holds(value: Any, needle: str, written: bool) -> bool:
    """Whether a name or a value in ``value`` contains the folded ``needle``.

    ``written``: JSON writes the needle as it is, so one look at the whole text can
    tell that it is not there.
    """
    if isinstance(value, str):
        return needle in _fold(value)
    if not isinstance(value, (dict, list, tuple)):
        return needle in _fold(_scalar_text(value))
    if written and needle not in _fold(_compact(value)):
        return False
    waiting: list[Any] = [value]
    while waiting:
        item = waiting.pop()
        if isinstance(item, dict):
            waiting += item.keys()
            waiting += item.values()
        elif isinstance(item, (list, tuple)):
            waiting += item
        elif needle in _fold(item if isinstance(item, str) else _scalar_text(item)):
            return True
    return False


def _matching(records: list, needle: str) -> array:
    """Numbers of the records that contain the folded ``needle``."""
    written = _WRITTEN_DIFFERENTLY.search(needle) is None
    found = array("q")
    for start in range(0, len(records), _PIECE_RECORDS):
        piece = records[start : start + _PIECE_RECORDS]
        if written and needle not in _fold(_compact(piece)):
            continue
        found.extend(
            at for at, one in enumerate(piece, start) if _holds(one, needle, written)
        )
    return found


class ReadResultInput(PydanticBaseModel):
    handle: str = Field(description="Handle of the stored result, for example r3")
    offset: int = Field(
        default=0,
        ge=0,
        description="First record to read, counted from 0. For a text: first character",
    )
    limit: int | None = Field(
        default=None, ge=1, description="At most this many records or characters"
    )
    path: str | None = Field(
        default=None,
        description=(
            "Only this part of the result, for example table.3.input. "
            "Omit it to read the records of the result"
        ),
    )
    contains: str | None = Field(
        default=None,
        description="Only records or passages that contain this text, in any case",
    )


class ReadResultTool(BaseTool):
    name = READ_TOOL_NAME
    description = (
        "Reads on in a result this conversation turn already has. Results that are "
        "too long are shown in part, with a handle: use it to read the remaining "
        "records, one long field in full, or only what contains a text. "
        "It never calls the original tool again."
    )
    category = "context"
    input_model = ReadResultInput
    annotations: ClassVar[dict[str, Any]] = {
        "readOnlyHint": True,
        "destructiveHint": False,
    }
    is_read_only = True
    uses_database = False

    def __init__(self, store: RunResults):
        self._store = store

    def _clean_params(self, raw_params: dict) -> dict:
        # The model repeats what it read, half an emoji as well.
        cleaned: dict = clean_value(super()._clean_params(raw_params))
        return cleaned

    def execute(self, params: PydanticBaseModel, context: ToolContext) -> ToolResult:
        assert isinstance(params, ReadResultInput)
        try:
            reading = self._store.read(params)
        except PathError as exc:
            return ToolResult.error(str(exc), error_code="NOT_FOUND")
        except RecursionError:
            return ToolResult.error(
                "This part is nested too deeply to be shown. Give a path further "
                "down, or a text it contains.",
                error_code="VALIDATION_ERROR",
            )
        return ToolResult(content=reading.text)


@dataclass
class _Reading:
    text: str
    stored: _Stored
    value: Any  # what was shown, for the facts
    seen: range = range(0)  # records of the result itself, or its characters
    path: Path = ()  # where it stands in the result


def _join(lines: Iterable[str], notes: Iterable[str], max_chars: int) -> str:
    """The needed lines, and as many of the notes as there is room for."""
    text = "\n".join(line for line in lines if line)
    for note in notes:
        if len(text) + len(note) + 1 > max_chars:
            break
        text = f"{text}\n{note}"
    return text


@dataclass(frozen=True)
class _Fingerprint:
    """What the tool returned, to notice an unchanged repeat."""

    digest: str
    chars: int


def _fingerprint(content: Any, data: Any) -> _Fingerprint:
    text = "" if content is None else str(content)
    packed = "" if data is None else _compact(data)
    digest = hashlib.sha256(text.encode("utf-8", "replace"))
    digest.update(b"\0")
    digest.update(packed.encode("utf-8", "replace"))
    return _Fingerprint(digest.hexdigest(), max(len(text), len(packed)))


class _NotKept(Exception):
    """The hits of this search are not kept any more."""


class _Searches:
    """The searches of a run, each done once.

    The tools of a step run in threads, and what they found is stored after that, on
    the event loop: there nothing may be searched again.
    """

    def __init__(self) -> None:
        self._hits: dict[tuple[Any, ...], array] = {}
        # One search at a time: more of them would only wait for each other, and
        # the event loop for all of them.
        self._turn = Lock()

    def known(self, key: tuple[Any, ...]) -> array | None:
        return self._hits.get(key)

    def find(self, key: tuple[Any, ...], look: Callable[[], array]) -> array:
        with self._turn:
            found = self._hits.get(key)
            if found is None:
                found = self._hits[key] = look()
                count = sum(len(one) for one in list(self._hits.values()))
                for oldest in list(self._hits):
                    if len(self._hits) <= _MAX_SEARCHES and count <= _MAX_HITS:
                        break
                    count -= len(self._hits.pop(oldest, ()))
            return found

    def forget(self, handle: str) -> None:
        for key in [key for key in list(self._hits) if key[0] == handle]:
            self._hits.pop(key, None)


class RunResults:
    """``ResultStore`` of ``ee.agent_runtime.contracts``.

    Everything that enters is cleaned here (``toolkit.clean``): views, facts,
    receipts and hits are made of text that can be sent and saved.
    """

    def __init__(self) -> None:
        self._stored: dict[str, _Stored] = {}
        # Handle and call of each result that was dropped to save memory.
        self._dropped: dict[str, str] = {}
        self._count = 0
        self._chars = 0
        # ``repeat_of`` comes right before ``add`` with the same objects.
        self._compared: tuple[Any, Any, _Fingerprint] | None = None
        self._searches = _Searches()
        self.read_tool = ReadResultTool(self)

    # ── Writing ──

    def add(
        self,
        *,
        tool: Any,
        args: dict[str, Any],
        content: str,
        data: Any,
        is_error: bool,
        max_chars: int,
    ) -> StoredResult:
        max_chars = max(MIN_VIEW_CHARS, max_chars)
        args = clean_value(dict(args or {}))
        text = clean_text("" if content is None else str(content))
        if tool is self.read_tool and not is_error:
            return self._add_reading(args, text, max_chars)
        mark = self._mark(content, data)
        self._compared = None
        try:
            value = self._value_of(tool, text, data, is_error, max_chars)
            return self._add(tool, args, value, mark, is_error, max_chars)
        except RecursionError:
            # Nested deeper than can be walked: it is still a text.
            return self._add(tool, args, text, mark, is_error, max_chars)

    def _add(
        self,
        tool: Any,
        args: dict[str, Any],
        value: Any,
        mark: _Fingerprint,
        is_error: bool,
        max_chars: int,
    ) -> StoredResult:
        label = clean_text(str(getattr(tool, "name", "") or "result"))
        stored = self._described(label, args, value, mark)
        stored.is_error = is_error
        stored.own_fields = getattr(tool, "generated", None) is not None
        view, seen = self._view(stored, max_chars)
        stored.mark_read(seen)
        facts = {}
        theirs = is_connector_tool(tool)
        if not is_error:
            facts_from = getattr(tool, "facts_from", None)
            facts = result_facts(
                facts_from(value) if facts_from else value,
                stored.records,
                args,
                own_fields=stored.own_fields,
                own_args=not theirs,
                named_by="" if theirs and says_that_it_failed(value) else label,
            )
        if stored.total is not None and stored.records is not None:
            facts["total"] = stored.total
            if stored.total_is_at_least:
                facts["total_is_at_least"] = True
        receipt = self._receipt(stored, facts, view, is_error)
        self._keep(stored)
        return StoredResult(
            handle=stored.handle, view=view, receipt=receipt, facts=facts
        )

    def _mark(self, content: Any, data: Any) -> _Fingerprint:
        if self._compared is not None:
            known_content, known_data, mark = self._compared
            if known_content is content and known_data is data:
                return mark
        return _fingerprint(content, data)

    def hold(
        self, name: str, text: str, *, max_chars: int, kind: str = "input"
    ) -> StoredResult:
        """Keep a long eval input or an attached file. The view is its beginning and
        the handle."""
        name, text = clean_text(name), clean_text(text)
        stored = self._described(
            f"{kind} {name}", {}, text, _Fingerprint("", len(text)), from_call=False
        )
        view, _ = self._view(stored, max(MIN_VIEW_CHARS, max_chars))
        self._keep(stored)
        return StoredResult(
            handle=stored.handle,
            view=view,
            receipt=self._receipt(stored, {}, view, False),
        )

    def inputs_not_read(self) -> str:
        """Which long inputs the run has not read to their end, for its last step."""
        parts = [
            f"{stored.label.removeprefix('input ')} (you have read the first "
            f"{stored.read_to:,} of its {len(stored.value):,} characters)"
            for stored in self._stored.values()
            if stored.is_input
            and isinstance(stored.value, str)
            and stored.read_to < len(stored.value)
        ]
        return ", ".join(parts)

    def bring_back(self, name: str, args: dict[str, Any], text: str) -> str:
        """Keep the text of an earlier turn's result. Returns its handle here."""
        stored = self._described(
            clean_text(name), args, text, _Fingerprint("", len(text)), from_call=False
        )
        self._keep(stored)
        return stored.handle

    def repeat_of(
        self, *, tool: Any, args: dict[str, Any], content: str, data: Any
    ) -> str | None:
        """Handle of the newest earlier result of this call, if it said the same.

        Compares the full payload. The text of a generated tool is a shortened
        copy, so comparing that would miss a change further down.
        """
        name = getattr(tool, "name", "")
        for stored in reversed(self._stored.values()):
            if stored.label == name and stored.args == clean_value(dict(args or {})):
                mark = _fingerprint(content, data)
                self._compared = (content, data, mark)
                return stored.handle if stored.digest == mark.digest else None
        return None

    @staticmethod
    def _value_of(
        tool: Any, text: str, data: Any, is_error: bool, max_chars: int
    ) -> Any:
        """The full payload of a generated tool, else the text the tool returned."""
        if is_error:
            return text
        if getattr(tool, "generated", None) is not None and data is not None:
            if isinstance(data, dict) and set(data) == {"result"}:
                # The wrapper that ToolResult.data puts around anything but an object.
                if data["result"] is None:
                    return text
                data = data["result"]
            # At most 64 KiB, so this is no work.
            packed = _compact(data)
            if not is_clean(packed) or may_write_unclean(packed):
                data = clean_value(data)
            return _without_ui(data)
        if len(text) <= max_chars:
            return text
        # A long JSON text is read by records too. A short one stays as it came.
        loaded = _load_json(text)
        if loaded is None:
            return text
        return _without_ui(loaded) if '"is_visible"' in text else loaded

    def _described(
        self,
        label: str,
        args: dict[str, Any],
        value: Any,
        mark: _Fingerprint,
        *,
        from_call: bool = True,
    ) -> _Stored:
        """The next result, with what is known about its records and pages."""
        stored = _Stored(
            f"r{self._count + 1}",
            label,
            args,
            value,
            mark.chars,
            mark.digest,
            from_call,
        )
        if not isinstance(value, str):
            stored.records = _records_path(value, stored.measures)
        elif from_call:
            stored.links = _links_before_records(value)
        if stored.records is None:
            return stored
        count = len(stored.record_list)
        for path in _page_dicts(value, stored.records):
            page = _get(value, path)
            for key in _CONTINUATION_ORDER:
                if page.get(key) is not None:
                    stored.page_paths.add(path)
                    stored.continuation[(*path, key)] = page[key]
            if stored.total is None:
                counted = next(
                    (
                        key
                        for key in _TOTAL_KEYS
                        if type(page.get(key)) is int and page[key] >= count
                    ),
                    None,
                )
                if counted is not None:
                    stored.total = page[counted]
                    stored.total_is_at_least = any(
                        page.get(mark) is True
                        for mark in (f"{counted}_is_lower_bound", "lower_bound")
                    )
        if stored.total is None and not stored.has_next_page:
            stored.total = count
        return stored

    def _keep(self, stored: _Stored) -> None:
        self._count += 1
        self._stored[stored.handle] = stored
        self._chars += stored.chars
        old = [one for one in self._stored.values() if one.from_call]
        for oldest in old:
            if self._chars <= MAX_STORED_CHARS or oldest is stored:
                break
            del self._stored[oldest.handle]
            self._searches.forget(oldest.handle)
            self._chars -= oldest.chars
            call = _compact(oldest.args)[:MAX_RECEIPT_CHARS]
            self._dropped[oldest.handle] = f"{oldest.label}({call})"

    def _add_reading(
        self, args: dict[str, Any], content: str, max_chars: int
    ) -> StoredResult:
        """A read of a stored result makes no new one: the text stays where it is.

        Made again for the room there is now, from what ``ReadResultTool`` has found.
        If that is not kept any more, its answer is used as it is.
        """
        params = ReadResultInput.model_validate(args)
        call = ", ".join(f"{key}={_compact(item)}" for key, item in args.items())[:400]
        again = f"{READ_TOOL_NAME}({call}) shows it again."
        try:
            reading = self.read(params, max_chars=max_chars, search=False)
        except (_NotKept, PathError, RecursionError):
            view = content
            if len(view) > max_chars:
                note = f"\n[{params.handle}] Cut here. Make the same call for less."
                view = view[: max_chars - len(note)] + note
            receipt = f"[{params.handle}] A part of it was read here. {again}"
            return StoredResult(
                handle=params.handle, view=view, receipt=min(receipt, view, key=len)
            )
        stored, path = reading.stored, reading.path
        stored.mark_read(reading.seen)
        receipt = (
            f"[{stored.handle}] A part of {stored.label} was read here and is trimmed "
            f"now. {again}"
        )
        return StoredResult(
            handle=stored.handle,
            view=reading.text,
            receipt=min(receipt, reading.text, key=len),
            facts=result_facts(
                reading.value,
                (),
                {},
                place=next((p for p in reversed(path) if isinstance(p, str)), ""),
                own_fields=stored.own_fields and has_our_fields(stored.value, path),
            ),
        )

    # ── Showing ──

    def _view(self, stored: _Stored, max_chars: int) -> tuple[str, range]:
        """The first look at a result, and the records or characters it shows."""
        head = f"[{stored.handle}] {stored.label}"
        value = stored.value
        if isinstance(value, str):
            if len(value) + len(head) + 12 <= max_chars:
                # "complete" above "timed out" would read as if the call was made.
                state = "an error" if stored.is_error else "complete"
                return f"{head}: {state}\n{value}", range(len(value))
            return self._text(stored, value, (), 0, None, max_chars)
        records = stored.record_list
        total = "" if stored.records is None else self._total_note(stored, len(records))
        whole = f"{head}: complete{total}\n"
        if len(whole) + stored.measures.size(value, max_chars) <= max_chars:
            return f"{whole}{_compact(value)}", range(len(records))

        def show(room: int) -> _Shown:
            fitting = _Fitting(stored.measures)
            body = _compact(fitting.fit(stored.open_page, room, (), stored.records))
            main = next(
                (
                    cut
                    for cut in fitting.cuts
                    if cut.unit == "records" and cut.path == stored.records
                ),
                None,
            )
            count = main.shown if main else len(records)
            lines = [f"{head}: shown in part{total}", body]
            if records:
                lines.append(self._range_note(stored, 0, count, "", len(records), None))
            cuts = [cut for cut in fitting.cuts if cut is not main]
            text = _join(lines, self._cut_notes(stored, cuts), max_chars)
            return _Shown(text, len(body), seen=range(count))

        shown = _that_fits(max_chars, show)
        if shown is not None:
            return shown.text, shown.seen
        if stored.records is None or not records:
            # Too little room for its field names: the beginning of the JSON text.
            text = stored.measures.text(stored.open_page)
            return self._text(stored, text, (), 0, None, max_chars)[0], range(0)
        # Too little room for the names around the records: the records alone.
        head = f"{head}: only its records are shown{total}\n"
        params = ReadResultInput(handle=stored.handle)
        reading = self._records(
            stored, records, stored.records, params, max_chars - len(head), 220
        )
        return f"{head}{reading.text}", reading.seen

    @staticmethod
    def _total_note(stored: _Stored, here: int) -> str:
        records = f"{here} record{'' if here == 1 else 's'}"
        if stored.total is None:
            return f", {records} on this page, more exist"
        if stored.total_is_at_least:
            return (
                f", {records} on this page, at least {stored.total} in total (a lower "
                "limit, not the number: say 'at least', or count another way)"
            )
        if stored.total > here:
            return f", {records} on this page, {stored.total} in total"
        return f", {records}"

    def _range_note(
        self,
        stored: _Stored,
        start: int,
        count: int,
        path: str,
        length: int,
        limit: int | None,
    ) -> str:
        """Which records these are, and the next step that skips none."""
        end = start + count
        note = f"[{stored.handle}] Records {start + 1}-{end} of {length}."
        if end < length:
            more = f", limit={limit}" if limit else ""
            note += (
                f" {length - end} are not shown yet. Read on: "
                f'{READ_TOOL_NAME}(handle="{stored.handle}"{path}, offset={end}{more}).'
            )
            if stored.has_next_page and not path:
                note += " Do not ask for the next page before you have read them."
            return note
        if path or not stored.continuation:
            return note
        missing = start - sum(1 for index in stored.seen if index < start)
        if missing:
            first = next(index for index in range(start) if index not in stored.seen)
            note += (
                f" {missing} earlier records of this page were not read: "
                f'{READ_TOOL_NAME}(handle="{stored.handle}", offset={first}).'
            )
        for where, item in stored.continuation.items():
            if stored.measures.size(item, 200) <= 200:
                note += f" {where[-1]}: {_compact(item)}."
            else:
                # A cursor is useless when it is cut.
                call = f'{READ_TOOL_NAME}(handle="{stored.handle}"{_place(where)})'
                note += f" {where[-1]}: {call}."
        return note

    @staticmethod
    def _cut_notes(stored: _Stored, cuts: list[_Cut]) -> list[str]:
        notes = []
        for cut in cuts[:_MAX_CUT_NOTES]:
            path = _dotted(cut.path)
            if cut.unit == "fields":
                notes.append(
                    f"[{stored.handle}] {cut.total - cut.shown} of {cut.total} fields "
                    f"of {path or 'the result'} are not shown."
                )
                continue
            notes.append(
                f"[{stored.handle}] {path}: first {cut.shown} of {cut.total} {cut.unit}. "
                f'{READ_TOOL_NAME}(handle="{stored.handle}", path="{path}", '
                f"offset={cut.shown})."
            )
        if len(cuts) > _MAX_CUT_NOTES:
            notes.append(
                f"[{stored.handle}] {len(cuts) - _MAX_CUT_NOTES} more fields are cut "
                f"where they show … [n characters]. Read one by its path."
            )
        return notes

    @staticmethod
    def _text(
        stored: _Stored,
        text: str,
        path: Path,
        offset: int,
        limit: int | None,
        max_chars: int,
    ) -> tuple[str, range]:
        """An exact piece of a text, and which. It ends at a line break near its end."""
        name, place = _dotted(path)[: _name_room(max_chars)], _place(path, max_chars)
        links = [] if text is not stored.value else stored.links
        hidden = [] if stored.page_was_read else links
        # A judge that looks for one line in a long input must not turn every page.
        search = (
            f" To look for a word in all of it: {READ_TOOL_NAME}("
            f'handle="{stored.handle}"{place}, contains="...").'
            if stored.is_input
            else ""
        )
        room = max_chars - 260 - len(search) - len(hidden) * len(_HELD_BACK)
        room -= max(len(name), len(place)) * 2
        room = max(80, room)
        end = min(len(text), offset + min(limit or room, room))
        if end < len(text) and limit is None:
            line = text.rfind("\n", offset, end)
            if line - offset > (end - offset) * 3 // 4:
                end = line + 1
        handle = f"[{stored.handle}]"
        head = f"{handle} {name or stored.label}: "
        if offset and offset >= len(text):
            nothing = (
                f"{head}it has {len(text)} characters, nothing at offset {offset}."
            )
            return nothing, range(0)
        body = (
            f"{head}characters {min(offset + 1, end)}-{end} of {len(text)}\n"
            f"{_piece(text, offset, end, hidden)}"
        )
        if end < len(text):
            body += (
                f"\n{handle} {len(text) - end} characters follow. Read on: "
                f'{READ_TOOL_NAME}(handle="{stored.handle}"{place}, offset={end}).'
                f"{search}"
            )
        elif links and offset > stored.read_to:
            body += (
                f"\n{handle} It names a next page, but {offset - stored.read_to} "
                f"characters before these were not read: "
                f'{READ_TOOL_NAME}(handle="{stored.handle}", offset={stored.read_to}).'
            )
        elif links and (hidden or offset > links[0].start):
            body += f"\n{handle} This was all of it."
            for link in links:
                body += f" {link.key}: {text[link.start : link.end].strip()[:300]}."
        return body, range(offset, end)

    def _receipt(
        self, stored: _Stored, facts: dict[str, Any], view: str, is_error: bool
    ) -> str:
        """The line that stands for a result after trimming."""
        args = _compact(stored.args) if stored.args else ""
        if len(args) > 160:
            args = args[:160] + "…"
        parts = [f"[{stored.handle}] {stored.label} {args}".rstrip() + ":"]
        if is_error:
            parts.append("an error.")
        elif stored.records is not None:
            count = len(stored.record_list)
            parts.append(f"{self._total_note(stored, count)[2:]}.")
        parts.append(
            "Trimmed from here. "
            f'{READ_TOOL_NAME}(handle="{stored.handle}") shows it again.'
        )
        receipt = " ".join(parts)
        for entry in facts.get("ids", []):
            named = (
                f"{entry['name']} = {entry['id']}" if entry.get("name") else entry["id"]
            )
            if len(receipt) + len(named) + 2 > MAX_RECEIPT_CHARS:
                break
            receipt += f" {named};"
        return min(receipt, view, key=len)

    # ── Reading on ──

    def read(
        self,
        params: ReadResultInput,
        *,
        max_chars: int = DEFAULT_VIEW_CHARS,
        search: bool = True,
    ) -> _Reading:
        """One part of a stored result. It changes nothing: ``add`` counts it as read.

        Without ``search`` it only knows the hits that are kept, else ``_NotKept``.
        """
        handle = params.handle.strip().strip("[]")
        stored = self._stored.get(handle)
        if stored is None:
            known = ", ".join(self._stored) or "none"
            if handle in self._dropped:
                raise PathError(
                    f"The result '{handle}' was dropped: the results of this turn were "
                    f"too large to keep them all. It came from "
                    f"{self._dropped[handle]}. If that call only reads, make it again "
                    f"for a smaller part. Never repeat a call that changes something. "
                    f"Still kept: {known}."
                )
            raise PathError(
                f"There is no result '{handle[:100]}' in this turn. Known: {known}. "
                "Results of earlier turns are gone: call the tool again."
            )
        in_parts = bool(params.offset or params.limit or params.contains)
        if not params.path:
            if not in_parts:
                text, seen = self._view(stored, max_chars)
                return _Reading(text, stored, stored.value, seen)
            path: Path = stored.records or ()
            part = _get(stored.value, path) if path else stored.open_page
            if params.contains and path:
                key = (stored.handle, path, params.contains, False)
                if not self._search(key, part, search):
                    # It may still stand beside the records.
                    path, part = (), stored.open_page
            return self._part(stored, path, part, params, max_chars, search)
        source = stored.value
        if not stored.page_was_read:
            source = stored.open_page
            if params.path.rpartition(".")[2] in _CONTINUATION_KEYS and stored.records:
                first = next(
                    i for i in range(len(stored.record_list)) if i not in stored.seen
                )
                raise PathError(
                    "This page has records you have not read yet. The next page comes "
                    f'after them: {READ_TOOL_NAME}(handle="{stored.handle}", '
                    f"offset={first})."
                )
        path, value = resolve_path(source, params.path)
        if (
            isinstance(value, dict)
            and not in_parts
            and stored.measures.size(value, max_chars) > max_chars - _NOTE_ROOM
        ):
            return self._object(stored, path, value, max_chars)
        return self._part(stored, path, value, params, max_chars, search)

    def _part(
        self,
        stored: _Stored,
        path: Path,
        value: Any,
        params: ReadResultInput,
        max_chars: int,
        search: bool,
    ) -> _Reading:
        if params.contains:
            return self._matches(stored, value, path, params, max_chars, search)
        if isinstance(value, list):
            return self._records(stored, value, path, params, max_chars)
        text = value if isinstance(value, str) else stored.measures.text(value)
        shown, seen = self._text(
            stored, text, path, params.offset, params.limit, max_chars
        )
        if not isinstance(stored.value, str) or value is not stored.value:
            seen = range(0)
        shown_value = "" if params.offset else value
        return _Reading(shown, stored, shown_value, seen, path)

    def _object(
        self, stored: _Stored, path: Path, value: dict, max_chars: int
    ) -> _Reading:
        """One large record: small fields whole, each long one with its path."""
        name = _dotted(path)[: _name_room(max_chars)]
        head = f"[{stored.handle}] {name}: shown in part"

        def show(room: int) -> _Shown:
            fitting = _Fitting(stored.measures, path)
            part = fitting.fit(value, room, path)
            body = _compact(part)
            notes = self._cut_notes(stored, fitting.cuts)
            return _Shown(_join([head, body], notes, max_chars), len(body), part)

        shown = _that_fits(max_chars, show)
        if shown is None:
            # Too little room for its field names: the beginning of its JSON text.
            part = stored.measures.text(value)
            text, _ = self._text(stored, part, path, 0, None, max_chars)
            return _Reading(text, stored, value, path=path)
        return _Reading(shown.text, stored, shown.value, path=path)

    def _records(
        self,
        stored: _Stored,
        items: list,
        path: Path,
        params: ReadResultInput,
        max_chars: int,
        note_room: int = _NOTE_ROOM,
    ) -> _Reading:
        main = path == stored.records
        place = "" if main else _place(path, max_chars)
        start = params.offset
        if start >= len(items):
            note = f"[{stored.handle}] There are {len(items)} records, none at {start}."
            return _Reading(note, stored, "")
        until = len(items) if params.limit is None else start + params.limit

        def show(room: int) -> _Shown:
            fitting = _Fitting(stored.measures, path)
            part = fitting.records(items[:until], room, path, start)
            body = _compact(part)
            note = self._range_note(
                stored, start, len(part), place, len(items), params.limit
            )
            cuts = [cut for cut in fitting.cuts if cut.path != path]
            text = _join([body, note], self._cut_notes(stored, cuts), max_chars)
            seen = range(start, start + len(part)) if main else range(0)
            return _Shown(text, len(body), part, seen)

        shown = _that_fits(max_chars, show, note_room) or show(_MIN_ROOM)
        return _Reading(shown.text[:max_chars], stored, shown.value, shown.seen, path)

    def _matches(
        self,
        stored: _Stored,
        value: Any,
        path: Path,
        params: ReadResultInput,
        max_chars: int,
        search: bool,
    ) -> _Reading:
        contains = str(params.contains)
        by_record = isinstance(value, list)
        unit = "records" if by_record else "passages"
        source = (
            value if isinstance(value, (list, str)) else stored.measures.text(value)
        )
        # Below a path the text changes once the page was read: the next page is in it.
        whole = bool(path and stored.page_paths and stored.page_was_read)
        key = (stored.handle, path, contains, whole and path != stored.records)
        found = self._search(key, source, search)
        # Passages are kept as two numbers each.
        count = len(found) if by_record else len(found) // 2
        hidden = (
            [] if stored.page_was_read or value is not stored.value else stored.links
        )
        where = _dotted(path)[:200] or stored.label
        if not count:
            looked_for = _compact(contains[:100])
            note = f"[{stored.handle}] Nothing in {where} contains {looked_for}."
            return _Reading(note, stored, "")
        start = min(params.offset, count - 1)
        until = count if params.limit is None else min(count, start + params.limit)

        def match(at: int) -> dict[str, Any]:
            if isinstance(source, list):
                return {"index": found[at], "record": source[found[at]]}
            begin, end = found[2 * at], found[2 * at + 1]
            return {"offset": begin, "text": _piece(source, begin, end, hidden)}

        def show(room: int) -> _Shown:
            # A match takes more than ten characters, so this is all that can fit.
            matches = [
                match(at) for at in range(start, min(until, start + room // 10 + 1))
            ]
            fitting = _Fitting(stored.measures)
            part = fitting.records(matches, room, ())
            end = start + len(part)
            note = (
                f"[{stored.handle}] Matching {unit} {start + 1}-{end} of {count} "
                f"in {where}."
            )
            if end < count:
                note += f" Repeat the call with offset={end} for the next ones."
            if any(cut.path for cut in fitting.cuts):
                note += " A long match is cut: read it by its index or offset."
            body = _compact(part)
            records = [one["record"] for one in part if "record" in one]
            return _Shown(f"{body}\n{note}", len(body), records)

        shown = _that_fits(max_chars, show) or show(_MIN_ROOM)
        return _Reading(shown.text[:max_chars], stored, shown.value, path=path)

    def _search(self, key: tuple[Any, ...], source: list | str, search: bool) -> array:
        """The matching records by number, or where the matching passages are.

        ``key`` says of which result this is, which part, what was looked for, and
        whether the next page was still hidden.
        """
        found = self._searches.known(key)
        if found is not None:
            return found
        if not search:
            raise _NotKept

        def look() -> array:
            needle = _fold(key[2])
            if isinstance(source, str):
                return _passages(source, needle)
            return _matching(source, needle)

        return self._searches.find(key, look)


def _passages(text: str, needle: str) -> array:
    """Where the text says ``needle``, with some room around it; near ones as one.

    Start and end of each passage, one after the other.
    """
    haystack = _fold(text)
    spans = array("q")
    at = haystack.find(needle)
    while at >= 0:
        begin = max(0, at - _MATCH_MARGIN)
        # On to the last match that is still near, not from each one to the next.
        last = at
        while True:
            end = min(len(text), last + len(needle) + _MATCH_MARGIN)
            near = haystack.rfind(needle, last + 1, end + _MATCH_MARGIN + len(needle))
            if near < 0:
                break
            last = near
        spans.extend((begin, end))
        at = haystack.find(needle, end + _MATCH_MARGIN)
    return spans
