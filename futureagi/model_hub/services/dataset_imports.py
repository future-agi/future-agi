"""Reviewed, bounded imports using the existing generator and Observe batch writer."""

import hashlib
import importlib.util
import json
import math
import re
from datetime import UTC, timedelta
from functools import partial
from types import SimpleNamespace
from typing import Any, NamedTuple

from django.conf import settings
from django.db import transaction
from django.db.models import Max, Q
from django.utils import timezone
from rest_framework.exceptions import (
    APIException,
    NotFound,
    PermissionDenied,
    ValidationError,
)

from accounts.omega_rate_window import Window, take, window_key
from model_hub.models.choices import CellStatus, SourceChoices
from model_hub.models.dataset_imports import DatasetImportJob, DatasetImportSource
from model_hub.models.dataset_versions import DatasetVersion
from model_hub.models.develop_dataset import Cell, Row
from model_hub.services.dataset_row_state import shown_rows
from model_hub.services.dataset_schema import (
    SchemaMismatch,
    check_added_rows,
    check_edited_cells,
)
from model_hub.services.dataset_share import require_saved_edit
from model_hub.services.dataset_updated_time import mark_dataset_updated
from model_hub.services.row_generation import (
    encode_value,
    for_dataset,
    generate_batch,
    schema_snapshot,
    valid_value,
    validate_append_config,
    validate_schema,
    writable_columns,
)
from model_hub.services.row_generation_sources import (
    generation_sources,
    selected_rows,
    validate_citations,
)
from model_hub.throttles import PlatformFeatureThrottled
from model_hub.utils.workspace_scope import (
    request_organization,
    request_workspace,
    request_workspace_filter,
    scoped_dataset_queryset,
    scoped_knowledge_base_queryset,
)
from tfc.middleware.workspace_context import (
    clear_workspace_context,
    set_workspace_context,
)
from tfc.temporal import temporal_activity

MAX_BYTES = 1_000_000
# Each preview stores up to MAX_BYTES of rows and a generated one calls a model, so
# one user may start at most PREVIEW_LIMIT previews in any PREVIEW_WINDOW_SECONDS.
PREVIEW_LIMIT = 30
PREVIEW_WINDOW_SECONDS = 600
# Previews never committed are deleted once they are this old.
PREVIEW_MAX_AGE = timedelta(hours=24)
PREVIEW_SWEEP_BATCH = 500
WRITE_BATCH = 1000


class ImportConflict(APIException):
    status_code = 409
    default_detail = "The import changed. Preview again or use a new request key."


class VersionedMatchUnavailable(APIException):
    status_code = 409
    default_detail = (
        "Matching traces into a dataset with saved versions is not available "
        "yet. Match into a dataset without versions."
    )


def version_save_available() -> bool:
    """Whether the dataset version save path a versioned match writes through
    is installed. Until it is, a match into a versioned grid is refused with a
    409 instead of failing in the worker."""
    return (
        importlib.util.find_spec("model_hub.services.dataset_version_save") is not None
    )


class ImportUnavailable(APIException):
    status_code = 503
    default_detail = "Import dispatch is unavailable. Retry with the same request key."


def _json_default(value):
    """Encode values commonly returned by database and tracing clients."""
    isoformat = getattr(value, "isoformat", None)
    if isoformat is not None:
        encoded = isoformat()
        return encoded[:-6] + "Z" if encoded.endswith("+00:00") else encoded
    return str(value)


def plain(value):
    return json.loads(json.dumps(value, default=_json_default))


def digest(value):
    return hashlib.sha256(json.dumps(plain(value), sort_keys=True).encode()).hexdigest()


def dataset_for(request, dataset_id, *, lock=False):
    if not request_workspace(request):
        raise PermissionDenied("An authorized workspace is required.")
    queryset = scoped_dataset_queryset(request)
    if lock:
        queryset = queryset.select_for_update(of=("self",))
    dataset = queryset.filter(id=dataset_id).first()
    if dataset is None:
        raise NotFound("Dataset not found")
    return dataset


def authorize_source(request, target, source):
    kind = source["kind"]
    if kind == "dataset":
        source_dataset = dataset_for(request, source["dataset_id"])
        from model_hub.services.dataset_share import access_view

        if not access_view(request, source_dataset)["me"]["perms"]["download"]:
            raise PermissionDenied("Source dataset download access is required.")
        if target is not None and source_dataset.pk == target.pk:
            raise ValidationError("Source and target datasets must differ.")
        if source.get("row_ids"):
            found = Row.no_workspace_objects.filter(
                dataset=source_dataset, deleted=False, id__in=source["row_ids"]
            ).count()
            if found != len(set(map(str, source["row_ids"]))):
                raise NotFound("Source rows not found")
        return source_dataset
    if kind in ("traces", "sessions"):
        # Sessions are read from the same Observe project as traces, so they
        # share its workspace and organization scoping.
        from tracer.models.project import Project

        project = Project.no_workspace_objects.filter(
            request_workspace_filter(request),
            organization=request_organization(request),
            id=source["project_id"],
            deleted=False,
        ).first()
        if project is None:
            raise NotFound("Project not found")
        return project
    if source.get("row_ids"):
        selected_rows(
            target, writable_columns(target), list(map(str, source["row_ids"]))
        )
    if (
        source.get("kb_id")
        and not scoped_knowledge_base_queryset(request)
        .filter(id=source["kb_id"])
        .exists()
    ):
        raise NotFound("Knowledge base not found")
    return None


def _wait_in_words(seconds):
    if seconds >= 60:
        minutes = math.ceil(seconds / 60)
        return "1 minute" if minutes == 1 else f"{minutes} minutes"
    return "1 second" if seconds == 1 else f"{seconds} seconds"


def limit_previews(user):
    """Count one preview for ``user``; refuse it with a 429 past the limit."""
    # The shared sliding window the platform-model throttles use.
    window = Window(
        window_key("dataset_import_preview", "user", str(user.pk)),
        PREVIEW_LIMIT,
        PREVIEW_WINDOW_SECONDS,
    )
    decision = take([window])
    if not decision.allowed:
        wait = decision.wait_seconds
        raise PlatformFeatureThrottled(
            "You have started too many import previews. "
            f"Try again in {_wait_in_words(wait)}.",
            wait,
        )


def generation_config(dataset, columns, source):
    description = (
        source.get("description")
        or source.get("instructions")
        or "Generate new examples like the reference rows."
    )
    config = {
        "generation_mode": "append",
        "model": source.get("model", ""),
        "num_rows": source["n"],
        "columns": [{"name": c.name, "data_type": c.data_type} for c in columns],
        "dataset": {
            "description": description,
            "instructions": source.get("instructions", ""),
        },
    }
    if source["basis"] == "rows":
        config["reference_row_ids"] = source["row_ids"]
    elif source["basis"] == "all":
        # The generator takes at most 50 reference rows; the form says that it
        # reads the first rows, up to 50.
        ids = list(
            Row.no_workspace_objects.filter(dataset=dataset, deleted=False)
            .order_by("order", "id")
            .values_list("id", flat=True)[:50]
        )
        if not ids:
            raise ValidationError(
                "Describe rows to generate or select saved reference rows."
            )
        config["reference_row_ids"] = ids
    elif source["basis"] == "description" and not source.get("description", "").strip():
        raise ValidationError("Describe the rows to generate.")
    if source["basis"] == "kb":
        config["kb_id"] = source["kb_id"]
    return for_dataset(validate_append_config(config), dataset)


def copied_rows(source_dataset, source):
    columns = writable_columns(source_dataset)
    rows = Row.no_workspace_objects.filter(
        dataset=source_dataset, deleted=False
    ).order_by("order", "id")
    if source.get("row_ids"):
        rows = rows.filter(id__in=source["row_ids"])
    ids = list(rows.values_list("id", flat=True)[:101])
    if len(ids) > 100:
        raise ValidationError("Select at most 100 rows per import batch.")
    # A failed cell holds an error, not data: its copy stays empty.
    cells = Cell.no_workspace_objects.filter(
        dataset=source_dataset, row_id__in=ids, column__in=columns, deleted=False
    ).exclude(status=CellStatus.ERROR.value)
    values = {}
    size = 0
    for row_id, column_id, value in cells.values_list(
        "row_id", "column_id", "value"
    ).iterator():
        size += len((value or "").encode())
        if size > MAX_BYTES:
            raise ValidationError("Source rows exceed the import size limit.")
        values[(row_id, column_id)] = value
    result = []
    for row_id in ids:
        record = {}
        for column in columns:
            value = values.get((row_id, column.id))
            if value is not None and column.data_type in (
                "json",
                "array",
                "boolean",
                "integer",
                "float",
            ):
                try:
                    value = json.loads(value)
                except (ValueError, TypeError):
                    raise ValidationError(
                        "Source contains an invalid typed value."
                    ) from None
            record[column.name] = value
        result.append(record)
    return result


