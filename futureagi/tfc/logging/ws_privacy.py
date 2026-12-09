"""Keep the path of a WebSocket target in exported logs, never its query.

A record is checked when it is created and again by every configured handler.
The attributes ``extra`` adds are checked when a logger dispatches the record,
before any filter or handler receives it. So a handler that a server installs
for itself receives a checked record. Each check replaces the record's message,
arguments, fields and added attributes with a detached snapshot:

- dict, list and tuple are copied, within ceilings the whole record shares.
  Past a ceiling the copy keeps what fits, plus a count of the entries it left
  out or a fixed marker;
- str and bytes are copied with the query of each WebSocket target replaced.
  Bytes are scanned as Latin-1, which maps every byte to one character;
- int, float, bool and None are kept;
- every other value is rendered to text once, when the record is checked, and
  each formatter renders that filtered text later.

An exception is rendered when the record is checked, and its filtered text is
the record's exc_text, which formatters print. Once a logger has dispatched the
record, its exc_info is a detached copy that renders that same text, or None.

A target starts with a ws:// or wss:// scheme or a /ws/ path segment, written
plainly or percent-encoded, and runs to the next ASCII whitespace character.
Its query starts at "?" or at an encoded "?".
"""

import functools
import json
import logging
import operator
import re
import traceback
from collections.abc import Callable, Mapping
from copy import copy
from enum import Enum
from itertools import islice
from threading import Lock
from types import TracebackType
from typing import Any

_FILTERED = "[Filtered]"
_CYCLE = "[Cycle]"
_DEEP = "[Too deep]"
_UNRENDERABLE = "[Unrenderable]"
_MORE_ITEMS = "[more items]"

# Ceilings for one record's snapshot. A list of 3,000 ids or a tree ten levels
# deep fits well inside them.
_MAX_ITEMS = 20_000  # container entries across the whole record
_MAX_DEPTH = 32  # containers nested inside one argument or field
_MAX_JSON = 65_536  # characters of serialized JSON decoded to project its fields

# Each marker character and the query delimiter may be percent-encoded, once or
# repeatedly ("%3F", "%253F"), in either letter case.
_ENCODED = r"%(?:25)*"
_SLASH = r"(?:/|" + _ENCODED + r"2f)"
_COLON = r"(?::|" + _ENCODED + r"3a)"
_W = r"(?:w|" + _ENCODED + r"[57]7)"
_S = r"(?:s|" + _ENCODED + r"[57]3)"
_SCHEME = _W + _S + _S + r"?" + _COLON + _SLASH + _SLASH
_PATH_SEGMENT = _SLASH + _W + _S + _SLASH
# ASCII whitespace ends a wire URI. Every other character belongs to it, quotes,
# punctuation, fragments, percent escapes and non-ASCII text or bytes included,
# so each target is consumed whole, query and all.
_WS_TARGET = re.compile(
    r"(?:" + _SCHEME + r"|" + _PATH_SEGMENT + r")\S*", re.I | re.ASCII
)
_QUERY = re.compile(r"\?|" + _ENCODED + r"3f", re.I)
# A serialized ASGI scope names its query string as a key or an attribute.
_SCOPE_QUERY = re.compile(r"query_string['\"]?\s*[:=]")
# Text that follows an already projected query inside a repr or a JSON record.
_CLOSING = "'\"`,:;)]}>"
# A printf-style directive, read as the % operator reads it.
_DIRECTIVE = re.compile(
    r"%(?:%|(?P<key>\([^)]*\))?(?P<flags>[#0\- +]*)(?P<width>\*|\d+)?"
    r"(?:\.(?P<precision>\*|\d+))?[hlL]?(?P<kind>[diouxXeEfFgGcrsa]))"
)
# Directives that read a number. An argument of another type is converted when
# the record is checked, as the % operator converts it.
_NUMBER_KINDS: dict[str, Callable[[Any], object]] = {
    **dict.fromkeys("diu", int),
    **dict.fromkeys("oxXc", operator.index),
    **dict.fromkeys("eEfFgG", float),
}
# Formatter metadata, and an exc_info that a later processor renders.
_PASSED_FIELDS = frozenset({"_record", "_from_structlog", "exc_info"})
# Attributes every record has, and those a formatter sets. Any other attribute
# was added by ``extra`` or by another record factory.
_BLANK_RECORD = logging.LogRecord("", logging.INFO, "", 0, "", (), None)
_RECORD_FIELDS = frozenset(vars(_BLANK_RECORD)) | {"message", "asctime"}
# Types a snapshot copies by value; it renders any other value as text.
_BY_VALUE = (str, bytes, int, float, dict, list, tuple)
_INSTALL_LOCK = Lock()
# Marks the Logger.handle wrapper, so it is installed once.
_INSTALLED = "_websocket_redaction"


