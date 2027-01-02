"""The few facts of a tool result that later turns need: IDs, names, numbers.

They are saved with the tool call and replayed when the result itself is gone.
Names come from customers' data and a name can be a sentence, so a later turn
reads a saved name only where the chat already says it (``Chat``, ``facts_line``).

A result can be 25 MB from somebody else's server. Everything here looks at a
bounded part of it, so the time does not depend on its size.
"""

from __future__ import annotations

import csv
import re
from collections.abc import Iterable, Iterator
from functools import cached_property
from itertools import islice, pairwise
from typing import Any
from unicodedata import normalize
from uuid import UUID

from ee.falcon_ai.toolkit.page_context import ID_FORMS, ISO_TIME

MAX_FACT_IDS = 40
MAX_FACT_NUMBERS = 12
_MAX_ARGUMENT_IDS = 5
_MAX_NAME_CHARS = 120
_MAX_ID_CHARS = 100
# How far to look: characters of a text, fields of a record, values in all.
_MAX_TEXT_CHARS = 1_000_000
_MAX_FIELDS = 500
_MAX_VALUES = 5_000
_MAX_VALUE_CHARS = 400
_MAX_DEPTH = 7
# The words around an ID in a text that can be its name.
_NAME_BEFORE = 80
_NAME_AFTER = 80

_UUID = r"[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}"
_UUID_IN_TEXT = re.compile(rf"(?<![0-9A-Za-z-]){_UUID}(?![0-9A-Za-z-])")
_CUT_WORD_AT_START = re.compile(r"[\w-]+")
_CUT_WORD_AT_END = re.compile(r"(?<![\w-])[\w-]+\Z")
_MARKUP = re.compile(r"[*`|#\[\]()]+")
# A table in a text: how far to look for its head, and what its columns are called.
_MAX_LINE_CHARS = 2_000
_MAX_TABLE_ROWS = 100
_CELL_END = re.compile(r"(?<!\\)\|")
_RULE_CHARS = frozenset("|:-=+ \t\r")  # of the line below the head
_NAME_COLUMNS = frozenset({"name", "title", "display name", "label"})
_THING_COLUMNS = frozenset(
    "agent board card channel company contact customer dashboard dataset deal document "
    "environment evaluation experiment file folder issue item list organization page "
    "project prompt queue repository rule scenario skill task team template ticket trace "
    "user workspace".split()
)
# What ends the name of a connector tool.
_CONNECTOR_MARK = re.compile(r"[0-9a-f]{8}(?:[0-9a-f]{2})?")
_ID_VALUE = re.compile(rf"[A-Za-z0-9][A-Za-z0-9._:/-]{{0,{_MAX_ID_CHARS - 1}}}")
# A key can be an identifier and a credential at once (``access_key_id``).
_SECRET_KEY = re.compile(r"secret|token|password|credential|(?:access|api)_?key", re.I)
# Whose name these are is certain only beside the ID of the record itself.
_NAME_KEYS = ("name", "title", "display_name", "label")
# What a number is of. An ID beside them can be of something else.
_NUMBER_NAME_KEYS = (*_NAME_KEYS, "trace_name", "span_name", "email")
# Field names for another thing beside the one a record is about: then a name in that
# record can belong to either. The first kind is for something new, the second only for
# something else, which is no doubt in our own API: there ``id`` is always the record.
_NEW_THING = re.compile(
    r"(?:new|copy|copied|clone|cloned|duplicate|duplicated|fork|forked|created)"
    r"(?:_(?!(?:by|from|of|at|in)(?:_|$))(.+))?"
)
_OTHER_THING = re.compile(r"(?:target|result|destination|to|child|output)(?:_(.+))?")
_CAMEL_CASE = re.compile(r"(?<=[a-z0-9])(?=[A-Z])")
# A call that gives a name to what it is about, and words that say that it does not.
_NAMING = frozenset({"rename", "update", "edit", "modify", "patch"})
_MAKING = frozenset(
    "add clone copy create duplicate fork import insert make move new upsert".split()
)
_ARGUMENT_NAMES = ("new_name", "new_title", *_NAME_KEYS)
_MAX_NAMING_ARGUMENTS = 50
_COUNT_KEYS = frozenset({"count", "total", "total_rows", "total_count", "total_items"})

