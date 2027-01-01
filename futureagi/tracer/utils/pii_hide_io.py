"""The ``hide_io`` redaction mode on the backend's ingest paths.

A project with PII redaction on chooses between two modes. ``mask_pii`` replaces
each detected value with a token. ``hide_io`` stores none of a span's inputs,
outputs, prompts, messages, transcripts, tool payloads, status messages, event
text, metadata or request parameters: each is replaced with ``HIDDEN_IO`` first,
and what is left (names, ids, tags) is then scanned as in ``mask_pii``.

Roles, ids, model and provider names, token counts, costs, timings, scores and
statuses are kept, so lists, filters, charts and pricing keep working. The rules
for attribute names are those of the collector and of the shared trace view
(``shared_trace_projection``). Everything here is pure Python and never edits
its argument, except ``hide_io_in_span``, which replaces the span's own keys.
"""

import re
from collections.abc import Collection
from enum import Enum
from typing import Any

from tracer.utils.pii_scrubber import (
    _CONTENT_KEY_SUBSTRINGS,
    _CONTENT_KEYS_EXACT,
    _METADATA_NESTED_LINK_ID_KEYS,
    _PHONE_NUMBER_KEYS,
    _SKILL_METADATA_KEPT_KEYS,
    _STRUCTURAL_KEY_SUFFIXES,
    HIDDEN_IO,
    _decode_json_layers,
    _encode_json_layers,
    _is_column_source_key,
    _is_uuid_link_value,
    _UnscannableJsonError,
    is_metadata_link_id,
)
from tracer.utils.skill_attributes import LANGFUSE_SKILLS

# Longer text under a structural name, such as a role or an id, is content.
_MAX_STRUCTURAL_BYTES = 256
# Past this length a nested key is judged by its own name.
_MAX_PATH_CHARS = 512
# A dict or list nested deeper than this is hidden whole.
_MAX_DEPTH = 64


class _KeyClass(Enum):
    NONE = "none"  # not content; content nested in it is hidden
    KEPT = "kept"  # a column's source, or covered by another rule
    CONTENT = "content"  # hidden, except structural names and counts
    METADATA = "metadata"  # hidden, except ids and numbers
    HIDDEN = "hidden"  # hidden whatever its suffix or type


# Adapter copies of a traced entity's input and output.
_INPUT_OUTPUT_PREFIXES = (
    "traceloop.entity.input",
    "traceloop.entity.output",
    "langfuse.observation.input",
    "langfuse.observation.output",
    "langfuse.trace.input",
    "langfuse.trace.output",
)
# Span metadata and request parameters. ``user.metadata`` describes the end
# user, not the span, and is scanned instead.
_METADATA_KEYS = frozenset(
    {
        "metadata",
        "gen_ai.request.parameters",
        "llm.invocation_parameters",
        "langfuse.observation.model.parameters",
    }
)
_METADATA_PREFIXES = (
    "metadata.",
    "traceloop.association.properties",
    "langfuse.observation.metadata",
    "langfuse.trace.metadata",
)
_KEPT_PREFIXES = ("user.metadata.", "fi.attachment.")
# Endings of the names of ids, versions, timings and formats, compared with "-"
# written as "_".
_STRUCTURAL_SUFFIXES = _STRUCTURAL_KEY_SUFFIXES + (
    ".id",
    "_id",
    ".ids",
    "_ids",
    ".key",
    ".version",
    "_version",
    ".label",
    "_label",
    "_type",
    "_kind",
    "_role",
    "_name",
    "_model",
    "_status",
    "_reason",
    "_reasons",
    "_tokens",
    ".count",
    "_count",
    ".time",
    "_time",
    ".timestamp",
    "_timestamp",
    "_ms",
    ".length",
    "_length",
    ".size",
    "_size",
    ".index",
    "_index",
    ".format",
    "_format",
    "_encoding",
    "_tier",
)


def _word_set(words: str) -> frozenset[str]:
    return frozenset(words.split())