class _Rendered(str):
    """Text an object rendered when its record was checked.

    repr() returns the text itself, so a container with it inside shows the
    object's own representation as it was at check time.
    """

    __slots__ = ()

    def __repr__(self) -> str:
        return str.__str__(self)


class _Omitted(str):
    """Names the entries a snapshot left out; ``count`` says how many.

    A later check of the snapshot keeps the marker and its count, so checking a
    record again returns the same snapshot.
    """

    count = 0


def _omitted(text: str, count: int) -> _Omitted:
    marker = _Omitted(text)
    marker.count = count
    return marker


class _ExcInfo(tuple[type[BaseException], BaseException, TracebackType | None]):
    """An exc_info whose exception is a detached copy this module made."""

    __slots__ = ()


# Values a snapshot copies by type, without rendering them.
_COPIED_TYPES = frozenset(
    {str, bytes, int, float, bool, type(None), dict, list, tuple, _Rendered, _Omitted}
)


def sanitize_websocket_text(text: str) -> str:
    """Return ``text`` with the query of every WebSocket target replaced."""
    if (
        "query_string" in text
        and _SCOPE_QUERY.search(text)
        and "websocket" in text.lower()
    ):
        return _FILTERED  # A serialized ASGI scope, not a standalone URL.
    if "?" not in text and "%" not in text:
        return text
    return _WS_TARGET.sub(_project_target, text)


def _project_target(match: re.Match[str]) -> str:
    target = match[0]
    delimiter = _QUERY.search(target)
    if delimiter is None:
        return target
    query = target[delimiter.end() :]
    if query.startswith(_FILTERED) and not query[len(_FILTERED) :].strip(_CLOSING):
        # An earlier check projected it. The quotes and brackets after it
        # belong to the text around the target.
        return target
    return target[: delimiter.end()] + _FILTERED


def _project_template_target(match: re.Match[str]) -> str:
    """Project a target in a format string and consume its query's arguments.

    Each argument keeps its position, so directives after the target receive
    theirs, and the query's own arguments render as empty text.
    """
    target = match[0]
    delimiter = _QUERY.search(target)
    if delimiter is None:
        return target
    consumers = []
    for directive in _DIRECTIVE.finditer(target, delimiter.end()):
        if directive["kind"] is None:
            continue  # A literal percent sign.
        if directive["key"] is not None:
            consumers.append("%" + directive["key"] + ".0s")
        else:
            stars = (directive["width"], directive["precision"]).count("*")
            consumers.append("%.0s" * (1 + stars))
    return target[: delimiter.end()] + _FILTERED + "".join(consumers)


def _project_template(template: str) -> str:
    if "?" not in template and "%" not in template:
        return template
    return _WS_TARGET.sub(_project_template_target, template)


def _directive_kinds(template: str) -> tuple[list[str], dict[str, str]]:
    """The conversion the % operator applies to each argument, in order."""
    positional: list[str] = []
    named: dict[str, str] = {}
    for directive in _DIRECTIVE.finditer(template):
        kind = directive["kind"]
        if kind is None:
            continue  # A literal percent sign.
        key = directive["key"]
        if key is not None:
            named.setdefault(key[1:-1], kind)
            continue
        stars = (directive["width"], directive["precision"]).count("*")
        positional.extend(["i"] * stars)
        positional.append(kind)
    return positional, named


