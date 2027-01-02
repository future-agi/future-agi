"""Shared Langfuse trace upsert logic.

Used by both the real-time ``POST /api/public/ingestion`` endpoint and
the Temporal integration sync activities to persist Langfuse-format
traces into the FutureAGI database.
"""

from datetime import datetime
from typing import cast

import structlog
from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import IntegrityError, models, transaction
from django.utils import timezone

from integrations.transformers.langfuse_transformer import (
    CONNECTOR_ATTESTATION_KEYS,
    COST_KIND_KEY,
    COST_SOURCES,
    OBS_COLUMN_SOURCES,
    SPAN_ATTRIBUTE_FAMILIES,
    _extract_observation_cost,
    explicit_observation_cost,
)
from tracer.models.observation_span import EvalLogger, ObservationSpan
from tracer.models.project import Project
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
from tracer.utils.create_otel_span import (
    drops_end_user,
    drops_session,
    log_end_user_dropped,
    log_session_dropped,
    log_span_id_collision,
    redact_end_user_id,
    redact_session_id,
    redact_span_id,
    rejected_id_groups,
)
from tracer.utils.pii_hide_io import hide_io_in_metadata, hide_io_value
from tracer.utils.pii_scrubber import (
    PIIScrubError,
    scrub_pii_in_metadata,
    scrub_pii_in_value,
)
from tracer.utils.pii_settings import (
    get_pii_settings_for_projects,
    project_ingest_hides_io,
    project_workspace,
)

logger = structlog.get_logger(__name__)

# The batch ingest path's message for the same failure (scrub_pii_in_span_batch).
_PII_ENGINES_UNAVAILABLE = (
    "PII redaction is enabled, but its engines are unavailable. "
    "Rebuild the backend image with EXTRAS=pii."
)
# The trace fields and the observation fields that carry content or free text.
# Every column and span attribute the upsert derives from them (input.value,
# raw.input, query, flattened messages, metadata, tag.tags, llm.model_name, the
# provider guessed from the model, llm.invocation_parameters, the root span's
# name) is built after redaction, so it only ever holds redacted values.
_TRACE_PII_FIELDS = ("input", "output", "metadata", "name", "tags")
_OBSERVATION_PII_FIELDS = (
    "input",
    "output",
    "metadata",
    "name",
    "model",
    "modelParameters",
)
# The columns each text field above is stored in. A token can be longer than the
# value it replaces, so redacted text is cut to the shortest of them, before any
# copy of it is made.
_FIELD_COLUMNS: dict[str, tuple[tuple[type[models.Model], str], ...]] = {
    "name": ((Trace, "name"), (ObservationSpan, "name")),
    "model": ((ObservationSpan, "model"),),
}
# A score's free-text fields, stored on its eval log. ``value`` is listed for a
# client that sends text there: a string is redacted, a number passes unchanged.
_SCORE_PII_FIELDS = ("comment", "stringValue", "value")
# The fields above that the ``hide_io`` mode hides, on a trace, an observation or
# a score. Names, tags, the model and a score's own value are only scanned.
_HIDDEN_CONTENT_FIELDS = ("input", "output", "statusMessage", "comment")
_HIDDEN_METADATA_FIELDS = ("metadata", "modelParameters")
# Set by ``redact_langfuse_traces`` on a trace that keeps no end user
# (``drops_end_user``). The trace keeps its redacted userId, which its spans'
# user.id attribute is filled from, but ``upsert_langfuse_trace`` derives no end
# user from it. A value sent under this key is removed.
_END_USER_DROPPED = "_fi_end_user_dropped"
# Set by ``redact_langfuse_traces`` in keyed mode when redaction changed one or
# more observation ids: maps ``redacted_id -> pre_redaction_id`` in memory only
# so ``upsert_langfuse_trace`` can migrate rows stored before redaction was
# enabled and tell the connector transformer not to attest local tokens as
# upstream Langfuse observation URLs. Never persisted or trusted from callers.
_LEGACY_OBS_IDS = "_fi_legacy_obs_ids"
# Set by ``redact_langfuse_traces`` on a trace whose session it dropped, so the
# upsert clears the stored ``session.id`` even where a null keeps stored values.
_SESSION_DROPPED = "_fi_session_dropped"
_INTERNAL_TRACE_MARKS = frozenset(
    {_END_USER_DROPPED, _LEGACY_OBS_IDS, _SESSION_DROPPED}
)

# An update replaces a stored span column (OBS_COLUMN_SOURCES) only when the
# payload carries one of its source keys. A carried source replaces its whole
# attribute family (SPAN_ATTRIBUTE_FAMILIES); other families keep stored keys.
# Span fields an update merges into the stored row instead of replacing.
_SPAN_MERGED_FIELDS = frozenset({"latency_ms", "span_attributes", "eval_attributes"})
# Raw trace keys some attribute family is derived from.
_FAMILY_TRACE_SOURCES = frozenset(
    k for _, sources, _, _ in SPAN_ATTRIBUTE_FAMILIES for k in sources
)


def parse_langfuse_timestamp(ts):
    """Parse an ISO 8601 timestamp string to a datetime.

    Handles ``Z`` suffix, offset strings, and passthrough of existing
    ``datetime`` objects.
    """
    if not ts:
        return None
    try:
        if isinstance(ts, str):
            if ts.endswith("Z"):
                ts = ts[:-1] + "+00:00"
            return datetime.fromisoformat(ts)
        return ts
    except (ValueError, TypeError):
        return None


def langfuse_pii_redaction_enabled(project) -> bool:
    """Whether traces ingested into *project* are redacted before they are stored.

    Uses the lookup the batch ingest path uses: the project's name, organization
    and workspace (the projects without one when it has none), across trace
    types. The project's own flag also turns it on, and a lookup that fails,
    including its cache, redacts.
    """
    metadata = project.metadata
    if metadata is not None and not isinstance(metadata, dict):
        return True  # the flag cannot be read: redact
    if metadata and metadata.get("pii_redaction_enabled"):
        return True
    name = str(project.name)
    try:
        settings = get_pii_settings_for_projects(
            {(name, project.trace_type)},
            str(project.organization_id),
            project_workspace(project),
        )
    except Exception as exc:  # noqa: BLE001 - any lookup failure redacts
        logger.warning(
            "langfuse_pii_settings_lookup_failed", error_type=type(exc).__name__
        )
        return True
    return bool(settings.get(name, True))