# A key is content wherever one of these words appears in it.
_CONTENT_WORDS = _word_set(
    "input inputs output outputs message messages prompt prompts completion "
    "completions content contents text body transcript transcripts transcription "
    "utterance utterances question questions answer answers argument arguments "
    "args kwargs instruction instructions document documents thought thoughts "
    "attachment attachments recording recordings"
)
# These also start structural names (gen_ai.response.model), so they count only
# as a key's last word.
_LAST_CONTENT_WORDS = _word_set(
    "query response responses result results reasoning thinking summary "
    "explanation history conversation statement tools functions"
)
_TOOL_OWNERS = _word_set("tool tools function functions")
_TOOL_CONTENT_WORDS = _word_set(
    "call calls parameters schema definition definitions description query "
    "response responses result results"
)
# Counts and charges, which conversion reads.
_METERED_WORDS = _word_set("token tokens usage cost costs count price")
# Content keys whose numbers and booleans are content too. Numbers under other
# content keys are counts, positions or timings.
_NUMBER_CONTENT_WORDS = _word_set(
    "value content text body input output result response arguments answer "
    "prompt completion query"
)
# A provider's raw call payload is hidden by default. Text is kept only under a
# name that ends in one of these, and nothing under the free-form ones.
_CALL_LABEL_WORDS = _word_set(
    "id sid type status reason direction version model provider at time "
    "timestamp created updated duration currency unit"
)
_CALL_FREE_FORM_WORDS = _word_set(
    "analysis variable variables metadata data custom dynamic collected values "
    "customer contact caller evaluation headers"
)
_CALL_URL_WORDS = _word_set("recording recordings url uri")
_CALL_LOG_FIELDS = ("id", "logged_at", "level", "severity_text", "category")
_CALL_LOG_PAYLOAD_FIELDS = ("level", "severityText", "timestamp", "time")

_CASE_CHANGE = re.compile(r"([a-z])([A-Z])")
_WORD = re.compile(r"[^\W_]+")
# The names of objects in text that is not valid JSON, such as a cut document.
_QUOTED_NAME = re.compile(r"""["']([^"'\\]{1,128})\\*["']\s*:""")


def _words(key: str) -> list[str]:
    """The lower-cased words of *key*, split at punctuation and at a change from
    lower to upper case. List positions are left out."""
    spaced = _CASE_CHANGE.sub(r"\1 \2", key)
    return [w.lower() for w in _WORD.findall(spaced) if not w[0].isdigit()]


def _key_class(key: str, words: list[str]) -> _KeyClass:
    """How *key*, an attribute name or the dotted path of a nested one, is
    treated. Every content key of the scrubber's own rule is content here."""
    lower = key.lower()
    if lower.startswith(_INPUT_OUTPUT_PREFIXES):
        return _KeyClass.HIDDEN
    if (
        lower == "user.metadata"
        or lower.startswith(_KEPT_PREFIXES)
        or lower in _PHONE_NUMBER_KEYS
    ):
        return _KeyClass.KEPT
    if lower in _METADATA_KEYS or lower.startswith(_METADATA_PREFIXES):
        return _KeyClass.METADATA
    if _is_column_source_key(key):
        return _KeyClass.KEPT
    found = set(words)
    if (
        lower in _CONTENT_KEYS_EXACT
        or any(part in lower for part in _CONTENT_KEY_SUBSTRINGS)
        or found & _CONTENT_WORDS
        or (words and words[-1] in _LAST_CONTENT_WORDS)
        or (found & _TOOL_OWNERS and found & _TOOL_CONTENT_WORDS)
    ):
        return _KeyClass.CONTENT
    return _KeyClass.NONE


def _is_empty(value: object) -> bool:
    return value is None or (isinstance(value, str | bytes | dict | list) and not value)


def _is_number(value: object) -> bool:
    return isinstance(value, int | float)


def _is_number_text(text: str) -> bool:
    try:
        float(text)
    except ValueError:
        return False
    return True


def _as_text(value: object) -> str:
    if isinstance(value, bytes):
        return value.decode("utf-8", "replace")
    return str(value)


def _is_long(text: str) -> bool:
    return len(text.encode("utf-8", "replace")) > _MAX_STRUCTURAL_BYTES


def _opens_json(text: str) -> bool:
    return text.lstrip().startswith(("{", "["))


def hide_io_value(value: object) -> object:
    """``HIDDEN_IO`` in place of *value*, whatever its type. An empty value stays
    empty, so a reader can still tell that nothing was sent."""
    return value if _is_empty(value) else HIDDEN_IO