def _has_padding(template: str) -> bool:
    """Whether a directive can put whitespace around an argument's text."""
    return any(
        directive["width"] or " " in (directive["flags"] or "")
        for directive in _DIRECTIVE.finditer(template)
    )


def _render(value: object, convert: Callable[[object], str]) -> str:
    """Render ``value`` once; a rendering that raises gives a fixed marker."""
    try:
        text = convert(value)
    except Exception:  # noqa: BLE001 - an object's own rendering may raise anything
        return _UNRENDERABLE
    return str.__str__(text)


def _project_bytes(data: bytes) -> bytes:
    # Latin-1 maps each byte to one character and back, so the scan sees every
    # byte and the bytes outside each query come back unchanged.
    text = data.decode("latin-1")
    clean = sanitize_websocket_text(text)
    return data if clean == text else clean.encode("latin-1")


def _project_json(text: str) -> str | None:
    """Project the decoded fields of serialized JSON and serialize them again."""
    try:
        decoded = json.loads(text)
    except (RecursionError, ValueError):
        return None
    projected = _Snapshot().value(decoded, 0)
    return text if projected == decoded else json.dumps(projected)


class _Snapshot:
    """A detached, filtered copy of one record's data, within shared ceilings."""

    def __init__(self) -> None:
        self.items = _MAX_ITEMS
        self.active: set[int] = set()

    def text(self, value: str) -> str:
        clean = sanitize_websocket_text(value)
        if clean == value:
            return value
        if value.startswith("{") and len(value) <= _MAX_JSON:
            # A worker can render JSON before stdlib logging receives it. Its
            # decoded fields are projected, so escapes and delimiters keep
            # their meaning and the record stays parseable.
            projected = _project_json(value)
            if projected is not None:
                return projected
        return clean

    def value(self, item: object, depth: int) -> object:
        """Copy a value inside a container; a leaf renders as repr() does."""
        if type(item) is str:
            return self.text(item)
        if item is None or type(item) in (bool, int, float, _Omitted):
            return item
        if type(item) is bytes:
            return _project_bytes(item)
        if type(item) is _Rendered:
            clean = self.text(item)
            return item if clean == item else _Rendered(clean)
        if isinstance(item, (dict, list, tuple)):
            return self.container(item, depth)
        # A subclass of a plain type keeps its plain value, as a JSON renderer
        # writes it. Every other value renders as repr() does, once.
        if isinstance(item, str):
            return self.text(str.__str__(item))
        if isinstance(item, int):
            return int.__int__(item)
        if isinstance(item, float):
            return float.__float__(item)
        return _Rendered(self.text(_render(item, repr)))

    def container(self, item: dict | list | tuple, depth: int) -> object:
        key = id(item)
        if key in self.active:
            return _CYCLE  # A reference back to a container being copied.
        if depth >= _MAX_DEPTH:
            return _DEEP
        self.active.add(key)
        try:
            if isinstance(item, dict):
                return self.mapping(item, depth)
            return self.sequence(item, depth)
        finally:
            self.active.discard(key)

    def mapping(self, item: dict, depth: int) -> dict:
        kind = item.get("type")
        if type(kind) is str and kind == "websocket":
            return self.scope(item)
        last = next(reversed(item), None)
        earlier = last.count if isinstance(last, _Omitted) else 0
        size = len(item) - (1 if isinstance(last, _Omitted) else 0)
        kept = min(size, self.items)
        self.items -= kept
        result: dict[Any, Any] = {}
        for name, child in islice(item.items(), kept):
            result[self.value(name, depth + 1)] = self.value(child, depth + 1)
        if omitted := size - kept + earlier:
            result[_omitted(_MORE_ITEMS, omitted)] = omitted
        return result

    def sequence(self, item: list | tuple, depth: int) -> list | tuple:
        last = item[-1] if item else None
        earlier = last.count if isinstance(last, _Omitted) else 0
        size = len(item) - (1 if isinstance(last, _Omitted) else 0)
        kept = min(size, self.items)
        self.items -= kept
        result = [self.value(child, depth + 1) for child in islice(item, kept)]
        if omitted := size - kept + earlier:
            result.append(_omitted(f"[{omitted} more items]", omitted))
        return tuple(result) if isinstance(item, tuple) else result

    def scope(self, item: dict) -> dict:
        """Keep an ASGI WebSocket scope's type, path and scheme only."""
        result = {"type": "websocket"}
        path = item.get("path")
        if type(path) is str:
            result["path"] = self.text(_QUERY.split(path, maxsplit=1)[0])
        scheme = item.get("scheme")
        if type(scheme) is str and scheme in ("ws", "wss"):
            result["scheme"] = scheme
        return result

    def fields(self, event: dict) -> dict:
        """Copy a structlog event dict; its "event" renders as str() does."""
        result: dict[Any, Any] = {}
        for name, value in event.items():
            if name in _PASSED_FIELDS:
                result[name] = value
            elif name == "event":
                result[name] = self.argument(value, "s")
            else:
                result[self.value(name, 0)] = self.value(value, 0)
        return result

    def argument(self, value: object, kind: str) -> object:
        """Copy one formatting argument as the directive ``kind`` renders it."""
        if type(value) in _COPIED_TYPES:
            return self.value(value, 0)
        convert = _NUMBER_KINDS.get(kind)
        if convert is not None:
            try:
                number = convert(value)
            except Exception:  # noqa: BLE001 - the value renders as text instead
                number = None
            if type(number) in (int, float):
                return number
        render: Callable[[object], str] = str if kind == "s" else repr
        return _Rendered(self.text(_render(value, render)))

    def arguments(self, template: str, args: object) -> object:
        """Copy a record's arguments the way ``template`` formats them."""
        positional, named = _directive_kinds(template)
        if isinstance(args, Mapping) and named:
            kept = min(len(args), self.items)
            self.items -= kept
            result: dict[Any, Any] = {}
            for name, value in islice(args.items(), kept):
                kind = named.get(name, "r")
                result[self.value(name, 1)] = self.argument(value, kind)
            if omitted := len(args) - kept:
                result[_omitted(_MORE_ITEMS, omitted)] = omitted
            return result
        if not isinstance(args, tuple):
            # A mapping without named directives is a single argument too.
            return self.argument(args, positional[0] if positional else "s")
        kept = min(len(args), self.items)
        self.items -= kept
        kinds = positional + ["r"] * (len(args) - len(positional))
        values = [
            self.argument(value, kind)
            for value, kind in zip(islice(args, kept), kinds, strict=False)
        ]
        if omitted := len(args) - kept:
            values.append(_omitted(f"[{omitted} more items]", omitted))
        return tuple(values)