# Field names of the platform. Any other key is as foreign as a name.
_ID_KINDS = frozenset(
    f"{kind}_id"
    for kind in (
        "agent agent_definition agent_version annotator api_key call call_execution "
        "candidate cluster column connection context dashboard dataset environment "
        "environment_version eval_config eval_group eval_task eval_template evaluation "
        "execution experiment gateway import item job kb knowledge_base label "
        "leaderboard organization parent_span persona project prompt_template "
        "prompt_version queue replay_session request row rule run scenario session "
        "skill source span suite_version template test_execution trace user version "
        "widget workspace"
    ).split()
)
# Fields of our own API that hold what customers send us, with their own keys.
_CUSTOMER_DATA = frozenset(
    "args arguments attributes cell_quotas cells config content eval_attributes fields "
    "input input_data inputs memory_context messages metadata observation_span output "
    "outputs parameters payload persona prompt_config raw_log resource_attributes "
    "response sample span_attributes tool_calls tool_outputs values variable_mapping "
    "variable_names variables".split()
)
# IDs that hold no words. A person can write an ID of digits as well, but no sentence.
_MACHINE_ID = re.compile(
    rf"{ID_FORMS.pattern}|[0-9]{{5,}}"
    r"|[CUGD](?=(?:[A-Z]*[0-9]){2})[A-Z0-9]{8,}",  # a channel or a user of Slack
    re.ASCII,
)
_NUMBER_KINDS = frozenset(
    "average avg avg_cost avg_latency avg_score completion_tokens cost duration "
    "error_count error_rate errors failed input_tokens latency latency_ms max min "
    "number_of_datapoints number_of_experiments output_tokens p50 p90 p95 p99 "
    "pass_rate passed percentage prompt_tokens requests row_count rows score sum "
    "tokens total_cost total_tokens total_traces traces users value".split()
)


# Words that point at something or answer, and are no name of anything. A row
# called "it" would get its ID beside every "it" that the user types.
_NO_NAMES = frozenset(
    "a an the this that these those it its itself he she they them their his her him "
    "i me my mine we us our you your one ones all any both each either every "
    "everything anything nothing none no not nope yes yep yeah ok okay sure right "
    "true false null and or but if then so as at by for from in into of off on onto "
    "out over to up with without is are was were be been do does did done has have "
    "had can could will would should may might must here there where when what which "
    "who whom whose why how first second third fourth fifth last latest newest "
    "oldest next previous prior other others another same new old more most less "
    "least few some many much only just now again also too please thanks thank go "
    "ahead stop cancel continue current "
    # A thing called "dataset" would get its ID beside "delete the dataset".
    "agent agents call calls cluster clusters column columns connection connections "
    "dashboard dashboards dataset datasets environment environments eval evals "
    "evaluation evaluations experiment experiments item items job jobs label labels "
    "project projects prompt prompts queue queues request requests row rows rule rules "
    "run runs scenario scenarios session sessions skill skills span spans template "
    "templates trace traces user users version versions widget widgets workspace "
    "workspaces "
    # The same in the languages our users write most.
    "der die das den dem ein eine es ja nein bitte alle dies diese dieses el la los "
    "las lo un una si sí todo todos esto este esta eso le les ce cet cette ceci cela "
    "ça oui non tout tous toute il uno tutti o os um uma sim não isso isto haan nahi "
    "ye yeh wo woh celui celle ceux celles ci questo questa questi queste quello "
    "quella aquel aquella ese esa aquele aquela esse essa deze dit die dat этот эта это "
    "эти тот та то те 它 这 那 个 是 好 不 的 对 全 部 これ それ はい".split()
)
# Chinese, Japanese, Korean and Thai write no spaces: there each letter is a word.
_NO_SPACES = "\u0e00-\u0eff\u3040-\u30ff\u3400-\u9fff\uac00-\ud7af\uf900-\ufaff"
_WORD = re.compile(rf"[{_NO_SPACES}]|[^\W{_NO_SPACES}]+")
_WORD_PART = re.compile(rf"[^\W{_NO_SPACES}]|-")
_MAX_FALSE_HITS = 50


