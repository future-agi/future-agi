"""OTel ingestion → ObservationSpan write path.

CH25-TODO: KEEP-PG. This entire module is the OTel ingest write
endpoint — every ObservationSpan.objects.create() / Trace.objects.get/
create is a dual-write source-of-truth operation (D-027). CH receives
the row via PeerDB CDC after the PG transaction commits. There is no
CH-write path by design; CHSpanReader cannot be applied here.
"""

import re
from collections.abc import Callable
from typing import Any, cast
from uuid import UUID

import structlog
from django.core.exceptions import FieldDoesNotExist
from django.db import models, transaction
from django.utils.crypto import salted_hmac

from model_hub.models.prompt_label import PromptLabel
from model_hub.models.run_prompt import PromptVersion
from tracer.models.observation_span import ObservationSpan
from tracer.models.project import PROJECT_TYPES
from tracer.models.trace import Trace
from tracer.services.clickhouse.v2.curated_writer import (
    CuratedEndUser,
    CuratedSession,
)
from tracer.services.clickhouse.v2.deterministic_id import (
    deterministic_end_user_id,
    deterministic_trace_session_id,
)
from tracer.utils.helper import get_default_project_session_config
from tracer.utils.otel import (
    SpanAttributes,
    convert_otel_span_to_observation_span,
    get_user_id_type,
)
from tracer.utils.pii_scrubber import (
    NESTED_KEY_MAX_DEPTH,
    PIIScrubError,
    ScrubCache,
    require_engines,
    scrub_column_source_values,
    scrub_pii_in_id,
    scrub_pii_in_span_batch,
    scrub_pii_in_value,
    scrub_span_attributes,
)
from tracer.utils.pii_settings import get_pii_settings_for_projects

logger = structlog.get_logger(__name__)

# Attributes this path stores under the key they were sent with, while batch
# ingestion's adapters first move their values elsewhere or drop them. Input and
# output move into content keys, which the batch scrubber reads, so they are
# scrubbed here too. Metadata is scrubbed here as well, although batch ingestion
# stores it unscrubbed under ``metadata``.
#
# The keys conversion reads into the input and output columns (``fi.llm.*``,
# ``raw.*``) are content keys of the batch scrubber's own rule, so it scrubs them.
_ADAPTER_CONTENT_KEY_PREFIXES = (
    "traceloop.entity.input",
    "traceloop.entity.output",
    "traceloop.association.properties",
    "langfuse.observation.input",
    "langfuse.observation.output",
    "langfuse.observation.metadata",
    "langfuse.trace.input",
    "langfuse.trace.output",
    "langfuse.trace.metadata",
)


def _project_name(span: dict) -> str | None:
    """The name the project is resolved by; the lookup compares it as text."""
    name = span.get("project_name")
    return None if name is None or name == "" else str(name)


def _flat_view(span: dict) -> dict:
    """The span in the shape the batch scrubber reads.

    This payload nests resource attributes under ``resource``; the scrubber reads
    them from ``resource_attributes``. Span events are under ``events`` in both,
    and conversion stores them as the span's events.
    """
    resource = span.get("resource")
    if not isinstance(resource, dict):
        resource = {}
    return {
        "project_name": _project_name(span),
        "attributes": span.get("attributes"),
        "resource_attributes": resource.get("attributes"),
        "events": span.get("events"),
    }


def _unscannable(view: dict, pii_settings: dict[str, bool]) -> bool:
    """Resource attributes the scrubber would pass through raw, of a project that
    redacts. Conversion stores them as sent."""
    value = view["resource_attributes"]
    enabled = pii_settings.get(view["project_name"], False)
    return enabled and bool(value) and not isinstance(value, dict)


def _is_adapter_key(path: str) -> bool:
    """Whether *path*, a key or the dotted path of nested keys, is named by
    ``_ADAPTER_CONTENT_KEY_PREFIXES``, in any letter case."""
    return path.lower().startswith(_ADAPTER_CONTENT_KEY_PREFIXES)


def _leads_to_adapter_key(path: str) -> bool:
    """Whether a key nested under *path* can still be named by those prefixes."""
    stem = f"{path.lower()}."
    return any(prefix.startswith(stem) for prefix in _ADAPTER_CONTENT_KEY_PREFIXES)


# How many nested dicts and lists the walk to an adapter key goes through. A
# value on the way to one that is nested deeper is scrubbed whole. The same
# bound as the batch scrubber's walk to nested content keys.
_ADAPTER_WALK_MAX_DEPTH = NESTED_KEY_MAX_DEPTH


def _scrub_adapter_value(path: str, value: object, depth: int = 0) -> object:
    """*value*, sent under *path*, scrubbed strictly when *path* is an adapter
    key. A dict on the way to one, as in ``{"langfuse": {"observation":
    {"input": ...}}}``, has its keys matched the same way, and a list on the way
    has each item matched under the same path; keys and order are kept. Past
    ``_ADAPTER_WALK_MAX_DEPTH`` levels, such a dict or list is scrubbed whole."""
    if _is_adapter_key(path):
        return scrub_pii_in_value(value, strict=True)
    if not isinstance(value, dict | list) or not _leads_to_adapter_key(path):
        return value
    if depth >= _ADAPTER_WALK_MAX_DEPTH:
        return scrub_pii_in_value(value, strict=True)
    if isinstance(value, list):
        return [_scrub_adapter_value(path, item, depth + 1) for item in value]
    scrubbed = {}
    for key, item in value.items():
        if isinstance(key, str):
            scrubbed[key] = _scrub_adapter_value(f"{path}.{key}", item, depth + 1)
        else:
            scrubbed[key] = item
    return scrubbed


def _scrub_adapter_keys(attributes: dict) -> dict:
    """*attributes* with the values of the keys named by
    ``_ADAPTER_CONTENT_KEY_PREFIXES`` scrubbed strictly, matched in any letter
    case and through nested dicts and lists; the dict is not edited."""
    scrubbed = {}
    for key, value in attributes.items():
        if isinstance(key, str):
            scrubbed[key] = _scrub_adapter_value(key, value)
        else:
            scrubbed[key] = value
    return scrubbed


def _scrub_adapter_content(view: dict) -> None:
    """Scrub the attributes named by ``_ADAPTER_CONTENT_KEY_PREFIXES``."""
    attributes = view["attributes"]
    if not isinstance(attributes, dict):
        return
    view["attributes"] = _scrub_adapter_keys(attributes)


def _scrub_event_values(view: dict) -> None:
    """Scrub the other values of each span event by bulk create's rule
    (``_scrub_event``): the batch scrubber only scrubbed the attribute values of
    a well-formed event. Events that are not a list are left for conversion,
    which refuses them."""
    events = view["events"]
    if isinstance(events, list):
        view["events"] = [_scrub_event(entry) for entry in events]


# Top-level span fields conversion stores as sent, each in the column of the same
# name. Bulk create scrubs those columns whole (``_SPAN_ROW_CONTENT_FIELDS``).
_OTEL_SPAN_CONTENT_FIELDS = ("name", "status_message", "metadata")


