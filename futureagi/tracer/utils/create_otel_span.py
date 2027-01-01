"""OTel ingestion → ObservationSpan write path.

CH25-TODO: KEEP-PG. Every ObservationSpan.objects.create() / Trace.objects.get/
create here is the Postgres source-of-truth write (D-027). Where the legacy PG
span CDC chain runs, PeerDB carries the committed row to ClickHouse. Where it
is dropped (CH25_DROP_LEGACY_CDC_CHAIN, or CH25_SPAN_DUAL_WRITE set), the span
is mirrored to ClickHouse ``spans`` after commit by
``tracer.services.clickhouse.v2.span_writer``, as the trace is by
``trace_writer``. CHSpanReader cannot be applied here.
"""

import json
import re
from collections.abc import Iterable, Iterator, Sequence
from contextlib import contextmanager
from functools import partial
from typing import Any, cast
from uuid import UUID

import structlog
from django.conf import settings
from django.core.exceptions import FieldDoesNotExist
from django.db import (
    IntegrityError,
    InterfaceError,
    OperationalError,
    models,
    transaction,
)
from django.utils.crypto import salted_hmac

from tracer.models.observation_span import ObservationSpan
from tracer.models.project import PROJECT_TYPES, Project
from tracer.models.trace import Trace
from tracer.services.clickhouse.v2.curated_writer import (
    CuratedEndUser,
    CuratedSession,
)
from tracer.services.clickhouse.v2.deterministic_id import (
    deterministic_end_user_id,
    deterministic_trace_session_id,
)
from tracer.utils import pii_scrubber
from tracer.utils.helper import get_default_project_session_config
from tracer.utils.nonfinite_floats import sanitize_nonfinite_floats
from tracer.utils.otel import SpanAttributes, convert_otel_span_to_observation_span
from tracer.utils.pii_hide_io import (
    hide_io_in_attributes,
    hide_io_in_events,
    hide_io_in_metadata,
    hide_io_in_span,
    hide_io_value,
)
from tracer.utils.pii_scrubber import (
    NESTED_KEY_MAX_DEPTH,
    IdSigner,
    PIIScrubError,
    ScrubCache,
    id_token,
    is_metadata_link_id,
    require_engines,
    scrub_column_source_values,
    scrub_pii_in_id,
    scrub_pii_in_metadata,
    scrub_pii_in_span_batch,
    scrub_pii_in_value,
    scrub_span_attributes,
)
from tracer.utils.pii_settings import (
    get_pii_settings_for_projects,
    hides_io,
    project_ingest_hides_io,
)
from tracer.utils.prompt_linking import resolve_prompt_version_and_label
from tracer.utils.semantic_conventions import get_attribute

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
    "langfuse.",
)
_ADAPTER_METADATA_KEY_PREFIXES = (
    "traceloop.association.properties",
    "langfuse.observation.metadata",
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


def _scrub_adapter_value(
    path: str, value: object, depth: int = 0, cache: ScrubCache | None = None
) -> object:
    """*value*, sent under *path*, scrubbed strictly when *path* is an adapter
    key. A dict on the way to one, as in ``{"langfuse": {"observation":
    {"input": ...}}}``, has its keys matched the same way, and a list on the way
    has each item matched under the same path; keys and order are kept. Past
    ``_ADAPTER_WALK_MAX_DEPTH`` levels, such a dict or list is scrubbed whole."""
    if _is_adapter_key(path):
        lower = path.lower()
        if lower in _ADAPTER_METADATA_KEY_PREFIXES:
            return scrub_pii_in_metadata(value, strict=True, cache=cache)
        for prefix in _ADAPTER_METADATA_KEY_PREFIXES:
            dotted = f"{prefix}."
            if lower.startswith(dotted):
                meta_suffix = path[len(dotted) :]
                if is_metadata_link_id(meta_suffix, value):
                    return value
                break
        return scrub_pii_in_value(value, strict=True, cache=cache)
    if not isinstance(value, dict | list) or not _leads_to_adapter_key(path):
        return value
    if depth >= _ADAPTER_WALK_MAX_DEPTH:
        return scrub_pii_in_value(value, strict=True, cache=cache)
    if isinstance(value, list):
        return [_scrub_adapter_value(path, item, depth + 1, cache) for item in value]
    scrub_keys = path.lower() == "langfuse" or path.lower().startswith("langfuse.")
    scrubbed: dict = {}
    next_suffix: dict[str, int] = {}
    for key, item in value.items():
        if isinstance(key, str):
            out_key = key
            if scrub_keys:
                scrubbed_key = pii_scrubber.scrub_langfuse_attribute_key(
                    f"langfuse.{key}", strict=True, cache=cache
                )
                base = scrubbed_key[len("langfuse.") :]
                if base != key:
                    suffix = next_suffix.get(base, 2)
                    out_key = base
                    while out_key in value or out_key in scrubbed:
                        out_key = f"{base}_{suffix}"
                        suffix += 1
                    next_suffix[base] = suffix
            scrubbed[out_key] = _scrub_adapter_value(
                f"{path}.{key}", item, depth + 1, cache
            )
        else:
            scrubbed[key] = item
    return scrubbed


def _scrub_adapter_keys(attributes: dict, cache: ScrubCache | None = None) -> dict:
    """*attributes* with the values of the keys named by
    ``_ADAPTER_CONTENT_KEY_PREFIXES`` scrubbed strictly, matched in any letter
    case and through nested dicts and lists, and with PII scrubbed from
    ``langfuse.*`` key names; the dict is not edited."""
    scrubbed: dict = {}
    next_suffix: dict[str, int] = {}
    for key, value in attributes.items():
        # These aliases follow the same identity rules as user.id and session.id.
        if key == "langfuse.session.id" or (
            isinstance(key, str) and key.lower() == "langfuse.user.id"
        ):
            scrubbed[key] = value
        elif isinstance(key, str):
            out_key = key
            if key.lower().startswith("langfuse."):
                base = pii_scrubber.scrub_langfuse_attribute_key(
                    key, strict=True, cache=cache
                )
                if base != key:
                    suffix = next_suffix.get(base, 2)
                    out_key = base
                    while out_key in attributes or out_key in scrubbed:
                        out_key = f"{base}_{suffix}"
                        suffix += 1
                    next_suffix[base] = suffix
            scrubbed[out_key] = _scrub_adapter_value(key, value, cache=cache)
        else:
            scrubbed[key] = value
    return scrubbed


def _scrub_adapter_content(view: dict) -> None:
    """Scrub the attributes named by ``_ADAPTER_CONTENT_KEY_PREFIXES``."""
    attributes = view["attributes"]
    if isinstance(attributes, dict):
        view["attributes"] = _scrub_adapter_keys(attributes)
    resource_attributes = view.get("resource_attributes")
    if isinstance(resource_attributes, dict):
        view["resource_attributes"] = _scrub_adapter_keys(resource_attributes)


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


def hide_io_in_otel_spans(spans: list, pii_settings: dict[str, bool]) -> None:
    """Hide, in place, the content of each span whose project is redacted in the
    ``hide_io`` mode by *pii_settings*. Called before the scrubs, which then scan
    only what is left (``pii_hide_io``)."""
    for span in spans:
        if isinstance(span, dict) and hides_io(pii_settings, _project_name(span)):
            hide_io_in_span(span)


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
        attrs: object = span.get("attributes")
        if isinstance(attrs, dict):
            span["attributes"] = _scrub_adapter_keys(attrs, cache)
        resource: object = span.get("resource")
        if isinstance(resource, dict):
            resource_attrs: object = resource.get("attributes")
            if isinstance(resource_attrs, dict):
                span["resource"] = {
                    **resource,
                    "attributes": _scrub_adapter_keys(resource_attrs, cache),
                }
        _scrub_span_fields(span, cache)
        events: object = span.get("events")
        if isinstance(events, list):
            span["events"] = [_scrub_event(entry, cache) for entry in events]
        _scrub_link_attributes(span, cache)


def _scrub_link(link: object, cache: ScrubCache | None = None) -> object:
    """*link* with its attributes scrubbed by the content-key rule bulk create
    applies to span attributes. Its ids are left for after conversion, which
    keeps a link only when both ids are hex digits and would drop one holding a
    token, and resolves the project for id redaction. The linked span's id
    then gets the rule of a span's own id (``_scrub_stored_links``),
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


def scrub_pii_in_span_views(views: list[dict], pii_settings: dict[str, bool]) -> None:
    """Redact PII in place in the span views whose project enables PII redaction.

    A view is a span in the shape the batch scrubber reads (see ``_flat_view``);
    its ``project_name`` is its key in *pii_settings*. Applies the batch scrubber,
    then scrubs the adapter attributes a span stored as sent keeps under the key
    they were sent with (``_ADAPTER_CONTENT_KEY_PREFIXES``). Raises
    ``PIIScrubError`` when a view of such a project cannot be scrubbed, and
    ``ValueError`` when its resource attributes are not an object; the caller must
    then store none of them.
    """
    if any(_unscannable(view, pii_settings) for view in views):
        raise ValueError("resource.attributes must be an object")
    scrub_pii_in_span_batch(views, pii_settings)
    for view in views:
        if pii_settings.get(view["project_name"], False):
            _scrub_adapter_content(view)


def _redaction_settings(
    span_dicts: list[dict], organization_id: UUID | str, workspace_id: UUID | str | None
) -> dict[str, bool]:
    """Whether each project name of *span_dicts* redacts; empty when none of them
    names a project."""
    # The setting is read per name in the request's workspace, across project
    # types: any project with the name and redaction on redacts it.
    projects: set[tuple[str, str | None]] = set()
    for span in span_dicts:
        name = _project_name(span)
        if name:
            # A list or dict type could not be hashed; the type does not decide.
            kind: object = span.get("project_type")
            projects.add((name, kind if isinstance(kind, str) else None))
    if not projects:
        return {}
    return get_pii_settings_for_projects(projects, str(organization_id), workspace_id)


def scrub_pii_in_otel_spans(
    spans: object,
    organization_id: UUID | str,
    workspace_id: UUID | str | None = None,
    *,
    pricing_models: dict[int, str] | None = None,
) -> dict[str, bool]:
    """Redact spans in place and return the decisions for post-conversion scrubbing.

    If requested, keep original model names in ``pricing_models`` by span index
    for cost lookup only, never in the span that will be stored.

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
    The content of a span whose project uses the ``hide_io`` mode is hidden first.
    Raises ``SpanFieldValueError``, before anything is scrubbed, when the status
    of a span of such a project is not one of its choices, ``PIIScrubError`` when
    such a span cannot be scrubbed, and ``ValueError`` when its resource
    attributes are not an object; the caller must then store none of them. Other
    malformed payloads are left for conversion to reject.
    """
    if not isinstance(spans, list):
        return {}
    span_dicts = [span for span in spans if isinstance(span, dict)]
    pii_settings = _redaction_settings(span_dicts, organization_id, workspace_id)
    if not pii_settings:
        return {}
    views = [_flat_view(span) for span in span_dicts]
    if any(_unscannable(view, pii_settings) for view in views):
        raise ValueError("resource.attributes must be an object")
    for index, span in enumerate(spans):
        if not isinstance(span, dict):
            continue
        name = _project_name(span)
        if name is None or not pii_settings.get(name, False):
            continue
        # Conversion stores the status as sent; bulk create checks it.
        _check_choice_fields({"status": span.get("status")})
        attributes = span.get("attributes")
        if pricing_models is not None and isinstance(attributes, dict):
            model = get_attribute(attributes, "model_name")
            if isinstance(model, str):
                pricing_models[index] = model
    hide_io_in_otel_spans(spans, pii_settings)
    views = [_flat_view(span) for span in span_dicts]
    scrub_pii_in_span_views(views, pii_settings)
    for span, view in zip(span_dicts, views, strict=True):
        if pii_settings.get(view["project_name"], False):
            _scrub_event_values(view)
            _scrub_span_fields(span)
            _scrub_link_attributes(span)
    for span, view in zip(span_dicts, views, strict=True):
        _write_back(span, view)
    return pii_settings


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
#   end_user(_id)                  | kept: end user reference (uuid), unless the
#                                  | row keeps no end user (``drops_end_user``)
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
#   id, pk, parent_span_id,        | each finding becomes <ENTITY:digest> with
#   eval_id                        | an id-token secret, else <ENTITY>. Distinct
#                                  | sent ids with the same stored value refuse
#                                  | the bulk create request.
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
#                                  | adapter keys, and the end user's ids, the
#                                  | session's ids and the span id of each link
#                                  | (``fi.otel.links``, by the rule for ``id``;
#                                  | its trace id is kept) with id tokens (as on
#                                  | the OTLP paths)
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
#
# In the ``hide_io`` mode the content fields are hidden before all of this
# (``_hide_row_io``).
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
# Compare these fields before and after redaction to refuse ambiguous span ids.
_SPAN_ROW_ID_FIELDS = ("id", "pk", "parent_span_id", "eval_id")
# Shared with the collector. The project id completes the salt.
_ID_TOKEN_PURPOSE = "tracer.span-row.id-token.v1"
# The name of the one token that replaces a whole id whose tokens would make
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
# How ``_hide_row_io`` treats a row in the ``hide_io`` mode. These text fields
# name or label the span and are only scanned; an object keeps its names; a list
# column stays a list. Any field no table names is hidden whole.
_SPAN_ROW_LABEL_FIELDS = frozenset(
    {"model", "provider", "operation_name", "semconv_source", "name", "tags"}
)
_ROW_METADATA_FIELDS = frozenset({"metadata", "model_parameters"})
_SPAN_ROW_LIST_FIELDS = frozenset({"input_images", "eval_input"})


class SpanFieldValueError(ValueError):
    """A span field holds a value outside its accepted set.

    The message names the field, never the value, so the caller can answer with it.
    """


class SpanIdCollisionError(SpanFieldValueError):
    """Span ids cannot be distinguished. The check logs the rejection;
    callers can return the field-only message without logging it again.
    """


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
    if field == "metadata":
        scrubbed = scrub_pii_in_metadata(value, strict=True, cache=cache)
    else:
        scrubbed = scrub_pii_in_value(value, strict=True, cache=cache)
    if not isinstance(scrubbed, str) or scrubbed == value:
        return scrubbed
    limit = _column_length(field)
    return scrubbed if limit is None else scrubbed[:limit]


def _id_signer(project_pk: object) -> IdSigner | None:
    """Match the collector's per-project digest, or use plain tokens if unset.

    Changing the id-token secret changes future tokens. Stored ids and their
    references are not rewritten, so links across the change may not match.
    """
    secret = settings.ID_TOKEN_SECRET
    if not secret:
        return None
    salt = f"{_ID_TOKEN_PURPOSE}:{project_pk}"

    def sign(value: str) -> str:
        data = value.encode("utf-8", "surrogatepass")
        digest = salted_hmac(salt, data, secret=secret, algorithm="sha256")
        return digest.hexdigest()[:12]

    return sign


def _scrub_id(field: str, value: object, sign: IdSigner | None) -> object:
    """Redact findings in an id. Scan integers as text and other non-strings whole.

    If the redacted id would overflow its column, use one LONG_ID token instead
    of truncating it. When keyed, its digest covers the entire original id.
    """
    if isinstance(value, int) and not isinstance(value, bool):
        value = str(value)
    if not isinstance(value, str):
        return _scrub_whole(field, value)
    scrubbed = scrub_pii_in_id(value, sign)
    limit = _column_length(field)
    if limit is None or scrubbed == value or len(scrubbed) <= limit:
        return scrubbed
    return id_token(_LONG_ID_TOKEN_NAME, value, sign)


def _row_ids(row: dict) -> tuple[str, ...]:
    """Snapshot the identities in a row, including retained link targets."""
    ids = [str(row[k]) for k in _SPAN_ROW_ID_FIELDS if row.get(k) is not None]
    for field in ("span_attributes", "eval_attributes"):
        attributes = row.get(field)
        links = attributes.get(_LINKS_ATTRIBUTE) if isinstance(attributes, dict) else ()
        if isinstance(links, list):
            ids.extend(
                str(link["span_id"])
                for link in links
                if isinstance(link, dict) and link.get("span_id") is not None
            )
    return tuple(ids)


# Tokens can replace a substring as well as an entire id.
_ID_TOKEN = re.compile(r"<[A-Z][A-Z0-9_]*(?::[0-9a-f]{12})?>")
ID_REFUSAL = "Span ids must remain distinct after redaction."


def contains_id_token(value: object) -> bool:
    return isinstance(value, str) and _ID_TOKEN.search(value) is not None


def rejected_id_groups(groups: Sequence[Iterable[tuple[str, str]]]) -> set[int]:
    """Return all affected span/trace indexes, not just the second claimant.

    Each pair reflects its own project's redaction decision. Without a key,
    an unchanged id is accepted unless the sender supplied a reserved token;
    that input rule applies in both modes, independently of redaction.
    """
    if not settings.ID_TOKEN_SECRET:
        return {
            i
            for i, group in enumerate(groups)
            if any(sent != stored or contains_id_token(sent) for sent, stored in group)
        }
    owners: dict[str, str] = {}
    ambiguous: set[str] = set()
    refused: set[int] = set()
    pairs = [tuple(group) for group in groups]
    for i, group in enumerate(pairs):
        for sent, stored in group:
            if contains_id_token(sent):
                refused.add(i)
            if owners.setdefault(stored, sent) != sent:
                ambiguous.add(stored)
    if ambiguous:
        refused.update(
            i for i, group in enumerate(pairs) if any(v in ambiguous for _, v in group)
        )
    return refused


def log_span_id_collision(project_pk: object) -> None:
    """Emit a countable rejection event without any span or trace values."""
    logger.warning(
        "span_ingest_rejected",
        project_id=str(project_pk),
        reason="span_id_collision",
    )


def drops_end_user(pairs: Iterable[tuple[object, object]]) -> bool:
    """Whether a span keeps no end user, given each of its end user's ids as a
    pair of the value sent and the value stored.

    Without a key, an id redaction changed holds plain entity tokens that
    distinct users share, so such a span keeps no end user; an id redaction
    did not change keeps its end user. With a key, per-value digests keep
    distinct users distinct, and every span keeps its end user. Decided from
    the request alone, as span ids are (``rejected_id_groups``).
    """
    if settings.ID_TOKEN_SECRET:
        return False
    return any(sent != stored for sent, stored in pairs)


def log_end_user_dropped(project_pk: object) -> None:
    """Count a span stored without its end user (``drops_end_user``), without
    any span or end user values."""
    logger.warning(
        "span_end_user_dropped",
        project_id=str(project_pk),
        reason="end_user_id_redacted",
    )


def drops_session(pairs: Iterable[tuple[object, object]]) -> bool:
    """Whether a span keeps no session, given each of its session's ids as a
    pair of the value sent and the value stored.

    Without a key, an id redaction changed holds plain entity tokens that
    distinct sessions share, so such a span keeps no session; an id redaction
    did not change keeps its session. With a key, per-value digests keep
    distinct sessions distinct, and every span keeps its session. Decided from
    the request alone, as span ids are (``rejected_id_groups``).
    """
    if settings.ID_TOKEN_SECRET:
        return False
    return any(sent != stored for sent, stored in pairs)


def log_session_dropped(project_pk: object) -> None:
    """Count a span stored without its session (``drops_session``), without
    any span or session values."""
    logger.warning(
        "span_session_dropped",
        project_id=str(project_pk),
        reason="session_id_redacted",
    )


def admitted_otel_spans(parsed: list) -> list:
    """Check only eligible spans together. Keep identity snapshots request-local."""
    rejected = rejected_id_groups([result.pop("id_pairs") for result in parsed])
    for i in sorted(rejected):
        log_span_id_collision(parsed[i]["project"].pk)
    return [result for i, result in enumerate(parsed) if i not in rejected]


def is_span_pk_conflict(exc: BaseException) -> bool:
    cause = exc.__cause__ or exc
    return (
        getattr(cause, "sqlstate", None) == "23505"
        and getattr(getattr(cause, "diag", None), "constraint_name", None)
        == f"{ObservationSpan._meta.db_table}_pkey"
    )


def insert_changed_span(span: ObservationSpan) -> bool:
    """Insert a changed primary key strictly, isolating a refusal to this row."""
    try:
        with transaction.atomic(using="default"):
            ObservationSpan.objects.bulk_create([span])
    except IntegrityError as exc:
        if not is_span_pk_conflict(exc):
            raise
        log_span_id_collision(span.project_id)
        return False
    return True


def _hide_row_io(row: dict) -> None:
    """Hide, in place, the content of an ``ObservationSpan`` field dict, before it
    is scanned. The legacy copy of the attributes stays the same object when it
    was one."""
    attributes = row.get("span_attributes")
    shares_attributes = row.get("eval_attributes") is attributes
    for field, value in list(row.items()):
        if (
            value is None
            or field in _SPAN_ROW_STRUCTURAL_FIELDS
            or field in _SPAN_ROW_CHOICE_FIELDS
            or field in _SPAN_ROW_ID_FIELDS
            or field in _SPAN_ROW_LABEL_FIELDS
        ):
            continue
        if field in _ROW_METADATA_FIELDS:
            row[field] = hide_io_in_metadata(value)
        elif field == "span_events" and isinstance(value, list):
            row[field] = hide_io_in_events(value)
        elif field in _SPAN_ROW_LIST_FIELDS and isinstance(value, list):
            row[field] = []
        elif isinstance(value, dict) and (
            field == "resource_attributes" or field in _END_USER_ID_ROW_FIELDS
        ):
            row[field] = hide_io_in_attributes(value)
        else:
            row[field] = hide_io_value(value)
    if attributes is not None and shares_attributes:
        row["eval_attributes"] = row["span_attributes"]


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


def _scrub_call_logs_attribute(attributes: dict) -> dict:
    """Scrub Vapi ``call_logs`` in *attributes* using the voice-call rules."""
    if "call_logs" not in attributes or attributes["call_logs"] is None:
        return attributes
    from tracer.utils.observability_provider import scrub_call_logs

    updated = dict(attributes)
    updated["call_logs"] = scrub_call_logs(attributes["call_logs"])
    return updated


def _scrub_row_field(
    field: str,
    value: object,
    view: dict,
    sign: IdSigner | None,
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
            scrubbed = _scrub_keyed_ids(_scrub_adapter_keys(view[key]), sign)
            return _scrub_call_logs_attribute(scrubbed)
        if field == "resource_attributes":
            return _scrub_end_user_ids(_scrub_adapter_keys(view[key]), sign)
        return view[key]
    if field in _SPAN_ROW_ATTRIBUTE_FIELDS and isinstance(value, dict):
        # The legacy copy of the attributes, which reads fall back to: the same
        # rules as span_attributes.
        scrubbed = _scrub_adapter_keys(scrub_span_attributes(value, strict=True))
        return _scrub_call_logs_attribute(_scrub_keyed_ids(scrubbed, sign))
    return _scrub_whole(field, value, cache)


# Attributes conversion reads an end user's ids from. Use the span id token rule.
_END_USER_ID_ATTRIBUTES = (
    SpanAttributes.USER_ID,
    SpanAttributes.USER_ID_HASH,
    "langfuse.user.id",
)
_END_USER_ID_ATTRIBUTE_SET = frozenset(_END_USER_ID_ATTRIBUTES)


def _leads_to_end_user_id_key(path: str) -> bool:
    stem = f"{path.lower()}."
    return any(key.startswith(stem) for key in _END_USER_ID_ATTRIBUTES)


def _scrub_end_user_id(key: str, value: object, sign: IdSigner | None) -> object:
    """*value*, an end user id sent under *key*, with each detected value swapped
    for an id token (``_scrub_id``). A value nothing was found in is kept as
    it is, with its type."""
    scrubbed = _scrub_id(key, value, sign)
    return value if scrubbed == str(value) else scrubbed


def _scrub_nested_end_user_ids(
    path: str, value: object, sign: IdSigner | None, depth: int = 0
) -> object:
    lower = path.lower()
    if lower in _END_USER_ID_ATTRIBUTE_SET:
        return None if value is None else _scrub_end_user_id(lower, value, sign)
    if not isinstance(value, dict | list) or not _leads_to_end_user_id_key(path):
        return value
    if depth >= _ADAPTER_WALK_MAX_DEPTH:
        return scrub_pii_in_value(value, strict=True)
    if isinstance(value, list):
        return [
            _scrub_nested_end_user_ids(path, item, sign, depth + 1) for item in value
        ]
    return {
        key: (
            _scrub_nested_end_user_ids(f"{path}.{key}", item, sign, depth + 1)
            if isinstance(key, str)
            else item
        )
        for key, item in value.items()
    }


def _scrub_end_user_ids(attributes: dict, sign: IdSigner | None) -> dict:
    """*attributes* with the end user's id attributes scrubbed
    (``_scrub_end_user_id``), matched in any letter case and through nested
    dicts and lists; the dict is not edited."""
    return {
        key: (
            _scrub_nested_end_user_ids(key, value, sign)
            if isinstance(key, str)
            else value
        )
        for key, value in attributes.items()
    }


def _end_user_id_pairs(sent: dict, stored: dict) -> list[tuple[object, object]]:
    """Each of the end user's id attributes (``_END_USER_ID_ATTRIBUTES``) of
    *sent*, paired with its value in *stored*."""
    return [
        (value, stored.get(key))
        for key, value in sent.items()
        if isinstance(key, str)
        and key.lower() in _END_USER_ID_ATTRIBUTE_SET
        and value is not None
    ]


# Attributes conversion reads a session's id from. Use the span id token rule.
_SESSION_ID_ATTRIBUTES = (
    SpanAttributes.SESSION_ID,
    SpanAttributes.CONVERSATION_ID,
    "langfuse.session.id",
)


def _scrub_session_id(key: str, value: object, sign: IdSigner | None) -> object:
    """*value*, a session id sent under *key*, with each detected value swapped
    for an id token (``_scrub_id``). A value nothing was found in is kept as
    it is, with its type."""
    scrubbed = _scrub_id(key, value, sign)
    return value if scrubbed == str(value) else scrubbed


def _scrub_session_ids(attributes: dict, sign: IdSigner | None) -> dict:
    """*attributes* with the session's id attributes scrubbed
    (``_scrub_session_id``); the dict is not edited."""
    scrubbed = dict(attributes)
    for key in _SESSION_ID_ATTRIBUTES:
        if scrubbed.get(key) is not None:
            scrubbed[key] = _scrub_session_id(key, scrubbed[key], sign)
    return scrubbed


# The attribute dicts of a span row that hold the end user's id attributes.
_END_USER_ID_ROW_FIELDS = ("span_attributes", "eval_attributes")
# The fields of a span row that link it to an end user.
_END_USER_LINK_FIELDS = ("end_user", "end_user_id")


def _sent_end_user_ids(row: dict) -> dict[tuple[str, str], object]:
    """The end user's id attributes of *row* as sent, by field and key."""
    sent: dict[tuple[str, str], object] = {}
    for field in _END_USER_ID_ROW_FIELDS:
        attributes = row.get(field)
        if not isinstance(attributes, dict):
            continue
        for key, value in attributes.items():
            if (
                isinstance(key, str)
                and key.lower() in _END_USER_ID_ATTRIBUTE_SET
                and value is not None
            ):
                sent[(field, key)] = value
    return sent


def _drop_changed_end_user(row: dict, sent: dict[tuple[str, str], object]) -> None:
    """Unlink *row* from its end user when it keeps none (``drops_end_user``):
    *sent* holds its end user's id attributes before redaction
    (``_sent_end_user_ids``). A drop is counted only for a row that named one."""
    pairs: list[tuple[object, object]] = []
    for (field, key), value in sent.items():
        attributes = row.get(field)
        stored = attributes.get(key) if isinstance(attributes, dict) else None
        pairs.append((value, stored))
    linked = [field for field in _END_USER_LINK_FIELDS if row.get(field) is not None]
    if not linked or not drops_end_user(pairs):
        return
    for field in linked:
        row[field] = None
    log_end_user_dropped(row["project"].pk)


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


def _scrub_link_id(value: object, sign: IdSigner | None) -> object:
    """*value*, a span id of a stored link, by the rule for a span's own id
    (``_scrub_row_field``): kept when written as OTel writes one
    (``_is_otel_hex_id``), else with each detected value replaced by the same
    token the span's own id gets (``_scrub_id``).
    A value nothing was found in is kept as it is, with its type."""
    if _is_otel_hex_id("id", value):
        return value
    scrubbed = _scrub_id("id", value, sign)
    return value if scrubbed == str(value) else scrubbed


def _try_parse_json_link_container(value: str) -> list | dict | None:
    """Decode JSON text carrying a link list or object; return None otherwise."""
    stripped = value.strip()
    if not stripped or stripped[0] not in "[{":
        return None
    try:
        parsed = json.loads(stripped)
    except (ValueError, TypeError):
        return None
    return parsed if isinstance(parsed, (list, dict)) else None


def _scrub_link_ids(link: object, sign: IdSigner | None) -> object:
    """*link*, one stored link, with each id of ``_LINK_ID_KEYS`` scrubbed
    (``_scrub_link_id``); the dict is not edited. Non-dict entries (JSON
    strings, nested lists, or opaque values) are parsed when JSON-structured
    or scrubbed directly with ``_scrub_link_id``."""
    if isinstance(link, dict):
        scrubbed = dict(link)
        for key in _LINK_ID_KEYS:
            if scrubbed.get(key) is not None:
                scrubbed[key] = _scrub_link_id(scrubbed[key], sign)
        return scrubbed
    if isinstance(link, list):
        return [_scrub_link_ids(item, sign) for item in link]
    if isinstance(link, str):
        parsed = _try_parse_json_link_container(link)
        if parsed is not None:
            return json.dumps(_scrub_link_ids(parsed, sign))
        return _scrub_link_id(link, sign)
    return _scrub_link_id(link, sign) if link is not None else link


def _scrub_stored_links(attributes: dict, sign: IdSigner | None) -> dict:
    """*attributes* with each link stored under ``_LINKS_ATTRIBUTE`` scrubbed
    (``_scrub_link_ids``); neither the dict nor the list is edited. Non-list
    values (such as JSON-encoded link arrays, single dicts, or opaque strings)
    are parsed when JSON-structured or scrubbed directly so the same span-id
    redaction rule applies on every path."""
    if _LINKS_ATTRIBUTE not in attributes:
        return attributes
    links: object = attributes.get(_LINKS_ATTRIBUTE)
    if links is None:
        return attributes
    scrubbed = _scrub_link_ids(links, sign)
    return {**attributes, _LINKS_ATTRIBUTE: scrubbed}


def _scrub_keyed_ids(attributes: dict, sign: IdSigner | None) -> dict:
    """*attributes* with the end user's ids (``_scrub_end_user_ids``), the
    session's ids (``_scrub_session_ids``) and the span ids of the stored links
    (``_scrub_stored_links``) redacted using the same signer, if configured;
    the dict is not edited."""
    with_users = _scrub_end_user_ids(attributes, sign)
    with_sessions = _scrub_session_ids(with_users, sign)
    return _scrub_stored_links(with_sessions, sign)


def redact_span_id(value: object, project_pk: object) -> object:
    """Use the same project key and length rule for a span and references to it."""
    return _scrub_link_id(value, _id_signer(project_pk))


def redact_end_user_id(value: object, project_pk: object) -> object:
    """*value*, an end user id of a span of *project_pk*, as the OTLP paths and
    bulk create store it (``_scrub_end_user_id``), for a path that derives the
    end user from it. Raises ``PIIScrubError`` as ``scrub_pii_in_id`` does."""
    return _scrub_end_user_id(SpanAttributes.USER_ID, value, _id_signer(project_pk))


def redact_session_id(value: object, project_pk: object) -> object:
    """*value*, a session id of a span of *project_pk*, as the OTLP paths and
    bulk create store it (``_scrub_session_id``), for a path that derives the
    session from it. Raises ``PIIScrubError`` as ``scrub_pii_in_id`` does."""
    return _scrub_session_id(SpanAttributes.SESSION_ID, value, _id_signer(project_pk))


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


def _redacting_rows(rows: list[dict]) -> list[dict]:
    decisions: dict = {}
    targets: list[dict] = []
    for row in rows:
        project = row["project"]
        if project.pk not in decisions:
            decisions[project.pk] = project_pii_redaction_enabled(project)
        if decisions[project.pk]:
            targets.append(row)
    return targets


def _hiding_projects(rows: list[dict]) -> set:
    """The keys of the projects of *rows*, which redact, in the ``hide_io`` mode."""
    projects = {row["project"].pk: row["project"] for row in rows}
    return {pk for pk, project in projects.items() if project_ingest_hides_io(project)}


def scrub_pii_in_trace_rows(rows: list[dict]) -> None:
    targets = _redacting_rows(rows)
    if not targets:
        return
    require_engines()
    hiding = _hiding_projects(targets)
    for row in targets:
        if row["project"].pk in hiding:
            for field in ("input", "output", "error"):
                if field in row:
                    row[field] = hide_io_value(row[field])
            if row.get("metadata") is not None:
                row["metadata"] = hide_io_in_metadata(row["metadata"])
        for field in ("name", "input", "output", "metadata", "tags", "error"):
            value = row.get(field)
            if value is not None:
                if field == "metadata":
                    scrubbed = scrub_pii_in_metadata(value, strict=True)
                else:
                    scrubbed = scrub_pii_in_value(value, strict=True)
                if field == "name" and isinstance(scrubbed, str) and scrubbed != value:
                    column = cast(models.Field, Trace._meta.get_field("name"))
                    scrubbed = scrubbed[: column.max_length]
                row[field] = scrubbed


def scrub_pii_in_span_rows(rows: list[dict], *, partial: bool = False) -> set[str]:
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
    * the end user's ids, the session's ids and each ``fi.otel.links`` span id
      by the same token rules as the OTLP paths. A link's trace id is kept, as
      a span's trace id is. A row that keeps no end user (``drops_end_user``)
      is unlinked from the one it names, and the drop is counted;
    * the ids (``_SPAN_ROW_ID_FIELDS``) with ``<ENTITY:digest>`` tokens when
      signing is configured or ``<ENTITY>`` otherwise. A redacted id longer than
      its column becomes a LONG_ID token instead of being cut. An id or parent
      id written as OTel writes one (``_is_otel_hex_id``) is kept;
    * every other field whole, as the Langfuse upsert scrubs input, output and
      metadata, including the model and provider names and a field this module
      does not name. Text that scrubbing changed is cut to its column's length.

    A string that is wholly one base64 data URI of media (an inline image) keeps
    its payload; only its type and parameters are scanned.

    A row of a project in the ``hide_io`` mode has its content hidden first
    (``_hide_row_io``); the rules above then apply to what is left.

    Raises ``SpanFieldValueError``, before anything is scrubbed, when a choice
    field of such a row holds a value outside its choices, and its subclass
    ``SpanIdCollisionError`` for ambiguous identities. With ``partial=True``,
    remove just the refused rows. Return changed primary keys for strict insert.
    A scrub failure still refuses the whole request.
    """
    targets = _redacting_rows(rows)
    for row in targets:
        _check_choice_fields(row)
    sent = [_row_ids(row) for row in rows]
    sent_users = [_sent_end_user_ids(row) for row in rows]
    original_pks = [str(row.get("pk", row.get("id"))) for row in rows]
    try:
        hiding = _hiding_projects(targets)
        for row in targets:
            if row["project"].pk in hiding:
                _hide_row_io(row)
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
        if views:
            enabled = {view["project_name"]: True for view in views}
            scrub_pii_in_span_batch(views, enabled)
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
    refused = rejected_id_groups(
        [
            zip(ids, _row_ids(row), strict=True)
            for ids, row in zip(sent, rows, strict=True)
        ]
    )
    for i in sorted(refused):
        log_span_id_collision(rows[i]["project"].pk)
    if refused and not partial:
        raise SpanIdCollisionError(ID_REFUSAL)
    changed = set()
    for i, row in enumerate(rows):
        if i in refused:
            continue
        _drop_changed_end_user(row, sent_users[i])
        pk = str(row.get("pk", row.get("id")))
        if pk != original_pks[i]:
            changed.add(pk)
    if refused:
        rows[:] = [row for i, row in enumerate(rows) if i not in refused]
    return changed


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


def _scrub_converted_keyed_ids(parsed: dict, sign: IdSigner | None) -> None:
    """Apply the project's id-token rule to the end user's ids and session's
    ids where conversion stored them, in the span's attributes (and their
    legacy copy), in the end user it built and in ``session_name``, whose
    derived ids come from them, and to the span id of each link conversion
    stored in those attributes (``_scrub_keyed_ids``), so a link names a span
    whose own id holds a token by that token. The end user's metadata was
    scrubbed before conversion (``user.metadata``).

    A span that keeps no end user (``drops_end_user``: without a key, one of
    its end user's ids changed) gets no end user built (``parsed["end_user"]``
    becomes None), so none is derived, stored or linked for it; the drop is
    counted (``log_end_user_dropped``). The same rule applies to its session
    (``drops_session`` / ``log_session_dropped``): ``parsed["session_name"]``
    becomes None so no session id or curated session row is derived. Its
    attributes keep their tokens."""
    row = parsed["observation_span"]
    pairs: list[tuple[object, object]] = []
    attributes = row.get("span_attributes")
    if isinstance(attributes, dict):
        scrubbed = _scrub_keyed_ids(attributes, sign)
        pairs.extend(_end_user_id_pairs(attributes, scrubbed))
        legacy = row.get("eval_attributes")
        row["span_attributes"] = scrubbed
        if legacy is attributes:
            row["eval_attributes"] = scrubbed
        elif isinstance(legacy, dict):
            row["eval_attributes"] = _scrub_keyed_ids(legacy, sign)
            pairs.extend(_end_user_id_pairs(legacy, row["eval_attributes"]))
    resource_attributes = row.get("resource_attributes")
    if isinstance(resource_attributes, dict):
        row["resource_attributes"] = _scrub_end_user_ids(resource_attributes, sign)
    end_user = parsed.get("end_user")
    if isinstance(end_user, dict):
        for field, key in _END_USER_ID_FIELDS:
            if end_user.get(field) is not None:
                sent = end_user[field]
                end_user[field] = _scrub_end_user_id(key, sent, sign)
                pairs.append((sent, end_user[field]))
        if drops_end_user(pairs):
            parsed["end_user"] = None
            log_end_user_dropped(row["project"].pk)
    session_name = parsed.get("session_name")
    if session_name is not None:
        scrubbed_session = _scrub_session_id(
            SpanAttributes.SESSION_ID, session_name, sign
        )
        parsed["session_name"] = scrubbed_session
        # Only ``session.id`` names the session (``session_name_from_attributes``);
        # a redacted alias such as ``gen_ai.conversation.id`` keeps its token in
        # the attributes but does not drop a session it does not name.
        if drops_session([(session_name, scrubbed_session)]):
            parsed["session_name"] = None
            log_session_dropped(row["project"].pk)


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


def scrub_converted_otel_span(
    parsed: dict, cache: ScrubCache | None = None, *, hide_io: bool = False
) -> None:
    """Scrub, in place, what conversion of a span of a redacting project filled
    from values the scrub before it does not reach, by bulk create's rule:
    ``_CONVERTED_TEXT_FIELDS`` whole, and ``_CONVERTED_ID_FIELDS`` with the same
    id tokens bulk create gives them, so a child names its parent by the stored
    token, whichever path stored either. An id written as OTel writes
    one (``_is_otel_hex_id``) is kept as sent. Each text of
    ``_CONVERTED_TEXT_FIELDS`` is then cut to its column's length
    (``_cut_converted_text``), and the attributes those fields are read from are
    scrubbed whole again (``_scrub_converted_attributes``). The end user's ids,
    the session's ids and the span id of each link stored under
    ``fi.otel.links`` by the rule for ``id`` get tokens by the same rule
    (``_scrub_converted_keyed_ids``), so a link to a span whose id holds a token
    names it by that token. *parsed* is the converter's result; the single-span
    and batch paths both call this, so the same span is stored the same way by
    either. Whole-value results are kept in *cache* when one is given.
    With *hide_io*, the content columns are hidden whatever attribute conversion
    filled them from (``_hide_row_io``).

    Raises ``PIIScrubError`` when the engines are unavailable or a value cannot be
    scrubbed; the caller must then not store the span. No error carries a value.
    """
    require_engines()
    row = parsed["observation_span"]
    sign = _id_signer(row["project"].pk)
    try:
        if hide_io:
            _hide_row_io(row)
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
    """Scrub converted spans and retain sent/stored identities for admission.

    Plain admission compares each span and its references with the sent ids.
    Keyed admission compares stored ids across eligible spans only, after the
    trace ownership and deletion checks. Changed PKs require a strict insert.
    """
    for span, result in zip(spans, parsed, strict=True):
        name = _project_name(span) if isinstance(span, dict) else None
        row = result["observation_span"]
        sent = _row_ids(row)
        pk = str(row["id"])
        if name is not None and pii_settings.get(name, False):
            scrub_converted_otel_span(
                result,
                _batch_cache(caches, name),
                hide_io=hides_io(pii_settings, name),
            )
        pairs = list(zip(sent, _row_ids(row), strict=True))
        # Normalization drops non-hex links. A supplied token still refuses
        # its source span even if no link target survived conversion.
        links = span.get("links") if isinstance(span, dict) else None
        if isinstance(links, list):
            for link in links:
                if isinstance(link, dict) and contains_id_token(link.get("span_id")):
                    pairs.append((link["span_id"], link["span_id"]))
        result["id_pairs"] = pairs
        result["changed_pk"] = str(row["id"]) != pk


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
    pii_settings: dict[str, bool] | None = None,
    pricing_model: str | None = None,
) -> dict:
    """*data*, one span, converted and, for a redacting project, scrubbed: what
    ``store_otel_span`` stores. Writes no trace, span or end user, so a caller
    with several spans can prepare all of them before storing any. Conversion
    resolves the project, creating it when the name is new. Raises as
    ``scrub_pii_in_otel_spans``, conversion and ``scrub_converted_otel_span`` do.
    """
    if pii_settings is None:
        pricing_models: dict[int, str] = {}
        pii_settings = scrub_pii_in_otel_spans(
            [data], organization_id, workspace_id, pricing_models=pricing_models
        )
        pricing_model = pricing_models.get(0)
    parsed_data: dict = convert_otel_span_to_observation_span(
        data, organization_id, user_id, workspace_id, pricing_model=pricing_model
    )
    scrub_converted_otel_spans([data], [parsed_data], pii_settings)
    return parsed_data


def create_single_otel_span(
    data: Any,
    organization_id: UUID | str,
    user_id: UUID | str | None,
    workspace_id: UUID | str | None = None,
    *,
    pii_settings: dict[str, bool] | None = None,
):
    """Store one span. For pre-scrubbed data, pass the first pass's decisions."""
    from tracer.utils.gateway_zdr import (
        is_gateway_log_storage_off,
        is_gateway_otel_span,
    )

    if is_gateway_otel_span(data) and is_gateway_log_storage_off(organization_id):
        logger.info(
            "gateway_otel_spans_dropped_zdr",
            org_id=str(organization_id),
            dropped_count=1,
        )
        return None
    parsed_data = prepare_otel_span(
        data, organization_id, user_id, workspace_id, pii_settings=pii_settings
    )
    return store_otel_span(parsed_data, organization_id)