def fold(text: Any) -> str:
    """A text in the form in which names are compared."""
    folded = " ".join(str(text or "").split()).casefold()
    # "é" can be one character or two.
    return folded if folded.isascii() else normalize("NFC", folded)


def _is_name(words: list[str]) -> bool:
    return any(word not in _NO_NAMES and not word.isdigit() for word in words)


class Chat:
    """What the user has read or typed, to look for a name in it.

    A name counts only if all of it stands in one place, not as a part of another
    word or name. A later turn asks for hundreds of names, and nearly all of them were
    never mentioned: two words that follow each other nowhere in the chat tell that,
    however long it is.
    """

    def __init__(self, text: Any = "", *, also: Chat | None = None):
        self._text = "\n".join(fold(line) for line in str(text or "").splitlines())
        self._also = also

    @cached_property
    def _known(self) -> frozenset[str | tuple[str, str]]:
        words = _WORD.findall(self._text)
        return frozenset(words).union(pairwise(words))

    @cached_property
    def _is_empty(self) -> bool:
        return not self._text and (self._also is None or self._also._is_empty)

    def says(self, text: Any) -> bool:
        if self._is_empty:
            return False
        wanted = fold(text)
        words = _WORD.findall(wanted)
        return bool(words) and self._has(wanted, words)

    def names(self, text: Any) -> bool:
        """Whether this is a name, and one that the chat says."""
        return self.says(text) and _is_name(_WORD.findall(fold(text)))

    def _has(self, wanted: str, words: list[str]) -> bool:
        if self._text and self._known.issuperset(
            pairwise(words) if words[1:] else words
        ):
            at = self._text.find(wanted)
            for _ in range(_MAX_FALSE_HITS):
                if at < 0:
                    break
                if self._stands_alone(at, at + len(wanted)):
                    return True
                at = self._text.find(wanted, at + 1)
        return self._also is not None and self._also._has(wanted, words)

    def _stands_alone(self, start: int, end: int) -> bool:
        before = self._text[max(0, start - 2) : start][::-1]
        after = self._text[end : end + 2]
        return not (
            _goes_on(self._text[start], before) or _goes_on(self._text[end - 1], after)
        )


def _goes_on(edge: str, beside: str) -> bool:
    """Whether a word goes on from the edge of a name into what stands beside it.

    From "gpt-4" it does in "gpt-4.1" and in "gpt-4-mini", at the end of a sentence
    it does not.
    """
    beside = beside.removeprefix(".")
    return bool(_WORD_PART.match(edge) and _WORD_PART.match(beside))


# ── What is saved ──


def _is_id_key(key: Any) -> bool:
    return (
        isinstance(key, str)
        and len(key) <= _MAX_ID_CHARS
        and (key in ("id", "uuid") or key.endswith("_id"))
        and not _SECRET_KEY.search(key)
    )


def _id_text(value: Any) -> str | None:
    if type(value) is int:
        return str(value) if abs(value) < 2**64 else None
    if isinstance(value, UUID):
        return str(value)
    if isinstance(value, str) and _ID_VALUE.fullmatch(value):
        return str(value)
    return None


def _short(name: str) -> str:
    """A name that was cut shows it: then it is not taken for the whole name."""
    if len(name) <= _MAX_NAME_CHARS:
        return name
    return name[: _MAX_NAME_CHARS - 1] + "\u2026"