def trace_rows(request, project, source):
    from tracer.services.clickhouse.v2 import get_reader
    from tracer.services.dataset_sources import preview_sources
    from tracer.tasks.dataset import _export_span_field_value
    from tracer.views.dataset import (
        SelectionReadTooSlow,
        _root_span_ids_for_trace_ids,
    )

    if source.get("trace_ids"):
        try:
            ids = _root_span_ids_for_trace_ids(request, source["trace_ids"], project.id)
        except SelectionReadTooSlow as exc:
            raise ValidationError(str(exc)) from None
        except ValueError:
            raise NotFound("Traces not found") from None
    else:
        preview = preview_sources(
            project,
            {"source_kind": "traces", "failures_only": False, **_window_of(source)},
            request=request,
        )
        if preview["limited"] or len(preview["items"]) > 100:
            raise ValidationError("Select at most 100 traces per batch.")
        ids = [item["span_id"] for item in preview["items"]]
    with get_reader() as reader:
        spans = reader.export_fields_by_ids(
            ids,
            {"input", "output", "trace_id", "trace_session_id"},
            project_id=str(project.id),
            org_id=str(project.organization_id),
        )
    if set(spans) != set(ids):
        raise NotFound("Traces not found")
    _check_payload(spans.values())
    from tracer.utils.media_offload import resolve_media

    # Offloaded media lands in the dataset as data URIs, never as tokens.
    spans = {id: resolve_media(spans[id], project.pk) for id in ids}
    rows = []
    for id in ids:
        span = spans[id]
        row = {
            field: _export_span_field_value(span, field)
            for field in ("input", "output")
        }
        read = span.get if isinstance(span, dict) else partial(getattr, span)
        row["trace_id"] = _plain_id(read("trace_id", None))
        row["session_id"] = _plain_id(
            read("trace_session_id", None) or read("session_id", None)
        )
        rows.append(row)
    return rows


def _plain_id(value):
    return None if value in (None, "") else str(value)


def _window_of(source):
    """The window an unpinned source reads, as preview_sources takes it
    (the newest 7 days without one)."""
    return {"window": source["window"]} if source.get("window") else {}


def _check_payload(spans):
    size = sum(
        len(str(span.get(field) or "").encode())
        for span in spans
        for field in ("input", "output")
    )
    if size > MAX_BYTES:
        raise ValidationError("Source rows exceed the import size limit.")


# One preview batch, like trace_rows and copied_rows; a commit names at most
# this many temp ids.
MAX_SESSIONS = 100
MAX_SESSION_TURNS = 1000
SESSION_FIELDS = ("session_id", "user_id", "metrics", "turns")


def session_rows(request, project, source):
    """One row per session, from the Observe session export."""
    from tracer.services.dataset_sources import preview_sources

    if source.get("session_ids"):
        ids = list(dict.fromkeys(str(value) for value in source["session_ids"]))
    else:
        preview = preview_sources(
            project,
            {"source_kind": "sessions", "failures_only": False, **_window_of(source)},
            request=request,
        )
        if preview["limited"]:
            raise ValidationError(f"Select at most {MAX_SESSIONS} sessions per batch.")
        ids = list(
            dict.fromkeys(
                item["session_id"] for item in preview["items"] if item["session_id"]
            )
        )
    if len(ids) > MAX_SESSIONS:
        raise ValidationError(f"Select at most {MAX_SESSIONS} sessions per batch.")
    if not ids:
        return []
    return _session_export(project, ids)


def _session_export(project, ids):
    """One row per session: its sent id, user, metrics and every turn, in order."""
    from tracer.services.clickhouse.v2 import get_reader
    from tracer.services.clickhouse.v2.end_user_dict_reader import resolve_user_ids
    from tracer.services.clickhouse.v2.trace_session_dict_reader import (
        resolve_session_fields,
    )
    from tracer.tasks.dataset import _export_span_field_value
    from tracer.utils.media_offload import resolve_media

    project_id = str(project.id)
    with get_reader() as reader:
        grouped: dict[str, list[Any]] = {sid: [] for sid in ids}
        for root in reader.roots_by_session_ids(ids, project_id=project_id):
            sid = str(root.trace_session_id)
            if str(root.project_id) == project_id and sid in grouped:
                grouped[sid].append(root)
        if any(not roots for roots in grouped.values()):
            raise ValidationError(
                "One or more sessions were not found in this project."
            )
        if sum(len(roots) for roots in grouped.values()) > MAX_SESSION_TURNS:
            raise ValidationError(
                f"Sessions have more than {MAX_SESSION_TURNS} turns. Select fewer."
            )
        root_ids = [str(root.id) for roots in grouped.values() for root in roots]
        spans = reader.export_fields_by_ids(
            root_ids,
            {"input", "output"},
            project_id=project_id,
            org_id=str(project.organization_id),
        )
        if set(spans) != set(root_ids):
            raise ValidationError("Session turns are unavailable. Nothing was read.")
        _check_payload(spans.values())
        aggregates = reader.aggregate_by_session_ids(ids, project_id=project_id)
        askers, aliases = reader.resolve_ids("trace_session_id_remap", ids)
    # Every id a session's spans are stored under: a merged session has several.
    stored: dict[str, list[str]] = {}
    for survivor, asked in askers.items():
        raw_ids = sorted(raw for raw, kept in aliases.items() if kept == survivor)
        for sid in asked:
            stored[sid] = raw_ids
    users = resolve_user_ids(
        {
            str(r.end_user_id)
            for roots in grouped.values()
            for r in roots
            if r.end_user_id
        }
    )
    sent = resolve_session_fields(ids, project_id=project_id)
    rows = []
    for sid in ids:
        roots = sorted(
            grouped[sid], key=lambda r: (r.start_time, str(r.trace_id), str(r.id))
        )
        user = next((str(r.end_user_id) for r in roots if r.end_user_id), None)
        turns = []
        for root in roots:
            # Offloaded media lands in the turns as data URIs, never as tokens.
            span = resolve_media(spans[str(root.id)], project.pk)
            turns.append(
                {
                    "input": _export_span_field_value(span, "input"),
                    "output": _export_span_field_value(span, "output"),
                }
            )
        rows.append(
            {
                # The session id the trace sent; a session without one keeps its own.
                "session_id": str(
                    (sent.get(sid) or {}).get("external_session_id") or sid
                ),
                # The session's own id first: the one recorded and deduped on.
                "source_session_ids": list(dict.fromkeys([sid, *stored.get(sid, [])])),
                # Every trace the row holds: a later trace import skips them.
                "source_trace_ids": list(
                    dict.fromkeys(str(root.trace_id) for root in roots)
                ),
                "user_id": users.get(user) if user else None,
                "metrics": aggregates.get(sid, {}),
                "turns": turns,
            }
        )
    return rows


TASK_TITLE_CHARS = 80


def _opening_text(value):
    """The first message a person sent, as plain text; None when there is none."""
    from tracer.services.dataset_bulk import unwrap_single_key_text_envelope

    value = unwrap_single_key_text_envelope(value)
    if isinstance(value, str):
        return value.strip() or None
    messages = value.get("messages") if isinstance(value, dict) else value
    for message in messages if isinstance(messages, list) else []:
        if (
            isinstance(message, dict)
            and message.get("role") in ("user", "human", "customer")
            and isinstance(message.get("content"), str)
        ):
            return message["content"].strip() or None
    return None


def _task_value(name, opening):
    """``title`` and ``instruction`` of a task row, both from its opening input."""
    text = _opening_text(opening)
    if name == "instruction":
        return text or opening
    title = " ".join((text or "").split())
    if len(title) > TASK_TITLE_CHARS:
        title = title[: TASK_TITLE_CHARS - 1].rstrip() + "…"
    return title or None


def _session_value(values, column, expected):
    name = column.name.lower()
    turns = values.get("turns") or []
    if name.startswith("expected"):
        if expected == "production_output" and turns:
            return turns[-1].get("output")
        return None
    if name in ("title", "instruction"):
        return _task_value(name, turns[0].get("input")) if turns else None
    if name in ("question", "prompt", "input"):
        return turns[0].get("input") if turns else None
    if name in ("response", "output"):
        return turns[-1].get("output") if turns else None
    if name in ("conversation", "source_conversation"):
        # A json column holds an object: the sheet's conversation shape.
        return {"turns": turns}
    field = {"session": "session_id", "user": "user_id"}.get(name, name)
    return values.get(field) if field in SESSION_FIELDS else None


