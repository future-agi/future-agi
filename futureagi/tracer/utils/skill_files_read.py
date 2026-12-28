"""Only bounded integer ordinals and counts may leave the file-read namespace."""

from __future__ import annotations

import json
import re
from collections.abc import Iterable
from typing import Any, TypeGuard

PREFIX = "fi.skill.files_read."
ORDINAL_KEY = PREFIX + "ordinal"
UNMANAGED_COUNT_KEY = PREFIX + "unmanaged_count"
DROPPED_COUNT_KEY = PREFIX + "dropped_count"
MAX_ENTRIES = 32
MAX_ORDINAL = 999_999
MAX_COUNT = 2**31 - 1


def valid_ordinals(values: Any) -> TypeGuard[list[int] | tuple[int, ...]]:
    return (
        isinstance(values, list | tuple)
        and len(values) <= MAX_ENTRIES
        and all(type(value) is int and 0 <= value <= MAX_ORDINAL for value in values)
    )


RESERVED_KEY_MESSAGE = "Skill file-read evidence keys cannot be requested."


def reserved(key: Any) -> bool:
    """Whether ``key`` names the evidence namespace: the namespace itself, a
    key below it, or a dotted key that holds it after other segments, as
    ``x.fi.skill.files_read`` and ``x.fi.skill.files_read.path`` do. The
    namespace must stand as whole segments, so ``x.fi.skill.files_reader`` and
    ``fi.x.skill.files_read`` are not reserved."""
    if not isinstance(key, str):
        return False
    # COPY drops NUL characters from jsonb keys: match a key as it is stored.
    stored = key.replace("\x00", "")
    namespace = PREFIX[:-1]
    return (
        stored == namespace
        or stored.startswith(PREFIX)
        or f".{PREFIX}" in stored
        or stored.endswith(f".{namespace}")
    )


# The exact keys that hold the evidence namespace as a nested value: a stored
# object (or its JSON text) under one of them can carry ``files_read`` inside.
CONTAINER_KEYS = ("fi", "fi.skill")


def reserved_value_key(key: Any) -> bool:
    """Whether the values stored under ``key`` may not be read back as they are.

    The evidence keys themselves, and the two container keys that hold them as
    a nested object. Reads of values by key name refuse all of these; lists and
    searches of key names are unaffected. A key is matched as it is stored, with
    NUL characters removed."""
    return reserved(key) or (
        isinstance(key, str) and key.replace("\x00", "") in CONTAINER_KEYS
    )


def reserved_keys(keys: Iterable[Any]) -> tuple[str, ...]:
    """The reserved evidence keys among ``keys``, in deterministic order.

    A request for one of these names is refused with ``RESERVED_KEY_MESSAGE``
    wherever attribute keys are read back, so a key name cannot be used to ask
    for the evidence."""
    return tuple(sorted({key for key in keys if reserved(key)}))


def _nested_value(value, prefix):
    """Clean evidence in maps, arrays and JSON text below an ordinary
    attribute key. A list item whose text is dropped becomes None."""
    if isinstance(value, str):
        return _nested_text(value, prefix)
    if isinstance(value, dict):
        cleaned = _without_file_evidence(value, prefix)
        return cleaned, cleaned is not value
    if not isinstance(value, list):
        return value, False

    cleaned = value
    for index, item in enumerate(value):
        nested, changed = _nested_value(item, prefix)
        if not changed:
            continue
        if cleaned is value:
            cleaned = list(value)
        cleaned[index] = nested
    return cleaned, cleaned is not value


# The start of JSON text holding an object, a list or a quoted string: "{", a
# double quote, or "[" and then, after optional whitespace, "{", "[", a double
# quote, or a scalar followed by optional whitespace and then "," or "]". A
# scalar is a number as the json module reads one, or one of the words true,
# false, null, NaN, Infinity and -Infinity. So a number or a word that runs on
# into other text, as in "[0x1f]", "[nullable]" or "[2026-12-13 05:16:00]",
# does not count. The collector checks the same (looksLikeJSON and
# opensJSONValue in fi-collector/pkg/adapter/file_read_holders.go).
_JSON_VALUE_START = re.compile(
    r'[{"]|\[\s*(?:[{\["]'
    r"|(?:-?[0-9]+(?:\.[0-9]+)?(?:[eE][+-]?[0-9]+)?|true|false|null|NaN|-?Infinity)"
    r"\s*[,\]])"
)