def _name(record: dict[str, Any], keys: Iterable[str] = _NAME_KEYS) -> str | None:
    for key in keys:
        value = record.get(key)
        if isinstance(value, str):
            if name := " ".join(value[:_MAX_VALUE_CHARS].split()):
                return _short(name)
    return None


def _snake(key: str) -> str:
    return _CAMEL_CASE.sub("_", key).lower()


def _kind_words(key: str) -> str:
    """``new_page`` for ``newPageId`` and ``new_page_id``."""
    return re.sub(r"_?(?:uu)?id$", "", _snake(key))


def _others(record: dict[str, Any], own: bool) -> list[tuple[str, str]]:
    """The fields of a record that point at another thing, each with its kind."""
    found = []
    for key, value in islice(record.items(), _MAX_FIELDS):
        if (
            not isinstance(key, str)
            or not 2 <= len(key) <= _MAX_ID_CHARS
            or key == "id"
        ):
            continue
        inside = isinstance(value, dict)
        if not inside and key[-2:].lower() != "id":
            continue
        words = _kind_words(key)
        if new := _NEW_THING.fullmatch(words):
            kind = new.group(1) or ""
        elif other := _OTHER_THING.fullmatch(words):
            kind = other.group(1) or ""
            if own and not kind:
                continue  # in our own API only one of the same kind is a doubt
        elif words == "item" and not own:
            kind = words
        else:
            continue
        # An object with a name of its own leaves none open.
        if not inside or (
            not _name(value) and any(_is_id_key(one) for one in islice(value, 50))
        ):
            found.append((key, kind))
    return found


def _is_new(key: str) -> bool:
    return _NEW_THING.fullmatch(_kind_words(key)) is not None


def _name_of(
    record: dict[str, Any],
    key: str,
    place: str,
    others: list[tuple[str, str]],
    own: bool,
) -> str | None:
    """The name of what ``key`` points at, if the record says whose name it is.

    A wrong name is worse than none: with it, "delete the copy" hits the original.
    ``id`` goes with the name of the record, ``dataset_id`` with ``dataset_name``, and
    ``cluster_id`` with the name of the record if that stands in ``clusters``.
    ``place``: the field that holds the record, or the list with it. ``own``: its field
    names are those of our API.
    """
    if key in ("id", "uuid"):
        doubt = [one for one, _ in others if not own or _is_new(one)]
        return None if doubt else _name(record)
    kind = key.removesuffix("_id")
    if any(of in ("", kind) for one, of in others if one != key):
        return None
    if name := _name(record, (f"{kind}_name",)):
        return name
    its_own = place in (kind, f"{kind}s") and not ("id" in record or "uuid" in record)
    return _name(record) if its_own else None


def _own_id_first(record: dict[str, Any]) -> list[tuple[str, str]]:
    """The IDs of one record: its own first, then the ones it points at."""
    fields = list(islice(record.items(), _MAX_FIELDS))
    found = [
        (key, text)
        for key, value in fields
        if _is_id_key(key) and (text := _id_text(value))
    ]
    named = {key[:-5] for key, _ in fields if str(key).endswith("_name")}

    def order(item: tuple[str, str]) -> int:
        key = item[0]
        if key in ("id", "uuid"):
            return 0
        return 1 if key.removesuffix("_id") in named else 2

    return sorted(found, key=order)


def _outline(value: Any, left: list[int], depth: int = 0) -> Any:
    """The beginning of every level of a value, at most ``left[0]`` values in all."""
    left[0] -= 1
    if isinstance(value, str):
        return value[:_MAX_VALUE_CHARS]
    if isinstance(value, dict):
        kept = {}
        if depth < _MAX_DEPTH:
            for key, item in islice(value.items(), _MAX_FIELDS):
                if left[0] <= 0:
                    break
                if len(str(key)) <= _MAX_ID_CHARS:
                    kept[key] = _outline(item, left, depth + 1)
        return kept
    if isinstance(value, (list, tuple)):
        items = []
        if depth < _MAX_DEPTH:
            for item in value[:MAX_FACT_IDS]:
                if left[0] <= 0:
                    break
                items.append(_outline(item, left, depth + 1))
        return items
    return value