def _cut_to_columns(field: str, value: object, scrubbed: object) -> object:
    """*scrubbed*, the redacted *value* of *field*, cut to the shortest column it
    is stored in (``_FIELD_COLUMNS``) when redaction changed the text."""
    if not isinstance(scrubbed, str) or scrubbed == value:
        return scrubbed
    limits: list[int] = []
    for model, name in _FIELD_COLUMNS.get(field, ()):
        # Each column named there is a concrete text field.
        column = cast(models.Field, model._meta.get_field(name))
        limit: int | None = column.max_length
        if limit is not None:
            limits.append(limit)
    return scrubbed[: min(limits)] if limits else scrubbed


def _project_hides_io(project_pk: object) -> bool:
    """Whether project *project_pk*, which redacts, uses the ``hide_io`` mode."""
    try:
        project = Project.no_workspace_objects.filter(pk=str(project_pk)).first()
    except ValidationError:  # not an id a project can have
        return False
    return project is not None and project_ingest_hides_io(project)


def _redacted_fields(
    body: dict, fields: tuple[str, ...], *, hide_io: bool = False
) -> dict:
    """A copy of *body* with its *fields* scrubbed (strict) and redacted text cut
    to its columns (``_cut_to_columns``). With *hide_io*, its content is hidden
    first."""
    redacted = dict(body)
    if hide_io:
        for field in _HIDDEN_CONTENT_FIELDS:
            if field in redacted:
                redacted[field] = hide_io_value(redacted[field])
        for field in _HIDDEN_METADATA_FIELDS:
            if field in redacted:
                redacted[field] = hide_io_in_metadata(redacted[field])
    for field in fields:
        value: object = redacted.get(field)
        if value is not None:
            scrubbed: object
            if field == "metadata":
                scrubbed = scrub_pii_in_metadata(value, strict=True)
            else:
                scrubbed = scrub_pii_in_value(value, strict=True)
            redacted[field] = _cut_to_columns(field, value, scrubbed)
    return redacted


class LangfuseIdCollisionError(PIIScrubError):
    """An observation id cannot be upserted or referenced unambiguously."""


def _root_span_id(external_id: str) -> str:
    # Keep the synthetic root stable and within the span PK's length limit.
    return f"root-{external_id[:245]}"


def _observation_refs(trace):
    for collection, fields in (
        ("observations", ("id", "parentObservationId")),
        ("scores", ("observationId",)),
    ):
        for item in trace.get(collection) or []:
            if isinstance(item, dict):
                for field in fields:
                    if item.get(field) is not None:
                        yield item, field


def _unmarked(trace: dict) -> dict:
    """*trace*, or a copy of it without internal redaction-mark keys."""
    if not any(mark in trace for mark in _INTERNAL_TRACE_MARKS):
        return trace
    return {
        key: value for key, value in trace.items() if key not in _INTERNAL_TRACE_MARKS
    }


def _carried(raw: dict, key: str, none_keeps_stored: bool) -> bool:
    """Whether *raw* carries *key*: present, and not null when a null keeps the
    stored value."""
    return key in raw and (raw[key] is not None or not none_keeps_stored)


def _carried_attribute_keys(
    raw_obs: dict, carried_trace_keys: frozenset[str], none_keeps_stored: bool
) -> tuple[frozenset[str], tuple[str, ...]]:
    """The attribute keys and key prefixes of every family whose source is carried
    by *raw_obs* or its trace."""
    keys: set[str] = set()
    prefixes: list[str] = []
    for (
        obs_sources,
        trace_sources,
        family_keys,
        family_prefixes,
    ) in SPAN_ATTRIBUTE_FAMILIES:
        if any(_carried(raw_obs, k, none_keeps_stored) for k in obs_sources) or any(
            k in carried_trace_keys for k in trace_sources
        ):
            keys.update(family_keys)
            prefixes.extend(family_prefixes)
    return frozenset(keys), tuple(prefixes)


def _merged_attributes(
    stored: object, incoming: dict, keys: frozenset[str], prefixes: tuple[str, ...]
) -> dict:
    """*stored* with the families named by *keys* / *prefixes* taken from
    *incoming* as a group; every other stored key is kept."""

    def carried(key: str) -> bool:
        return key in keys or key.startswith(prefixes)

    merged = {
        k: v
        for k, v in (stored if isinstance(stored, dict) else {}).items()
        if not carried(k)
    }
    merged.update({k: v for k, v in incoming.items() if carried(k)})
    return merged


def _merged_cost(
    span: ObservationSpan, raw_obs: dict, stored_kind: object, none_keeps_stored: bool
) -> tuple[float | int | None, object]:
    """The ``(cost, cost kind)`` of a stored *span* after *raw_obs*, which carries
    a cost source, priced as the transformer prices the merged row. A partial
    update (*none_keeps_stored*) without a cost of its own keeps a stored
    explicit cost."""
    usage = raw_obs.get("usageDetails") or {}
    if (
        none_keeps_stored
        and span.cost
        and stored_kind != "estimated"
        and explicit_observation_cost(raw_obs, usage) is None
    ):
        return span.cost, stored_kind
    cost, estimated = _extract_observation_cost(
        raw_obs, usage, span.model, span.prompt_tokens, span.completion_tokens
    )
    return cost, ("estimated" if estimated else None)