def _looks_like_json(text):
    """Whether *text* starts as JSON text holding an object, a list or a quoted
    string does (``_JSON_VALUE_START``): text cut short, quoted, or encoded more
    than twice. A log line such as ``[INFO] ...`` does not. NUL characters and
    leading whitespace are ignored."""
    return bool(_JSON_VALUE_START.match(text.replace("\x00", "").lstrip()))


def _nested_text(text, prefix):
    """Text below an ordinary attribute key, checked as the collector checks
    it (ordinaryText in fi-collector/pkg/adapter/file_read_holders.go).

    Text that does not name the namespace is kept as sent and is not decoded.
    Text that does is read as container text is, two layers at most, as an
    object or a list, and cleaned. It is written again as JSON text when
    anything was taken out or the text repeats a key, so no earlier copy of a
    value stays, and is kept as sent otherwise; an object left with nothing
    else is dropped (None). Text that reads as neither is dropped when it looks
    like JSON and it or its key path names the containers
    (``_names_containers``), since it cannot be shown free of evidence. It is
    kept as sent otherwise: prose or code that only mentions the namespace, or
    an input cut short or written as a Python repr that has a ``files_read``
    key of its own. Text that only counts as naming the namespace because its
    escapes are too long or too deep to resolve (``_mark_unresolved``) is kept
    as sent too when it reads as neither. Container text keeps the fail-closed
    rule."""
    if not _text_names_namespace(text):
        return text, False
    decoded, repeated = _read_text_flagged(text)
    if decoded is None:
        if (
            _looks_like_json(text)
            and not _mark_unresolved(text)
            and _names_containers(f"{prefix}{text}")
        ):
            return None, True
        return text, False
    try:
        cleaned, changed = _nested_value(decoded, prefix)
        if not changed and not repeated:
            return text, False
        if isinstance(cleaned, dict) and not cleaned:
            return None, True
        return _json_text(cleaned), True
    except RecursionError:
        # Nested too deeply to walk or write: it cannot be shown free of
        # evidence.
        return None, True


def _without_file_evidence(attributes, prefix="", *, legacy_eval=False):
    """Remove reserved names at every decoded map or array depth.

    A ``fi`` or ``fi.skill`` value held as JSON text is decoded as a container
    is everywhere else; text that does not decode to an object cannot be shown
    free of evidence and is dropped. Text that repeats a key is written again
    from what it reads as, so no earlier copy of a value stays. Text under any
    other key is checked by ``_nested_text``, at any depth. The key's own
    stored name is checked in addition to its flattened path: an outer dotted
    key must not hide a reserved evidence name.

    ``legacy_eval`` leaves a top-level ``eval_attributes`` map to the caller's
    second pass; callers without one clean it here like any other value."""
    result = attributes
    for key, value in attributes.items():
        # As stored: a container key split by NUL characters is still one.
        stored_key = key.replace("\x00", "") if isinstance(key, str) else key
        path = f"{prefix}{key}".replace("\x00", "")
        holder = None
        if stored_key in CONTAINER_KEYS:
            holder = stored_key
        elif path in CONTAINER_KEYS:
            holder = path

        if holder and prefix and isinstance(value, str | list):
            # Below the top level, a container key holding text or a list is
            # kept as sent unless it names the namespace, as the collector
            # keeps it (holderText and holderValue): {"labels": {"fi": "Hei"}}.
            if not _names_namespace(value):
                continue
        if holder and isinstance(value, str):
            decoded, repeated = _read_flagged(value)
            cleaned = _without_file_evidence(decoded, f"{holder}.") if decoded else None
            if decoded is not None and cleaned is decoded and not repeated:
                # No evidence in it: the text stays as it was stored.
                continue
            if cleaned and repeated:
                if result is attributes:
                    result = attributes.copy()
                result[key] = _json_text(cleaned)
                continue
        elif holder and isinstance(value, dict):
            cleaned = _without_file_evidence(value, f"{holder}.")
            if cleaned is value:
                continue
        elif holder and isinstance(value, list):
            # A list of objects held at a container key: each object is the
            # container's value. Anything else in it cannot be shown free of
            # evidence, so the list is dropped.
            items = [
                _without_file_evidence(item, f"{holder}.")
                if isinstance(item, dict)
                else None
                for item in value
            ]
            if all(item is old for item, old in zip(items, value, strict=True)):
                continue
            cleaned = None if any(item is None for item in items) else items
        elif legacy_eval and not prefix and stored_key == "eval_attributes":
            # file_attributes_as_sent and stored_file_attributes sanitize this
            # legacy attribute map in a second pass, where its bounded values
            # are top-level values.
            continue
        elif reserved(path) or reserved(key):
            # A container name holding a scalar is not evidence and is kept;
            # container values were handled above.
            cleaned = None
        else:
            cleaned, changed = _nested_value(value, f"{path}.")
            if not changed:
                continue
        if result is attributes:
            result = attributes.copy()
        if cleaned:
            result[key] = cleaned
        else:
            del result[key]
    return result