def _scrub_span_fields(span: dict, cache: ScrubCache | None = None) -> None:
    """Scrub the span's name, status message and metadata whole, as bulk create
    scrubs those columns. The batch scrubber scrubs the metadata attribute, which
    conversion stores as the metadata column when the span has none, whole too."""
    for field in _OTEL_SPAN_CONTENT_FIELDS:
        if span.get(field) is not None:
            span[field] = _scrub_whole(field, span[field], cache)


def _batch_cache(caches: dict[str, ScrubCache] | None, name: str) -> ScrubCache | None:
    """The scrub results of project *name* in *caches*, the batch's results by
    project (``scrub_pii_in_span_batch``), or None without them."""
    return None if caches is None else caches.setdefault(name, {})


def scrub_otel_span_fields(
    spans: list,
    pii_settings: dict[str, bool],
    caches: dict[str, ScrubCache] | None = None,
) -> None:
    """For batch OTLP ingestion, after ``scrub_pii_in_span_batch``: for each span
    whose project redacts by *pii_settings*, in place, as the single-span path
    and bulk create do, scrub the name, status message and metadata whole, every
    other value of each event (``_scrub_event``) and each link's attributes.
    *caches* holds the batch's scrub results by project name."""
    for span in spans:
        if not isinstance(span, dict):
            continue
        name = _project_name(span)
        if name is None or not pii_settings.get(name, False):
            continue
        cache = _batch_cache(caches, name)
        _scrub_span_fields(span, cache)
        events: object = span.get("events")
        if isinstance(events, list):
            span["events"] = [_scrub_event(entry, cache) for entry in events]
        _scrub_link_attributes(span, cache)


def _scrub_link(link: object, cache: ScrubCache | None = None) -> object:
    """*link* with its attributes scrubbed by the content-key rule bulk create
    applies to span attributes. Its ids are left for after conversion, which
    keeps a link only when both ids are hex digits and would drop one holding a
    token, and which resolves the project the keyed tokens need: the linked
    span's id then gets the rule of a span's own id (``_scrub_stored_links``),
    so an id of decimal digits only is scanned there; the trace id is kept, as
    a span's trace id is. A link that is not a dict,
    or whose attributes are not, is left as sent: conversion then keeps none of
    its attributes or refuses the span."""
    if not isinstance(link, dict) or not isinstance(link.get("attributes"), dict):
        return link
    attributes = scrub_span_attributes(link["attributes"], strict=True, cache=cache)
    return {**link, "attributes": attributes}


def _scrub_link_attributes(span: dict, cache: ScrubCache | None = None) -> None:
    """Scrub the attributes of each of the span's links, which conversion stores
    under ``fi.otel.links`` in the span's attributes; the list that was sent is
    not edited."""
    links: object = span.get("links")
    if isinstance(links, list):
        span["links"] = [_scrub_link(link, cache) for link in links]


def _write_back(span: dict, view: dict) -> None:
    """Keep the scrubbed copies: the scrubber replaces dicts and never edits them."""
    if view["attributes"] is not span.get("attributes"):
        span["attributes"] = view["attributes"]
    resource = span.get("resource")
    scrubbed = view["resource_attributes"]
    if isinstance(resource, dict) and scrubbed is not resource.get("attributes"):
        resource["attributes"] = scrubbed
    if view["events"] is not span.get("events"):
        span["events"] = view["events"]


def _redaction_settings(
    span_dicts: list[dict], organization_id: UUID | str, workspace_id: UUID | str | None
) -> dict[str, bool]:
    """Whether each project name of *span_dicts* redacts; empty when none of them
    names a project."""
    # A project is identified as conversion resolves it: by name, project type and
    # the request's workspace.
    projects: set[tuple[str, str | None]] = set()
    for span in span_dicts:
        name = _project_name(span)
        if name:
            # Conversion stores a span with a non-text type under "experiment",
            # as the lookup does for None; a list or dict could not be hashed.
            kind: object = span.get("project_type")
            projects.add((name, kind if isinstance(kind, str) else None))
    if not projects:
        return {}
    return get_pii_settings_for_projects(projects, str(organization_id), workspace_id)


def _redacts(
    span: object, organization_id: UUID | str, workspace_id: UUID | str | None
) -> bool:
    """Whether *span*'s project redacts, decided as ``scrub_pii_in_otel_spans``
    decides it; the setting it read is usually still in the cache."""
    if not isinstance(span, dict):
        return False
    name = _project_name(span)
    if name is None:
        return False
    settings = _redaction_settings([span], organization_id, workspace_id)
    return settings.get(name, False)


def scrub_pii_in_otel_spans(
    spans: object,
    organization_id: UUID | str,
    workspace_id: UUID | str | None = None,
) -> None:
    """Redact PII in place in the spans whose project enables PII redaction.

    Applies the batch ingestion scrubber, whose content-key rule covers the keys
    conversion reads into the input and output columns, and also scrubs the
    adapter attributes this path stores as sent (``_ADAPTER_CONTENT_KEY_PREFIXES``)
    and every other value of each span event, as bulk create does: conversion
    stores the events as sent unless a producer profile applies. The span's name,
    status message and metadata are scrubbed whole, as bulk create scrubs those
    columns (the batch scrubber scrubs the metadata attributes whole), and each
    link's attributes get the content-key rule. The fields conversion fills from
    the ids, the end user's ids, the span ids of the links and other
    attributes are scrubbed after it (``scrub_converted_otel_span``).
    Raises ``SpanFieldValueError``, before anything is scrubbed, when the status
    of a span of such a project is not one of its choices, ``PIIScrubError`` when
    such a span cannot be scrubbed, and ``ValueError`` when its resource
    attributes are not an object; the caller must then store none of them. Other
    malformed payloads are left for conversion to reject.
    """
    if not isinstance(spans, list):
        return
    span_dicts = [span for span in spans if isinstance(span, dict)]
    pii_settings = _redaction_settings(span_dicts, organization_id, workspace_id)
    if not pii_settings:
        return
    views = [_flat_view(span) for span in span_dicts]
    if any(_unscannable(view, pii_settings) for view in views):
        raise ValueError("resource.attributes must be an object")
    for span, view in zip(span_dicts, views, strict=True):
        if pii_settings.get(view["project_name"], False):
            # Conversion stores the status as sent; bulk create checks it.
            _check_choice_fields({"status": span.get("status")})
    scrub_pii_in_span_batch(views, pii_settings)
    for span, view in zip(span_dicts, views, strict=True):
        if pii_settings.get(view["project_name"], False):
            _scrub_adapter_content(view)
            _scrub_event_values(view)
            _scrub_span_fields(span)
            _scrub_link_attributes(span)
    for span, view in zip(span_dicts, views, strict=True):
        _write_back(span, view)