def _hide_metadata_dict(mapping: dict[Any, Any]) -> dict[Any, Any]:
    """Every value of *mapping* hidden, keeping its names and the UUID call and
    run links the recording gates read (``is_metadata_link_id``)."""
    hidden: dict[Any, Any] = {}
    for key, item in mapping.items():
        if is_metadata_link_id(key, item):
            hidden[key] = item
        elif key == "fi" and isinstance(item, dict):
            hidden[key] = {
                parent: _hide_link_parent(parent, child)
                for parent, child in item.items()
            }
        else:
            hidden[key] = hide_io_value(item)
    return hidden


def _hide_link_parent(parent: object, child: object) -> object:
    links = _METADATA_NESTED_LINK_ID_KEYS.get(str(parent))
    if links is None or not isinstance(child, dict):
        return hide_io_value(child)
    return {
        key: item if key in links and _is_uuid_link_value(item) else hide_io_value(item)
        for key, item in child.items()
    }


def hide_io_in_metadata(value: object) -> object:
    """Span or trace metadata, or request parameters, with every value hidden.

    An object, or the JSON text of one, stays an object with the same names, as
    its readers expect one. Any other value is hidden whole.
    """
    if isinstance(value, dict):
        return _hide_metadata_dict(value)
    if isinstance(value, str):
        try:
            decoded = _decode_json_layers(value)
        except _UnscannableJsonError:
            return HIDDEN_IO
        if decoded is not None and isinstance(decoded[0], dict):
            return _encode_json_layers(_hide_metadata_dict(decoded[0]), decoded[1])
    return hide_io_value(value)


def _hide_metadata_attribute(key: str, value: object) -> object:
    """*value* of a metadata attribute. A flattened one, such as
    ``metadata.tenant_id``, keeps numbers and short ids."""
    if _is_number(value) or is_metadata_link_id(key.rpartition(".")[2], value):
        return value
    if not isinstance(value, dict | list):
        text = _as_text(value)
        name = key.lower().replace("-", "_")
        if (
            name.endswith(("_id", ".id"))
            and not _is_long(text)
            and not _opens_json(text)
        ):
            return value
    return hide_io_in_metadata(value)


def _keep_numbers(value: object, depth: int = 0) -> object:
    """*value* of a content key that counts or prices something, such as
    ``usage.prompt_tokens_details``, with everything but its numbers hidden."""
    if _is_empty(value) or _is_number(value):
        return value
    if isinstance(value, dict | list) and depth < _MAX_DEPTH:
        if isinstance(value, list):
            return [_keep_numbers(item, depth + 1) for item in value]
        return {key: _keep_numbers(item, depth + 1) for key, item in value.items()}
    if isinstance(value, str) and _is_number_text(value):
        return value
    if isinstance(value, str) and _opens_json(value):
        try:
            decoded = _decode_json_layers(value)
        except _UnscannableJsonError:
            return HIDDEN_IO
        if decoded is not None and isinstance(decoded[0], dict | list):
            kept = _keep_numbers(decoded[0], depth + 1)
            return _encode_json_layers(kept, decoded[1])
    return HIDDEN_IO


def _join(path: str, name: str) -> str:
    return f"{path}.{name}" if path and len(path) <= _MAX_PATH_CHARS else name


def _hide_attribute(
    key: str, value: object, *, event: bool = False, depth: int = 0
) -> object:
    """*value*, sent under *key*, by the rule for that name. Every attribute of an
    event is content unless its name is structural, as the scrubber scans every
    one of them."""
    if _is_empty(value):
        return value
    words = _words(key)
    kind = _key_class(key, words)
    if kind is _KeyClass.KEPT:
        return value
    if kind is _KeyClass.HIDDEN:
        return HIDDEN_IO
    if kind is _KeyClass.METADATA:
        return _hide_metadata_attribute(key, value)
    if kind is _KeyClass.NONE and not event:
        return _hide_nested(key, value, depth)
    metered = kind is _KeyClass.CONTENT and bool(_METERED_WORDS.intersection(words))
    if _is_number(value):
        hidden = (
            kind is _KeyClass.CONTENT
            and not metered
            and bool(words)
            and words[-1] in _NUMBER_CONTENT_WORDS
        )
        return HIDDEN_IO if hidden else value
    if isinstance(value, dict | list):
        return _keep_numbers(value) if metered else HIDDEN_IO
    text = _as_text(value)
    if _opens_json(text):
        return _keep_numbers(value) if metered else HIDDEN_IO
    # The leading "." lets a nested name that is only "role" or "id" match.
    name = "." + key.lower().replace("-", "_")
    structural = name.endswith(_STRUCTURAL_SUFFIXES)
    if not _is_long(text) and (structural or (metered and _is_number_text(text))):
        return value
    return HIDDEN_IO