# ---- one deduplication rule for production sources --------------------------------
#
# Every import of an Observe session or trace names its source in the row's
# metadata, whichever route wrote the row (this service, or the Observe routes
# in tracer.views.dataset):
#
#   source_session_id   the session's own id. Rows Add rows wrote before
#                       TH-16381 hold the id the trace sent instead.
#   source_trace_id     the trace of a row that holds one trace.
#   source_trace_ids    every trace of a row that holds a whole session.
#
# A dataset already holds
#
#   a session  when a row names it, under any id the session has;
#   a trace    when a row names it, or when a whole-session row written before
#              source_trace_ids existed names its session.
#
# held_sources() reads that; skip_duplicates() and the Observe bulk import
# (tracer.services.dataset_bulk) both ask it, so no route adds what another
# already added.
DEDUPE_FIELDS = {"source_session_id": "session_id", "source_trace_id": "trace_id"}
SOURCE_ID_FIELDS = ("session_id", "trace_id")
SOURCE_ID_LISTS = ("source_session_ids", "source_trace_ids")


class HeldSources(NamedTuple):
    """The sessions and traces a dataset's rows name as their source."""

    sessions: frozenset[str]
    traces: frozenset[str]
    # Sessions held by a row that lists no traces: all of their traces count.
    whole_sessions: frozenset[str]

    def holds_session(self, ids):
        return any(value in self.sessions for value in ids)

    def holds_trace(self, trace_id, session_id=None):
        return trace_id in self.traces or (
            session_id is not None and session_id in self.whole_sessions
        )


NOTHING_HELD = HeldSources(frozenset(), frozenset(), frozenset())


def held_sources(dataset, *, session_ids=(), trace_ids=()):
    """Which of these sessions and traces ``dataset`` already holds (the rule
    above). Pass a trace's session id along with it: an older whole-session
    row is found by that."""
    sessions = sorted({str(value) for value in session_ids if value})
    traces = sorted({str(value) for value in trace_ids if value})
    if dataset is None or not (sessions or traces):
        return NOTHING_HELD
    named = Q()
    if sessions:
        named |= Q(metadata__source_session_id__in=sessions)
    if traces:
        named |= Q(metadata__source_trace_id__in=traces)
        # A whole-session row lists its traces. It is found by them too: a
        # merged session's trace may carry another id than the row recorded.
        named |= Q(metadata__source_trace_ids__has_any_keys=traces)
    held_sessions: set[str] = set()
    held_traces: set[str] = set()
    whole: set[str] = set()
    for metadata in (
        Row.no_workspace_objects.filter(named, dataset=dataset, deleted=False)
        .values_list("metadata", flat=True)
        .iterator()
    ):
        if not isinstance(metadata, dict):
            continue
        session_id = _plain_id(metadata.get("source_session_id"))
        trace_id = _plain_id(metadata.get("source_trace_id"))
        listed = metadata.get("source_trace_ids")
        context = metadata.get("source_context")
        if isinstance(context, dict) and context.get("kind") == "span":
            # One span of a trace is neither the trace nor its session.
            continue
        if session_id:
            held_sessions.add(session_id)
        if trace_id:
            held_traces.add(trace_id)
        elif isinstance(listed, list):
            held_traces.update(str(value) for value in listed if value)
        elif session_id:
            whole.add(session_id)
    return HeldSources(
        frozenset(held_sessions), frozenset(held_traces), frozenset(whole)
    )


def source_items(raw_rows, mapped_rows, kind):
    """Preview items; a session or trace row also carries its session_id / trace_id,
    and a session row the ids its spans are stored under and its traces."""
    items = []
    for index, (raw, cells) in enumerate(zip(raw_rows, mapped_rows, strict=True)):
        item = {"temp_id": str(index), "status": "new", "cells": cells}
        if kind in ("sessions", "traces") and isinstance(raw, dict):
            for field in SOURCE_ID_FIELDS:
                value = _plain_id(raw.get(field))
                if value:
                    item[field] = value
            if kind == "sessions":
                for field in SOURCE_ID_LISTS:
                    if raw.get(field):
                        item[field] = [str(value) for value in raw[field]]
        items.append(item)
    return items


def source_metadata(item):
    """Row metadata naming the session / trace a row was imported from."""
    metadata: dict[str, Any] = {
        f"source_{field}": item[field] for field in SOURCE_ID_FIELDS if item.get(field)
    }
    if item.get("source_session_ids"):
        # The session's own id, as a new dataset from Observe records it; the
        # id the trace sent stays in the session_id cell.
        metadata["source_session_id"] = item["source_session_ids"][0]
    if item.get("source_trace_ids"):
        metadata["source_trace_ids"] = list(item["source_trace_ids"])
    if metadata:
        # No user metadata: keeps provenance out of the row's user fields.
        metadata["metadata"] = {}
    return metadata


def _session_ids_of(item):
    """Every id a row may hold the item's session under: its own ids, and the
    id the trace sent (an import before TH-16381 recorded that one)."""
    ids = [item.get("session_id"), *(item.get("source_session_ids") or [])]
    return [value for value in ids if value]


def skip_duplicates(dataset, items, dedupe):
    """(kept, skipped): drop items whose session / trace the dataset already holds,
    whichever import added it, or that repeat one earlier in the batch."""
    field = DEDUPE_FIELDS.get(dedupe)
    if field is None:
        return list(items), []
    by_session = field == "session_id"
    held = held_sources(
        dataset,
        session_ids=[value for item in items for value in _session_ids_of(item)],
        trace_ids=[] if by_session else [item.get("trace_id") for item in items],
    )
    kept, skipped, seen = [], [], set()
    for item in items:
        if by_session:
            ids = _session_ids_of(item)
            duplicate = held.holds_session(ids)
        else:
            ids = [item["trace_id"]] if item.get("trace_id") else []
            duplicate = bool(ids) and held.holds_trace(
                ids[0], (item.get("source_session_ids") or [item.get("session_id")])[0]
            )
        if duplicate or any(value in seen for value in ids):
            skipped.append({"temp_id": item["temp_id"], field: item.get(field)})
            continue
        seen.update(ids)
        kept.append(item)
    return kept, skipped


OUTPUT_TEXT_ENVELOPE_KEYS = frozenset(
    {"output", "response", "answer", "text", "content"}
)


def _is_output_column(name: str) -> bool:
    lowered = name.lower()
    return lowered in ("response", "output", "answer") or lowered.startswith("expected")


def unwrap_text(value: object, column_name: str) -> object:
    """Return the inner string for a single-key text envelope matching column_name."""
    if _is_output_column(column_name):
        if isinstance(value, dict) and len(value) == 1:
            ((key, inner),) = value.items()
            if (
                isinstance(key, str)
                and key.lower() in OUTPUT_TEXT_ENVELOPE_KEYS
                and isinstance(inner, str)
            ):
                return inner
        return value
    from tracer.services.dataset_bulk import unwrap_single_key_text_envelope

    return unwrap_single_key_text_envelope(value)


# Every other source is a prompt, an evaluation or a step that fills its column.
PLAIN_COLUMN = SourceChoices.OTHERS.value


def map_rows(rows, columns, data):
    mapping = {item["target"]: item["from"] for item in data.get("mapping", [])}
    if len(mapping) != len(data.get("mapping", [])) or set(mapping) - {
        c.name for c in columns
    }:
        raise ValidationError("Mapping must name distinct existing target columns.")
    result = []
    for values in rows:
        record = {}
        for column in columns:
            rule = mapping.get(column.name)
            if rule and rule.get("empty"):
                value = None
            elif rule:
                if rule["field"] not in values:
                    raise ValidationError("Mapping source field not found.")
                value = values[rule["field"]]
            elif (
                data["source"]["kind"] in ("traces", "sessions")
                and getattr(column, "source", PLAIN_COLUMN) != PLAIN_COLUMN
            ):
                # A production value here would pass for the column's own result.
                value = None
            elif data["source"]["kind"] == "traces":
                field = {
                    "question": "input",
                    "prompt": "input",
                    "input": "input",
                    "response": "output",
                    "output": "output",
                    "trace_id": "trace_id",
                    "session_id": "session_id",
                }.get(column.name.lower())
                if column.name.lower().startswith("expected"):
                    field = (
                        "output" if data["expected"] == "production_output" else None
                    )
                value = values.get(field)
                if column.name.lower() in ("title", "instruction"):
                    value = _task_value(column.name.lower(), values.get("input"))
            elif data["source"]["kind"] == "sessions":
                value = _session_value(values, column, data["expected"])
            else:
                value = values.get(column.name)
            # Source clients may return native dates, decimals, and UUIDs;
            # normalize them before validation and before storing preview JSON.
            if value is not None:
                value = plain(value)
            if value is not None and not valid_value(value, column.data_type):
                if column.data_type == "text" and data["source"]["kind"] in (
                    "traces",
                    "sessions",
                ):
                    unwrapped = unwrap_text(value, column.name)
                    value = (
                        unwrapped
                        if isinstance(unwrapped, str)
                        else json.dumps(
                            unwrapped, ensure_ascii=False, default=_json_default
                        )
                    )
                else:
                    raise ValidationError(
                        f'Value does not match column "{column.name}".'
                    )
            record[column.name] = value
        result.append(record)
    if len(json.dumps(result, ensure_ascii=False).encode()) > MAX_BYTES:
        raise ValidationError("Rows exceed the import size limit.")
    return result