# How ``scrub_pii_in_span_rows`` treats each ``ObservationSpan`` field of a row
# whose project redacts. Only typed fields (uuid references, numbers, timestamps,
# flags) and the choice fields, once checked, are kept as sent: no text column a
# client can fill freely is kept. Every other key, including one this table does
# not name, is scrubbed.
#
#   field                          | handling
#   -------------------------------+----------------------------------------------
#   project, project_id            | kept: project reference (uuid)
#   project_version(_id)           | kept: version reference (uuid)
#   trace, trace_id                | kept: trace reference (uuid)
#   custom_eval_config(_id)        | kept: eval config reference (uuid)
#   end_user(_id)                  | kept: end user reference (uuid)
#   prompt_version(_id)            | kept: prompt version reference (uuid)
#   prompt_label(_id)              | kept: prompt label reference (uuid)
#   org_id, org_user_id            | kept: uuid columns
#   start_time, end_time           | kept: timestamps
#   latency_ms, response_time      | kept: timings
#   prompt_tokens,                 | kept: token counts
#   completion_tokens, total_tokens|
#   cost                           | kept: cost
#   created_at, updated_at,        | kept: row bookkeeping
#   deleted, deleted_at            |
#   observation_type, status,      | kept once checked: a value outside the
#   eval_status                    | field's choices refuses the request
#   id, pk, parent_span_id,        | scrubbed with keyed tokens: each detected
#   eval_id                        | value becomes <ENTITY:digest>, the same for
#                                  | the same value in the project and different
#                                  | for different ones; two different ids that
#                                  | would be stored as one refuse the request.
#                                  | An id or parent_span_id written as OTel
#                                  | writes one is kept (``_is_otel_hex_id``)
#   model, provider,               | scrubbed whole (semconv_source has no fixed
#   operation_name, semconv_source,| set of values)
#   name                           |
#   span_attributes                | scrubbed: values of content keys, also nested,
#                                  | of the metadata keys and of the keys
#                                  | conversion reads model, provider,
#                                  | operation_name, model_parameters and tags
#                                  | from, whole (batch rule), of
#                                  | adapter keys, and the end user's ids and the
#                                  | span id of each link (``fi.otel.links``, by
#                                  | the rule for ``id``; its trace id is kept)
#                                  | with keyed tokens (as the OTLP paths)
#   resource_attributes            | scrubbed: values of content keys (batch rule)
#   eval_attributes                | scrubbed: as span_attributes (reads fall back
#                                  | to it when span_attributes is empty)
#   span_events                    | scrubbed: every value of an event, keys kept;
#                                  | an entry that is not an event is scrubbed whole
#   input, output, metadata,       | scrubbed whole
#   model_parameters, eval_input,  |
#   input_images, status_message,  |
#   tags                           |
#   any other key                  | scrubbed whole
#
# Text that scrubbing changed is cut to its column's length: a token can be
# longer than the value it replaces.
_SPAN_ROW_STRUCTURAL_FIELDS = frozenset(
    {
        "project",
        "project_id",
        "project_version",
        "project_version_id",
        "trace",
        "trace_id",
        "custom_eval_config",
        "custom_eval_config_id",
        "end_user",
        "end_user_id",
        "prompt_version",
        "prompt_version_id",
        "prompt_label",
        "prompt_label_id",
        "org_id",
        "org_user_id",
        "start_time",
        "end_time",
        "latency_ms",
        "response_time",
        "prompt_tokens",
        "completion_tokens",
        "total_tokens",
        "cost",
        "created_at",
        "updated_at",
        "deleted",
        "deleted_at",
    }
)
# Fields kept as sent only when the value is one of the field's choices, or empty
# where the field allows it; any other value refuses the request.
_SPAN_ROW_CHOICE_FIELDS = ("observation_type", "status", "eval_status")
# Span fields read by the batch scrubber, under the key it reads each one from,
# with the type it scrubs. A value of another type is scrubbed whole instead.
_SPAN_ROW_BATCH_FIELDS = (
    ("span_attributes", "attributes", dict),
    ("resource_attributes", "resource_attributes", dict),
    ("span_events", "events", list),
)
# Attribute dicts the batch scrubber has no slot for, scrubbed by its content-key
# rule. A value that is not a dict is scrubbed whole instead.
_SPAN_ROW_ATTRIBUTE_FIELDS = frozenset({"eval_attributes"})
# Id fields: each detected value becomes a keyed token, so different ids stay
# different and the same id keeps matching across requests.
_SPAN_ROW_ID_FIELDS = ("id", "pk", "parent_span_id", "eval_id")
# The purpose label of the key behind those tokens. With the project id it scopes
# the key derived from SECRET_KEY, so a value gets different tokens in different
# projects.
_ID_TOKEN_PURPOSE = "tracer.span-row.id-token.v1"
# The name of the one keyed token that replaces a whole id whose tokens would make
# it longer than its column. No entity has this name.
_LONG_ID_TOKEN_NAME = "LONG_ID"
# Fields scrubbed whole. Any key not named above is scrubbed the same way; this
# list documents the known ones.
_SPAN_ROW_CONTENT_FIELDS = (
    "model",
    "provider",
    "operation_name",
    "semconv_source",
    "name",
    "input",
    "output",
    "metadata",
    "model_parameters",
    "eval_input",
    "input_images",
    "status_message",
    "tags",
)


class SpanFieldValueError(ValueError):
    """A span field holds a value outside its accepted set.

    The message names the field, never the value, so the caller can answer with it.
    """


class SpanIdCollisionError(SpanFieldValueError):
    """Two different ids of a request would be stored as the same value. Like its
    base, it names the field and never carries a value."""


def _check_choice_fields(row: dict) -> None:
    """Raise ``SpanFieldValueError`` unless each choice field of *row* is absent,
    empty where the field allows it, or one of the field's choices."""
    for field in _SPAN_ROW_CHOICE_FIELDS:
        value = row.get(field)
        # Each choice field is a concrete column.
        model_field = cast(models.Field, ObservationSpan._meta.get_field(field))
        if value is None or (value == "" and model_field.blank):
            continue
        accepted = {choice for choice, _label in model_field.flatchoices}
        if not isinstance(value, str) or value not in accepted:
            raise SpanFieldValueError(f"{field} is not one of its accepted values")


def _column_length(field: str) -> int | None:
    """The length limit of *field*'s column, or None when it has none."""
    try:
        model_field = cast(models.Field, ObservationSpan._meta.get_field(field))
        return model_field.max_length
    except FieldDoesNotExist:
        return None


def _scrub_whole(field: str, value: object, cache: ScrubCache | None = None) -> object:
    """*value* scrubbed strictly. Text that scrubbing changed is cut to the
    column's length, since a token can be longer than the value it replaces."""
    scrubbed = scrub_pii_in_value(value, strict=True, cache=cache)
    if not isinstance(scrubbed, str) or scrubbed == value:
        return scrubbed
    limit = _column_length(field)
    return scrubbed if limit is None else scrubbed[:limit]