# A stored map is walked this many levels deep, so a read stays bounded however
# deeply a value nests. A map or list below that is kept as it is when its text
# does not name the namespace, and is emptied when it does.
_MAX_WALK_DEPTH = 64

# Only the end of *outer* can join a key into the namespace: the path above was
# checked at every level, so a new match takes in the current key, and no
# reserved pattern is longer than 21 characters. The path passed down keeps its
# last 64 characters only, behind a "~" that no pattern holds (so a cut path
# never reads as starting with the namespace), and the walk stays linear in the
# size of a map however long the keys above it are.
_OUTER_KEPT = 64


def _outer_below(dotted):
    """*outer* for the values below a key whose joined path is *dotted*."""
    outer = f"{dotted}."
    if len(outer) > _OUTER_KEPT:
        outer = "~" + outer[-_OUTER_KEPT:]
    return outer


def _without_nested_file_evidence_list(values, depth=0, outer=""):
    """Clean the maps, lists and text inside an ordinary list read from storage.

    Items keep their places: a map that loses every key stays as ``{}``, and
    text that cannot be shown free of evidence stays as ``""``. *outer* is the
    dotted path of the ordinary keys above the list (see
    ``_without_nested_file_evidence``)."""
    if depth > _MAX_WALK_DEPTH:
        return _unread(values, [])
    result = values
    for index, value in enumerate(values):
        if isinstance(value, dict):
            cleaned = _without_nested_file_evidence(value, depth=depth + 1, outer=outer)
        elif isinstance(value, list):
            cleaned = _without_nested_file_evidence_list(value, depth + 1, outer)
        elif isinstance(value, str):
            cleaned = _without_nested_file_evidence_text(value, depth + 1, outer)
        else:
            continue
        if cleaned is value:
            continue
        if result is values:
            result = list(values)
        result[index] = cleaned
    return result


def _without_nested_file_evidence_text(text, depth=0, outer=""):
    """Ordinary text read from storage, checked as container text is.

    Text that does not name the namespace is returned as it is, and is never
    decoded. Text that does is decoded as container text is, at most twice.
    When it reads as a map or a list, what it reads as is walked, and the text
    is written again from what the walk leaves. It stays as stored when the
    walk took nothing out and the text repeats no key. Text that names the
    namespace and looks like JSON (``_looks_like_json``) but does not read as a
    map or a list cannot be shown free of evidence, so it
    comes back as ``""``: a map drops its key, as it drops container text that
    does not decode, and a list keeps the item's place. Other text, such as
    prose or code that mentions the name, is served as stored."""
    if not _text_names_namespace(text):
        return text
    decoded, repeated = _decoded_flagged(text)
    if isinstance(decoded, dict):
        cleaned = _without_nested_file_evidence(decoded, depth=depth, outer=outer)
    elif isinstance(decoded, list):
        cleaned = _without_nested_file_evidence_list(decoded, depth, outer)
    elif _looks_like_json(text):
        return ""
    else:
        return text
    if cleaned is decoded and not repeated:
        return text
    return _json_text(cleaned)