def _admit_single_span(parsed_data: dict) -> None:
    # A batch that checked this span has already consumed its identity pairs.
    if "id_pairs" in parsed_data and not admitted_otel_spans([parsed_data]):
        raise SpanIdCollisionError(ID_REFUSAL)


@contextmanager
def mirrored_otel_spans() -> Iterator[list[dict[str, Any]]]:
    """Mirror the spans ``store_otel_span`` stores in the block in one insert.

    Yields the list to pass to ``store_otel_span``. A stored span adds its
    ClickHouse row once its write commits, so a write that rolls back adds
    none. Leaving the block, by an exception too, schedules one mirror of the
    rows after commit (span_writer), skipped while the legacy CDC chain feeds
    ``spans``.
    """
    from tracer.services.clickhouse.v2 import span_writer

    span_rows: list[dict[str, Any]] = []
    try:
        yield span_rows
    finally:
        # Outside a transaction each committed store has added its row by
        # now; inside one, the rows are added at commit, before this mirror.
        if span_writer.span_dual_write_enabled() and (
            span_rows or transaction.get_connection().in_atomic_block
        ):
            transaction.on_commit(
                lambda: span_writer.mirror_spans_to_clickhouse(span_rows)
            )


def hold_projects_to_seed(parsed_spans: Iterable[dict]) -> None:
    """Take, for the caller's transaction, each project whose first session is
    among these spans. Storing one writes the project's session settings after
    its trace, and a delete takes the project before its traces: call this
    before the first span is stored, so that neither waits for the other."""
    ids = {
        parsed["project"].pk
        for parsed in parsed_spans
        if parsed.get("session_name") is not None
        and not parsed["project"].session_config
    }
    if ids:
        list(
            Project._base_manager.using("default")
            .select_for_update(no_key=True)
            .filter(pk__in=ids)
            .order_by("pk")
            .values_list("pk", flat=True)
        )