# Rotating SECRET_KEY changes the key behind every token: after it, a value gets
# a new token that differs from the one it got before. Links across the rotation
# stop matching for ids that hold a token (a child sent after it does not name a
# parent stored before it, and a span sent again is stored beside its old copy
# rather than refused). No data becomes unreadable: stored rows keep their old
# tokens, and a token was never meant to be turned back into its value.
#
# A digest is 12 hex digits, 48 bits: after about 2**24 different values in one
# project, two of them sharing a digest becomes likely. Within a request that is refused
# (``_check_id_collisions``); across requests the later span is refused as
# already stored, or a child naming it links to the other parent. Widening the
# digest changes every token, so links to spans stored before it stop matching,
# as after a SECRET_KEY rotation.
def _id_signer(project_pk: object) -> Callable[[str], str]:
    """The digest of a value redacted from an id of *project_pk*'s spans: an HMAC
    keyed from SECRET_KEY, ``_ID_TOKEN_PURPOSE`` and the project, cut to 12 hex
    digits. Neither the key nor the value is ever logged."""
    salt = f"{_ID_TOKEN_PURPOSE}:{project_pk}"

    def sign(value: str) -> str:
        data = value.encode("utf-8", "surrogatepass")
        return salted_hmac(salt, data, algorithm="sha256").hexdigest()[:12]

    return sign


def _scrub_id(field: str, value: object, sign: Callable[[str], str]) -> object:
    """*value* of an id field with each detected value swapped for a keyed token
    (``scrub_pii_in_id``). An integer id is scrubbed as its text; a value of any
    other type is scrubbed whole.

    An id that scrubbing changed and made longer than its column is never cut:
    two ids that differ only past the cut would be stored as one. The whole id
    becomes one keyed token, ``<LONG_ID:digest>``, signed over the full text as
    sent, which is short and differs for different ids."""
    if isinstance(value, int) and not isinstance(value, bool):
        value = str(value)
    if not isinstance(value, str):
        return _scrub_whole(field, value)
    scrubbed = scrub_pii_in_id(value, sign)
    limit = _column_length(field)
    if limit is None or scrubbed == value or len(scrubbed) <= limit:
        return scrubbed
    return f"<{_LONG_ID_TOKEN_NAME}:{sign(value)}>"


def _sent_ids(row: dict) -> dict:
    """The id fields of *row* as they were sent, as text."""
    return {
        field: str(row[field])
        for field in _SPAN_ROW_ID_FIELDS
        if row.get(field) is not None
    }


def _check_id_collisions(rows: list[dict], sent: list[dict]) -> None:
    """Raise ``SpanIdCollisionError`` when two different ids sent in *rows* (as
    *sent* records them) are now stored as the same value, in any id field."""
    sent_by_stored: dict[str, str] = {}
    for row, ids in zip(rows, sent, strict=True):
        for field, raw in ids.items():
            first = sent_by_stored.setdefault(str(row.get(field)), raw)
            if first != raw:
                raise SpanIdCollisionError(
                    f"{field}: two different ids would be stored as the same value"
                )


def _is_event(entry: object) -> bool:
    """Whether the batch scrubber scrubbed *entry* as an event."""
    return isinstance(entry, dict) and isinstance(entry.get("attributes"), dict)


def _scrub_event(entry: object, cache: ScrubCache | None = None) -> object:
    """A span event after the batch scrubber's pass, on bulk create and on the
    OTLP path (``_scrub_event_values``).

    The batch scrubber scrubbed an event's attribute values and kept the rest; its
    other values (name, time, any other key) are scrubbed here, and every key is
    kept. An entry that is not an event is scrubbed whole.
    """
    if not isinstance(entry, dict) or not _is_event(entry):
        return scrub_pii_in_value(entry, strict=True, cache=cache)
    return {
        key: (
            item
            if key == "attributes"
            else scrub_pii_in_value(item, strict=True, cache=cache)
        )
        for key, item in entry.items()
    }


def _scrub_row_field(
    field: str,
    value: object,
    view: dict,
    sign: Callable[[str], str],
    cache: ScrubCache | None = None,
) -> object:
    """The value of *field* to store, given the batch scrubber's *view* of the row
    and the *sign* of its project's id tokens. A field scrubbed whole keeps its
    results in *cache* when one is given.

    Called only after the batch scrubber has confirmed the engines are ready, and
    after ``_check_choice_fields`` has checked the row.
    """
    if field in _SPAN_ROW_STRUCTURAL_FIELDS or field in _SPAN_ROW_CHOICE_FIELDS:
        return value
    if field in _SPAN_ROW_ID_FIELDS:
        # As the OTLP paths store it, so a tree keeps its links across paths.
        if _is_otel_hex_id(field, value):
            return value
        return _scrub_id(field, value, sign)
    for name, key, kind in _SPAN_ROW_BATCH_FIELDS:
        if field != name:
            continue
        if not isinstance(value, kind):
            return scrub_pii_in_value(value, strict=True)
        if field == "span_events":
            return [_scrub_event(entry) for entry in view[key]]
        if field == "span_attributes":
            # The adapter keys the OTLP path scrubs too (``_scrub_adapter_content``),
            # and the end user's ids and the links' span ids, as the OTLP paths
            # scrub them.
            return _scrub_keyed_ids(_scrub_adapter_keys(view[key]), sign)
        return view[key]
    if field in _SPAN_ROW_ATTRIBUTE_FIELDS and isinstance(value, dict):
        # The legacy copy of the attributes, which reads fall back to: the same
        # rules as span_attributes.
        scrubbed = _scrub_adapter_keys(scrub_span_attributes(value, strict=True))
        return _scrub_keyed_ids(scrubbed, sign)
    return _scrub_whole(field, value, cache)


# Attributes conversion reads an end user's ids from. Each detected value becomes
# a keyed token, as in a span id: one end user keeps one id, and different end
# users keep different ones.
_END_USER_ID_ATTRIBUTES = (SpanAttributes.USER_ID, SpanAttributes.USER_ID_HASH)


def _scrub_end_user_id(key: str, value: object, sign: Callable[[str], str]) -> object:
    """*value*, an end user id sent under *key*, with each detected value swapped
    for a keyed token (``_scrub_id``). A value nothing was found in is kept as
    it is, with its type."""
    scrubbed = _scrub_id(key, value, sign)
    return value if scrubbed == str(value) else scrubbed


def _scrub_end_user_ids(attributes: dict, sign: Callable[[str], str]) -> dict:
    """*attributes* with the end user's id attributes scrubbed
    (``_scrub_end_user_id``); the dict is not edited."""
    scrubbed = dict(attributes)
    for key in _END_USER_ID_ATTRIBUTES:
        if scrubbed.get(key) is not None:
            scrubbed[key] = _scrub_end_user_id(key, scrubbed[key], sign)
    return scrubbed