class _ExceptionCopy:
    """Detached copies of an exception and of the exceptions chained to it.

    Each copy keeps its class and traceback, and its arguments are snapshotted.
    Of its other attributes, enum members and the values a snapshot copies by
    value are kept, and the rest are left out.
    """

    def __init__(self, snapshot: _Snapshot) -> None:
        self.snapshot = snapshot
        self.copies: dict[int, BaseException] = {}

    def detach(self, original: BaseException, depth: int) -> BaseException:
        """Copy ``original``; an exception it cannot copy raises TypeError."""
        known = self.copies.get(id(original))
        if known is not None:
            return known
        if depth >= _MAX_DEPTH or isinstance(original, BaseExceptionGroup):
            # A group renders the exceptions inside it, which a copy shares.
            raise TypeError(type(original).__name__)
        copied = copy(original)
        if copied is original or type(copied) is not type(original):
            raise TypeError(type(original).__name__)
        self.copies[id(original)] = copied
        args = original.args
        if len(args) == 1:
            # BaseException renders a single argument as str() does.
            copied.args = (self.snapshot.argument(args[0], "s"),)
        else:
            copied.args = tuple(self.snapshot.value(arg, 0) for arg in args)
        state = vars(copied)
        for name, value in list(state.items()):
            if isinstance(value, Enum):
                continue
            if value is None or isinstance(value, _BY_VALUE):
                state[name] = self.snapshot.value(value, 0)
            else:
                del state[name]
        copied.__traceback__ = original.__traceback__
        copied.__cause__ = self.linked(original.__cause__, depth)
        copied.__context__ = self.linked(original.__context__, depth)
        # Assigning __cause__ sets this flag, so it is restored last.
        copied.__suppress_context__ = original.__suppress_context__
        return copied

    def linked(
        self,
        original: BaseException | None,
        depth: int,
    ) -> BaseException | None:
        return None if original is None else self.detach(original, depth + 1)