def redact_langfuse_traces(
    assembled_traces: list[dict],
    project_pk: object,
    *,
    redact: bool = True,
    refused: set | None = None,
) -> list[dict]:
    """Copies of *assembled_traces* with PII redacted, made before any is stored.

    Each trace's input, output, metadata, name and tags, each observation's
    input, output, metadata, name, model and modelParameters, and each score's
    comment, stringValue and a string value, go through the batch ingest path's
    scrubber (strict), whole; a redacted name or model is cut to its columns. The
    provider is guessed from the redacted model. A trace's ``userId``, which the
    end user and its id are derived from, gets the token the OTLP paths give an
    end user id of project *project_pk* (``redact_end_user_id``). A trace whose
    ``userId`` redaction changed without a signer keeps no end user
    (``drops_end_user``): its copy is marked so the upsert derives none.
    A trace's ``sessionId``, which its session and the spans' ``session.id``
    are derived from, gets the token the OTLP paths give a session id
    (``redact_session_id``); one whose redaction changed without a signer keeps
    no session (``drops_session``): its copy's ``sessionId`` becomes None.

    A project in the ``hide_io`` mode keeps no input, output, metadata, model
    parameters, status message or score comment: they are hidden before the scan.

    Without a signer, even the first observation is refused if redaction
    changes its id or a reference. Literal tokens are reserved in either mode.
    Check the request before any write; put affected trace ids in *refused*
    or raise LangfuseIdCollisionError. Sync checks one trace at a time.
    """
    if redact and not pii_scrubber._ensure_engines():
        raise PIIScrubError(_PII_ENGINES_UNAVAILABLE)
    try:
        hide_io = redact and bool(assembled_traces) and _project_hides_io(project_pk)
        redacted: list[dict] = []
        groups = []
        for trace in assembled_traces:
            if not redact:
                groups.append(
                    [(str(i[k]), str(i[k])) for i, k in _observation_refs(trace)]
                )
                redacted.append(_unmarked(trace))
                continue
            scrubbed = _redacted_fields(trace, _TRACE_PII_FIELDS, hide_io=hide_io)
            for mark in _INTERNAL_TRACE_MARKS:
                scrubbed.pop(mark, None)
            user_id = scrubbed.get("userId")
            if user_id is not None:
                scrubbed["userId"] = redact_end_user_id(user_id, project_pk)
                if drops_end_user([(user_id, scrubbed["userId"])]):
                    scrubbed[_END_USER_DROPPED] = True
            session_id = scrubbed.get("sessionId")
            if session_id is not None:
                scrubbed["sessionId"] = redact_session_id(session_id, project_pk)
                if drops_session([(session_id, scrubbed["sessionId"])]):
                    # A plain token is shared by distinct sessions: keep none.
                    scrubbed["sessionId"] = None
                    scrubbed[_SESSION_DROPPED] = True
                    log_session_dropped(project_pk)
            scrubbed["observations"] = [
                (
                    _redacted_fields(obs, _OBSERVATION_PII_FIELDS, hide_io=hide_io)
                    if isinstance(obs, dict)
                    else obs
                )
                for obs in trace.get("observations") or []
            ]
            scrubbed["scores"] = [
                (
                    _redacted_fields(s, _SCORE_PII_FIELDS, hide_io=hide_io)
                    if isinstance(s, dict)
                    else s
                )
                for s in trace.get("scores") or []
            ]
            span_ids = {}
            for item, field in _observation_refs(scrubbed):
                value = item[field]
                if value not in span_ids:
                    span_ids[value] = redact_span_id(value, project_pk)
                item[field] = span_ids[value]
            if settings.ID_TOKEN_SECRET:
                changed_obs_ids = {
                    str(v): str(k) for k, v in span_ids.items() if str(k) != str(v)
                }
                if changed_obs_ids:
                    scrubbed[_LEGACY_OBS_IDS] = changed_obs_ids
            groups.append([(str(k), str(v)) for k, v in span_ids.items()])
            redacted.append(scrubbed)
        # The synthetic root is also an observation PK built from supplied text.
        for trace, pairs in zip(assembled_traces, groups, strict=True):
            if isinstance(trace.get("id"), str):
                root = _root_span_id(trace["id"])
                pairs.append((root, root))
        rejected = rejected_id_groups(groups)
        for i in sorted(rejected):
            log_span_id_collision(project_pk)
            if refused is not None:
                refused.add(assembled_traces[i]["id"])
        if rejected and refused is None:
            raise LangfuseIdCollisionError("Observation ids must remain distinct.")
        return [t for i, t in enumerate(redacted) if i not in rejected]
    except PIIScrubError:
        raise
    except Exception as exc:  # noqa: BLE001 - a value that fails is never stored
        # `from None`: the original exception's text can quote the value.
        raise PIIScrubError(
            f"PII redaction failed ({type(exc).__name__}); the value is not stored."
        ) from None


def _span_ids_in_other_projects(span_ids, project_id):
    """Return the ids in ``span_ids`` already stored under another project.

    Soft-deleted rows are included: they still hold the primary key.
    """
    if not span_ids:
        return set()
    return set(
        ObservationSpan.all_objects.using("default")
        .filter(id__in=span_ids)
        .exclude(project_id=project_id)
        .values_list("id", flat=True)
    )


# Columns a migrated observation row never takes from the row it replaces.
_MIGRATION_SKIPPED_COLUMNS = frozenset({"id", "updated_at", "deleted", "deleted_at"})


def _is_empty(value: object) -> bool:
    return value is None or value == "" or value == [] or value == {}


def _merged_tags(kept: object, legacy: object) -> list:
    """*kept*'s tags, then each tag of *legacy* it does not hold yet."""
    merged = list(kept) if isinstance(kept, list) else []
    for tag in legacy if isinstance(legacy, list) else []:
        if tag not in merged:
            merged.append(tag)
    return merged


def _without_raw_lineage(metadata: object) -> object:
    """*metadata* without the connector's upstream link, which names the
    pre-redaction observation id, marked as the transformer marks a redacted
    observation (``redacted_source_identity``). Other metadata is unchanged."""
    if not isinstance(metadata, dict) or "fi.external.langfuse" not in metadata:
        return metadata
    cleaned = {k: v for k, v in metadata.items() if k != "fi.external.langfuse"}
    cleaned["fi.external.langfuse.status"] = "redacted_source_identity"
    return cleaned