# The attribute conversion stores a span's links under (``store_details``): a
# list of dicts, each naming the linked span by ``span_id`` and its trace by
# ``trace_id``. Bulk create stores the attribute as sent.
_LINKS_ATTRIBUTE = "fi.otel.links"
# The ids of a stored link scrubbed by the rule for a span's own id, so a link
# names a span by the id that span is stored under. The link's ``trace_id`` is
# kept as sent, by the rule for a span's trace id: every path stores a span's
# trace id as sent (the trace's row keeps its digits), so a token in the link's
# copy alone would hide nothing and would stop the link matching its trace.
_LINK_ID_KEYS = ("span_id",)


def _scrub_link_id(value: object, sign: Callable[[str], str]) -> object:
    """*value*, a span id of a stored link, by the rule for a span's own id
    (``_scrub_row_field``): kept when written as OTel writes one
    (``_is_otel_hex_id``), else with each detected value swapped for the keyed
    token of *sign*'s project (``_scrub_id``), the token the span's own id gets.
    A value nothing was found in is kept as it is, with its type."""
    if _is_otel_hex_id("id", value):
        return value
    scrubbed = _scrub_id("id", value, sign)
    return value if scrubbed == str(value) else scrubbed


def _scrub_link_ids(link: object, sign: Callable[[str], str]) -> object:
    """*link*, one stored link, with each id of ``_LINK_ID_KEYS`` scrubbed
    (``_scrub_link_id``); the dict is not edited. An entry that is not a dict
    is left as it is."""
    if not isinstance(link, dict):
        return link
    scrubbed = dict(link)
    for key in _LINK_ID_KEYS:
        if scrubbed.get(key) is not None:
            scrubbed[key] = _scrub_link_id(scrubbed[key], sign)
    return scrubbed


def _scrub_stored_links(attributes: dict, sign: Callable[[str], str]) -> dict:
    """*attributes* with each link stored under ``_LINKS_ATTRIBUTE`` scrubbed
    (``_scrub_link_ids``); neither the dict nor the list is edited. A value
    there that is not a list is left as it is."""
    links: object = attributes.get(_LINKS_ATTRIBUTE)
    if not isinstance(links, list):
        return attributes
    scrubbed: list = [_scrub_link_ids(link, sign) for link in links]
    return {**attributes, _LINKS_ATTRIBUTE: scrubbed}


def _scrub_keyed_ids(attributes: dict, sign: Callable[[str], str]) -> dict:
    """*attributes* with the end user's ids (``_scrub_end_user_ids``) and the
    span ids of the stored links (``_scrub_stored_links``) given the keyed tokens
    of *sign*'s project; the dict is not edited."""
    return _scrub_stored_links(_scrub_end_user_ids(attributes, sign), sign)


def redact_end_user_id(value: object, project_pk: object) -> object:
    """*value*, an end user id of a span of *project_pk*, as the OTLP paths and
    bulk create store it (``_scrub_end_user_id``), for a path that derives the
    end user from it. Raises ``PIIScrubError`` as ``scrub_pii_in_id`` does."""
    return _scrub_end_user_id(SpanAttributes.USER_ID, value, _id_signer(project_pk))


# The attributes conversion builds a span's end user from
# (``convert_otel_span_to_observation_span``).
_END_USER_ATTRIBUTES = (
    SpanAttributes.USER_ID,
    SpanAttributes.USER_ID_TYPE,
    SpanAttributes.USER_ID_HASH,
    SpanAttributes.USER_METADATA,
)


def derive_collector_end_user(
    attrs: dict,
    project,
    organization_id: UUID | str,
    *,
    redacting: bool,
    scrub_cache: ScrubCache | None = None,
) -> CuratedEndUser | None:
    """The end user a span of *project* stored by the collector names, derived
    as the OTLP paths derive it (``prepare_otel_span`` and ``store_otel_span``),
    so a user gets the same end user id whichever path stored its spans
    (Users-view parity for collector spans).

    *attrs* holds the span's end user attributes (``_END_USER_ATTRIBUTES``) as
    stored; other keys are ignored. Returns None unless *project* is an observe
    project and ``user.id`` is set, as the OTLP paths do.

    *redacting* is whether the project redacts (``pii_redaction_for_project``).
    The collector end-user resolver calls it only with *redacting* True: it
    skips a project that does not redact now, and refuses a call without
    redaction (``collector_end_users._derive``). When the project redacts,
    the engines are checked before any value is read
    (``require_engines``), and the values are scrubbed as ingestion scrubs them:
    first by the batch scrubber's attribute rule, which scrubs the metadata
    whole, then the ids with the project's keyed tokens (``_scrub_end_user_ids``).
    Whole-value results are kept in *scrub_cache* when one is given.

    Raises ``PIIScrubError`` when the engines are unavailable or a value cannot
    be scrubbed; the caller must then store nothing derived from *attrs*. No
    error carries a value.
    """
    if project.trace_type != "observe":
        return None
    if redacting:
        # Before any value is read: without the engines, the single-value
        # scrubbers return a value unchanged.
        require_engines()
    if not attrs.get(SpanAttributes.USER_ID):
        return None
    values = {key: attrs[key] for key in _END_USER_ATTRIBUTES if key in attrs}
    if redacting:
        try:
            scrubbed = scrub_span_attributes(values, strict=True, cache=scrub_cache)
            values = _scrub_end_user_ids(scrubbed, _id_signer(project.pk))
        except PIIScrubError:
            raise
        except Exception as exc:  # noqa: BLE001 - a value that fails is never stored
            # `from None`: the original exception's text can quote the value.
            raise PIIScrubError(
                f"PII redaction failed ({type(exc).__name__}); the value is not stored."
            ) from None
    user_id = values[SpanAttributes.USER_ID]
    user_id_type = get_user_id_type(values.get(SpanAttributes.USER_ID_TYPE))
    end_user_id = deterministic_end_user_id(
        project.id, str(organization_id), user_id, user_id_type
    )
    return CuratedEndUser(
        project_id=project.id,
        end_user_id=end_user_id,
        organization_id=organization_id,
        user_id=str(user_id),
        user_id_type=user_id_type,
        user_id_hash=values.get(SpanAttributes.USER_ID_HASH),
        metadata=values.get(SpanAttributes.USER_METADATA, {}),
    )


def project_pii_redaction_enabled(project) -> bool:
    """Whether spans stored in *project* are redacted before they are stored.

    Ingestion decides by project name: ``get_pii_settings_for_projects`` is asked
    for the project's name under every project type, in its organization and
    workspace, so the name is redacted if any project of that name has redaction
    on. The project's own flag also turns it on, and a flag that cannot be read or
    a lookup that fails redacts.
    """
    metadata = project.metadata
    if metadata is not None and not isinstance(metadata, dict):
        return True
    if metadata and metadata.get("pii_redaction_enabled"):
        return True
    name = str(project.name)
    # A project without a workspace reads the default workspace (see pii_settings).
    try:
        settings = get_pii_settings_for_projects(
            {(name, trace_type) for trace_type, _label in PROJECT_TYPES},
            str(project.organization_id),
            project.workspace_id,
        )
    except Exception as exc:  # noqa: BLE001 - any lookup failure redacts
        logger.warning("pii_settings_lookup_failed", error_type=type(exc).__name__)
        return True
    return bool(settings.get(name, True))