def store_otel_span(
    parsed_data: dict,
    organization_id: UUID | str,
    span_rows: list[dict[str, Any]] | None = None,
):
    """Roll back trace creation too if a changed primary key is refused.

    With ``span_rows`` (``mirrored_otel_spans``), the span's ClickHouse row is
    added to it once the write commits; without it, the span is mirrored on
    its own after commit.
    """
    from tracer.utils.gateway_zdr import (
        is_gateway_log_storage_off,
        is_gateway_otel_span,
    )

    span_payload = parsed_data.get("observation_span")
    if is_gateway_otel_span(span_payload) and is_gateway_log_storage_off(
        organization_id
    ):
        logger.info(
            "gateway_otel_spans_dropped_zdr",
            org_id=str(organization_id),
            dropped_count=1,
        )
        return None
    if not settings.ID_TOKEN_SECRET:
        _admit_single_span(parsed_data)
    if parsed_data.get("changed_pk"):
        with transaction.atomic(using="default"):
            hold_projects_to_seed([parsed_data])
            return _store_otel_span(parsed_data, organization_id, span_rows)
    return _store_otel_span(parsed_data, organization_id, span_rows)


def _store_otel_span(
    parsed_data: dict,
    organization_id: UUID | str,
    span_rows: list[dict[str, Any]] | None = None,
):
    _refuse_out_of_scope(_trace_by_id(parsed_data["trace"]), parsed_data["project"])
    _admit_single_span(parsed_data)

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

        except (OperationalError, InterfaceError):
            raise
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
            raw_hash = end_user_data.get("user_id_hash")
            raw_meta = end_user_data.get("metadata", {})
            _ch_end_user = CuratedEndUser(
                project_id=parsed_data["project"].id,
                end_user_id=eu_id,
                organization_id=organization_id,
                user_id=str(end_user_data["user_id"]),
                user_id_type=end_user_data.get("user_id_type"),
                user_id_hash=sanitize_nonfinite_floats(raw_hash),
                metadata=sanitize_nonfinite_floats(raw_meta),
            )

    if (
        parsed_data["prompt_details"] is not None
        and val.get("observation_type", None) == "llm"
    ):
        prompt_details = parsed_data["prompt_details"]
        prompt_version, req_label = resolve_prompt_version_and_label(
            organization_id,
            prompt_template_name=prompt_details.get("prompt_template_name"),
            prompt_template_version=prompt_details.get("prompt_template_version"),
            prompt_template_label=prompt_details.get("prompt_template_label"),
            workspace=getattr(parsed_data.get("project"), "workspace", None),
        )
        if prompt_version is not None:
            val["prompt_version"] = prompt_version
            if req_label is not None:
                val["prompt_label_id"] = str(req_label.id)

    val = sanitize_nonfinite_floats(val)
    try:
        observation_span = ObservationSpan.objects.create(**val)
    except IntegrityError as exc:
        if not parsed_data.get("changed_pk") or not is_span_pk_conflict(exc):
            raise
        log_span_id_collision(parsed_data["project"].pk)
        raise SpanIdCollisionError(ID_REFUSAL) from None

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
    # Whether this span gave the trace tags or a session it did not have yet.
    trace_changed = False
    span_tags = getattr(observation_span, "tags", None)
    if span_tags:
        from tracer.utils.trace_ingestion import _merge_trace_tags

        merged_tags = _merge_trace_tags(getattr(trace, "tags", None), span_tags)
        if merged_tags:
            trace_changed = merged_tags != trace.tags
            trace.tags = merged_tags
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
        trace_changed = trace_changed or str(trace.session_id) != str(ts_id)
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
    # fires ~once per trace instead of once per span — or on a child span that
    # changed the trace, which can arrive after the root was mirrored.
    # Post-commit + best-effort so a CH hiccup never breaks PG ingestion.
    is_root = observation_span.parent_span_id is None
    if is_root or trace_changed:
        from tracer.services.clickhouse.v2.trace_writer import (
            mirror_traces_to_clickhouse,
        )

        transaction.on_commit(
            lambda tid=str(trace.id): mirror_traces_to_clickhouse([tid])
        )

    if is_root:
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

    # CH25: mirror the span itself into CH `spans`, every span and not only the
    # root, as the app-level replacement for the removed PG span CDC chain.
    # Captured after the session stamp above and registered after the trace
    # mirror. Post-commit + best-effort; skipped while the legacy chain still
    # feeds `spans`. A caller's ``span_rows`` takes the row on commit instead,
    # to mirror every span of its request at once.
    from tracer.services.clickhouse.v2 import span_writer

    if span_writer.span_dual_write_enabled():
        span_row = span_writer.span_to_pg_row(observation_span, trace.session_id)
        if span_rows is None:
            transaction.on_commit(
                lambda: span_writer.mirror_spans_to_clickhouse([span_row])
            )
        else:
            transaction.on_commit(partial(span_rows.append, span_row))

    return observation_span