# ---- match_rows: attach traces to rows that already exist --------------------------

BASIS = ["description", "rows", "all", "kb"]
MATCH_MAX_ITEMS = 5000
# Roots per content read: their span and trace ids are part of the statement text,
# which ClickHouse limits in size.
MATCH_READ_BATCH = 1000
MATCH_MAX_ROWS = 10000
MATCH_LISTED = 50
MATCH_WINDOWS = {
    "24h": timedelta(hours=24),
    "7d": timedelta(days=7),
    "30d": timedelta(days=30),
}
TRACE_FIELDS = ("input", "output", "trace_id", "span_id", "session_id", "metadata")


def _condition_holds(condition, metadata):
    found = metadata.get(condition["key"])
    found = "" if found is None else str(found)
    wanted = condition.get("value", "")
    if condition["op"] == "=":
        return found == wanted
    if condition["op"] == "≠":
        return found != wanted
    return wanted in found


def _utc(value):
    """ClickHouse hands back UTC datetimes without a timezone."""
    return value if value.tzinfo else value.replace(tzinfo=UTC)


def trace_match_items(request, project, source, *, sides=("input", "output")):
    """The root span of each trace the source selects: ids, metadata, session and
    the ``sides`` of its content the caller uses.

    The project's own roots are listed by id first and only those spans are then
    read, all within one wall. A source that selects more than MATCH_MAX_ITEMS
    traces is refused, never cut short."""
    from tracer.services.clickhouse.read_budget import (
        ReadDeadline,
        is_read_budget_error,
    )
    from tracer.services.clickhouse.v2 import reader_with_server_cap

    filters = source.get("filters") or {}
    # These select the rows, so child spans are never grouped. An update can give
    # a root a parent; the content read below sees that and drops it. The rest is
    # checked on the newest version only: filtered earlier, a deleted or changed
    # span would come back as an older version.
    keys = ["project_id = %(project)s", "parent_span_id = ''"]
    newest = ["root_deleted = 0", "root_org = toUUID(%(org)s)"]
    params: dict[str, Any] = {
        "project": str(project.id),
        "org": str(project.organization_id),
        "limit": MATCH_MAX_ITEMS + 1,
    }
    if source.get("trace_ids"):
        keys.append("trace_id IN %(trace_ids)s")
        params["trace_ids"] = tuple(str(value) for value in source["trace_ids"])
    else:
        since = timezone.now() - MATCH_WINDOWS[filters.get("window", "7d")]
        params["since"] = since.astimezone(UTC).strftime("%Y-%m-%d %H:%M:%S.%f")
        bound = "toDateTime64(%(since)s, 6, 'UTC')"
        keys.append(f"toDate(start_time) >= toDate({bound})")
        keys.append(f"toStartOfHour(start_time) >= toStartOfHour({bound})")
        newest.append(f"root_start >= {bound}")
    if source.get("project_version"):
        newest.append("root_project_version = toUUID(%(version)s)")
        params["version"] = str(source["project_version"])
    sql = (
        "SELECT id, trace_id, toString(root_session), root_start FROM ("
        " SELECT id, trace_id,"
        # A tuple keeps a newest NULL: argMax skips NULL values themselves.
        " argMax(tuple(trace_session_id), _version).1 AS root_session,"
        " argMax(tuple(project_version_id), _version).1 AS root_project_version,"
        " argMax(tuple(org_id), _version).1 AS root_org,"
        " argMax(start_time, _version) AS root_start,"
        " argMax(is_deleted, _version) AS root_deleted"
        f" FROM spans WHERE {' AND '.join(keys)} GROUP BY trace_id, id"
        f") WHERE {' AND '.join(newest)}"
        " ORDER BY root_start, id LIMIT %(limit)s"
    )
    deadline = ReadDeadline.start(
        getattr(settings, "INTERACTIVE_READ_DEFAULT_WALL_MS", 30_000)
    )
    spans: dict[tuple[str, str], Any] = {}
    try:
        with reader_with_server_cap(deadline.remaining_ms()) as reader:
            roots = reader._client.query(
                sql,
                parameters=params,
                settings={"max_bytes_before_external_group_by": 512 * 1024 * 1024},
            ).result_rows
        if len(roots) > MATCH_MAX_ITEMS:
            raise ValidationError(
                f"More than {MATCH_MAX_ITEMS} traces match. Narrow the window or "
                "the filters."
            )
        for start in range(0, len(roots), MATCH_READ_BATCH):
            batch = roots[start : start + MATCH_READ_BATCH]
            with reader_with_server_cap(deadline.remaining_ms()) as reader:
                found = reader.list_by_ids(
                    [str(root[0]) for root in batch],
                    project_id=params["project"],
                    org_id=params["org"],
                    trace_ids=[str(root[1]) for root in batch],
                    # Roots are in start order, so a batch spans few partitions.
                    start_window=(_utc(batch[0][3]), _utc(batch[-1][3])),
                    include_heavy=False,
                    dedup_via_limit_by=True,
                    columns=["id", "trace_id", "parent_span_id", "metadata", *sides],
                )
            for span in found:
                spans[(str(span["trace_id"]), str(span["id"]))] = span
    except Exception as exc:
        if not is_read_budget_error(exc):
            raise
        raise ValidationError(
            "The traces took too long to read. Narrow the window or select fewer "
            "traces and try again."
        ) from exc
    items = []
    for span_id, trace_id, session_id, started in roots:
        span = spans.get((str(trace_id), str(span_id)))
        if span is None or span["parent_span_id"]:
            continue  # Deleted since its id was read, or no longer a root.
        try:
            metadata = json.loads(span["metadata"]) if span["metadata"] else {}
        except ValueError:
            metadata = {}
        items.append(
            {
                "trace_id": str(trace_id),
                "span_id": str(span_id),
                "input": span.get("input"),
                "output": span.get("output"),
                "metadata": metadata if isinstance(metadata, dict) else {},
                "session_id": session_id
                if session_id not in (None, "", "NULL")
                else None,
                "start_time": started.isoformat(),
            }
        )
    conditions = filters.get("conditions") or []
    return [
        item
        for item in items
        if all(_condition_holds(c, item["metadata"]) for c in conditions)
    ]


def _live_rows(dataset):
    rows = list(
        Row.no_workspace_objects.filter(dataset=dataset, deleted=False).order_by(
            "order", "id"
        )[: MATCH_MAX_ROWS + 1]
    )
    if len(rows) > MATCH_MAX_ROWS:
        raise ValidationError(f"Matching supports at most {MATCH_MAX_ROWS} rows.")
    return rows


def _row_keys(dataset, rows, match, columns):
    """row key -> rows holding it, by the match rule."""
    keys: dict[str, list[Any]] = {}
    if match["by"] == "metadata":
        for row in rows:
            keys.setdefault(str(row.id), []).append(row)
        return keys
    column = next((c for c in columns if c.name == match["column"]), None)
    if column is None:
        raise ValidationError({"match": "The match column is not in the target."})
    values = dict(
        Cell.no_workspace_objects.filter(
            dataset=dataset, column=column, row__in=rows, deleted=False
        ).values_list("row_id", "value")
    )
    for row in rows:
        value = values.get(row.id)
        if value is not None and str(value).strip():
            keys.setdefault(str(value).strip(), []).append(row)
    return keys


def _item_key(item, match):
    if match["by"] == "metadata":
        value = item["metadata"].get(match["key"])
    elif match["by"] == "input":
        value = item["input"]
    else:
        value = item["session_id"]
    return None if value is None or not str(value).strip() else str(value).strip()