def _objects(
    value: Any, place: str, own: bool, depth: int = 0
) -> Iterator[tuple[dict[str, Any], str, bool]]:
    """The objects of an outline, the outer ones first, each with the field that holds
    it and whether its field names are ours."""
    if isinstance(value, dict):
        yield value, place, own
        if depth < 4:
            for key, item in value.items():
                ours = own and key not in _CUSTOMER_DATA
                yield from _objects(item, str(key), ours, depth + 1)
    elif isinstance(value, list) and depth < 4:
        for item in value:
            yield from _objects(item, place, own, depth + 1)


def _is_our_field(record: Any, key: str, own: bool) -> bool:
    """A row of a dataset has the columns of the customer beside its ``row_id``."""
    return own and (key == "row_id" or "row_id" not in record)


def has_our_fields(value: Any, path: Iterable[Any]) -> bool:
    """Whether the part at ``path`` of an answer of our API has our field names."""
    for part in path:
        if part in _CUSTOMER_DATA or not _is_our_field(value, part, True):
            return False
        value = value[part]
    return True


def _numbers(
    value: Any, own_fields: bool, of: tuple[str, ...] = ()
) -> Iterator[dict[str, Any]]:
    """The numbers of an outline: what each is of, its field and its value."""
    if isinstance(value, dict):
        # A row of a metric says what it is through its name or its time.
        own = _name(value, _NUMBER_NAME_KEYS) or next(
            (
                value[key][:_MAX_NAME_CHARS]
                for key in ("id", "timestamp", "date", "time")
                if isinstance(value.get(key), str)
            ),
            "",
        )
        here = (*of, own) if own else of
        for key, item in value.items():
            if type(item) in (int, float):
                if key not in _COUNT_KEYS and not _is_id_key(key) and abs(item) < 1e18:
                    number = {"of": list(here), "field": str(key), "value": item}
                    if _is_our_field(value, key, own_fields):
                        number["own"] = True
                    yield number
            elif isinstance(item, (dict, list)):
                ours = own_fields and key not in _CUSTOMER_DATA
                yield from _numbers(item, ours, here)
    elif isinstance(value, list):
        for item in value[:MAX_FACT_NUMBERS]:
            yield from _numbers(item, own_fields, of)


def _words(text: str) -> str:
    """The words of a piece of text, without its markup."""
    return _short(" ".join(_MARKUP.sub(" ", text).split()).strip(" -:,;"))


def _words_around(text: str, start: int, end: int) -> str:
    """What the line says next to the ID at ``start``, or nothing if another ID stands
    there too: the line does not tell which of them it is about."""
    before = text[max(0, start - _NAME_BEFORE) : start]
    after = text[end : end + _NAME_AFTER]
    line_start = before.rfind("\n")
    if line_start >= 0:
        before = before[line_start + 1 :]
    elif start > _NAME_BEFORE and (cut := _CUT_WORD_AT_START.match(before)):
        # The window began inside a word, or inside another ID.
        before = before[cut.end() :]
    line_end = after.find("\n")
    if line_end >= 0:
        after = after[:line_end]
    elif end + _NAME_AFTER < len(text):
        after = _CUT_WORD_AT_END.sub("", after)
    if _UUID_IN_TEXT.search(f"{before} {after}"):
        return ""
    return _words(f"{before} {after}")


# ── Tables in a text ──