def _without_nested_file_evidence(attributes, prefix="", keep=(), depth=0, outer=""):
    """Remove evidence keys at any depth of a map read from storage.

    The ingestion sanitizer above only understands the shapes it receives at
    the write boundary. Stored rows can hold evidence below another key, so a
    read also walks ordinary maps and list items. A key is evidence when its
    expanded path is reserved (``files_read`` below the ``fi`` containers) or
    when its own name is, as stored: ``fi.skill.files_read.path`` nested below
    ``fi.skill`` names the namespace whatever path it flattens to. A key
    named ``fi`` or ``fi.skill`` at any depth is read as a container is at the
    top, JSON text included, except that below the top level such a key
    holding text or a list without the namespace mark is kept as sent. An
    ordinary map or list is walked on its own
    (with no prefix), so a key in another namespace keeps its value, and it
    stays, as ``{}`` when evidence was all it held. Ordinary text that names
    the namespace is read as container text is, and stays text. Keys in
    *keep* are left for the caller at this level.

    *outer* is the dotted path of the ordinary keys above this map, cut to its
    end (``_outer_below``). It only decides whether a key is reserved:
    ``{"x.fi.skill": {"files_read": ...}}`` names the namespace once its keys
    are joined, though neither key does on its own. It never makes an ordinary
    map a container."""
    if depth > _MAX_WALK_DEPTH:
        return _unread(attributes, {})
    below = depth + 1
    result = attributes
    for key, value in attributes.items():
        if key in keep:
            continue
        # As stored: COPY drops NUL characters from jsonb keys.
        name = key.replace("\x00", "") if isinstance(key, str) else key
        path = f"{prefix}{key}".replace("\x00", "")
        dotted = f"{outer}{name}"
        if reserved(key) or reserved(path) or (outer and reserved(dotted)):
            cleaned = None
        elif path in CONTAINER_KEYS or name in CONTAINER_KEYS:
            if depth and isinstance(value, str | list) and not _names_namespace(value):
                # Below the top level, kept as sent unless it names the
                # namespace, as the write path and the collector keep it:
                # {"labels": {"fi": "Hei"}}.
                continue
            container = f"{path if path in CONTAINER_KEYS else name}."
            if isinstance(value, str):
                decoded, repeated = _read_flagged(value)
                cleaned = (
                    _without_nested_file_evidence(decoded, container, depth=below)
                    if decoded
                    else None
                )
                if decoded is not None and cleaned is decoded and not repeated:
                    continue
                if cleaned and repeated:
                    if result is attributes:
                        result = attributes.copy()
                    result[key] = _json_text(cleaned)
                    continue
            elif isinstance(value, dict):
                cleaned = _without_nested_file_evidence(value, container, depth=below)
                if cleaned is value:
                    continue
            elif isinstance(value, list):
                # As at the top: each object in the list is the container's
                # value; any other item cannot be shown free of evidence.
                items = [
                    _without_nested_file_evidence(item, container, depth=below)
                    if isinstance(item, dict)
                    else None
                    for item in value
                ]
                if all(item is old for item, old in zip(items, value, strict=True)):
                    continue
                cleaned = None if any(item is None for item in items) else items
            else:
                continue
        elif isinstance(value, dict | list):
            # An ordinary map or list: walked on its own, and kept.
            inner = _outer_below(dotted)
            cleaned = (
                _without_nested_file_evidence(value, depth=below, outer=inner)
                if isinstance(value, dict)
                else _without_nested_file_evidence_list(value, below, inner)
            )
            if cleaned is not value:
                if result is attributes:
                    result = attributes.copy()
                result[key] = cleaned
            continue
        elif isinstance(value, str):
            # Ordinary text: checked as container text is, and kept as text.
            cleaned = _without_nested_file_evidence_text(
                value, below, _outer_below(dotted)
            )
            if cleaned is value:
                continue
        else:
            continue
        if result is attributes:
            result = attributes.copy()
        if cleaned:
            result[key] = cleaned
        else:
            del result[key]
    return result


def _sanitize_read_file_attributes(attributes):
    """Clean a stored attribute map while retaining valid top-level counters.

    A top-level ``eval_attributes`` is left to ``stored_file_attributes``,
    which cleans it as an attribute map of its own, its counters kept."""
    result = _without_nested_file_evidence(attributes, keep=("eval_attributes",))
    if result is attributes:
        return attributes
    ordinals = attributes.get(ORDINAL_KEY)
    if valid_ordinals(ordinals):
        result[ORDINAL_KEY] = list(ordinals)
    for key in (UNMANAGED_COUNT_KEY, DROPPED_COUNT_KEY):
        value = attributes.get(key)
        if type(value) is int and 0 <= value <= MAX_COUNT:
            result[key] = value
    return result