def _trace_value(item, field):
    if field == "metadata":
        return json.dumps(item["metadata"], ensure_ascii=False)
    return item.get(field)


def match_rows(dataset, columns, items, data, project):
    """Which row each trace belongs to. Never a guess: a trace whose key names no
    row, or more than one, is listed as unmatched; a row with more traces than
    ``max_trials`` keeps the latest ones and the summary counts the others."""
    match = data["match"]
    max_trials = data.get("max_trials", 1)
    rows = _live_rows(dataset)
    keys = _row_keys(dataset, rows, match, columns)
    names = {c.name: c for c in columns}
    mapping = {m["target"]: m["from"] for m in data.get("mapping", [])}
    if len(mapping) != len(data.get("mapping", [])) or set(mapping) - set(names):
        raise ValidationError("Mapping must name distinct existing target columns.")
    per_row: dict[str, list[Any]] = {}
    unmatched: list[Any] = []
    for item in sorted(items, key=lambda i: (i["start_time"], i["span_id"])):
        found = keys.get(_item_key(item, match) or "", [])
        if len(found) != 1:
            unmatched.append(item["trace_id"])
            continue
        per_row.setdefault(found[0].id, []).append(item)
    out, superseded = [], 0
    by_id = {row.id: row for row in rows}
    for index, (row_id, traces) in enumerate(per_row.items()):
        kept = traces[-max_trials:]
        superseded += len(traces) - len(kept)
        cells = {}
        for target, rule in mapping.items():
            if rule.get("empty"):
                value = None
            else:
                if rule["field"] not in TRACE_FIELDS:
                    raise ValidationError("Mapping source field not found.")
                value = _trace_value(kept[-1], rule["field"])
            kind = names[target].data_type
            if value is not None and not valid_value(value, kind):
                if kind != "text":
                    raise ValidationError(f'Value does not match column "{target}".')
                value = json.dumps(value, ensure_ascii=False, default=_json_default)
            cells[target] = value
        out.append(
            {
                "temp_id": str(index),
                "status": "match",
                "row_id": str(row_id),
                "row_label": f"Row {by_id[row_id].order + 1}",
                "cells": cells,
                "traces": [
                    {
                        "trace_id": t["trace_id"],
                        "span_id": t["span_id"],
                        "project_id": str(project.id),
                        "start_time": t["start_time"],
                    }
                    for t in kept
                ],
            }
        )
    open_rows = [row for row in rows if row.id not in per_row]
    summary = {
        "matched": len(out),
        "unmatched_rows": len(open_rows),
        "unmatched_row_ids": [str(r.id) for r in open_rows[:MATCH_LISTED]],
        "unmatched_row_labels": [
            f"Row {r.order + 1}" for r in open_rows[:MATCH_LISTED]
        ],
        "unmatched_items": {
            "count": len(unmatched),
            "listed": unmatched[:MATCH_LISTED],
        },
        "rows_with_more_than_trials": len(
            [traces for traces in per_row.values() if len(traces) > max_trials]
        ),
        "superseded_traces": superseded,
        "add": 0,
        "skip_duplicates": superseded,
        "needs_review": len(out),
        "rejected": len(unmatched),
    }
    return out, summary


def prepare_match_preview(request, dataset, project, data, source_record):
    columns = writable_columns(dataset)
    if len(columns) > 100:
        raise ValidationError("Choose a target with 1 to 100 writable columns.")
    snapshot = plain(schema_snapshot(columns))
    column_result = [
        {"id": str(c.id), "name": c.name, "data_type": c.data_type} for c in columns
    ]
    if data["estimate_only"]:
        return {"columns": column_result, "estimate": None, "supported_basis": BASIS}
    wanted = data["match"].get("column")
    if wanted and wanted not in {c.name for c in columns}:
        raise ValidationError({"match": "The match column is not in the target."})
    # Only the content the match rule or the mapping uses is read.
    used = {rule["from"].get("field") for rule in data.get("mapping", [])}
    if data["match"]["by"] == "input":
        used.add("input")
    traces = trace_match_items(
        request,
        project,
        data["source"],
        sides=tuple(side for side in ("input", "output") if side in used),
    )
    items, summary = match_rows(dataset, columns, traces, data, project)
    job = DatasetImportJob.objects.create(
        dataset=dataset,
        workspace=request_workspace(request),
        user=request.user,
        source=source_record,
        config=plain(data),
        snapshot=snapshot,
        items=items,
        total=len(items),
    )
    return {
        "preview_id": str(job.id),
        "items": items,
        "columns": column_result,
        "total": len(items),
        "summary": summary,
    }


def _trace_links(row, new_links):
    from model_hub.services.dataset_row_state import user_metadata

    have = user_metadata(row.metadata or {}).get("traces") or []
    seen = {link.get("trace_id") for link in have if isinstance(link, dict)}
    return list(have) + [link for link in new_links if link["trace_id"] not in seen]


def write_matches(request, dataset, items, columns):
    """Write each matched row's trace links and mapped cells. A versioned grid
    takes them through the version save path, like a person's edit; any other
    grid is written in place. Nothing is created or deleted."""
    from model_hub.services.dataset_row_state import user_metadata

    ids = [item["row_id"] for item in items]
    rows = {
        str(row.id): row
        for row in Row.no_workspace_objects.select_for_update().filter(
            dataset=dataset, deleted=False, id__in=ids
        )
    }
    if set(ids) - set(rows):
        raise ImportConflict()
    by_name = {c.name: c for c in columns}
    latest = (
        DatasetVersion.objects.filter(dataset=dataset)
        .order_by("-created_at", "-id")
        .first()
    )
    if latest is not None:
        if not version_save_available():
            raise VersionedMatchUnavailable()
        from model_hub.services.dataset_version_save import SaveError, save_version

        operations = []
        for item in items:
            row = rows[item["row_id"]]
            operations.append(
                {
                    "op": "set_row_metadata",
                    "row_id": item["row_id"],
                    "metadata": {"traces": _trace_links(row, item["traces"])},
                }
            )
            for name, value in item["cells"].items():
                operations.append(
                    {
                        "op": "update_cell",
                        "row_id": item["row_id"],
                        "column_id": str(by_name[name].id),
                        "value": value,
                        "source": {"kind": "trace_match"},
                    }
                )
        try:
            save_version(
                request,
                dataset.id,
                {
                    "base_version_id": latest.id,
                    "description": f"Matched traces to {len(items)} "
                    + ("row" if len(items) == 1 else "rows"),
                    "operations": operations,
                },
            )
        except SaveError as error:
            if error.status == 409:
                raise ImportConflict() from None
            if error.message == "There are no changes to save.":
                return len(items)
            raise ValidationError(
                error.message if isinstance(error.message, str) else "Save failed."
            ) from None
        return len(items)
    for item in items:
        row = rows[item["row_id"]]
        metadata = dict(row.metadata or {})
        metadata["metadata"] = {
            **user_metadata(metadata),
            "traces": _trace_links(row, item["traces"]),
        }
        row.metadata = metadata
        row.save(update_fields=["metadata"])
        for name, value in item["cells"].items():
            column = by_name[name]
            encoded = None if value is None else encode_value(value, column.data_type)
            if not Cell.no_workspace_objects.filter(row=row, column=column).update(
                value=encoded, deleted=False
            ):
                Cell.no_workspace_objects.create(
                    dataset=dataset, row=row, column=column, value=encoded
                )
    return len(items)


# ---- a new dataset as the target ------------------------------------------------------


def _new_columns(origin, source):
    """The columns a new dataset gets: the source's, or the ones named by column_map."""
    columns = writable_columns(origin)
    if any(
        c.data_type
        not in {"text", "integer", "float", "boolean", "json", "array", "datetime"}
        for c in columns
    ):
        raise ValidationError("Source contains unsupported import column types.")
    chosen = source.get("column_map")
    if chosen is None:
        return [(c, c.name) for c in columns]
    by_name = {c.name: c for c in columns}
    if set(chosen) - set(by_name):
        raise ValidationError("column_map names a column the source does not have.")
    pairs = [(by_name[name], new.strip()) for name, new in chosen.items()]
    new_names = [new for _, new in pairs]
    if not all(new_names) or len(set(new_names)) != len(new_names):
        raise ValidationError("New column names must be distinct and not empty.")
    return pairs


def _check_new_name(request, name):
    from model_hub.validators.dataset_validators import validate_dataset_name_unique

    validate_dataset_name_unique(name, request_organization(request))