def scrub_pii_in_span_rows(rows: list[dict]) -> None:
    """Redact PII in place in ``ObservationSpan`` field dicts before they are stored.

    Each row's ``project`` is the resolved ``Project``; rows of a project that
    redacts (``project_pii_redaction_enabled``) are scrubbed, strictly. Only the
    typed structural fields (``_SPAN_ROW_STRUCTURAL_FIELDS``) and the choice
    fields (``_SPAN_ROW_CHOICE_FIELDS``), once checked, are kept as sent:

    * ``span_attributes``, ``resource_attributes`` and ``span_events`` through the
      batch ingestion scrubber (content keys of the attributes, every attribute
      value of each event), as the OTLP paths scrub them; the other values of
      each event are scrubbed too, and an entry of ``span_events`` that is not an
      event is scrubbed whole;
    * the adapter keys of ``span_attributes`` (``_ADAPTER_CONTENT_KEY_PREFIXES``),
      as the OTLP path scrubs them;
    * ``eval_attributes``, the legacy copy reads fall back to, by both rules;
    * the end user's ids in those attributes, and the span id of each link
      stored there under ``fi.otel.links`` by the rule for ``id`` below, with
      the keyed tokens the OTLP paths give them (``_scrub_keyed_ids``); a
      link's trace id is kept, as a span's trace id is;
    * the ids (``_SPAN_ROW_ID_FIELDS``) with keyed tokens: each detected value
      becomes ``<ENTITY:digest>``, an HMAC keyed by the project, so the same id
      gets the same token across requests and different ids different tokens;
      an id those tokens would make longer than its column becomes one keyed
      token over the whole id instead of being cut. An id or parent id written
      as OTel writes one (``_is_otel_hex_id``) is kept, as the OTLP paths keep
      it;
    * every other field whole, as the Langfuse upsert scrubs input, output and
      metadata, including the model and provider names and a field this module
      does not name. Text that scrubbing changed is cut to its column's length.

    A string that is wholly one base64 data URI of media (an inline image) keeps
    its payload; only its type and parameters are scanned.

    Raises ``SpanFieldValueError``, before anything is scrubbed, when a choice
    field of such a row holds a value outside its choices, and its subclass
    ``SpanIdCollisionError`` when two different ids of *rows* would be stored as
    the same value. Raises ``PIIScrubError`` when the engines are unavailable or
    a value cannot be scrubbed. In each case the caller must store none of the
    rows; no error ever carries a value.
    """
    decisions: dict = {}
    targets: list[dict] = []
    for row in rows:
        project = row["project"]
        if project.pk not in decisions:
            decisions[project.pk] = project_pii_redaction_enabled(project)
        if decisions[project.pk]:
            targets.append(row)
    if not targets:
        return
    for row in targets:
        _check_choice_fields(row)
    sent = [_sent_ids(row) for row in rows]
    try:
        # The batch scrubber groups by project name; the project id stands in for
        # it, so each project keeps its own results.
        views = []
        for row in targets:
            view: dict[str, Any] = {
                key: row.get(name) for name, key, _ in _SPAN_ROW_BATCH_FIELDS
            }
            view["project_name"] = str(row["project"].pk)
            views.append(view)
        # Raises when the engines are unavailable, before any value below is
        # scrubbed: the single-value scrubbers would return it unchanged.
        scrub_pii_in_span_batch(views, {view["project_name"]: True for view in views})
        for row, view in zip(targets, views, strict=True):
            sign = _id_signer(row["project"].pk)
            for field, value in list(row.items()):
                if value is not None:
                    row[field] = _scrub_row_field(field, value, view, sign)
    except PIIScrubError:
        raise
    except Exception as exc:  # noqa: BLE001 - a value that fails is never stored
        # `from None`: the original exception's text can quote the value.
        raise PIIScrubError(
            f"PII redaction failed ({type(exc).__name__}); the value is not stored."
        ) from None
    _check_id_collisions(rows, sent)


# Fields of a converted OTLP span that bulk create scrubs (``_scrub_row_field``).
# Conversion takes the ids from the span, which the scrub before it does not
# reach, and the others from attributes that scrub already scrubbed whole
# (``pii_scrubber._is_column_source_key``); scrubbing them again changes nothing
# and keeps a column safe if conversion reads a key that list misses.
_CONVERTED_ID_FIELDS = ("id", "parent_span_id")
_CONVERTED_TEXT_FIELDS = (
    "model",
    "provider",
    "operation_name",
    "model_parameters",
    "tags",
)
# The end user's fields conversion fills from ``_END_USER_ID_ATTRIBUTES``.
_END_USER_ID_FIELDS = (
    ("user_id", SpanAttributes.USER_ID),
    ("user_id_hash", SpanAttributes.USER_ID_HASH),
)


def _scrub_converted_keyed_ids(parsed: dict, sign: Callable[[str], str]) -> None:
    """Give the keyed tokens of *sign*'s project to the end user's ids where
    conversion stored them, in the span's attributes (and their legacy copy) and
    in the end user it built, whose id is derived from its ``user_id``, and to
    the span id of each link conversion stored in those attributes
    (``_scrub_keyed_ids``), so a link names a span whose own id holds a token by
    that token. The end user's metadata was scrubbed before conversion
    (``user.metadata``)."""
    row = parsed["observation_span"]
    attributes = row.get("span_attributes")
    if isinstance(attributes, dict):
        scrubbed = _scrub_keyed_ids(attributes, sign)
        legacy = row.get("eval_attributes")
        row["span_attributes"] = scrubbed
        if legacy is attributes:
            row["eval_attributes"] = scrubbed
        elif isinstance(legacy, dict):
            row["eval_attributes"] = _scrub_keyed_ids(legacy, sign)
    end_user = parsed.get("end_user")
    if not isinstance(end_user, dict):
        return
    for field, key in _END_USER_ID_FIELDS:
        if end_user.get(field) is not None:
            end_user[field] = _scrub_end_user_id(key, end_user[field], sign)


# A span or trace id as OTel writes it: 16 or 32 hex digits and nothing else.
_OTEL_HEX_ID = re.compile(r"[0-9a-fA-F]{16}|[0-9a-fA-F]{32}")


def _is_otel_hex_id(field: str, value: object) -> bool:
    """Whether *value* of *field* is one of ``_CONVERTED_ID_FIELDS`` written as
    OTel writes an id (``_OTEL_HEX_ID``), with at least one letter among its
    digits. Such an id is stored as sent on the single-span, batch and bulk paths
    alike: it holds no text, and the analyser could only read its digits as a
    number (a card number that passes the checksum). An id of decimal digits
    only could be a card number, so it is scanned like any other id. A link's
    span id is checked as an ``id`` (``_scrub_link_id``)."""
    return (
        field in _CONVERTED_ID_FIELDS
        and isinstance(value, str)
        and _OTEL_HEX_ID.fullmatch(value) is not None
        and not value.isdigit()
    )