def _project_message(
    msg: object,
    args: object,
    snapshot: _Snapshot,
) -> tuple[Any, Any]:
    """Return a record's message and arguments as a detached, filtered pair."""
    if not args:
        empty = None if args is None else ()
        if isinstance(msg, dict):
            return snapshot.fields(msg), empty
        if type(msg) is str:
            return snapshot.text(msg), empty
        return _Rendered(snapshot.text(_render(msg, str))), empty
    text = msg if type(msg) is str else _render(msg, str)
    template = _project_template(text)
    safe_args = snapshot.arguments(template, args)
    try:
        formatted = template % safe_args
    except Exception:  # noqa: BLE001 - a template that cannot format renders bare
        return sanitize_websocket_text(template), ()
    clean = sanitize_websocket_text(formatted)
    if clean != formatted and _has_padding(template):
        # The query was assembled from the template and its arguments, and
        # padding can put whitespace inside it.
        return _FILTERED, ()
    if template == text and clean == formatted:
        return (msg if type(msg) is str else _Rendered(text)), safe_args
    return clean, ()


def scrub_ws_arguments(logger: object, method_name: str, event_dict: dict) -> dict:
    """Keep a template and its arguments paired before they are formatted."""
    args = event_dict.get("positional_args")
    if args and "event" in event_dict:
        # structlog formats a single non-empty dict as the mapping itself.
        single = (
            type(args) is tuple
            and len(args) == 1
            and isinstance(args[0], dict)
            and bool(args[0])
        )
        values = args[0] if single else args
        message, safe = _project_message(event_dict["event"], values, _Snapshot())
        event_dict["event"] = message
        event_dict["positional_args"] = (safe,) if single and safe else safe
    return event_dict


def scrub_ws_event(logger: object, method_name: str, event_dict: dict) -> dict:
    """Snapshot every field after stack and exception rendering, before encoding."""
    return _Snapshot().fields(event_dict)


def _exception_text(
    kind: type[BaseException],
    value: BaseException,
    tb: TracebackType | None,
) -> str:
    """Render an exception as logging.Formatter.formatException does."""
    return "".join(traceback.format_exception(kind, value, tb)).removesuffix("\n")


def _detach_exception(record: logging.LogRecord, snapshot: _Snapshot) -> None:
    """Replace the record's live exception with a detached copy, or with None.

    The copy is kept only when it renders exactly as the record's exc_text, so
    every rendering of the record matches and the SDK keeps the class and stack.
    """
    exc_info = record.exc_info
    if not isinstance(exc_info, tuple) or isinstance(exc_info, _ExcInfo):
        return
    kind, value, tb = exc_info
    if kind is None or value is None:
        return
    record.exc_info = None
    try:
        copied = _ExceptionCopy(snapshot).detach(value, 0)
        if _exception_text(kind, copied, tb) == record.exc_text:
            record.exc_info = _ExcInfo((kind, copied, tb))
    except Exception:  # noqa: BLE001 - the record keeps its checked exc_text
        return


def _check_exception(record: logging.LogRecord, snapshot: _Snapshot) -> None:
    """Store the live exception's filtered text, rendered as it is now.

    An exception whose text has a socket query is replaced by a detached copy
    at once. Any other one stays while the record is dispatched, so the SDK can
    match it to a later report of the same object, and is replaced when the
    dispatch ends.
    """
    exc_info = record.exc_info
    if not isinstance(exc_info, tuple) or isinstance(exc_info, _ExcInfo):
        return
    kind, value, tb = exc_info
    if kind is None or value is None:
        return
    rendered = _exception_text(kind, value, tb)
    record.exc_text = sanitize_websocket_text(rendered)
    if record.exc_text != rendered:
        _detach_exception(record, snapshot)