def stored_attribute_value(value, *, key=None):
    """A decoded stored map or list without evidence at any depth, or *value*
    itself when it holds none. Text is checked as ordinary text in a map is:
    as it is unless it names the namespace. Any other value is returned as it
    is.

    Given *key*, *value* is checked as the value of that key in a stored map
    is (``nonspan_attributes`` on ``{key: value}``): one level down, with the
    key joined above it, so ``{"files_read": ...}`` held under ``x.fi.skill``
    names the namespace. *key* is one that value reads accept, so it is never
    reserved nor a container itself (``reserved_value_key``)."""
    if key is None:
        depth, outer = 0, ""
    else:
        # As stored: COPY drops NUL characters from jsonb keys.
        depth, outer = 1, _outer_below(key.replace("\x00", ""))
    if isinstance(value, dict):
        return _without_nested_file_evidence(value, depth=depth, outer=outer)
    if isinstance(value, list):
        return _without_nested_file_evidence_list(value, depth, outer)
    if isinstance(value, str):
        return _without_nested_file_evidence_text(value, depth, outer)
    return value


def sanitize_skill_files_read(attributes: dict[str, Any]) -> dict[str, Any]:
    """Drop unknown keys and malformed values without retaining any emitter text."""

    result: dict[str, Any] = _without_file_evidence(attributes, legacy_eval=True)
    if result is attributes:
        return attributes
    ordinals = attributes.get(ORDINAL_KEY)
    if valid_ordinals(ordinals):
        result[ORDINAL_KEY] = list(ordinals)
    for key in (UNMANAGED_COUNT_KEY, DROPPED_COUNT_KEY):
        value = attributes.get(key)
        if type(value) is int and 0 <= value <= MAX_COUNT:
            result[key] = value
    return result


def _json_value(value, default):
    if isinstance(value, str):
        try:
            return json.loads(value)
        except ValueError:
            return default
    return value


def _loads_flagged(text):
    """*text* parsed as JSON, and whether any object in it repeats a key.
    Parsing keeps the last value of a repeated key, so the text can hold values
    the parsed object does not."""
    repeated = False

    def to_dict(pairs):
        nonlocal repeated
        result = dict(pairs)
        if len(result) != len(pairs):
            repeated = True
        return result

    return json.loads(text, object_pairs_hook=to_dict), repeated


def _decoded_flagged(value):
    """*value* with JSON text decoded, and decoded once more when it held
    quoted JSON text, and whether the text it read repeats a key. A value that
    is not text is returned as it is, and so is text still left after the
    second decoding. None when the text is empty or is not JSON."""
    repeated = False
    for _ in range(2):
        if not isinstance(value, str):
            break
        text = value.strip()
        if not text:
            return None, repeated
        try:
            value, again = _loads_flagged(text)
        except (ValueError, RecursionError):
            return None, repeated
        repeated = repeated or again
    return value, repeated


def _read_flagged(value):
    """``_read_object``, and whether the text it read repeats a key."""
    value, repeated = _decoded_flagged(value)
    return (value if isinstance(value, dict) else None), repeated


def _read_text_flagged(text):
    """*text* read as ``_read_flagged`` reads container text, two layers of
    JSON at most, but as an object or a list, and whether the text it read
    repeats a key. None when it reads as neither."""
    value, repeated = _decoded_flagged(text)
    return (value if isinstance(value, dict | list) else None), repeated


def _read_object(value):
    """``value`` as a dict, read as the call-link resolver reads a container: a
    dict as it is, JSON text decoded, and decoded once more when it held quoted
    JSON text (a ``String`` column read through ``toJSONString``). None when it
    does not read as one."""
    return _read_flagged(value)[0]


def _json_object(value):
    """``_read_object``, or ``{}`` for a value that does not read as a dict."""
    value = _read_object(value)
    return {} if value is None else value


def nonspan_attributes(value):
    return _without_nested_file_evidence(_json_object(value))


def stored_events(value):
    events = _json_value(value, [])
    if not isinstance(events, list):
        return []
    return [_stored_event(event) for event in events]