def _cut_converted_text(row: dict) -> None:
    """Cut each text of ``_CONVERTED_TEXT_FIELDS`` in *row* that is longer than
    its column to the column's length. The attribute scrub before conversion may
    already have put a token longer than the value it replaced there; scrubbed
    again, such text does not change, so ``_scrub_whole`` does not cut it."""
    for field in _CONVERTED_TEXT_FIELDS:
        value: object = row.get(field)
        limit = _column_length(field)
        if isinstance(value, str) and limit is not None and len(value) > limit:
            row[field] = value[:limit]


def _scrub_converted_attributes(row: dict, cache: ScrubCache | None) -> None:
    """Scrub whole, again, the values of the span's attributes (and of their
    legacy copy) that a column is read from (``scrub_column_source_values``).
    Conversion can write such a key from one the scrub before it did not treat
    as a column's source; the stored attribute then still holds what its column
    holds."""
    attributes = row.get("span_attributes")
    legacy = row.get("eval_attributes")
    if isinstance(attributes, dict):
        scrubbed = scrub_column_source_values(attributes, cache=cache)
        row["span_attributes"] = scrubbed
        if legacy is attributes:
            row["eval_attributes"] = scrubbed
    if isinstance(legacy, dict) and legacy is not attributes:
        row["eval_attributes"] = scrub_column_source_values(legacy, cache=cache)


def scrub_converted_otel_span(parsed: dict, cache: ScrubCache | None = None) -> None:
    """Scrub, in place, what conversion of a span of a redacting project filled
    from values the scrub before it does not reach, by bulk create's rule:
    ``_CONVERTED_TEXT_FIELDS`` whole, and ``_CONVERTED_ID_FIELDS`` with the keyed
    tokens of the span's project that bulk create gives them, so a child still
    names its parent, whichever path stored either. An id written as OTel writes
    one (``_is_otel_hex_id``) is kept as sent. Each text of
    ``_CONVERTED_TEXT_FIELDS`` is then cut to its column's length
    (``_cut_converted_text``), and the attributes those fields are read from are
    scrubbed whole again (``_scrub_converted_attributes``). The end user's ids,
    and the span id of each link stored under ``fi.otel.links`` by the rule for
    ``id``, get keyed tokens of the same project
    (``_scrub_converted_keyed_ids``), so a link to a span whose id holds a token
    names it by that token. *parsed* is the converter's result; the single-span
    and batch paths both call this, so the same span is stored the same way by
    either. Whole-value results are kept in *cache* when one is given.

    Raises ``PIIScrubError`` when the engines are unavailable or a value cannot be
    scrubbed; the caller must then not store the span. No error carries a value.
    """
    require_engines()
    row = parsed["observation_span"]
    sign = _id_signer(row["project"].pk)
    try:
        for field in (*_CONVERTED_ID_FIELDS, *_CONVERTED_TEXT_FIELDS):
            value: object = row.get(field)
            if value is not None and not _is_otel_hex_id(field, value):
                row[field] = _scrub_row_field(field, value, {}, sign, cache)
        _cut_converted_text(row)
        _scrub_converted_attributes(row, cache)
        _scrub_converted_keyed_ids(parsed, sign)
    except PIIScrubError:
        raise
    except Exception as exc:  # noqa: BLE001 - a value that fails is never stored
        # `from None`: the original exception's text can quote the value.
        raise PIIScrubError(
            f"PII redaction failed ({type(exc).__name__}); the value is not stored."
        ) from None


def scrub_converted_otel_spans(
    spans: list,
    parsed: list,
    pii_settings: dict[str, bool],
    caches: dict[str, ScrubCache] | None = None,
) -> None:
    """For batch OTLP ingestion: ``scrub_converted_otel_span`` for each converted
    span in *parsed*, in the order of *spans*, whose project redacts by
    *pii_settings*, with the batch's scrub results of its project from
    *caches*."""
    for span, result in zip(spans, parsed, strict=True):
        name = _project_name(span) if isinstance(span, dict) else None
        if name is not None and pii_settings.get(name, False):
            scrub_converted_otel_span(result, _batch_cache(caches, name))


def _trace_by_id(trace_id) -> Trace | None:
    """The Trace row with this id, read from the primary, or None.

    The row is found by id alone, whichever project owns it, and a
    soft-deleted row is included: it still holds its id.
    """
    return Trace.all_objects.using("default").filter(id=trace_id).first()


def _refuse_out_of_scope(trace: Trace | None, project) -> None:
    """Raise unless ``trace`` is absent, or live and owned by ``project``.

    Ownership is checked first: the caller sees the message, so a deleted
    trace of another project must read like a live one of another project.
    """
    if trace is None:
        return
    if trace.project_id != project.id:
        raise ValueError("Trace does not belong to the resolved project")
    if trace.deleted:
        raise ValueError("Trace is deleted")


def prepare_otel_span(
    data: Any,
    organization_id: UUID | str,
    user_id: UUID | str | None,
    workspace_id: UUID | str | None = None,
    *,
    pii_scrubbed: bool = False,
) -> dict:
    """*data*, one span, converted and, for a redacting project, scrubbed: what
    ``store_otel_span`` stores. Writes no trace, span or end user, so a caller
    with several spans can prepare all of them before storing any. Conversion
    resolves the project, creating it when the name is new. Raises as
    ``scrub_pii_in_otel_spans``, conversion and ``scrub_converted_otel_span`` do.
    """
    if not pii_scrubbed:
        scrub_pii_in_otel_spans([data], organization_id, workspace_id)
    redacting = _redacts(data, organization_id, workspace_id)
    parsed_data: dict = convert_otel_span_to_observation_span(
        data, organization_id, user_id, workspace_id
    )
    if redacting:
        scrub_converted_otel_span(parsed_data)
    return parsed_data


def create_single_otel_span(
    data: Any,
    organization_id: UUID | str,
    user_id: UUID | str | None,
    workspace_id: UUID | str | None = None,
    *,
    pii_scrubbed: bool = False,
):
    parsed_data = prepare_otel_span(
        data, organization_id, user_id, workspace_id, pii_scrubbed=pii_scrubbed
    )
    return store_otel_span(parsed_data, organization_id)