def prepare_new_target_preview(request, data):
    if not request_workspace(request):
        raise PermissionDenied("An authorized workspace is required.")
    name = data["target"]["new"]["name"]
    _check_new_name(request, name)
    origin = authorize_source(request, None, data["source"])
    if data["source"]["kind"] in ("sessions", "traces"):
        return _production_new_target_preview(request, data, origin, name)
    pairs = _new_columns(origin, data["source"])
    if not pairs or len(pairs) > 100:
        raise ValidationError("Choose 1 to 100 columns to copy.")
    column_result = [{"name": new, "data_type": c.data_type} for c, new in pairs]
    v1 = {
        "name": name,
        "rows": 0,
        "columns": len(pairs),
        "note": "Imported from a dataset",
    }
    if data["estimate_only"]:
        # Match Add as new without loading cells or staging an import batch.
        row_ids = data["source"].get("row_ids")
        if row_ids:
            # authorize_source already checked every selected row.
            v1["rows"] = len(set(row_ids))
        else:
            source_rows = Row.no_workspace_objects.filter(dataset=origin, deleted=False)
            v1["rows"] = shown_rows(source_rows).count()
        return {
            "columns": column_result,
            "estimate": None,
            "supported_basis": BASIS,
            "v1": v1,
        }
    records = copied_rows(origin, data["source"])
    rows = [{new: record[c.name] for c, new in pairs} for record in records]
    items = [
        {"temp_id": str(index), "status": "new", "cells": row}
        for index, row in enumerate(rows)
    ]
    v1["rows"] = len(items)
    job = DatasetImportJob.objects.create(
        dataset=None,
        workspace=request_workspace(request),
        user=request.user,
        config=plain(data),
        snapshot=plain([(new, c.data_type) for c, new in pairs]),
        items=items,
        total=len(items),
    )
    return {
        "preview_id": str(job.id),
        "items": items,
        "columns": column_result,
        "total": len(items),
        "v1": v1,
        "summary": {
            "add": len(items),
            "skip_duplicates": 0,
            "needs_review": len(items),
            "rejected": 0,
        },
    }


PRODUCTION_NEW_COLUMNS = {
    # input / output are the first question and the last answer; conversation
    # keeps every turn in between.
    "sessions": (
        ("input", "text"),
        ("output", "text"),
        ("session_id", "text"),
        ("conversation", "json"),
    ),
    "traces": (
        ("input", "text"),
        ("output", "text"),
        ("trace_id", "text"),
        ("session_id", "text"),
    ),
}


def _production_new_target_preview(request, data, project, name):
    kind = data["source"]["kind"]
    spec = list(PRODUCTION_NEW_COLUMNS[kind])
    if data.get("expected") == "production_output":
        # The production output as the expected value needs a column to hold
        # it; map_rows fills a column named "expected…" with it.
        spec.append(("expected_output", "text"))
    v1 = {"name": name, "rows": 0, "note": f"Imported from production {kind}"}
    if data["estimate_only"]:
        v1["columns"] = len(spec)
        return {
            "columns": [{"name": n, "data_type": t} for n, t in spec],
            "estimate": None,
            "supported_basis": BASIS,
            "v1": v1,
        }
    if kind == "sessions":
        rows = session_rows(request, project, data["source"])
        if any(isinstance(row, dict) and row.get("metrics") for row in rows):
            spec.append(("metrics", "json"))
    else:
        rows = trace_rows(request, project, data["source"])
    columns = [SimpleNamespace(name=n, data_type=t) for n, t in spec]
    items = source_items(rows, map_rows(rows, columns, data), kind)
    items, skipped = skip_duplicates(None, items, data.get("dedupe"))
    v1["rows"], v1["columns"] = len(items), len(spec)
    job = DatasetImportJob.objects.create(
        dataset=None,
        workspace=request_workspace(request),
        user=request.user,
        config=plain(data),
        snapshot=plain(spec),
        items=items,
        total=len(items),
    )
    return {
        "preview_id": str(job.id),
        "items": items,
        "columns": [{"name": n, "data_type": t} for n, t in spec],
        "total": len(items),
        "v1": v1,
        **({"skipped": skipped} if skipped else {}),
        "summary": {
            "add": len(items),
            "skip_duplicates": len(skipped),
            "needs_review": len(items),
            "rejected": 0,
        },
    }


def _admit_new_dataset(request, rows):
    """The plan limits the manual create path applies to a new dataset and its rows."""
    from model_hub.views import develop_dataset as views
    from model_hub.views.utils.dataset_limit import dataset_add_refusal

    guard = views.log_and_deduct_cost_for_resource_request
    if guard is None:
        return  # type: ignore[unreachable]
    organization, workspace = request_organization(request), request_workspace(request)
    entry = guard(
        organization,
        api_call_type=views.APICallTypeChoices.DATASET_ADD.value,
        workspace=workspace,
    )
    if dataset_add_refusal(entry) is not None:
        raise PlatformFeatureThrottled(
            "The dataset limit of this plan is reached. Nothing was created.", 0
        )
    entry.status = views.APICallStatusChoices.SUCCESS.value
    entry.save()
    if rows:
        entry = guard(
            organization,
            api_call_type=views.APICallTypeChoices.ROW_ADD.value,
            config={"total_rows": rows},
            workspace=workspace,
        )
        if (
            entry is None
            or entry.status == views.APICallStatusChoices.RESOURCE_LIMIT.value
        ):
            raise PlatformFeatureThrottled(views.ROW_LIMIT_REACHED_MESSAGE, 0)
        entry.status = views.APICallStatusChoices.SUCCESS.value
        entry.save()


def _without_new_name(config):
    """A new-dataset import without the dataset's name. Nothing a preview reads
    depends on the name, so it may still change before the commit, which
    checks it again."""
    target = config.get("target") or {}
    if "new" not in target:
        return config
    new = {k: v for k, v in target["new"].items() if k != "name"}
    return {**config, "target": {**target, "new": new}}


def commit_new_target(request, data):
    """Create the dataset and write the previewed rows into it in one transaction."""
    from model_hub.views.datasets.create.blank_grid import create_blank_grid

    workspace = request_workspace(request)
    if not workspace:
        raise PermissionDenied("An authorized workspace is required.")
    with transaction.atomic():
        mine = DatasetImportJob.objects.select_for_update().filter(
            workspace=workspace, user=request.user, config__target__new__isnull=False
        )
        job = mine.filter(id=data["preview_id"]).first()
        if job is None:
            raise NotFound("Preview not found")
        fingerprint = digest(data)
        existing = mine.filter(idempotency_key=data["idempotency_key"]).first()
        if existing and (existing.pk != job.pk or existing.fingerprint != fingerprint):
            raise ImportConflict()
        if job.state != "preview":
            if job.fingerprint != fingerprint:
                raise ImportConflict()
            return describe_job(job)
        preview_data = {
            k: v
            for k, v in data.items()
            if k not in ("preview_id", "idempotency_key", "temp_ids", "edits")
        }
        preview_data["op"] = "preview"
        if _without_new_name(plain(preview_data)) != _without_new_name(job.config):
            raise ImportConflict()
        names = {name for name, _ in job.snapshot}
        selected = data.get("temp_ids", [item["temp_id"] for item in job.items])
        allowed = {item["temp_id"] for item in job.items}
        if (
            len(set(selected)) != len(selected)
            or set(selected) - allowed
            or set(data.get("edits", {})) - set(selected)
        ):
            raise ValidationError(
                "Selection contains unknown or repeated preview rows."
            )
        items = [item for item in job.items if item["temp_id"] in selected]
        for item in items:
            edits = data.get("edits", {}).get(item["temp_id"], {})
            if set(edits) - names:
                raise ValidationError("Edit contains unknown columns.")
            item["cells"].update(edits)
        name = data["target"]["new"]["name"]
        _check_new_name(request, name)
        authorize_source(request, None, job.config["source"])
        _admit_new_dataset(request, len(items))
        dataset = create_blank_grid(
            name=name,
            organization=request_organization(request),
            workspace=workspace,
            user=request.user,
            row_count=0,
            columns=[{"name": n, "type": kind} for n, kind in job.snapshot],
        )
        columns = writable_columns(dataset)
        # Validates edited values against the new columns without remapping them.
        for item in items:
            for column in columns:
                value = item["cells"].get(column.name)
                if value is not None and not valid_value(value, column.data_type):
                    raise ValidationError(
                        f'Value does not match column "{column.name}".'
                    )
        write_rows(dataset, items, columns)
        job.dataset, job.items, job.total = dataset, items, len(items)
        job.idempotency_key, job.fingerprint = data["idempotency_key"], fingerprint
        job.state, job.done, job.error = "done", len(items), None
        job.result = {
            "dataset_id": str(dataset.id),
            "dataset_name": dataset.name,
            "rows_created": len(items),
            "added": len(items),
        }
        job.save()
    return describe_job(job)