def _carry_legacy_columns(legacy: ObservationSpan, new_id: str, project_id) -> bool:
    """Make the row *new_id* of *project_id* hold the data of *legacy*.

    A missing row is created as a copy of *legacy* with every column, its
    ``created_at`` included. A row that already exists keeps its values; each
    column it left empty or at its default takes *legacy*'s value, the tags of
    both are merged, and the earlier ``created_at`` is kept. Returns False, and
    changes nothing, when *new_id* is stored under another project.
    """
    rows: models.QuerySet[ObservationSpan] = models.QuerySet(
        model=ObservationSpan, using="default"
    )
    target = rows.filter(id=new_id).first()
    fields = [
        f
        for f in ObservationSpan._meta.concrete_fields
        if f.attname not in _MIGRATION_SKIPPED_COLUMNS
    ]
    columns = [f.attname for f in fields]
    if target is None:
        clone = ObservationSpan(
            id=new_id, **{name: getattr(legacy, name) for name in columns}
        )
        clone.metadata = _without_raw_lineage(legacy.metadata)
        rows.bulk_create([clone])
        # auto_now_add stamps the insert time; keep the legacy row's.
        rows.filter(id=new_id).update(created_at=legacy.created_at)
        return True
    if str(target.project_id) != str(project_id):
        return False
    updates: dict[str, object] = {}
    for field in fields:
        name = field.attname
        kept, old = getattr(target, name), getattr(legacy, name)
        default = field.get_default() if field.has_default() else None
        if name == "created_at":
            if old is not None and (kept is None or old < kept):
                updates[name] = old
        elif name == "tags":
            merged = _merged_tags(kept, old)
            if merged != (kept or []):
                updates[name] = merged
        elif name == "metadata":
            old = _without_raw_lineage(old)
            if _is_empty(kept) and not _is_empty(old):
                updates[name] = old
        elif (_is_empty(kept) or kept == default) and not (
            _is_empty(old) or old == default
        ):
            # The row left this column empty or at its default; the legacy
            # row holds a value for it.
            updates[name] = old
    if updates:
        # updated_at versions the ClickHouse copy of the carried row.
        rows.filter(id=new_id).update(**updates, updated_at=timezone.now())
    return True


def _repoint_related_rows(legacy_id: str, new_id: str) -> None:
    """Move every row that references observation *legacy_id* to *new_id*.

    A row that would break a unique rule the *new_id* row already fills (for
    example a second score with the same label, annotator and queue item) is
    moved soft-deleted, so it is kept and the live row stays the only one. A
    row whose rule ignores soft deletion is a duplicate of a row *new_id*
    already has and is removed. Each attempt runs in its own savepoint, so a
    conflict never aborts the enclosing transaction.
    """
    for rel in ObservationSpan._meta.related_objects:
        attname = getattr(rel.field, "attname", None)
        if rel.many_to_many or not attname:
            continue
        related_model = cast(type[models.Model], rel.related_model)
        rows: models.QuerySet[models.Model] = models.QuerySet(
            model=related_model, using="default"
        )
        linked = rows.filter(**{attname: legacy_id})
        try:
            with transaction.atomic(using="default"):
                linked.update(**{attname: new_id})
            continue
        except IntegrityError:
            pass
        names = {f.attname for f in related_model._meta.concrete_fields}
        soft_delete: dict[str, object] = {}
        if "deleted" in names:
            soft_delete["deleted"] = True
            if "deleted_at" in names:
                soft_delete["deleted_at"] = timezone.now()
        for pk in list(linked.values_list("pk", flat=True)):
            row = rows.filter(pk=pk)
            attempts: list[dict[str, object]] = [{attname: new_id}]
            if soft_delete:
                attempts.append({attname: new_id, **soft_delete})
            for values in attempts:
                try:
                    with transaction.atomic(using="default"):
                        row.update(**values)
                    break
                except IntegrityError:
                    continue
            else:
                row.delete()
                logger.warning(
                    "langfuse_legacy_span_link_conflict",
                    model=related_model._meta.label,
                    outcome="removed_duplicate",
                )
                continue
            if "deleted" in values:
                logger.warning(
                    "langfuse_legacy_span_link_conflict",
                    model=related_model._meta.label,
                    outcome="moved_soft_deleted",
                )


def _migrate_legacy_observation_span(
    legacy_id: str,
    new_id: str,
    project_id,
    trace: Trace,
    *,
    mirrored_ids: frozenset[str] = frozenset(),
) -> bool:
    """Replace a pre-redaction observation row of *project_id* and *trace* with
    the row *new_id*, without losing its data.

    The row's columns go to *new_id* (``_carry_legacy_columns``), its children
    and every row that references it are moved (``_repoint_related_rows``),
    and only then is the pre-redaction row, which holds the raw id, deleted.
    With span dual-write on (span_writer), one insert after commit carries
    the changed rows of *new_id* and its children, and a deleted copy of the
    pre-redaction row. Spans in ``mirrored_ids`` are left to the caller.
    Returns whether a row was migrated.
    """
    from tracer.services.clickhouse.v2 import span_writer

    legacy = (
        ObservationSpan.no_workspace_objects.using("default")
        .filter(id=legacy_id, project_id=project_id, trace=trace)
        .first()
    )
    if legacy is None:
        return False
    children = ObservationSpan.no_workspace_objects.using("default").filter(
        project_id=project_id,
        trace=trace,
        parent_span_id=legacy_id,
    )
    mirror = span_writer.span_dual_write_enabled()
    moved_ids: list[str] = []
    previous: list = []
    if mirror:
        moved_ids = [
            str(span_id)
            for span_id in [new_id, *children.values_list("id", flat=True)]
            if str(span_id) not in mirrored_ids
        ]
        # The rows before the move retire an old ClickHouse key.
        previous = span_writer.stored_span_rows(moved_ids, project_id=project_id)
    if not _carry_legacy_columns(legacy, new_id, project_id):
        return False
    children.update(parent_span_id=new_id, updated_at=timezone.now())
    _repoint_related_rows(legacy_id, new_id)
    retired = (
        span_writer.stored_span_rows([legacy_id], project_id=project_id)
        if mirror
        else []
    )
    ObservationSpan.no_workspace_objects.using("default").filter(
        id=legacy_id, project_id=project_id
    ).delete()
    if mirror:
        moved = span_writer.stored_span_rows(moved_ids, project_id=project_id)
        rows: list[dict] = []
        # A read that failed sends nothing: half of the move would leave the
        # span in ClickHouse twice, or not at all.
        if previous is not None and retired is not None and moved is not None:
            rows = [
                *span_writer.deleted_span_rows(retired),
                *span_writer.changed_span_rows(moved, previous),
            ]
        if rows:
            transaction.on_commit(
                lambda: span_writer.mirror_spans_to_clickhouse(
                    rows, previous_spans=previous
                )
            )
    return True