def store_otel_span(parsed_data: dict, organization_id: UUID | str):
    """Store a span ``prepare_otel_span`` returned: its trace, the span, and the
    end user and session it names."""
    _refuse_out_of_scope(_trace_by_id(parsed_data["trace"]), parsed_data["project"])

    try:
        trace = Trace.objects.using("default").get(
            id=parsed_data["trace"], project=parsed_data["project"]
        )
    except Trace.DoesNotExist:
        try:
            # all_objects: a deleted row with this id is returned (and refused
            # below) instead of failing the create on its primary key.
            trace, created = Trace.all_objects.using("default").get_or_create(
                id=parsed_data["trace"],
                defaults={
                    "project": parsed_data["project"],
                    **(
                        {"project_version": parsed_data["project_version"]}
                        if parsed_data["project_type"] == "experiment"
                        else {}
                    ),
                },
            )

        except Exception as e:
            logger.exception(f"{e}")
            raise Exception(  # noqa: B904
                "Error creating trace while creating observation span from otel"
            )

    # get_or_create looks the id up alone: a trace another project committed,
    # or one deleted, after the check above is returned here. Refuse it before
    # a span is attached or its input, output or session are written.
    _refuse_out_of_scope(trace, parsed_data["project"])

    val = parsed_data["observation_span"]
    val["trace"] = trace

    # CH-derived-dimensions P3b flip: NO PG ``EndUser.get_or_create`` (the hot-path
    # round-trip is removed; DESIGN §8 drops the PG write last). Instead STAMP the
    # DETERMINISTIC end_user_id (DESIGN §3) into the span's FK COLUMN. The column is
    # ``db_constraint=False`` (migration 0080), so a bare id needs no PG ``EndUser``
    # row; it carries to the CH span via the ``s.end_user_id`` materialization.
    # ``user_id_type`` is the normalized value (``get_user_id_type``) — the SAME
    # value fed to ``deterministic_end_user_id`` and to the CH ``end_users`` row, so
    # the row's key matches its id and the §11.1a NULL→'' sentinel lines up with the
    # committed read-side remap.
    _ch_end_user = None
    if parsed_data.get("end_user"):
        end_user_data = parsed_data["end_user"]
        if (
            end_user_data.get("user_id") is not None
            and parsed_data["project"].trace_type == "observe"
        ):
            eu_id = deterministic_end_user_id(
                parsed_data["project"].id,
                organization_id,
                end_user_data["user_id"],
                end_user_data.get("user_id_type"),
            )
            val["end_user_id"] = eu_id
            _ch_end_user = CuratedEndUser(
                project_id=parsed_data["project"].id,
                end_user_id=eu_id,
                organization_id=organization_id,
                user_id=str(end_user_data["user_id"]),
                user_id_type=end_user_data.get("user_id_type"),
                user_id_hash=end_user_data.get("user_id_hash"),
                metadata=end_user_data.get("metadata", {}),
            )

    if (
        parsed_data["prompt_details"] is not None
        and val.get("observation_type", None) == "llm"
    ):
        prompt_details = parsed_data["prompt_details"]
        prompt_template_name = prompt_details.get("prompt_template_name", None)
        prompt_template_version = prompt_details.get("prompt_template_version", None)
        prompt_template_label = prompt_details.get("prompt_template_label", None)

        if prompt_template_name and prompt_template_label:
            filters: dict[str, Any] = {
                "original_template__name": prompt_template_name,
                "original_template__organization": organization_id,
                "labels__name": prompt_template_label,
            }

            if prompt_template_version:
                filters["template_version"] = prompt_template_version

            prompt_version = PromptVersion.objects.filter(**filters).first()

            if prompt_version:
                prompt_labels_ids = prompt_version.labels.through.objects.filter(
                    promptversion_id=prompt_version
                ).values_list("promptlabel_id", flat=True)
                req_label = None
                if prompt_labels_ids:
                    req_label = PromptLabel.no_workspace_objects.filter(
                        id__in=prompt_labels_ids, name=prompt_template_label
                    ).first()

                if req_label:
                    val["prompt_version"] = prompt_version
                    val["prompt_label_id"] = str(req_label.id)

    observation_span = ObservationSpan.objects.create(**val)

    if not observation_span:
        raise ValueError("observation_span is None")

    if not observation_span.project:
        raise ValueError(f"Project is None for observation_span {observation_span}")

    if not observation_span.trace:
        raise ValueError(f"Trace is None for observation_span {observation_span}")

    # Update trace with input/output from root span
    if observation_span.parent_span_id is None:
        attrs = val.get("span_attributes") or val.get("eval_attributes") or {}
        input_val = getattr(observation_span, "input", None) or attrs.get("input.value")
        output_val = getattr(observation_span, "output", None) or attrs.get(
            "output.value"
        )
        if input_val:
            trace.input = input_val
        if output_val:
            trace.output = output_val
    trace.save()

    # CH-derived-dimensions P3b flip: NO PG ``TraceSession.get/create``. STAMP the
    # DETERMINISTIC trace_session_id (DESIGN §3) onto ``trace.session_id`` (the
    # COLUMN). ``Trace.session`` is ``db_constraint=False`` (migration 0082), so a
    # bare id needs no PG ``trace_session`` row; it carries to the CH span via the
    # ``t.session_id`` materialization join AND to CH ``traces.session_id`` via
    # ``trace_writer``. The first-session-seeds-the-project's-session_config side
    # effect is preserved, but now idempotently (no PG row to signal "created"):
    # seed only when the project still has no config — fires once per project, then
    # the truthy config skips it.
    _ch_session = None
    if parsed_data["session_name"] is not None:
        ts_id = deterministic_trace_session_id(
            observation_span.project.id, parsed_data["session_name"]
        )
        trace.session_id = ts_id
        trace.save()
        _ch_session = CuratedSession(
            project_id=observation_span.project.id,
            trace_session_id=ts_id,
            external_session_id=parsed_data["session_name"],
        )

        project = observation_span.project
        if not project.session_config:
            project.session_config = get_default_project_session_config()
            project.save(update_fields=["session_config"])

    # CH25: mirror the trace into the CH `traces` table (the app-level
    # replacement for the removed PeerDB CDC path that fed trace_dict). Gate on
    # the ROOT span — it carries the trace's identity + input/output, so this
    # fires ~once per trace instead of once per span. Post-commit + best-effort
    # so a CH hiccup never breaks PG ingestion.
    if observation_span.parent_span_id is None:
        from tracer.services.clickhouse.v2.trace_writer import (
            mirror_traces_to_clickhouse,
        )

        transaction.on_commit(
            lambda tid=str(trace.id): mirror_traces_to_clickhouse([tid])
        )

        # CH25 (P3b flip): mirror the curated EndUser / TraceSession into CH
        # `end_users` / `trace_sessions`, keyed by the DETERMINISTIC id stamped
        # above (_ch_end_user ~L80, _ch_session ~L165). The PG get_or_create is
        # GONE, so we pass the curated fields directly — no PG object, no PG read.
        # Gated on the ROOT span like the trace mirror so it fires ~once per trace,
        # not per span; post-commit + best-effort so a CH hiccup never breaks
        # ingestion.
        if _ch_end_user is not None or _ch_session is not None:
            from tracer.services.clickhouse.v2.curated_writer import (
                mirror_curated_dimensions_to_clickhouse,
            )

            transaction.on_commit(
                lambda eu=_ch_end_user, s=_ch_session: (
                    mirror_curated_dimensions_to_clickhouse(
                        [eu] if eu is not None else None,
                        [s] if s is not None else None,
                    )
                )
            )

    return observation_span