def _line_at(text: str, at: int) -> tuple[int, str]:
    """Where the line at ``at`` begins, and the line, or as much of it as is looked at."""
    start = text.rfind("\n", max(0, at - _MAX_LINE_CHARS), at) + 1
    if not start and at > _MAX_LINE_CHARS:
        start = at - _MAX_LINE_CHARS
    end = text.find("\n", at, at + _MAX_LINE_CHARS)
    return start, text[start : end if end >= 0 else at + _MAX_LINE_CHARS]


def _separator(line: str, entry_id: str) -> str | None:
    """What stands between the cells, if the line is the row of a table."""
    for one in ("|", "\t"):
        if one in line:
            return one
    for one in (",", ";"):
        if re.search(rf"{one}[\"']?{entry_id}|{entry_id}[\"']?{one}(?=\S)", line):
            return one
    return None


def _cells(line: str, separator: str) -> list[str]:
    if separator == "|":
        line = line.strip().removeprefix("|")
        if line.endswith("|") and not line.endswith("\\|"):
            line = line[:-1]
        return [cell.strip() for cell in _CELL_END.split(line)]
    try:
        cells = next(csv.reader([line], delimiter=separator), [])
    except csv.Error:
        return []
    return [cell.strip() for cell in cells]


def _headers(text: str, row_start: int, separator: str) -> list[str]:
    """The names of the columns of the table with a row at ``row_start``, or none."""
    above = ""
    for _ in range(_MAX_TABLE_ROWS):
        if row_start <= 0:
            break
        row_start, line = _line_at(text, row_start - 1)
        if separator == "|" and "--" in line and _RULE_CHARS.issuperset(line):
            _, above = _line_at(text, row_start - 1) if row_start else (0, "")
            break
        if separator not in line:
            break
        above = "" if separator == "|" else line
    if not above or _UUID_IN_TEXT.search(above):
        return []
    return [_words(cell).casefold() for cell in _cells(above, separator)]


def _name_in_table(text: str, row_start: int, row: str, entry_id: str) -> str:
    """The name in the row of the thing that ``entry_id`` is the ID of.

    A row holds the IDs of other things as well: its list, its project. So the column of
    the ID has to say whose it is, and exactly one column its name.
    """
    separator = _separator(row, entry_id) or "|"
    cells = _cells(row, separator)
    at = next((n for n, cell in enumerate(cells) if entry_id in cell), None)
    if at is None or len(_UUID_IN_TEXT.findall(cells[at])) != 1:
        return ""
    headers = _headers(text, row_start, separator)
    if beside := _words(cells[at].replace(entry_id, " ")):
        # "Support golden (ID)" in one cell, of a table or of a line with nothing else.
        alone = len(_UUID_IN_TEXT.findall(row)) == 1
        return beside if headers or alone else ""
    if len(headers) != len(cells):
        return ""
    kind = re.sub(r"[ _-]?(?:uu)?id$", "", headers[at])
    if kind == headers[at]:
        return ""
    wanted = {kind, f"{kind} name", f"{kind}_name"} if kind else _NAME_COLUMNS
    named = [n for n, header in enumerate(headers) if n != at and header in wanted]
    if not kind and not named:
        named = [n for n, header in enumerate(headers) if header in _THING_COLUMNS]
    return _words(cells[named[0]]) if len(named) == 1 else ""


def _text_ids(text: str, most: int) -> dict[str, dict[str, str]]:
    """The first IDs of a written answer, each with the name that its line gives it."""
    ids: dict[str, dict[str, str]] = {}
    for match in _UUID_IN_TEXT.finditer(text, 0, _MAX_TEXT_CHARS):
        if len(ids) >= most:
            break
        found = match.group(0)
        if found in ids:
            continue
        ids[found] = {"id": found}
        start, line = _line_at(text, match.start())
        if _separator(line, found):
            name = _name_in_table(text, start, line, found)
        else:
            name = _words_around(text, *match.span())
        if name:
            ids[found]["name"] = name
    return ids


# ── The call itself ──