# ---- kb_refresh: add the knowledge-base passages the dataset does not cite yet -----------

KB_CITATION = re.compile(r"^kb:([0-9a-fA-F-]{36})/")


def _cited_knowledge_bases(dataset, columns):
    citation = next((c for c in columns if c.name == "citation"), None)
    if citation is None:
        return []
    found = []
    for value in Cell.no_workspace_objects.filter(
        dataset=dataset, column=citation, deleted=False
    ).values_list("value", flat=True):
        match = KB_CITATION.match(value or "")
        if match and match.group(1).lower() not in found:
            found.append(match.group(1).lower())
    return found


def refresh_rows(request, dataset, columns, source):
    kinds = {c.name: c.data_type for c in columns}
    if kinds.get("context") != "text" or kinds.get("citation") != "text":
        raise ValidationError(
            "Knowledge-base refresh needs text columns named context and citation."
        )
    kb_ids = (
        [str(source["kb_id"])]
        if source.get("kb_id")
        else _cited_knowledge_bases(dataset, columns)
    )
    if not kb_ids:
        raise ValidationError(
            "This dataset cites no knowledge base. Add rows from one first."
        )
    cited = set(
        Cell.no_workspace_objects.filter(
            dataset=dataset,
            column__name="citation",
            column__deleted=False,
            deleted=False,
        ).values_list("value", flat=True)
    )
    rows = []
    for kb_id in kb_ids:
        sources = generation_sources(request, dataset, columns, {"kb_id": kb_id})
        for passage in sources.get("passages", []):
            if passage["citation"] in cited:
                continue
            cited.add(passage["citation"])
            rows.append({"context": passage["text"], "citation": passage["citation"]})
    return rows


def prepare_preview(request, data, *, source_record=None):
    if "new" in data["target"]:
        return prepare_new_target_preview(request, data)
    dataset = dataset_for(request, data["target"]["dataset_id"])
    # The worker checks this again; here the person is told at once.
    require_saved_edit(request, dataset)
    source = data["source"]
    origin = authorize_source(request, dataset, source)
    if data.get("shape") == "match_rows":
        return prepare_match_preview(request, dataset, origin, data, source_record)
    columns = writable_columns(dataset)
    if not columns or len(columns) > 100:
        raise ValidationError("Choose a target with 1 to 100 writable columns.")
    if any(
        c.data_type
        not in {"text", "integer", "float", "boolean", "json", "array", "datetime"}
        for c in columns
    ):
        raise ValidationError("Target contains unsupported import column types.")
    column_result = [
        {"id": str(c.id), "name": c.name, "data_type": c.data_type} for c in columns
    ]
    snapshot = plain(schema_snapshot(columns))
    if data["estimate_only"]:
        return {
            "columns": column_result,
            "estimate": None,
            "supported_basis": BASIS,
        }
    if source.get("mode") == "kb_refresh":
        rows = refresh_rows(request, dataset, columns, source)
    elif source["kind"] == "generate":
        config = generation_config(dataset, columns, source)
        validate_schema(columns, config)
        sources = generation_sources(request, dataset, columns, config)
        rows = generate_batch(request, dataset, config, sources)
        validate_citations(rows, sources)
    elif source["kind"] == "dataset":
        rows = copied_rows(origin, source)
    elif source["kind"] == "sessions":
        rows = session_rows(request, origin, source)
    else:
        rows = trace_rows(request, origin, source)
    if source.get("mode") != "kb_refresh":
        mapped = map_rows(rows, columns, data)
    else:
        # Only the two columns a passage fills; every other cell stays empty.
        mapped = [{c.name: row.get(c.name) for c in columns} for row in rows]
    items = source_items(rows, mapped, source["kind"])
    items, skipped = skip_duplicates(dataset, items, data.get("dedupe"))
    job = DatasetImportJob.objects.create(
        dataset=dataset,
        workspace=request_workspace(request),
        user=request.user,
        source=source_record,
        config=plain(data),
        snapshot=snapshot,
        items=items,
        total=len(items),
    )
    return {
        "preview_id": str(job.id),
        "items": items,
        "columns": column_result,
        "total": len(items),
        **({"skipped": skipped} if skipped else {}),
        "summary": {
            "add": len(items),
            "skip_duplicates": len(skipped),
            "needs_review": len(items),
            "rejected": 0,
        },
    }


def describe_job(job):
    return {
        "job_id": str(job.id),
        "state": job.state,
        "dataset_id": str(job.dataset_id),
        "done": job.done,
        "total": job.total,
        "result": job.result,
        "error": job.error,
    }


def jobs_for(request):
    if not request_workspace(request):
        raise PermissionDenied("An authorized workspace is required.")
    return DatasetImportJob.objects.filter(
        dataset__in=scoped_dataset_queryset(request),
        workspace=request_workspace(request),
    )


def dispatch(job):
    if job.state not in ("queued", "failed"):
        return
    try:
        run_import_job.delay(str(job.id))
    except Exception:  # noqa: BLE001 - dispatch boundary; any broker failure is a retryable 503
        # The durable queued record survives a broker failure. The same commit
        # or refresh key re-dispatches it, without ever creating another batch.
        raise ImportUnavailable() from None


def commit_preview(request, data, *, dispatch_now=True):
    if "new" in data["target"]:
        return commit_new_target(request, data)
    with transaction.atomic():
        dataset = dataset_for(request, data["target"]["dataset_id"], lock=True)
        require_saved_edit(request, dataset)
        authorize_source(request, dataset, data["source"])
        # The worker writes as the person who made the preview, so only that
        # person may commit it (as commit_new_target binds the caller too).
        job = (
            jobs_for(request)
            .select_for_update()
            .filter(id=data["preview_id"], dataset=dataset, user=request.user)
            .first()
        )
        if job is None:
            raise NotFound("Preview not found")
        if (
            job.state == "preview"
            and data.get("shape") == "match_rows"
            and not version_save_available()
            and DatasetVersion.objects.filter(dataset=dataset).exists()
        ):
            raise VersionedMatchUnavailable()
        fingerprint = digest(data)
        existing = DatasetImportJob.objects.filter(
            dataset=dataset, idempotency_key=data["idempotency_key"]
        ).first()
        if existing and (existing.pk != job.pk or existing.fingerprint != fingerprint):
            raise ImportConflict()
        if job.state != "preview":
            if job.fingerprint != fingerprint:
                raise ImportConflict()
            if job.state == "failed":
                # It runs again, so a reader must not see the old failure.
                job.state, job.error = "queued", None
                job.save(update_fields=["state", "error"])
        else:
            preview_data = {
                k: v
                for k, v in data.items()
                if k not in ("preview_id", "idempotency_key", "temp_ids", "edits")
            }
            preview_data["op"] = "preview"
            if plain(preview_data) != job.config:
                raise ImportConflict()
            if plain(schema_snapshot(writable_columns(dataset))) != job.snapshot:
                raise ImportConflict()
            selected = data.get("temp_ids", [item["temp_id"] for item in job.items])
            allowed = {item["temp_id"] for item in job.items}
            if (
                len(set(selected)) != len(selected)
                or set(selected) - allowed
                or set(data.get("edits", {})) - set(selected)
            ):
                raise ValidationError(
                    "Selection contains unknown or repeated preview rows."
                )
            items = [item for item in job.items if item["temp_id"] in selected]
            columns = writable_columns(dataset)
            names = {c.name for c in columns}
            if data.get("shape") == "match_rows" and data.get("edits"):
                raise ValidationError("A match cannot be edited before import.")
            for item in items:
                edits = data.get("edits", {}).get(item["temp_id"], {})
                if set(edits) - names:
                    raise ValidationError("Edit contains unknown columns.")
                item["cells"].update(edits)
            if data.get("shape") != "match_rows":
                # Validates edited values without remapping them a second time.
                map_rows(
                    [item["cells"] for item in items],
                    columns,
                    {"source": {"kind": "dataset"}},
                )
            if data["source"].get("kb_id") and data.get("edits"):
                raise ValidationError(
                    "Grounded previews cannot be edited before import."
                )
            check_schema(dataset, items, columns, data)
            job.items, job.total = items, len(items)
            job.idempotency_key, job.fingerprint, job.state = (
                data["idempotency_key"],
                fingerprint,
                "queued",
            )
            job.save()
    if dispatch_now:
        dispatch(job)
    return describe_job(job)