def _hide_nested(path: str, value: object, depth: int) -> object:
    """*value*, whose own name is not content, with the content nested in it
    hidden: in dicts, in lists and in JSON text."""
    if isinstance(value, dict | list) and depth >= _MAX_DEPTH:
        return HIDDEN_IO
    if isinstance(value, dict):
        return {
            key: _hide_attribute(_join(path, str(key)), item, depth=depth + 1)
            for key, item in value.items()
        }
    if isinstance(value, list):
        return [_hide_nested(path, item, depth + 1) for item in value]
    if isinstance(value, str | bytes):
        return _hide_json_text(path, value, depth)
    return value


def _hide_json_text(path: str, value: str | bytes, depth: int) -> object:
    """*value* with the content of the JSON object or list it holds hidden. Text
    without content is returned as it came. JSON that cannot be read is hidden
    whole when it names a content key."""
    text = _as_text(value)
    if not text.lstrip().startswith(("{", "[", '"')):
        return value
    try:
        decoded = _decode_json_layers(text)
    except _UnscannableJsonError:
        return HIDDEN_IO
    if decoded is None:
        for match in _QUOTED_NAME.finditer(text):
            name = _join(path, match.group(1))
            if _key_class(name, _words(name)) not in (_KeyClass.NONE, _KeyClass.KEPT):
                return HIDDEN_IO
        return value
    parsed, layers, repeated_keys = decoded
    if not isinstance(parsed, dict | list):
        return value
    hidden = _hide_nested(path, parsed, depth + 1)
    if hidden == HIDDEN_IO:
        return HIDDEN_IO
    # Parsing kept only the last value of a repeated name, so such text is
    # always written again.
    if hidden == parsed and not repeated_keys:
        return value
    return _encode_json_layers(hidden, layers)


def _hide_call_mapping(
    mapping: dict[Any, Any],
    keep: Collection[tuple[str | int, ...]],
    path: tuple[str | int, ...],
    free_form: bool,
) -> dict[Any, Any]:
    hidden: dict[Any, Any] = {}
    for key, item in mapping.items():
        here = (*path, key)
        if here in keep or _is_empty(item):
            hidden[key] = item
            continue
        words = _words(str(key))
        found = set(words)
        metered = bool(found & _METERED_WORDS)
        closed = free_form or (
            not metered and bool(found & (_CALL_FREE_FORM_WORDS | _CONTENT_WORDS))
        )
        if isinstance(item, dict):
            leads = any(kept[: len(here)] == here for kept in keep)
            hidden[key] = (
                _hide_call_mapping(item, keep, here, closed)
                if len(here) < _MAX_DEPTH and (leads or not closed)
                else {}
            )
        elif isinstance(item, list):
            hidden[key] = []
        elif found & _CALL_URL_WORDS:
            hidden[key] = None
        elif _is_number(item):
            hidden[key] = None if closed else item
        else:
            text = _as_text(item)
            label = bool(words) and words[-1] in _CALL_LABEL_WORDS
            kept = label or (metered and _is_number_text(text))
            if closed or not kept or _is_long(text) or _opens_json(text):
                hidden[key] = HIDDEN_IO
            else:
                hidden[key] = item
    return hidden


def hide_io_in_raw_log(
    value: object, keep: Collection[tuple[str | int, ...]] = ()
) -> object:
    """A provider's raw call payload with everything hidden but its ids,
    statuses, timings, costs and the paths in *keep*.

    Its readers walk the payload by type, so a list becomes empty, a free-form
    object becomes empty and a recording's address becomes None; other text
    becomes ``HIDDEN_IO``.
    """
    if isinstance(value, dict):
        return _hide_call_mapping(value, keep, (), False)
    if isinstance(value, str):
        try:
            decoded = _decode_json_layers(value)
        except _UnscannableJsonError:
            return HIDDEN_IO
        if decoded is not None and isinstance(decoded[0], dict):
            hidden = _hide_call_mapping(decoded[0], keep, (), False)
            return _encode_json_layers(hidden, decoded[1])
    return hide_io_value(value)