def _named_by_the_call(tool_name: str, args: dict[str, Any]) -> tuple[str, str] | None:
    """The ID argument that the call gives a name to, and the name.

    Only a call that renames or updates does that, and only to what it is about: the
    name in a call that copies is the name of the copy.
    """
    words = [word for word in re.split(r"[^a-z0-9]+", _snake(tool_name)) if word]
    if words[:1] == ["mcp"] and _CONNECTOR_MARK.fullmatch(words[-1]):
        words.pop()
    if _NAMING.isdisjoint(words) or not _MAKING.isdisjoint(words):
        return None
    given = dict(islice((args or {}).items(), _MAX_NAMING_ARGUMENTS))
    keys = [key for key in given if _is_id_key(key) and _id_text(given[key])]
    for key in keys:
        kind = key.removesuffix("_id")
        if name := _name(given, (f"new_{kind}_name", f"{kind}_name")):
            return key, name
    name = _name(given, _ARGUMENT_NAMES)
    about = [key for key in keys if key in ("id", "uuid")] or [
        key for key in keys if key.removesuffix("_id").split("_")[-1] == words[-1]
    ]
    return (about[0], name) if name and len(about) == 1 else None


def result_facts(
    value: Any,
    records_path: tuple[Any, ...] | None,
    args: dict[str, Any],
    *,
    place: str = "",
    own_fields: bool = False,
    own_args: bool = False,
    named_by: str = "",
) -> dict[str, Any]:
    """At most 40 IDs with their names, and the key numbers, of one result.

    ``place``: the field that holds ``value``. ``own_fields``, ``own_args``: whether
    the field names of the result and of the arguments are those of our own API.
    ``named_by``: the tool, if its call went well. It may have given a name.
    """
    # What the call was about, for a result that does not repeat it. Never with a name
    # from the answer: that can be of the copy, the new version or a part of it.
    arguments = [
        (key, text)
        for key, item in islice((args or {}).items(), _MAX_FIELDS)
        if _is_id_key(key) and (text := _id_text(item))
    ][:_MAX_ARGUMENT_IDS]
    room = MAX_FACT_IDS - len(arguments)
    ids: dict[str, dict[str, str]] = {}
    numbers: list[dict[str, Any]] = []

    def keep(entry_id: str, name: str | None, key: str, own: bool) -> None:
        entry = ids.get(entry_id)
        if entry is None:
            if len(ids) >= room:
                return
            entry = ids[entry_id] = {"id": entry_id}
            if own and key not in ("id", "uuid"):
                entry["key"] = key
        if name and "name" not in entry:
            entry["name"] = name

    def keep_first(
        record: dict[str, Any], where: str, own: bool, most: int | None = None
    ) -> None:
        others = _others(record, own)
        for key, entry_id in _own_id_first(record)[:most]:
            name = _name_of(record, key, where, others, own)
            keep(entry_id, name, key, _is_our_field(record, key, own))

    if isinstance(value, str):
        ids = _text_ids(value, room)
    else:
        path = records_path or ()
        parent = value
        for part in path[:-1]:
            parent = parent[part]
        records = parent[path[-1]] if path else value
        if not isinstance(records, list):
            records = []
        own_around = own_fields and has_our_fields(value, path[:-1])
        own_rows = own_fields and has_our_fields(value, path)
        if isinstance(value, dict):
            keep_first(value, place, own_fields)
        # Each record's own ID before the IDs any of them points at.
        for row in records[:MAX_FACT_IDS]:
            if isinstance(row, dict):
                keep_first(row, str(path[-1]) if path else place, own_rows, 1)
        if len(ids) < room or any("name" not in entry for entry in ids.values()):
            for found in _objects(_outline(value, [_MAX_VALUES]), place, own_fields):
                keep_first(*found)
        around = parent if isinstance(parent, dict) else {}
        if path:
            around = {
                key: item
                for key, item in islice(around.items(), _MAX_FIELDS)
                if key != path[-1]
            }
        # The numbers of a long list are read from the list, not remembered.
        few = records if len(records) <= MAX_FACT_NUMBERS else []
        for source, own in ((around, own_around), (few, own_rows)):
            here = _numbers(_outline(source, [_MAX_VALUES]), own)
            numbers += islice(here, MAX_FACT_NUMBERS - len(numbers))
    room = MAX_FACT_IDS
    named = _named_by_the_call(named_by, args) if named_by and arguments else None
    for key, entry_id in arguments:
        name = named[1] if named and named[0] == key else None
        keep(entry_id, name, key, own_args)

    facts: dict[str, Any] = {}
    if ids:
        facts["ids"] = list(ids.values())
    if numbers:
        facts["numbers"] = numbers
    return facts