def _stored_event(event):
    """*event* with its attributes cleaned as ``nonspan_attributes`` cleans
    them, and its other keys as any stored map is: an evidence key nested at
    any depth of an event is taken out as it is from the attributes."""
    if not isinstance(event, dict):
        return stored_attribute_value(event)
    cleaned = _without_nested_file_evidence(event, keep=("attributes",))
    if "attributes" not in event:
        return cleaned
    return {**cleaned, "attributes": nonspan_attributes(event["attributes"])}


def stored_file_attributes(value, *, ch_numbers=False):
    """Check historical JSON (including text JSON) at each copy/read boundary.

    Every level is decoded as the call-link resolver decodes a container, so a
    call link held as quoted JSON text stays a link after the file evidence is
    taken out."""
    value = _json_object(value)
    if ch_numbers:
        # Numeric maps in ClickHouse represent even integer counts as Float64.
        for key in (UNMANAGED_COUNT_KEY, DROPPED_COUNT_KEY):
            count = value.get(key)
            if type(count) is float and count.is_integer() and 0 <= count <= MAX_COUNT:
                value = {**value, key: int(count)}
    result = _sanitize_read_file_attributes(value)
    if "eval_attributes" in result:
        result = {
            **result,
            "eval_attributes": stored_file_attributes(result["eval_attributes"]),
        }
    return result


# The checks below take file evidence out of a value as the ones above do, but
# return the value itself when it holds none, and keep text as text when it
# does, so a later step reads the value in the form it was sent. Text that
# repeats a key is written again from what it reads as, so no earlier copy of
# a value stays. A value that does not read as its container is kept as sent
# unless it names the namespace, with JSON escapes resolved; then it is stored
# empty, as the checks above read it.

# The dotted and the expanded form of a file-read key both hold this.
_NAMESPACE_MARK = "files_read"
# One JSON string escape: ``\uXXXX``, or a backslash before any one character.
# A left-to-right pass resolves one layer of encoding, so an escaped backslash
# leaves the next layer's escape whole.
_JSON_ESCAPE = re.compile(r"\\(?:u([0-9a-fA-F]{4})|(.))", re.DOTALL)
_MAX_UNESCAPES = 16
# Text with escapes is resolved only up to this length, so the check stays
# bounded; longer text counts as naming the namespace.
_MAX_ESCAPED_LENGTH = 1 << 20


def _unescape(match):
    code, char = match.groups()
    return char if code is None else chr(int(code, 16))


def _find_mark(text):
    """Whether *text* holds the mark, as written or with its JSON escapes
    resolved one layer per pass, at every encoding depth: True when it is
    found, False when it is not, and None when the text has escapes that are
    too long to resolve or still holds escapes after many passes. An escaped
    character other than ``\\uXXXX`` reads as itself, which can only find the
    mark more often. NUL characters, written or escaped, are removed at every
    depth: COPY drops them from jsonb keys."""
    text = text.replace("\x00", "")
    if _NAMESPACE_MARK in text:
        return True
    if "\\" not in text:
        return False
    if len(text) > _MAX_ESCAPED_LENGTH:
        return None
    for _ in range(_MAX_UNESCAPES):
        resolved = _JSON_ESCAPE.sub(_unescape, text).replace("\x00", "")
        if _NAMESPACE_MARK in resolved:
            return True
        if "\\" not in resolved or resolved == text:
            return False
        text = resolved
    return None


def _text_names_namespace(text):
    """Whether *text* holds the mark (``_find_mark``). Text with escapes that
    is too long to resolve, or that still holds escapes after many passes,
    counts as one that does."""
    return _find_mark(text) is not False


def _mark_unresolved(text):
    """Whether *text* counts as naming the namespace (``_text_names_namespace``)
    only because its escapes could not be resolved: the mark was not found as
    written nor at any depth that was resolved."""
    return _find_mark(text) is None


# The two container segments of a key path into the namespace, each standing on
# its own: not part of a longer word, and possibly right after an escaped line
# break or tab.
_FI_SEGMENT = re.compile(r"(?:^|[^A-Za-z0-9_]|\\[nrt])fi(?:\Z|[^A-Za-z0-9_])")
_SKILL_SEGMENT = re.compile(r"(?:^|[^A-Za-z0-9_]|\\[nrt])skill(?:\Z|[^A-Za-z0-9_])")