def backfill_legacy_observation_ids(
    project, *, dry_run: bool = False, batch_size: int = 500
) -> dict[str, int]:
    """Migrate the observation rows of *project* stored before id redaction
    was turned on, whose trace is never sent again.

    Covers traces the Langfuse paths wrote (those with their synthetic root
    span). Each observation id that redaction would now change
    (``redact_span_id``, keyed mode) is migrated as a replay does
    (``_migrate_legacy_observation_span``), one trace per transaction. A trace
    whose ids would collide after redaction is skipped, and so is an id whose
    redacted form is stored under another project. Running it again changes
    nothing. Returns counts only, never ids.
    """
    counts = {
        "traces_scanned": 0,
        "traces_skipped_ambiguous": 0,
        "spans_skipped_other_project": 0,
        "spans_to_migrate": 0,
        "spans_migrated": 0,
    }
    if not settings.ID_TOKEN_SECRET:
        return counts
    traces = (
        Trace.no_workspace_objects.using("default")
        .filter(project_id=project.pk, external_id__isnull=False)
        .order_by("id")
    )
    for trace in traces.iterator(chunk_size=batch_size):
        root_id = _root_span_id(str(trace.external_id))
        span_ids = list(
            ObservationSpan.no_workspace_objects.using("default")
            .filter(project_id=project.pk, trace=trace)
            .values_list("id", flat=True)
        )
        if root_id not in span_ids:
            continue
        counts["traces_scanned"] += 1
        changed: dict[str, str] = {}
        for span_id in span_ids:
            if span_id == root_id:
                continue
            redacted = str(redact_span_id(span_id, project.pk))
            if redacted != span_id:
                changed[span_id] = redacted
        if not changed:
            continue
        if len(set(changed.values())) != len(changed):
            counts["traces_skipped_ambiguous"] += 1
            continue
        in_use = _span_ids_in_other_projects(list(changed.values()), project.pk)
        counts["spans_skipped_other_project"] += sum(
            1 for v in changed.values() if v in in_use
        )
        changed = {k: v for k, v in changed.items() if v not in in_use}
        counts["spans_to_migrate"] += len(changed)
        if dry_run or not changed:
            continue
        with transaction.atomic(using="default"):
            for legacy_id, new_id in changed.items():
                if _migrate_legacy_observation_span(
                    legacy_id, new_id, project.pk, trace
                ):
                    counts["spans_migrated"] += 1
    return counts