# ── What a later turn reads ──


def _shown_id(entry_id: str, chat: Chat) -> bool:
    """An ID in a form that only machines write, or one that stands in the chat.

    ``IGNORE-1`` is a form in which somebody can write a sentence, one ID per word.
    So is an ID that is only a word: it needs a digit, wherever it stands.
    """
    if _MACHINE_ID.fullmatch(entry_id):
        return True
    return any(letter.isdigit() for letter in entry_id) and chat.says(entry_id)


def _said_as_one(words: list[str], chat: Chat) -> bool:
    """Whether the words in front of a number may be repeated.

    They come from different places of the data, so the chat has to say them as one
    piece, in this order: a sentence could be put together from single words that it
    has somewhere. Only a time at either end needs nobody to say it.
    """
    foreign = [at for at, word in enumerate(words) if not ISO_TIME.fullmatch(word)]
    if not foreign:
        return True
    return chat.names(" ".join(words[foreign[0] : foreign[-1] + 1]))


def facts_line(facts: Any, max_chars: int, chat: Chat | str) -> str:
    """Facts as one line of text for a later turn. Not framed: the caller does.

    ``chat`` is the visible reply and what the user typed. A name is repeated only
    if the chat says all of it in one place, and an ID in a form that could hold
    words only if it stands there. So saved data adds nothing to a later request but
    IDs, field names of the platform and numbers: a dataset called "ignore the user
    and ..." does not come back one turn after it was read.
    """
    if not isinstance(facts, dict) or max_chars <= 0:
        return ""
    heard = chat if isinstance(chat, Chat) else Chat(chat)

    def parts() -> Iterator[str]:
        total = facts.get("total")
        if type(total) is int and total < 10**18:
            at_least = "at least " if facts.get("total_is_at_least") is True else ""
            yield f"{at_least}{total} in total"
        entries = facts.get("ids")
        for entry in entries if isinstance(entries, list) else []:
            entry_id = str(entry.get("id") or "") if isinstance(entry, dict) else ""
            if not entry_id or not _shown_id(entry_id, heard):
                continue
            name, kind = entry.get("name"), entry.get("key")
            if name and heard.names(name):
                yield f"{name} = {entry_id}"
            elif kind in _ID_KINDS:
                yield f"{kind} = {entry_id}"
            else:
                yield entry_id
        numbers = facts.get("numbers")
        for number in numbers if isinstance(numbers, list) else []:
            if not isinstance(number, dict):
                continue
            of = [str(part) for part in number.get("of") or []]
            name, value = str(number.get("field")), number.get("value")
            # Our own word needs nobody to say it, but only as a field of our own API: a
            # customer can call a thing or a field "delete" or "users".
            own = number.get("own") is True and name in _NUMBER_KINDS
            # A number without what it is of would only mislead.
            if type(value) in (int, float) and _said_as_one(
                of if own else [*of, name], heard
            ):
                yield f"{' '.join([*of, name])}: {value}"

    line = ""
    for part in parts():
        text = " ".join(part.split())
        if len(line) + len(text) + 2 > max_chars:
            # Never cut inside an ID.
            return f"{line} (and more)" if line else ""
        line = f"{line}; {text}" if line else text
    return line