def _added_attributes(record: logging.LogRecord) -> list[Any]:
    """The attributes ``extra`` or another record factory added to ``record``.

    A logger, which structlog passes as ``_logger``, and an enum member, such as
    the gRPC status the SDK reads, are left as they are: each renders text that
    its code fixes.
    """
    attributes = record.__dict__
    return [
        name
        for name in attributes.keys() - _RECORD_FIELDS
        if not isinstance(attributes[name], (logging.Logger, Enum))
    ]


def _check_attributes(record: logging.LogRecord, snapshot: _Snapshot) -> None:
    """Snapshot each added attribute as a ``%(name)s`` directive renders it."""
    attributes = record.__dict__
    for name in _added_attributes(record):
        attributes[name] = snapshot.argument(attributes[name], "s")


def _clear_attributes(record: logging.LogRecord) -> None:
    for name in _added_attributes(record):
        record.__dict__[name] = _FILTERED


def _check_record(record: logging.LogRecord) -> None:
    snapshot = _Snapshot()
    record.msg, record.args = _project_message(record.msg, record.args, snapshot)
    if isinstance(record.stack_info, str):
        record.stack_info = sanitize_websocket_text(record.stack_info)
    if isinstance(record.exc_text, str):
        record.exc_text = sanitize_websocket_text(record.exc_text)
    _check_exception(record, snapshot)
    _check_attributes(record, snapshot)


class WebSocketURLRedactFilter(logging.Filter):
    """Give the handler a detached, filtered snapshot of the record's data."""

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            _check_record(record)
        except Exception:  # noqa: BLE001 - logging never raises into its caller
            # The record keeps none of its data.
            record.msg, record.args = _FILTERED, ()
            record.exc_info = record.exc_text = record.stack_info = None
            _clear_attributes(record)
        return True


class _RecordFactory:
    """Check each record as soon as the previous factory creates it."""

    def __init__(self, previous: Callable[..., logging.LogRecord]) -> None:
        self.previous = previous
        self.check = WebSocketURLRedactFilter()

    def __call__(self, *args: Any, **kwargs: Any) -> logging.LogRecord:
        record = self.previous(*args, **kwargs)
        self.check.filter(record)
        return record


def _release_exception(record: logging.LogRecord) -> None:
    """Leave a dispatched record with a detached copy of its exception, or None."""
    try:
        snapshot = _Snapshot()
        if isinstance(record.exc_text, str):
            record.exc_text = sanitize_websocket_text(record.exc_text)
        else:
            _check_exception(record, snapshot)
        _detach_exception(record, snapshot)
    except Exception:  # noqa: BLE001 - logging never raises into its caller
        record.exc_info = None


def _checked_dispatch(
    handle: Callable[[logging.Logger, logging.LogRecord], None],
) -> Callable[[logging.Logger, logging.LogRecord], None]:
    """Wrap Logger.handle so that a dispatched record carries checked data only.

    ``extra`` sets its attributes after the record factory runs, so they are
    checked here, before any filter or handler receives the record. Handlers,
    and the SDK hook that runs after them, receive the live exception when its
    text had no socket query; once they return, the record keeps a detached
    copy of it, or None.
    """

    @functools.wraps(handle)
    def checked(logger: logging.Logger, record: logging.LogRecord) -> None:
        try:
            _check_attributes(record, _Snapshot())
        except Exception:  # noqa: BLE001 - logging never raises into its caller
            _clear_attributes(record)
        try:
            handle(logger, record)
        finally:
            _release_exception(record)

    setattr(checked, _INSTALLED, True)
    return checked


def install_websocket_redaction() -> None:
    """Check every record the process creates or a logger dispatches."""
    with _INSTALL_LOCK:
        previous = logging.getLogRecordFactory()
        if not isinstance(previous, _RecordFactory):
            logging.setLogRecordFactory(_RecordFactory(previous))
        if not getattr(logging.Logger.handle, _INSTALLED, False):
            # Set on the class, so loggers that already exist use it too.
            wrap = _checked_dispatch(logging.Logger.handle)
            logging.Logger.handle = wrap  # type: ignore[method-assign]  # class-wide