def check_schema(dataset, items, columns, data):
    """Refuse the rows or matched cells the dataset's schema rejects.

    Generated rows are a model's output, which a schema does not judge.
    """
    if data["source"]["kind"] == "generate":
        return
    types = {column.name: column.data_type for column in columns}

    def stored(name, value):
        return None if value is None else encode_value(value, types[name])

    if data.get("shape") != "match_rows":
        check_added_rows(
            dataset,
            (
                {name: stored(name, value) for name, value in item["cells"].items()}
                for item in items
            ),
        )
        return
    orders = {
        str(row_id): order
        for row_id, order in Row.no_workspace_objects.filter(
            dataset=dataset, id__in=[item["row_id"] for item in items]
        ).values_list("id", "order")
    }
    check_edited_cells(
        dataset,
        (
            (orders.get(item["row_id"], 0) + 1, name, stored(name, value))
            for item in items
            for name, value in item["cells"].items()
        ),
    )


@transaction.atomic
def write_rows(dataset, items, columns):
    """Append one row per item after the dataset's last row, in one transaction."""
    from model_hub.models.develop_dataset import Dataset

    # Serialize appends to this dataset so row order never collides.
    Dataset.no_workspace_objects.select_for_update().get(id=dataset.id)
    last = Row.all_objects.filter(dataset=dataset).aggregate(last=Max("order"))["last"]
    first = 0 if last is None else last + 1
    if not items:
        return []
    rows = Row.objects.bulk_create(
        [
            Row(dataset=dataset, order=first + index, metadata=source_metadata(item))
            for index, item in enumerate(items)
        ],
        batch_size=WRITE_BATCH,
    )
    Cell.objects.bulk_create(
        [
            Cell(
                dataset=dataset,
                row=row,
                column=column,
                value=None
                if item["cells"].get(column.name) is None
                else encode_value(item["cells"][column.name], column.data_type),
            )
            for row, item in zip(rows, items, strict=True)
            for column in columns
        ],
        batch_size=WRITE_BATCH,
    )
    return rows


def execute_import_job(job_id):
    try:
        with transaction.atomic():
            job = DatasetImportJob.objects.select_related(
                "dataset__organization", "workspace", "user"
            ).get(id=job_id)
            from model_hub.models.develop_dataset import Dataset

            if job.dataset_id is None:
                raise ValidationError("Import has no dataset.")
            Dataset.no_workspace_objects.select_for_update().get(id=job.dataset_id)
            job = DatasetImportJob.objects.select_for_update().get(id=job_id)
            if job.state == "done":
                return job.result
            if job.state not in ("queued", "failed"):
                raise ValidationError("Import is not committed.")
            job_dataset = job.dataset
            if job_dataset is None:
                raise ValidationError("Import has no dataset.")
            request = SimpleNamespace(
                user=job.user,
                organization=job_dataset.organization,
                workspace=job.workspace,
            )
            set_workspace_context(
                workspace=job.workspace,
                organization=job_dataset.organization,
                user=job.user,
            )
            if not job.user.is_active or not job.user.can_write_to_workspace(
                job.workspace
            ):
                raise PermissionDenied("Workspace access revoked.")
            dataset = dataset_for(request, job.dataset_id, lock=True)
            from model_hub.services.dataset_share import access_view

            if not access_view(request, dataset)["me"]["perms"]["edit"]:
                raise PermissionDenied("Dataset edit access revoked.")
            authorize_source(request, dataset, job.config["source"])
            columns = writable_columns(dataset)
            if plain(schema_snapshot(columns)) != job.snapshot:
                raise ImportConflict()
            # Rejecting may have been switched on since the person committed.
            check_schema(dataset, job.items, columns, job.config)
            if job.config.get("shape") == "match_rows":
                updated = write_matches(request, dataset, job.items, columns)
                job.result = {
                    "dataset_id": str(dataset.id),
                    "rows_created": 0,
                    "added": 0,
                    "rows_updated": updated,
                    "matched": updated,
                }
            else:
                # Another import may have added the same session or trace since
                # the preview: skip it here too.
                items, skipped = skip_duplicates(
                    dataset, job.items, job.config.get("dedupe")
                )
                write_rows(dataset, items, columns)
                job.result = {
                    "dataset_id": str(dataset.id),
                    "rows_created": len(items),
                    "added": len(items),
                    **({"skipped_duplicates": len(skipped)} if skipped else {}),
                }
            if job.result["rows_created"] or job.result.get("rows_updated"):
                mark_dataset_updated(dataset.pk)
            job.state, job.done, job.error = "done", job.total, None
            job.save(update_fields=["state", "done", "result", "error"])
            return job.result
    except Exception as failure:
        DatasetImportJob.objects.filter(id=job_id).exclude(
            state__in=["done", "preview"]
        ).update(
            state="failed",
            done=0,
            error=str(failure.detail[0])  # type: ignore[index]  # raised with a text
            if isinstance(failure, SchemaMismatch)
            else "Import failed. Retry with the same request key.",
        )
        raise
    finally:
        clear_workspace_context()


@temporal_activity(max_retries=3, time_limit=600, queue="tasks_l")
def run_import_job(job_id):
    return execute_import_job(job_id)


def delete_stale_previews(now=None):
    """Delete previews older than PREVIEW_MAX_AGE that were never committed."""
    cutoff = (now or timezone.now()) - PREVIEW_MAX_AGE
    deleted = 0
    while True:
        with transaction.atomic():
            # Skip a preview a commit holds locked; the lock keeps the rest in
            # "preview" until they are deleted.
            ids = list(
                DatasetImportJob.objects.select_for_update(skip_locked=True)
                .filter(state="preview", created_at__lt=cutoff)
                .values_list("id", flat=True)[:PREVIEW_SWEEP_BATCH]
            )
            if not ids:
                return deleted
            DatasetImportJob.objects.filter(id__in=ids).delete()
        deleted += len(ids)
        if len(ids) < PREVIEW_SWEEP_BATCH:
            return deleted


@temporal_activity(time_limit=300, queue="default")
def sweep_stale_import_previews():
    return delete_stale_previews()


@temporal_activity(max_retries=3, retry_delay=300, time_limit=1800, queue="default")
def sweep_import_image_slots():
    """Delete the stored objects and claims of imported image slots whose
    dataset, row or column is gone (import_image_slots.sweep_orphaned_slots).
    """
    from model_hub.services.import_image_slots import (
        SWEEP_FAILURES,
        sweep_orphaned_slots,
    )

    totals = sweep_orphaned_slots()
    failed = {r: n for r, n in totals["kept"].items() if r in SWEEP_FAILURES}
    if failed:
        # Everything else was swept; fail so the retry policy runs it again
        # soon rather than at the next hourly run.
        raise RuntimeError(f"import image slot sweep left claims: {failed}")
    return totals


def source_for(request, dataset_id, source_id=None):
    dataset = dataset_for(request, dataset_id)
    sources = DatasetImportSource.objects.filter(dataset=dataset)
    if source_id is None:
        return dataset, sources
    source = sources.filter(pk=source_id).first()
    if source is None:
        raise NotFound("Source not found")
    authorize_source(request, dataset, source.config["source"])
    return dataset, source


def describe_source(source):
    return {
        "id": str(source.id),
        "name": source.name,
        "import": source.config,
        "window": source.window,
        "on_refresh": source.on_refresh,
        "paused": source.paused,
    }


def refresh_source(request, dataset_id, source_id, key):
    with transaction.atomic():
        dataset = dataset_for(request, dataset_id, lock=True)
        _, source = source_for(request, dataset_id, source_id)
        if source.paused:
            raise ImportConflict("Resume this source before refreshing.")
        existing = (
            jobs_for(request).filter(dataset=dataset, idempotency_key=key).first()
        )
        if existing:
            if existing.source_id != source.id:
                raise ImportConflict()
        else:
            # A refresh starts a new preview, so it takes from the same per-user
            # budget as an import preview; a same-key retry starts none.
            limit_previews(request.user)
            preview = prepare_preview(request, source.config, source_record=source)
            data = {
                **source.config,
                "op": "commit",
                "preview_id": preview["preview_id"],
                "idempotency_key": str(key),
            }
            # Dispatch only after the source refresh transaction has committed.
            transaction.on_commit(
                lambda: dispatch(DatasetImportJob.objects.get(id=preview["preview_id"]))
            )
            return commit_preview_without_dispatch(request, data)
    dispatch(existing)
    return describe_job(existing)


def commit_preview_without_dispatch(request, data):
    return commit_preview(request, data, dispatch_now=False)