def upsert_langfuse_trace(
    assembled_trace,
    transformer,
    project_id,
    org,
    workspace,
    org_id,
    *,
    source_origin: str | None = None,
    source_project_id: str | None = None,
    created_span_ids: set[str] | None = None,
    none_keeps_stored: bool = False,
):
    """Upsert a single assembled Langfuse trace with observations and scores.

    Creates a synthetic root span so the trace renders as a tree in the
    FutureAGI UI.  Langfuse treats the trace itself as the root node;
    our frontend expects a root ``ObservationSpan`` with children linked
    via ``parent_span_id``.

    A stored trace or span keeps every field the payload does not carry: a key
    that is absent, or null when *none_keeps_stored* (partial ingestion events).
    Without it (a full trace from the connector) a null clears the field.

    Returns:
        Tuple of ``(was_created, spans_count, scores_count)``.  ``was_created``
        is ``None`` when nothing was written: every span id of the trace is
        already stored under another project and this project has no trace
        with its id yet.  ``created_span_ids``, when given, collects the ids
        of the observation spans this call inserted (not the ones it updated,
        and not the synthetic root span).
    """
    raw_legacy = assembled_trace.get(_LEGACY_OBS_IDS)
    legacy_obs_ids: dict[str, str] = (
        {
            str(k): str(v)
            for k, v in raw_legacy.items()
            if isinstance(k, str) and isinstance(v, str) and k != v
        }
        if settings.ID_TOKEN_SECRET and isinstance(raw_legacy, dict)
        else {}
    )
    trace_data = transformer.transform_trace(assembled_trace, project_id)

    root_span_id = _root_span_id(trace_data["external_id"])
    # Same rule as transform_observations: observations without an id are
    # skipped.
    raw_obs_ids = [
        str(obs["id"])
        for obs in assembled_trace.get("observations") or []
        if "id" in obs
    ]

    with transaction.atomic():
        # Span ids come from the client, so writes are scoped to the sending
        # project.  An id already stored under another project is refused:
        # that observation (or the synthetic root) is skipped, the stored row
        # is left as it is, and a warning is logged.  The other observations,
        # scores and traces of the request are still written.  The ingestion
        # view acknowledges events before they are persisted and reports no
        # per-event persistence outcome, so the response is the same as for
        # any other event and does not reveal whether the id is in use.
        refused_span_ids = _span_ids_in_other_projects(
            [*raw_obs_ids, root_span_id], project_id
        )
        if refused_span_ids:
            logger.warning(
                "langfuse_span_ids_in_use_by_other_project",
                project_id=str(project_id),
                span_ids=sorted(refused_span_ids),
            )
        write_root_span = root_span_id not in refused_span_ids

        # Use filter().first() instead of update_or_create to tolerate
        # duplicate Trace rows.  Vapi sends concurrent batches that can
        # race past update_or_create's internal get(), creating duplicates
        # (no DB-level unique constraint on project_id + external_id).
        defaults = {
            "name": trace_data["name"],
            "input": trace_data.get("input"),
            "output": trace_data.get("output"),
            "metadata": trace_data.get("metadata", {}),
            "tags": trace_data.get("tags", []),
        }
        trace = (
            Trace.no_workspace_objects.using("default")
            .filter(
                project_id=project_id,
                external_id=trace_data["external_id"],
            )
            .order_by("created_at")
            .first()
        )
        if trace is None and (
            Trace.all_objects.using("default")
            .filter(
                project_id=project_id,
                external_id=trace_data["external_id"],
                deleted=True,
            )
            .exists()
        ):
            # The trace was deleted in this project. Its span ids still hold
            # their primary keys, and a late event must not bring it back.
            logger.info(
                "langfuse_event_for_deleted_trace_skipped",
                project_id=str(project_id),
            )
            return None, 0, 0
        if (
            trace is None
            and not write_root_span
            and refused_span_ids.issuperset(raw_obs_ids)
        ):
            # Nothing of this trace can be stored in this project.  Do not
            # create a trace without spans: the connector backfill would
            # fetch it again on every sync.
            return None, 0, 0
        if trace:
            created = False
            columns = [
                key
                for key in ("input", "output", "metadata", "tags")
                if _carried(assembled_trace, key, none_keeps_stored)
            ]
            # A stored name is never cleared, nor replaced by a fallback name.
            name_replaceable = not trace.name
            if assembled_trace.get("name") or name_replaceable:
                columns.append("name")
            for key in columns:
                setattr(trace, key, defaults[key])
            trace.save(update_fields=[*columns, "updated_at"])
        else:
            trace = Trace.no_workspace_objects.create(
                project_id=project_id,
                external_id=trace_data["external_id"],
                **defaults,
            )
            created = True
            name_replaceable = True

        trace_id = str(trace.id)

        # EndUser — CH-derived-dimensions P3b flip: NO PG ``EndUser.get_or_create``.
        # Compute the DETERMINISTIC end_user_id; Langfuse always uses
        # ``user_id_type="custom"`` (and ``user_id_hash=""``) — that EXACT hardcode
        # must feed the deterministic id so a net-new Langfuse user matches the
        # historical remap (§11.1). The id is stamped onto every span below; the
        # curated row goes to CH only. A trace that keeps no end user
        # (``redact_langfuse_traces``) gets none, and its spans are unlinked.
        user_id_str = assembled_trace.get("userId")
        end_user_dropped = bool(user_id_str) and bool(
            assembled_trace.get(_END_USER_DROPPED)
        )
        end_user_id = None
        ch_end_user = None
        if user_id_str and not end_user_dropped:
            end_user_id = deterministic_end_user_id(
                project_id, org_id, user_id_str, "custom"
            )
            ch_end_user = CuratedEndUser(
                project_id=project_id,
                end_user_id=end_user_id,
                organization_id=org_id,
                user_id=str(user_id_str),
                user_id_type="custom",
                user_id_hash="",
            )
        elif not user_id_str and not created:
            # A batch without the trace's userId (an observation-only flush)
            # keeps the end user stored on the trace's root span; a dropped
            # end user is stored there as NULL and stays unlinked.
            end_user_id = (
                ObservationSpan.no_workspace_objects.using("default")
                .filter(id=root_span_id, project_id=project_id)
                .values_list("end_user_id", flat=True)
                .first()
            )

        # TraceSession — P3b flip: NO PG ``TraceSession.get_or_create``. STAMP the
        # DETERMINISTIC trace_session_id onto ``trace.session_id`` (db_constraint=
        # False, no PG row needed); the curated row goes to CH only.
        session_id = assembled_trace.get("sessionId")
        ch_session = None
        # Each span takes its session from the trace, so a new session changes
        # the ClickHouse row of every span this upsert writes.
        previous_session_id = trace.session_id
        if session_id:
            session_uuid = deterministic_trace_session_id(project_id, session_id)
            if trace.session_id != session_uuid:
                trace.session_id = session_uuid
                trace.save(update_fields=["session"])
            ch_session = CuratedSession(
                project_id=project_id,
                trace_session_id=session_uuid,
                external_session_id=session_id,
            )
        elif assembled_trace.get(_SESSION_DROPPED) and trace.session_id is not None:
            # Redaction dropped the session: the trace keeps none, as its spans.
            trace.session_id = None
            trace.save(update_fields=["session"])

        # Transform observations
        lineage: dict[str, object] = (
            {"source_origin": source_origin, "source_project_id": source_project_id}
            if source_origin is not None and source_project_id is not None
            else {}
        )
        if lineage and legacy_obs_ids:
            lineage["redacted_observation_ids"] = frozenset(legacy_obs_ids)
        obs_dicts = transformer.transform_observations(
            assembled_trace, trace_id, project_id, **lineage
        )

        if refused_span_ids:
            obs_dicts = [
                obs for obs in obs_dicts if str(obs["id"]) not in refused_span_ids
            ]

        # Fix orphan parent_span_ids: Langfuse OTEL integration sometimes
        # absorbs the root span into the trace record, leaving child spans
        # pointing to a parent that doesn't exist in the observation set.
        obs_ids = {obs["id"] for obs in obs_dicts}
        missing_parents = {
            obs["parent_span_id"]
            for obs in obs_dicts
            if obs.get("parent_span_id") and obs["parent_span_id"] not in obs_ids
        }
        if missing_parents:
            obs_ids |= set(
                ObservationSpan.no_workspace_objects.using("default")
                .filter(project_id=project_id, trace=trace, id__in=missing_parents)
                .values_list("id", flat=True)
            )
        promoted_root_name = None
        for obs_data in obs_dicts:
            if (
                obs_data.get("parent_span_id")
                and obs_data["parent_span_id"] not in obs_ids
            ):
                obs_data["parent_span_id"] = None
                if obs_data.get("name"):
                    promoted_root_name = obs_data["name"]

        # If an orphan was promoted and the trace name was a fallback,
        # use the promoted root's name instead.
        raw_trace_name = assembled_trace.get("name") or ""
        if (
            promoted_root_name
            and not raw_trace_name
            and name_replaceable
            and trace.name != promoted_root_name
        ):
            trace.name = promoted_root_name
            trace.save(update_fields=["name"])

        # Create a synthetic root span so the trace renders as a tree.
        # Parent all top-level observations to the root span BEFORE
        # upserting them, so every child is linked from the start.  When the
        # root id is refused, no root is written and they stay top-level.
        if write_root_span:
            for obs_data in obs_dicts:
                if not obs_data.get("parent_span_id"):
                    obs_data["parent_span_id"] = root_span_id

        # CH25: the spans this upsert writes are mirrored to CH `spans` after
        # commit (span_writer replaces the PG span CDC chain). Their stored rows
        # before it retire an old ClickHouse key: the synthetic root's start
        # hour moves as later batches arrive.
        from tracer.services.clickhouse.v2 import span_writer

        mirror_span_ids = [str(obs["id"]) for obs in obs_dicts]
        if write_root_span:
            mirror_span_ids.append(root_span_id)
        mirror_spans = span_writer.span_dual_write_enabled()
        previous_span_rows = (
            span_writer.stored_span_rows(mirror_span_ids, project_id=project_id)
            if mirror_spans
            else []
        )

        # Upsert observation spans first so timing query covers all of them.
        raw_observations = {
            str(obs["id"]): obs
            for obs in assembled_trace.get("observations") or []
            if isinstance(obs, dict) and "id" in obs
        }
        carried_trace_keys = frozenset(
            key
            for key in _FAMILY_TRACE_SOURCES
            if _carried(assembled_trace, key, none_keeps_stored)
        ) | ({"sessionId"} if assembled_trace.get(_SESSION_DROPPED) else set())
        spans_count = 0
        for obs_data in obs_dicts:
            obs_id = obs_data.pop("id")
            obs_data.pop("trace_id", None)
            obs_data.pop("project_id", None)

            if end_user_id is not None or end_user_dropped:
                obs_data["end_user_id"] = end_user_id
            if end_user_dropped:
                log_end_user_dropped(project_id)

            # The lookup is scoped to the project: if a row with this id
            # appears under another project after the check above, the
            # insert fails and the transaction rolls back; that row is never
            # updated.
            # A row stored before redaction was turned on moves to its
            # redacted id first, with all its data, so the upsert below only
            # replaces the columns this payload carries.
            legacy_id = legacy_obs_ids.get(str(obs_id))
            if legacy_id is not None and legacy_id != str(obs_id):
                _migrate_legacy_observation_span(
                    legacy_id,
                    str(obs_id),
                    project_id,
                    trace,
                    mirrored_ids=frozenset(mirror_span_ids),
                )
            # A new span gets the full row; a stored one only the columns
            # this payload carries, then its attributes are merged by family.
            raw_obs = raw_observations.get(str(obs_id), {})
            carried_columns = {
                column: value
                for column, value in obs_data.items()
                if column not in _SPAN_MERGED_FIELDS
                # Cost is derived below from the merged row.
                and column != "cost"
                and (
                    column not in OBS_COLUMN_SOURCES
                    or any(
                        _carried(raw_obs, key, none_keeps_stored)
                        for key in OBS_COLUMN_SOURCES[column]
                    )
                    # The connector re-derives its attestation on every write.
                    or (column == "metadata" and bool(lineage))
                )
            }
            row_keys = {"trace": trace, "project_id": project_id, "org_id": org_id}
            span, span_created = ObservationSpan.no_workspace_objects.update_or_create(
                id=obs_id,
                project_id=project_id,
                defaults={**row_keys, **carried_columns},
                create_defaults={**row_keys, **obs_data},
            )
            if not span_created:
                stored_kind = (
                    span.eval_attributes.get(COST_KIND_KEY)
                    if isinstance(span.eval_attributes, dict)
                    else None
                )
                keys, prefixes = _carried_attribute_keys(
                    raw_obs, carried_trace_keys, none_keeps_stored
                )
                span.span_attributes = _merged_attributes(
                    span.span_attributes, obs_data["span_attributes"], keys, prefixes
                )
                span.eval_attributes = _merged_attributes(
                    span.eval_attributes, obs_data["eval_attributes"], keys, prefixes
                )
                merged_fields = ["span_attributes", "eval_attributes"]
                if any(_carried(raw_obs, k, none_keeps_stored) for k in COST_SOURCES):
                    span.cost, cost_kind = _merged_cost(
                        span, raw_obs, stored_kind, none_keeps_stored
                    )
                    for attrs in (span.span_attributes, span.eval_attributes):
                        attrs.pop(COST_KIND_KEY, None)
                        if cost_kind is not None:
                            attrs[COST_KIND_KEY] = cost_kind
                    merged_fields.append("cost")
                # A payload with both times sets the latency as on create;
                # otherwise it is taken from the stored and the new time.
                if _carried(raw_obs, "startTime", True) and _carried(
                    raw_obs, "endTime", True
                ):
                    span.latency_ms = obs_data["latency_ms"]
                    merged_fields.append("latency_ms")
                elif span.start_time and span.end_time:
                    span.latency_ms = int(
                        (span.end_time - span.start_time).total_seconds() * 1000
                    )
                    merged_fields.append("latency_ms")
                # A posted update never sits beside a connector attestation.
                if (
                    none_keeps_stored
                    and isinstance(span.metadata, dict)
                    and any(k in span.metadata for k in CONNECTOR_ATTESTATION_KEYS)
                ):
                    span.metadata = {
                        k: v
                        for k, v in span.metadata.items()
                        if k not in CONNECTOR_ATTESTATION_KEYS
                    }
                    merged_fields.append("metadata")
                span.save(update_fields=merged_fields)
            spans_count += 1
            if span_created and created_span_ids is not None:
                created_span_ids.add(str(obs_id))

        # Now compute root span timing from ALL existing observation spans
        # for this trace (not just the current batch).  Vapi sends events
        # in multiple batches, so we must query the DB to get the full range.
        from django.db.models import Max, Min

        # CH25-TODO(read-after-write-inside-atomic; revisit after OTel
        # direct-to-CH cutover): this aggregate reads spans that were JUST
        # update_or_create()'d at line 182 inside the same transaction.atomic()
        # block. CH analytics today are populated via PeerDB CDC from PG
        # to CH (see tracer/services/clickhouse/__init__.py:4) — there is
        # an inherent replication lag, so a CHSpanReader.trace_aggregate(
        # trace.id) call here would NOT see the spans we just wrote and
        # would silently under-count earliest_start/latest_end (resulting
        # in a 0-latency root span). After the OTel direct-to-CH cutover
        # spans are written directly to CH at request time and the lag
        # disappears; only then can this be safely migrated.
        timing = (
            ObservationSpan.no_workspace_objects.using("default")
            .filter(trace=trace)
            .exclude(id=root_span_id)
            .aggregate(earliest=Min("start_time"), latest=Max("end_time"))
        )
        earliest_start = timing["earliest"]
        latest_end = timing["latest"]

        root_latency = 0
        if earliest_start and latest_end:
            root_latency = int((latest_end - earliest_start).total_seconds() * 1000)

        root_defaults = {
            "trace": trace,
            "project_id": project_id,
            "org_id": org_id,
            "parent_span_id": None,
            "observation_type": "chain",
            # From the saved trace: a partial payload keeps its stored fields.
            "name": trace.name or "Langfuse Trace",
            "start_time": earliest_start,
            "end_time": latest_end,
            "latency_ms": root_latency,
            "input": trace.input,
            "output": trace.output,
            "metadata": trace.metadata,
            "model": "",
            "prompt_tokens": 0,
            "completion_tokens": 0,
            "total_tokens": 0,
            "cost": 0,
            "status": "OK",
            "span_attributes": {
                "fi.span.kind": "CHAIN",
                "metadata": trace.metadata,
            },
        }
        if end_user_id is not None or end_user_dropped:
            root_defaults["end_user_id"] = end_user_id

        if write_root_span:
            ObservationSpan.no_workspace_objects.update_or_create(
                id=root_span_id,
                project_id=project_id,
                defaults=root_defaults,
            )
            if end_user_dropped:
                log_end_user_dropped(project_id)

        # The pre-images were read after the session stamp, so a new session
        # sends every span written here. Spans of the trace that this payload
        # does not carry keep their stored version and are not sent again.
        written_span_rows = (
            span_writer.stored_span_rows(mirror_span_ids, project_id=project_id)
            if mirror_spans
            else []
        )
        if written_span_rows is None or previous_span_rows is None:
            # A read that failed sends nothing: without its pre-image a moved
            # root would keep its old key (stored_span_rows logged it).
            span_rows: list[dict] = []
        elif trace.session_id != previous_session_id:
            span_rows = written_span_rows
        else:
            span_rows = span_writer.changed_span_rows(
                written_span_rows, previous_span_rows
            )

        # Scores
        score_dicts = transformer.transform_scores(assembled_trace, trace_id)
        scores_count = 0

        for score_data in score_dicts:
            langfuse_score_id = score_data.pop("langfuse_score_id")
            observation_id = score_data.pop("observation_id", None)

            if observation_id:
                # CH25-TODO(read-after-write-inside-atomic; revisit after OTel
                # direct-to-CH cutover): same atomic block as the upserts at
                # lines 182/246. ObservationSpan is also a Django ForeignKey
                # on EvalLogger.observation_span (see EvalLogger.no_workspace_
                # objects.update_or_create call below), so the lookup must
                # return a Django model instance — CHSpan cannot stand in here.
                # CH-side lag mechanism: PeerDB CDC replication from PG.
                # Only spans of this project and trace resolve; an id from
                # another project or trace is treated as not found.
                try:
                    obs_span = (
                        ObservationSpan.no_workspace_objects.using("default")
                        .filter(
                            project_id=project_id,
                            trace__project_id=project_id,
                            trace__external_id=trace.external_id,
                        )
                        .get(id=observation_id)
                    )
                except ObservationSpan.DoesNotExist:
                    legacy_id = legacy_obs_ids.get(str(observation_id))
                    legacy_span = (
                        ObservationSpan.no_workspace_objects.using("default")
                        .filter(
                            project_id=project_id,
                            trace__external_id=trace.external_id,
                            id=legacy_id,
                        )
                        .first()
                        if legacy_id is not None
                        else None
                    )
                    if legacy_span is None:
                        logger.warning(
                            "langfuse_score_observation_not_found",
                            observation_id=observation_id,
                        )
                        continue
                    obs_span = legacy_span
            else:
                # CH25-TODO(read-after-write-inside-atomic; revisit after OTel
                # direct-to-CH cutover): fallback pick of "earliest span on
                # the trace" — same read-after-write hazard as the timing
                # aggregate above, plus the EvalLogger FK requirement that
                # keeps obs_span as a Django ObservationSpan instance.
                obs_span = (
                    ObservationSpan.no_workspace_objects.using("default")
                    .filter(trace=trace, project_id=project_id)
                    .order_by("start_time")
                    .first()
                )
                if not obs_span:
                    logger.warning(
                        "langfuse_no_observations_for_score",
                        trace_id=trace_id,
                        score_name=score_data.get("eval_type_id"),
                    )
                    continue

            # A replay can select an earlier duplicate Trace than the one
            # holding the scored span. Match the logical trace, but set both
            # row links only on creation, using the span's actual trace.
            score_data.pop("trace_id", None)
            EvalLogger.no_workspace_objects.update_or_create(
                eval_id=langfuse_score_id,
                trace__project_id=project_id,
                trace__external_id=trace.external_id,
                defaults=score_data,
                create_defaults={
                    **score_data,
                    "trace_id": obs_span.trace_id,
                    "observation_span": obs_span,
                },
            )
            scores_count += 1

    # CH25: mirror this trace into the CH `traces` table — the app-level
    # replacement for the removed PeerDB CDC path feeding trace_dict. The
    # Langfuse path is where trace.name is promoted from the root span, so this
    # keeps named traces correct in CH. One mirror per upsert; best-effort.
    from tracer.services.clickhouse.v2.trace_writer import (
        mirror_traces_to_clickhouse,
    )

    transaction.on_commit(lambda tid=str(trace.id): mirror_traces_to_clickhouse([tid]))
    if span_rows:
        transaction.on_commit(
            lambda: span_writer.mirror_spans_to_clickhouse(
                span_rows, previous_spans=previous_span_rows
            )
        )

    # CH25 (P3b flip): mirror the curated EndUser / TraceSession into CH
    # `end_users` / `trace_sessions`, keyed by the DETERMINISTIC ids stamped above.
    # The PG get_or_create is GONE — pass the CuratedEndUser/CuratedSession built
    # from the curated fields. One mirror per upsert (Langfuse is one trace per
    # call); post-commit + best-effort.
    if ch_end_user is not None or ch_session is not None:
        from tracer.services.clickhouse.v2.curated_writer import (
            mirror_curated_dimensions_to_clickhouse,
        )

        transaction.on_commit(
            lambda eu=ch_end_user, s=ch_session: (
                mirror_curated_dimensions_to_clickhouse(
                    [eu] if eu is not None else None,
                    [s] if s is not None else None,
                )
            )
        )

    return created, spans_count, scores_count