def _hide_call_log_entry(entry: object) -> object:
    if not isinstance(entry, dict):
        return hide_io_value(entry)
    hidden = {key: entry[key] for key in _CALL_LOG_FIELDS if key in entry}
    if "body" in entry:
        hidden["body"] = hide_io_value(entry["body"])
    if "attributes" in entry:
        hidden["attributes"] = {}
    payload = entry.get("payload")
    if isinstance(payload, dict):
        kept = {key: payload[key] for key in _CALL_LOG_PAYLOAD_FIELDS if key in payload}
        if "body" in payload:
            kept["body"] = hide_io_value(payload["body"])
        hidden["payload"] = kept
    return hidden


def hide_io_in_call_logs(value: object) -> object:
    """A voice call's log entries with only their id, time, level and category
    kept."""
    if isinstance(value, list):
        return [_hide_call_log_entry(entry) for entry in value]
    if isinstance(value, str):
        try:
            decoded = _decode_json_layers(value)
        except _UnscannableJsonError:
            return HIDDEN_IO
        if decoded is not None and isinstance(decoded[0], list):
            hidden = [_hide_call_log_entry(entry) for entry in decoded[0]]
            return _encode_json_layers(hidden, decoded[1])
    return hide_io_value(value)


def _hide_skill_metadata(value: object) -> object:
    """The retained skill metadata, treated as flattened ``metadata`` is."""
    if not isinstance(value, dict):
        return hide_io_value(value)
    return {
        key: (
            item
            if key in _SKILL_METADATA_KEPT_KEYS
            else _hide_metadata_attribute(f"metadata.{key}", item)
        )
        for key, item in value.items()
    }


def hide_io_in_attributes(attributes: dict[Any, Any]) -> dict[Any, Any]:
    """Span, resource or link attributes with their content hidden."""
    hidden: dict[Any, Any] = {}
    for key, value in attributes.items():
        if key == LANGFUSE_SKILLS:
            hidden[key] = _hide_skill_metadata(value)
        elif key == "raw_log":
            hidden[key] = hide_io_in_raw_log(value)
        elif key == "call_logs":
            hidden[key] = hide_io_in_call_logs(value)
        else:
            hidden[key] = _hide_attribute(str(key), value)
    return hidden


def hide_io_in_events(events: list[Any]) -> list[Any]:
    """Span events with the text of their attributes hidden. An event keeps its
    name and time; an entry that is not an event is hidden whole."""
    hidden: list[Any] = []
    for entry in events:
        if not isinstance(entry, dict):
            hidden.append(hide_io_value(entry))
            continue
        event: dict[Any, Any] = {}
        for key, item in entry.items():
            if key == "name":
                event[key] = item
            elif key == "attributes" and isinstance(item, dict):
                event[key] = {
                    name: _hide_attribute(str(name), value, event=True)
                    for name, value in item.items()
                }
            else:
                event[key] = _hide_attribute(str(key), item, event=True)
        hidden.append(event)
    return hidden


def hide_io_in_span(span: dict[str, Any]) -> None:
    """Hide, in place, the content of a parsed OTLP span before it is scanned and
    converted. A field of an unexpected type is left for conversion to refuse."""
    for field in ("attributes", "resource_attributes"):
        if isinstance(span.get(field), dict):
            span[field] = hide_io_in_attributes(span[field])
    resource = span.get("resource")
    if isinstance(resource, dict) and isinstance(resource.get("attributes"), dict):
        attributes = hide_io_in_attributes(resource["attributes"])
        span["resource"] = {**resource, "attributes": attributes}
    if isinstance(span.get("events"), list):
        span["events"] = hide_io_in_events(span["events"])
    if isinstance(span.get("links"), list):
        span["links"] = [
            (
                {**link, "attributes": hide_io_in_attributes(link["attributes"])}
                if isinstance(link, dict) and isinstance(link.get("attributes"), dict)
                else link
            )
            for link in span["links"]
        ]
    span_metadata = span.get("metadata")
    if span_metadata is not None:
        span["metadata"] = hide_io_in_metadata(span_metadata)
    if span.get("status_message") is not None:
        span["status_message"] = hide_io_value(span["status_message"])