def _names_containers(text):
    """Whether *text*, given with the key path that leads to it, can place
    ``files_read`` under the containers, as the collector checks it
    (namesContainers): it holds ``fi.skill``, or ``fi`` and later ``skill``, as
    written or with its JSON escapes resolved one layer per pass. ``files_read``
    under any other key is the sender's own. Text whose escapes are too long or
    too deep to resolve counts as naming them."""
    text = text.replace("\x00", "")
    for _ in range(_MAX_UNESCAPES + 1):
        if "fi.skill" in text:
            return True
        found = _FI_SEGMENT.search(text)
        if found and _SKILL_SEGMENT.search(text[found.end() :]):
            return True
        if "\\" not in text:
            return False
        if len(text) > _MAX_ESCAPED_LENGTH:
            return True
        resolved = _JSON_ESCAPE.sub(_unescape, text).replace("\x00", "")
        if resolved == text:
            return False
        text = resolved
    return True


def _names_namespace(value):
    """Whether *value*, as text or written as JSON text, holds the namespace's
    last key segment. A value that cannot be written as JSON counts as one
    that does."""
    if not isinstance(value, str):
        try:
            value = json.dumps(value, default=str)
        except (TypeError, ValueError, RecursionError):
            return True
    return _text_names_namespace(value)


def _unread(value, empty):
    """*value*, which does not read as its container, as sent, or *empty* when
    it names the namespace."""
    return empty if _names_namespace(value) else value


def _read_list(value):
    """*value* as a list, with JSON text decoded once as ``stored_events``
    reads it, and whether the text repeats a key. None when it does not read
    as a list."""
    repeated = False
    if isinstance(value, str):
        try:
            value, repeated = _loads_flagged(value)
        except (ValueError, RecursionError):
            return None, False
    return (value if isinstance(value, list) else None), repeated


def _json_text(value):
    """*value* as JSON text with non-ASCII characters kept as they are, or
    escaped when one cannot be encoded as UTF-8 (a lone surrogate)."""
    text = json.dumps(value, ensure_ascii=False)
    try:
        text.encode("utf-8")
    except UnicodeEncodeError:
        return json.dumps(value)
    return text


def _as_sent(cleaned, sent):
    return _json_text(cleaned) if isinstance(sent, str) else cleaned


def _checked(value, read, cleaned, repeated):
    """*value* itself when its check took nothing out of *read*, the value it
    reads as, and its text repeats no key. Text that repeats a key is written
    again from *cleaned* even then: an earlier copy can hold what its reading
    does not show."""
    if cleaned is read and not repeated:
        return value
    return _as_sent(cleaned, value)


def nonspan_attributes_as_sent(value):
    """``nonspan_attributes``, or *value* itself when it holds no file evidence."""
    attributes, repeated = _read_flagged(value)
    if attributes is None:
        return _unread(value, {})
    cleaned = _without_file_evidence(attributes)
    return _checked(value, attributes, cleaned, repeated)


def events_as_sent(value):
    """``stored_events``, or *value* itself when no event holds file evidence.
    An event left with none keeps its attributes as sent."""
    events, repeated = _read_list(value)
    if events is None:
        return _unread(value, [])
    cleaned = events
    for i, event in enumerate(events):
        if not isinstance(event, dict) or "attributes" not in event:
            continue
        attributes = nonspan_attributes_as_sent(event["attributes"])
        if attributes is not event["attributes"]:
            if cleaned is events:
                cleaned = list(events)
            cleaned[i] = {**event, "attributes": attributes}
    return _checked(value, events, cleaned, repeated)


def file_attributes_as_sent(value):
    """``stored_file_attributes``, or *value* itself when it holds no file
    evidence. A nested ``eval_attributes`` is checked the same way."""
    attributes, repeated = _read_flagged(value)
    if attributes is None:
        return _unread(value, {})
    cleaned = sanitize_skill_files_read(attributes)
    if "eval_attributes" in cleaned:
        legacy = file_attributes_as_sent(cleaned["eval_attributes"])
        if legacy is not cleaned["eval_attributes"]:
            cleaned = {**cleaned, "eval_attributes": legacy}
    return _checked(value, attributes, cleaned, repeated)
