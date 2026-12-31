from __future__ import annotations

import base64
import hashlib
import json
import logging
from collections import defaultdict
from contextlib import contextmanager
from datetime import datetime, timedelta
from typing import Any
from uuid import UUID, uuid4

from django.contrib.auth import get_user_model
from django.db import DataError, transaction
from django.db.models import F
from django.utils import timezone
from minio.error import S3Error
from rest_framework.exceptions import PermissionDenied
from temporalio.common import WorkflowIDConflictPolicy
from temporalio.exceptions import TemporalError
from urllib3.exceptions import HTTPError

from model_hub.services.kb_snapshot import CapturedKnowledgeBaseSource
from model_hub.utils.kb_download import authorized_knowledge_base
from simulate.models import (
    HarnessSourceReview,
    HarnessSourceScenarioGeneration,
    HostedHarnessJob,
)
from simulate.services import harness_sources as sources
from simulate.services.harness_design_contract import column_type, declared_columns
from simulate.services.harness_provider import request_organization, request_workspace
from simulate.services.harness_source_preview import (
    diagnostic_message,
    is_failed_source_review,
    public_source_preview,
    safe_diagnostics,
)
from simulate.services.harness_source_summary import resolve_legacy_filenames
from simulate.services.harness_versioning import archives, drafts
from simulate.services.harness_versioning import read as version_reads
from simulate.services.hosted_harness import HostedHarnessError
from simulate.utils.websocket_notifications import (
    EnvironmentUpdateResource,
    schedule_environment_update,
)
from tfc.constants.roles import RolePermissions

Owner = HarnessSourceReview.Owner
State = HarnessSourceReview.State
_REVIEWABLE = {State.READY, State.NEEDS_REPAIR}
_PREPARE_DISPATCH_ERROR = "source_prepare_dispatch_failed"
_ACCEPT_DISPATCH_ERROR = "source_accept_dispatch_failed"

logger = logging.getLogger(__name__)


def _notify_review_state(
    organization_id: Any,
    workspace_id: Any,
    owner_id: Any,
    review_id: Any,
    state: Any,
) -> None:
    schedule_environment_update(
        organization_id=organization_id,
        workspace_id=workspace_id,
        resource=EnvironmentUpdateResource.SOURCE_REVIEW,
        environment_id=owner_id,
        review_id=review_id,
        state=state,
    )


def _build_selection(owner, kind):
    key = {
        Owner.DESIGN: "design_source_selection",
        Owner.BUILD_JOB: "build_source_selection",
    }.get(kind)
    return (owner.payload.get("metadata") or {}).get(key) if key else None


def _build_basis(owner, kind, target_table, captured):
    if kind == Owner.DESIGN:
        from simulate.services.harness_designs import design_source_basis

        return design_source_basis(owner, target_table, captured)
    if target_table:
        raise _conflict("A new connected build infers its record schema.")
    return {"revision": 1, "schema_digest": None}, None


def schema_digest(schema: dict) -> str:
    body = json.dumps(
        schema,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
    ).encode()
    return "sha256:" + hashlib.sha256(body).hexdigest()


def _conflict(message: str = "The source review changed. Reload it and try again."):
    return HostedHarnessError("source_review_stale", message, status_code=409)


def _not_found():
    return HostedHarnessError(
        "source_review_not_found", "Source review not found.", status_code=404
    )


def require_source_scope(request, *, write: bool) -> dict:
    from simulate.selectors.held_back import coding_agent_key

    if coding_agent_key(request):
        raise _not_found()
    organization = request_organization(request)
    workspace = request_workspace(request)
    if organization is None or (
        workspace is not None
        and (
            workspace.organization_id != organization.id
            or not workspace.is_active
            or workspace.deleted
        )
    ):
        raise _not_found()
    if workspace is None:
        roles = (
            RolePermissions.WRITE_ACCESS_ROLES
            if write
            else RolePermissions.READ_ACCESS_ROLES
        )
        permitted = request.user.get_organization_role(organization) in roles
    else:
        permitted = (
            request.user.can_write_to_workspace(workspace)
            if write
            else request.user.can_read_from_workspace(workspace)
        )
    if not permitted:
        raise PermissionDenied("Access denied to this source review.")
    return {
        "organization_id": organization.id,
        "workspace_id": getattr(workspace, "id", None),
    }


def _owner(query: dict, owner_id) -> HostedHarnessJob:
    row = HostedHarnessJob.no_workspace_objects.filter(
        **query, pk=owner_id, deleted=False, environment_id=None
    ).first()
    if row is None:
        raise _not_found()
    return row


def _environment_basis(
    owner: HostedHarnessJob,
    expected_draft: drafts.DraftRef,
    target_table=None,
    *,
    records=True,
) -> tuple[dict, dict | None]:
    refs = drafts.draft_refs(owner)
    if refs["environment"] != expected_draft:
        raise _conflict(
            "The Environment draft changed. Prepare the source review again."
        )
    schema, tables = (
        _environment_schema(owner, target_table)
        if records
        else ({"fields": [], "origin": "simulation", "repair_choices": []}, [])
    )
    return {
        "environment_version_id": str(owner.environment_version_id),
        "draft": sources._ref_value(expected_draft),
        "suite_version_id": str(owner.suite_version_id),
        "suite_draft": sources._ref_value(refs["suite"]),
        "target_table": (target_table or (tables[0] if len(tables) == 1 else None))
        if records
        else None,
        **({"record_mapping_required": False} if not records else {}),
        "schema_digest": schema_digest(schema) if schema else None,
        **({"destination_tables": tables} if schema is None else {}),
    }, schema


def _environment_schema(
    owner: HostedHarnessJob, target_table, *, fields_by_table=None
) -> tuple[dict | None, list[str]]:
    version = drafts.fresh_draft(owner, "environment") or owner.environment_version
    if version is None:
        raise _conflict(
            "Save an Environment version before reviewing its source schema."
        )
    schema = ((version.documents or {}).get("contract") or {}).get("data_schema") or {}
    columns: list[tuple[str, str, str]] = []
    if isinstance(schema, dict):
        for table, table_schema in schema.items():
            columns.extend(
                (str(table), name, column_type(declaration))
                for name, declaration in declared_columns(table_schema).items()
            )
    if not columns:
        columns = _sql_columns(version.archive_object_key)
    if fields_by_table is not None:
        for table, name, _kind in columns:
            fields_by_table.setdefault(table, set()).add(name.casefold())
    tables = sorted({table for table, _name, _kind in columns})
    if target_table is not None and target_table not in tables:
        raise _conflict(
            "The selected destination table is unavailable in this Environment version."
        )
    if target_table is None and len(tables) > 1:
        return None, tables
    fields = [
        {"name": name, "data_type": _data_type(sql_type), "required": False}
        for table, name, sql_type in sorted(set(columns))
        if target_table is None or table == target_table
    ]
    if not fields:
        raise _conflict(
            "The Environment version has no typed source destination schema."
        )
    return {"fields": fields}, tables


def _sql_columns(archive_key: str) -> list[tuple[str, str, str]]:
    from sqlglot import exp, parse
    from sqlglot.errors import ParseError

    files = archives.read_members(
        archives.get_archive(archive_key),
        {"schema.sql"},
        max_size=256 * 1024,
    )
    try:
        statements = parse(files.get("schema.sql", b"").decode(), dialect="postgres")
    except (UnicodeDecodeError, ParseError):
        return []
    return [
        (statement.this.this.name, column.name, column.kind.sql())
        for statement in statements
        if isinstance(statement, exp.Create)
        and statement.kind == "TABLE"
        and isinstance(statement.this, exp.Schema)
        for column in statement.this.expressions
        if isinstance(column, exp.ColumnDef) and column.kind is not None
    ]


def _data_type(sql_type: str) -> str:
    words = sql_type.upper().split("(")[0].split()
    name = words[0] if words else ""
    if name in {"BOOLEAN", "BOOL"}:
        return "boolean"
    if name in {"SMALLINT", "INT", "INTEGER", "BIGINT", "SERIAL", "BIGSERIAL"}:
        return "integer"
    if name in {"DECIMAL", "NUMERIC", "REAL", "DOUBLE", "FLOAT"}:
        return "number"
    if name == "DATE":
        return "date"
    if name in {"TIMESTAMP", "TIMESTAMPTZ", "DATETIME"}:
        return "datetime"
    return "string"


def _require_no_unsaved_scenario_edits(owner: HostedHarnessJob) -> None:
    """The scenario generation of an Environment import refuses unsaved scenario edits
    (``_suite_bundle``), so the import is refused for them up front."""
    from simulate.services import harness_source_generation

    harness_source_generation.require_no_unsaved_scenario_edits(owner)


def _owner_basis(
    owner: HostedHarnessJob, kind: str, scope: dict, *, records=True
) -> tuple[dict, dict | None]:
    from simulate.services.harness_designs import is_design

    metadata = (owner.payload or {}).get("metadata") or {}
    if kind == Owner.ENVIRONMENT:
        version_reads.require_versioning()
        if (
            is_design(metadata)
            or metadata.get("adaptation")
            or not owner.environment_version_id
        ):
            raise _not_found()
        current = sources._require_import_basis(
            owner, scope["environment_version_id"], scope["expected_draft"]
        )
        return _environment_basis(
            owner, current, scope.get("target_table"), records=records
        )
    if is_design(metadata) != (kind == Owner.DESIGN) or metadata.get("adaptation"):
        raise _not_found()
    raw = metadata.get("source_review_basis")
    if (
        not isinstance(raw, dict)
        or not isinstance(raw.get("destination_schema"), dict)
        or not raw["destination_schema"].get("fields")
        or not isinstance(raw.get("revision"), int)
    ):
        raise _conflict("The owner has not published a source review schema.")
    destination_schema = raw["destination_schema"]
    digest = schema_digest(destination_schema)
    if (raw.get("revision"), raw.get("schema_digest")) != (
        scope.get("revision", raw["revision"]),
        digest,
    ) or (scope.get("schema_digest", digest) != digest):
        raise _conflict("The owner published a different source review schema.")
    return {"revision": raw["revision"], "schema_digest": digest}, destination_schema


def design_review_waiting(owner: HostedHarnessJob) -> bool:
    from simulate.services.harness_design_review import design_review_pending

    return owner.state == HostedHarnessJob.State.RECEIVED and design_review_pending(
        owner
    )


def waiting_for_sources(owner: HostedHarnessJob) -> bool:
    from simulate.services.harness_designs import AWAITING_REVIEW

    return owner.current_stage == AWAITING_REVIEW or design_review_waiting(owner)


def _required_basis(row: HarnessSourceReview, owner: HostedHarnessJob) -> None:
    metadata = (owner.payload or {}).get("metadata") or {}
    if _build_selection(owner, row.owner_kind):
        if (
            row.state != State.READING
            and str(row.id) != metadata.get("source_review_id")
        ) or not waiting_for_sources(owner):
            raise _conflict("The design is no longer waiting for this review.")
        return
    scope = dict(row.basis)
    if row.owner_kind == Owner.ENVIRONMENT:
        scope["expected_draft"] = scope["draft"]
    current, _schema = _owner_basis(
        owner,
        row.owner_kind,
        scope,
        records=row.basis.get("record_mapping_required", True),
    )
    if current != _without_refresh(row.basis):
        raise _conflict()


def _without_refresh(basis: dict) -> dict:
    """The basis a review was staged on, without a source refresh's marker."""
    return {key: value for key, value in basis.items() if key != "refresh"}


def is_refresh(row: HarnessSourceReview) -> bool:
    basis = getattr(row, "basis", None)
    return isinstance(basis, dict) and "refresh" in basis


def _staging_key(row: HarnessSourceReview) -> str:
    return f"{sources.STAGING_PREFIX}/{row.organization_id}/{row.owner_id}/{row.staged_digest}.json"


def _check_batch(captured) -> None:
    if (
        len(captured) > sources.MAX_SELECTION_FILES
        or sum(len(item.original_content) for item in captured)
        > sources.MAX_SELECTION_BYTES
    ):
        raise HostedHarnessError(
            "source_limit_exceeded",
            "Choose at most 100 files up to 200 MiB in total.",
            status_code=413,
        )


def _store_staging(row, staged):
    body = sources._canonical(staged)
    row.staged_digest = hashlib.sha256(body).hexdigest()
    key = _staging_key(row)
    try:
        sources._schedule_staging_expiry(key)
        sources._put_private(key, body)
    except (OSError, RuntimeError, TemporalError, S3Error, HTTPError, ValueError):
        raise HostedHarnessError(
            "source_processor_unavailable",
            "Source storage is temporarily unavailable.",
            status_code=503,
            retryable=True,
        ) from None


def _retained_inputs(captured):
    return [
        {
            "source_id": item.source_id,
            "filename": item.filename,
            "role": item.role,
            "media_type": item.media_type,
            "origin": item.origin,
            "content": base64.b64encode(item.content).decode(),
            **(
                {"original": base64.b64encode(item.original_content).decode()}
                if item.content != item.original_content
                else {}
            ),
        }
        for item in captured
    ]


def table_choices(captured, table_fields, *, record_shapes=None):
    import csv
    import io

    tables = sorted(table_fields)
    if len(tables) < 2:
        return {}
    headers: set[str] = set()
    for source in captured:
        if source.role != "seed_records":
            continue
        try:
            if source.media_type == "text/csv":
                records = csv.reader(io.StringIO(source.content.decode("utf-8-sig")))
                sample = next(records, [])
                if record_shapes is not None:
                    record_shapes[source.source_id] = {
                        "row_count": sum(1 for row in records if row),
                        "field_count": len(sample),
                    }
            elif source.media_type == "application/json":
                records = json.loads(source.content)
                sample = (
                    list(records[0])
                    if isinstance(records, list)
                    and records
                    and isinstance(records[0], dict)
                    else []
                )
                if (
                    record_shapes is not None
                    and isinstance(records, list)
                    and all(isinstance(row, dict) for row in records)
                ):
                    record_shapes[source.source_id] = {
                        "row_count": len(records),
                        "field_count": len({key for row in records for key in row}),
                    }
            else:
                continue
            headers.update(str(name).casefold() for name in sample)
        except (UnicodeError, csv.Error, ValueError):
            continue
    scores = {name: len(fields & headers) for name, fields in table_fields.items()}
    best = max(scores.values(), default=0)
    matches = [name for name, score in scores.items() if score == best and best]
    return {
        "destination_tables": tables,
        **({"suggested_target_table": matches[0]} if len(matches) == 1 else {}),
    }


def _merged_repairs(previous, latest):
    """Layer the latest per-source repair answers over the earlier ones.

    A re-prepare answers one question at a time, so the identity column chosen
    after "treat as text" must not drop the text fields already confirmed.
    """
    merged = {repair["source_id"]: dict(repair) for repair in previous}
    for repair in latest:
        current = merged.setdefault(
            repair["source_id"], {"source_id": repair["source_id"]}
        )
        for key, value in repair.items():
            if key == "text_fields":
                current[key] = list(dict.fromkeys([*current.get(key, ()), *value]))
            else:
                current[key] = value
    return list(merged.values())


def _stage(
    row: HarnessSourceReview,
    capture,
    schema: dict | None,
    schema_repairs=(),
    *,
    repair_request=None,
    redact_text_sources=(),
    synthetic_text_sources=(),
    keep_text_sources=(),
    previous=None,
) -> HarnessSourceReview:
    reading = HarnessSourceReview.objects.filter(
        pk=row.id, state=State.READING, revision=row.revision
    )
    try:
        captured = capture()
        _check_batch(captured)
        if not captured:
            raise HostedHarnessError(
                "source_selection_empty",
                "Choose files or a Knowledge Base.",
                status_code=422,
            )
        if len({item.source_id for item in captured}) != len(captured):
            raise HostedHarnessError(
                "source_duplicate", "An input is selected twice.", status_code=422
            )
        choices = {
            key: row.basis[key]
            for key in ("destination_tables", "suggested_target_table")
            if key in row.basis
        }
        record_shapes: dict[str, dict[str, int]] = {}
        if row.owner_kind == Owner.ENVIRONMENT and (
            row.basis.get("target_table") or row.basis.get("destination_tables")
        ):
            table_fields: dict[str, set[str]] = {}
            _environment_schema(
                row.owner, row.basis.get("target_table"), fields_by_table=table_fields
            )
            choices.update(
                table_choices(
                    captured,
                    table_fields,
                    record_shapes=record_shapes if schema is None else None,
                )
            )
        if schema is None and "destination_tables" in row.basis:
            _store_staging(
                row,
                {
                    "review_id": str(row.id),
                    "retained_inputs": _retained_inputs(captured),
                },
            )
            if not reading.filter(expires_at__gt=timezone.now()).update(
                state=State.NEEDS_REPAIR,
                revision=row.revision + 1,
                staged_digest=row.staged_digest,
                preview={
                    **choices,
                    "sources": [
                        {
                            "pin": {"source_id": source.source_id, "role": source.role},
                            "filename": source.origin.get("original_name")
                            or source.filename,
                            **record_shapes.get(source.source_id, {}),
                        }
                        for source in captured
                    ],
                    "diagnostics": [
                        {
                            "code": "source_schema_ambiguous",
                            "severity": "blocking",
                            "span": {},
                        }
                    ],
                },
            ):
                raise _conflict()
            _notify_review_state(
                row.organization_id,
                row.workspace_id,
                row.owner_id,
                row.id,
                State.NEEDS_REPAIR,
            )
            row.refresh_from_db()
            return row
        options = {}
        if synthetic_text_sources:
            options["synthetic_text_sources"] = synthetic_text_sources
        if keep_text_sources:
            options["keep_text_sources"] = keep_text_sources
        if schema_repairs:
            options["schema_repairs"] = schema_repairs
        if redact_text_sources:
            options["redact_text_sources"] = redact_text_sources
        # Kept on its own: clearing the privacy blocker skips prepare_options.
        text_privacy = {
            **dict.fromkeys(redact_text_sources, "redact"),
            **dict.fromkeys(synthetic_text_sources, "synthetic_replace"),
            **dict.fromkeys(keep_text_sources, "keep"),
        }
        # What a failed preparation puts back: nothing for a new review, the
        # reviewed draft for a repair.
        previous = previous or {
            "staged_digest": row.staged_digest,
            "preview": row.preview,
            "basis": row.basis,
        }
        # The sandbox runs in prepare_environment_source_review, not this request.
        _store_staging(
            row,
            {
                "review_id": str(row.id),
                "retained_inputs": _retained_inputs(captured),
                "pending": {
                    "schema": schema,
                    "options": options,
                    "choices": choices,
                    "text_privacy": text_privacy,
                    "repair_request": repair_request,
                    "previous": previous,
                },
            },
        )
        if not reading.filter(expires_at__gt=timezone.now()).update(
            staged_digest=row.staged_digest
        ):
            raise _conflict()
    except Exception as exc:
        code = (
            exc.code
            if isinstance(exc, HostedHarnessError)
            else "source_processor_unavailable"
        )
        if reading.update(
            state=State.NEEDS_REPAIR,
            revision=row.revision + 1,
            preview={"diagnostics": _error_diagnostics(exc, code)},
        ):
            _notify_review_state(
                row.organization_id,
                row.workspace_id,
                row.owner_id,
                row.id,
                State.NEEDS_REPAIR,
            )
        if not isinstance(exc, (HostedHarnessError, PermissionDenied)):
            raise HostedHarnessError(
                "source_processor_unavailable",
                "Source processing is temporarily unavailable.",
                status_code=503,
                retryable=True,
            ) from exc
        raise
    _start_after_commit(dispatch_preparation, row.id, row.staged_digest, previous)
    row.refresh_from_db()
    return row


def _start_after_commit(dispatch, *args) -> None:
    transaction.on_commit(lambda: dispatch(*args))


def _blocking(
    code: str, *, message: str = "", span: dict[str, Any] | None = None
) -> dict[str, Any]:
    entry: dict[str, Any] = {
        "code": code,
        "severity": "blocking",
        "span": dict(span or {}),
    }
    resolved = diagnostic_message(code, message)
    if resolved:
        entry["message"] = resolved
    return entry


def _failure_code(exc: Exception) -> tuple[str, bool]:
    """Classify a background preparation or acceptance failure as (code, retryable)."""
    if isinstance(exc, DataError):
        return "source_text_unstorable", False
    if isinstance(exc, HostedHarnessError):
        return exc.code, exc.retryable
    return "source_processor_unavailable", True


def _error_diagnostics(exc: Exception, code: str) -> list[dict[str, Any]]:
    if isinstance(exc, HostedHarnessError) and isinstance(exc.details, dict):
        existing = safe_diagnostics(list(exc.details.get("diagnostics") or []))
        if existing:
            return existing
    raw_message = exc.message if isinstance(exc, HostedHarnessError) else ""
    return [_blocking(code, message=raw_message)]


def _fail_preparation(
    review_id,
    digest: str,
    code: str,
    previous: dict,
    diagnostics: list[dict[str, Any]] | tuple[dict[str, Any], ...] | None = (),
) -> None:
    """Leave the review reviewable with the error, its earlier draft (if any) back in place."""
    preview = previous.get("preview") or {}
    sanitized = (
        safe_diagnostics(list(diagnostics))
        if isinstance(diagnostics, (list, tuple))
        else []
    )
    added = sanitized if sanitized else [_blocking(code)]
    updated = HarnessSourceReview.objects.filter(
        pk=review_id, state=State.READING, staged_digest=digest
    ).update(
        state=State.NEEDS_REPAIR,
        revision=F("revision") + 1,
        staged_digest=previous.get("staged_digest") or "",
        **({"basis": previous["basis"]} if "basis" in previous else {}),
        preview={
            **preview,
            "diagnostics": [*preview.get("diagnostics", []), *added],
        },
    )
    if updated:
        meta = (
            HarnessSourceReview.objects.filter(pk=review_id)
            .values("organization_id", "workspace_id", "owner_id")
            .first()
        )
        if meta is not None:
            _notify_review_state(
                meta["organization_id"],
                meta["workspace_id"],
                meta["owner_id"],
                review_id,
                State.NEEDS_REPAIR,
            )


def dispatch_preparation(review_id, digest: str, previous: dict) -> bool:
    from simulate.tasks.environment_source_imports import (
        prepare_environment_source_review,
    )

    try:
        prepare_environment_source_review.apply_async(
            args=[str(review_id)],
            task_id=f"environment-source-prepare-{review_id}-{uuid4().hex}",
            id_conflict_policy=WorkflowIDConflictPolicy.USE_EXISTING,
            dispatch_timeout_seconds=30,
        )
    except (OSError, RuntimeError, TemporalError):
        _fail_preparation(review_id, digest, _PREPARE_DISPATCH_ERROR, previous)
        return False
    return True


def _captured(retained_inputs) -> tuple[CapturedKnowledgeBaseSource, ...]:
    return tuple(
        CapturedKnowledgeBaseSource(
            source_id=item["source_id"],
            filename=item["filename"],
            role=item["role"],
            media_type=item["media_type"],
            origin=item["origin"],
            content=base64.b64decode(item["content"]),
            original_content=base64.b64decode(item.get("original", item["content"])),
        )
        for item in retained_inputs
    )


def process_preparation(review_id, *, retry_available=False) -> None:
    """Run the sandbox prepare for a review left reading, then stage its draft."""
    row = HarnessSourceReview.objects.filter(pk=review_id).first()
    if row is None or row.state != State.READING or not row.staged_digest:
        return
    digest = row.staged_digest
    pending: dict = {}
    try:
        staged = _read_staging(row)
        pending = staged.get("pending") or {}
        if not pending:
            return
        captured = _captured(staged["retained_inputs"])
        draft = sources.prepare_draft(captured, pending["schema"], **pending["options"])
        _finish_preparation(row, digest, staged["retained_inputs"], pending, draft)
    except Exception as exc:
        code, retryable = _failure_code(exc)
        logger.warning(
            "Environment source review %s preparation failed: %s (%s)",
            row.id,
            code,
            type(exc).__name__,
            exc_info=not isinstance(exc, (HostedHarnessError, DataError)),
        )
        if retryable and retry_available:
            raise
        if is_refresh(row):
            _cancel_refresh(row.id, code)
        else:
            _fail_preparation(
                row.id,
                digest,
                code,
                pending.get("previous") or {},
                diagnostics=_error_diagnostics(exc, code),
            )
        if retryable:
            raise


def _cancel_refresh(review_id, code: str) -> bool:
    """End a source refresh that cannot be accepted; it has no repair step."""
    row = (
        HarnessSourceReview.objects.filter(
            pk=review_id,
            basis__has_key="refresh",
            state__in=[State.READING, State.NEEDS_REPAIR, State.READY],
        )
        .values("organization_id", "workspace_id", "owner_id")
        .first()
    )
    if row is None:
        return False
    cancelled = HarnessSourceReview.objects.filter(
        pk=review_id, state__in=[State.READING, State.NEEDS_REPAIR, State.READY]
    ).update(
        state=State.CANCELLED,
        revision=F("revision") + 1,
        acceptance={"error": code},
    )
    if cancelled:
        _notify_review_state(
            row["organization_id"],
            row["workspace_id"],
            row["owner_id"],
            review_id,
            State.CANCELLED,
        )
    return bool(cancelled)


def _accept_refresh(review_id) -> None:
    """Accept a prepared source refresh with the decisions its ticked changes imply."""
    from simulate.services.harness_source_refresh import refresh_decisions

    code = None
    with transaction.atomic():
        row = (
            HarnessSourceReview.objects.select_related("owner")
            .select_for_update()
            .filter(pk=review_id, state=State.READY, basis__has_key="refresh")
            .first()
        )
        if row is None:
            return
        try:
            with transaction.atomic():
                decisions = refresh_decisions(row, _read_staging(row))
                _begin_acceptance(
                    row,
                    decisions,
                    reviewer_id=row.basis["refresh"]["reviewer_id"],
                    request=None,
                    return_state=State.CANCELLED,
                    base_url=None,
                    key=f"refresh:{row.id}",
                    digest=_acceptance_digest(
                        decisions, row.revision, row.draft_digest
                    ),
                )
        except HostedHarnessError as exc:
            code = exc.code
        except Exception:
            logger.exception("Source refresh %s could not be accepted", review_id)
            code = "source_processor_unavailable"
    if code is not None:
        _cancel_refresh(review_id, code)


def _finish_preparation(row, digest, retained, pending, draft) -> None:
    owner = _owner(
        {"organization_id": row.organization_id, "workspace_id": row.workspace_id},
        row.owner_id,
    )
    _required_basis(row, owner)
    basis = (
        row.basis
        if pending["schema"] is not None
        else {**row.basis, "schema_digest": schema_digest(draft["destination_schema"])}
    )
    origins = [item["origin"] for item in retained]
    staged = {
        "draft_payload": draft,
        "origins": origins,
        "originals": [
            {
                "source_id": item["source_id"],
                "content_base64": item.get("original", item["content"]),
            }
            for item in retained
        ],
        "review_id": str(row.id),
    }
    blocking = any(
        item.get("severity") == "blocking" for item in draft.get("diagnostics", [])
    )
    if blocking or pending["choices"]:
        staged["retained_inputs"] = retained
        staged["prepare_options"] = pending["options"]
    if pending["text_privacy"]:
        staged["text_privacy"] = pending["text_privacy"]
    if pending["repair_request"] is not None:
        staged["repair_request"] = pending["repair_request"]
    _store_staging(row, staged)
    preview = {
        **sources.safe_source_preview(draft, origins),
        **pending["choices"],
    }
    next_state = State.NEEDS_REPAIR if blocking else State.READY
    refresh = is_refresh(row)
    if not HarnessSourceReview.objects.filter(
        pk=row.id,
        state=State.READING,
        staged_digest=digest,
        expires_at__gt=timezone.now(),
    ).update(
        basis=basis,
        state=next_state,
        revision=row.revision + 1,
        staged_digest=row.staged_digest,
        draft_digest=draft["draft_digest"],
        preview=preview,
    ):
        raise _conflict()
    if refresh:
        # A refresh never waits for a person: it is accepted with its ticked changes.
        first_blocking = next(
            (
                item["code"]
                for item in preview.get("diagnostics", [])
                if item.get("severity") == "blocking"
            ),
            None,
        )
        if blocking:
            _cancel_refresh(row.id, first_blocking or "source_review_blocked")
        else:
            _accept_refresh(row.id)
        return
    _notify_review_state(
        row.organization_id, row.workspace_id, row.owner_id, row.id, next_state
    )
    blocking_diagnostics = [
        (item["code"], (item.get("span") or {}).get("source_id"))
        for item in preview.get("diagnostics", [])
        if item.get("severity") == "blocking"
    ]
    if blocking_diagnostics:
        logger.info(
            "Environment source review %s prepared with blocking diagnostics: %s",
            row.id,
            blocking_diagnostics,
        )


def _stage_review(
    owner,
    kind,
    basis,
    schema,
    capture,
    idempotency_key=None,
    request_digest="",
    schema_repairs=(),
    *,
    retry_failed: bool = False,
):
    values = {
        "organization_id": owner.organization_id,
        "workspace_id": owner.workspace_id,
        "basis": basis,
        "expires_at": timezone.now()
        + timedelta(seconds=sources.IMPORT_REF_MAX_AGE_SECONDS),
        "request_digest": request_digest,
    }
    if idempotency_key:
        row, created = HarnessSourceReview.objects.get_or_create(
            owner=owner,
            owner_kind=kind,
            idempotency_key=idempotency_key,
            defaults=values,
        )
        if not created:
            recorded = (
                {**row.basis, "schema_digest": None}
                if basis.get("schema_digest") is None
                else row.basis
            )
            if row.request_digest != request_digest or recorded != basis:
                raise _conflict(
                    "The idempotency key already names a different source selection."
                )
            row = _expire(row)
            can_retry = row.state == State.NEEDS_REPAIR and (
                (not row.staged_digest and not row.draft_digest)
                or (
                    retry_failed
                    and is_failed_source_review(
                        row.state, row.preview, row.draft_digest
                    )
                )
            )
            if not can_retry:
                return row
            claimed = HarnessSourceReview.objects.filter(
                pk=row.pk,
                state=State.NEEDS_REPAIR,
                revision=row.revision,
                expires_at__gt=timezone.now(),
            ).update(
                state=State.READING,
                revision=row.revision + 1,
                basis=basis,
                staged_digest="",
                draft_digest="",
                preview={},
            )
            if claimed:
                _notify_review_state(
                    row.organization_id,
                    row.workspace_id,
                    row.owner_id,
                    row.id,
                    State.READING,
                )
            row.refresh_from_db()
            if not claimed:
                return _expire(row)
    else:
        row = HarnessSourceReview.objects.create(owner=owner, owner_kind=kind, **values)
    return _stage(row, capture, schema, schema_repairs)


def prepare_environment_review(
    owner, captured, expected_draft, target_table=None
) -> dict:
    _require_no_unsaved_scenario_edits(owner)
    basis, schema = _environment_basis(
        owner,
        expected_draft,
        target_table,
        records=any(item.role == "seed_records" for item in captured),
    )
    row = _stage_review(owner, Owner.ENVIRONMENT, basis, schema, lambda: captured)
    return {
        "import_ref": str(row.id),
        "revision": row.revision,
        "state": row.state,
        "draft_digest": row.draft_digest,
        "draft": public_source_preview(row.preview),
        "suggested_purposes": {item.source_id: item.role for item in captured},
        "capabilities": sources.source_capabilities(owner),
    }


def stage_source_refresh(
    owner: HostedHarnessJob, captured: CapturedKnowledgeBaseSource, marker: dict
) -> HarnessSourceReview:
    """Stage a refreshed copy of an accepted source; it is accepted once prepared."""
    _require_no_unsaved_scenario_edits(owner)
    basis, schema = _owner_basis(
        owner,
        Owner.ENVIRONMENT,
        {
            "environment_version_id": str(owner.environment_version_id),
            "expected_draft": sources._ref_value(
                drafts.draft_refs(owner)["environment"]
            ),
        },
        records=False,
    )
    row: HarnessSourceReview = _stage_review(
        owner,
        Owner.ENVIRONMENT,
        {**basis, "refresh": marker},
        schema,
        lambda: (captured,),
    )
    return row


def create_review(
    request,
    *,
    scope,
    document_ids,
    knowledge_base,
    idempotency_key,
    document_purposes=None,
    schema_repairs=(),
    retry_failed: bool = False,
) -> dict:
    owner = _owner(require_source_scope(request, write=True), scope["id"])
    kind = scope["kind"]
    if kind == Owner.ENVIRONMENT:
        sources.require_world_snapshot(owner)
        _require_no_unsaved_scenario_edits(owner)
    if not document_ids and not knowledge_base:
        raise HostedHarnessError(
            "source_selection_empty",
            "Choose files or a Knowledge Base.",
            status_code=422,
        )
    web_ids = [str(item) for item in document_ids]
    selected = json.dumps(knowledge_base, default=str)
    digest = hashlib.sha256(
        sources._canonical(
            {
                "documents": web_ids,
                "document_purposes": document_purposes or {},
                "knowledge_base": json.loads(selected),
                **({"schema_repairs": schema_repairs} if schema_repairs else {}),
                **(
                    {"target_table": scope["target_table"]}
                    if "target_table" in scope
                    else {}
                ),
            }
        )
    ).hexdigest()

    def capture():
        captured = list(
            sources.capture_documents(owner, document_ids, document_purposes)
        )
        for selection in knowledge_base:
            captured.extend(sources.capture_kb(request, selection))
            _check_batch(captured)
        return tuple(captured)

    if _build_selection(owner, kind):
        with transaction.atomic():
            owner = HostedHarnessJob.no_workspace_objects.select_for_update().get(
                pk=owner.pk
            )
            metadata = owner.payload["metadata"]
            selection = _build_selection(owner, kind)
            if not waiting_for_sources(owner) or (
                web_ids,
                json.loads(selected),
                document_purposes or {},
            ) != (
                selection["document_ids"],
                selection["knowledge_base"],
                selection["document_purposes"],
            ):
                raise _conflict("This review must use the design's selected sources.")
            if "revision" in scope:
                previous = HarnessSourceReview.objects.filter(
                    owner=owner, pk=metadata.get("source_review_id")
                ).first()
                if not previous or (scope["revision"], scope["schema_digest"]) != (
                    previous.basis["revision"],
                    previous.basis["schema_digest"],
                ):
                    raise _conflict()
            if (
                HarnessSourceReview.objects.filter(
                    owner=owner, owner_kind=kind, idempotency_key=idempotency_key
                )
                .exclude(pk=metadata.get("source_review_id"))
                .exists()
            ):
                raise _conflict("This source preview was superseded.")
            captured = capture()
            _check_batch(captured)
            basis, schema = _build_basis(
                owner,
                kind,
                scope.get("target_table", selection.get("target_table")),
                captured,
            )
            row = _stage_review(
                owner,
                kind,
                basis,
                schema,
                lambda: captured,
                idempotency_key,
                digest,
                schema_repairs,
                retry_failed=retry_failed,
            )
            if row.state in {State.READING, *_REVIEWABLE} and metadata.get(
                "source_review_id"
            ) != str(row.id):
                metadata["source_review_id"] = str(row.id)
                owner.save(update_fields=["payload", "updated_at"])
            return public_review(row)
    if schema_repairs:
        raise _conflict("Schema repairs require an inferred simulation schema.")
    if kind == Owner.ENVIRONMENT:
        captured = capture()
        _check_batch(captured)
        basis, schema = _owner_basis(
            owner,
            kind,
            scope,
            records=any(item.role == "seed_records" for item in captured),
        )
        return public_review(
            _stage_review(
                owner, kind, basis, schema, lambda: captured, idempotency_key, digest
            )
        )
    basis, schema = _owner_basis(owner, kind, scope)
    return public_review(
        _stage_review(owner, kind, basis, schema, capture, idempotency_key, digest)
    )


def _find(review_id, scope: dict, *, lock=False) -> HarnessSourceReview:
    try:
        review_id = UUID(str(review_id))
    except (ValueError, TypeError):
        raise _not_found() from None
    queryset = (
        HarnessSourceReview.objects.select_related("owner").select_for_update()
        if lock
        else HarnessSourceReview.objects
    )
    row = queryset.filter(
        pk=review_id,
        owner__deleted=False,
        owner__organization_id=scope["organization_id"],
        owner__workspace_id=scope["workspace_id"],
        **scope,
    ).first()
    if row is None:
        raise _not_found()
    return row


def _end_parked_owner(row):
    if row.owner_kind not in {Owner.DESIGN, Owner.BUILD_JOB}:
        return
    from simulate.services.harness_designs import AWAITING_REVIEW

    cancelled = row.state == State.CANCELLED
    state = (
        HostedHarnessJob.State.CANCELED if cancelled else HostedHarnessJob.State.FAILED
    )
    now = timezone.now()
    failure = {
        "code": ("source_review_cancelled" if cancelled else "source_review_expired"),
        "message": (
            "The source review was cancelled."
            if cancelled
            else "The source review expired."
        ),
    }
    ended_owner = HostedHarnessJob.no_workspace_objects.filter(
        pk=row.owner_id,
        current_stage=AWAITING_REVIEW,
        state=HostedHarnessJob.State.QUEUED,
        payload__metadata__source_review_id=str(row.id),
    ).update(
        state=state,
        current_stage=state,
        terminal_at=now,
        failure=failure,
        updated_at=now,
    )
    if ended_owner:
        schedule_environment_update(
            organization_id=row.organization_id,
            workspace_id=row.workspace_id,
            resource=EnvironmentUpdateResource.HARNESS_JOB,
            environment_id=row.owner_id,
            job_id=row.owner_id,
            state=state,
            stage=state,
        )
    if row.owner_kind == Owner.BUILD_JOB:
        _end_design_reviewed_owner(row, state, failure, now)


def _end_design_reviewed_owner(row, state, failure, now) -> None:
    from simulate.services.harness_design_review import close_open_review

    owner = (
        HostedHarnessJob.no_workspace_objects.select_for_update()
        .filter(
            pk=row.owner_id,
            state=HostedHarnessJob.State.RECEIVED,
            payload__metadata__source_review_id=str(row.id),
        )
        .first()
    )
    if owner is None or not close_open_review(owner):
        return
    owner.state = state
    owner.current_stage = state
    owner.terminal_at = now
    owner.failure = failure
    owner.save(
        update_fields=[
            "payload",
            "state",
            "current_stage",
            "terminal_at",
            "failure",
            "updated_at",
        ]
    )
    from simulate.services.hosted_harness_key_retirement import (
        schedule_job_sandbox_key_retirement,
    )

    schedule_job_sandbox_key_retirement(owner.id)


def close_owner_review(owner: HostedHarnessJob) -> None:
    """Close the build's open source review without ending the build; the caller ends or
    changes the build itself."""
    review_id = ((owner.payload or {}).get("metadata") or {}).get("source_review_id")
    if not review_id or not _build_selection(owner, Owner.BUILD_JOB):
        return
    closed = HarnessSourceReview.objects.filter(
        pk=review_id,
        owner=owner,
        owner_kind=Owner.BUILD_JOB,
        state__in=[State.READING, State.ACCEPTING, *_REVIEWABLE],
    ).update(state=State.CANCELLED, revision=F("revision") + 1, preview={})
    if closed:
        _notify_review_state(
            owner.organization_id,
            owner.workspace_id,
            owner.id,
            review_id,
            State.CANCELLED,
        )


def _acceptance_stale(row: HarnessSourceReview) -> bool:
    """An acceptance whose every activity attempt is over without it finishing."""
    from simulate.tasks.environment_source_imports import SOURCE_REVIEW_BUDGET_SECONDS

    started = (row.acceptance or {}).get("started_at")
    since = datetime.fromisoformat(started) if started else row.expires_at
    return timezone.now() >= since + timedelta(seconds=SOURCE_REVIEW_BUDGET_SECONDS)


def _due(row: HarnessSourceReview) -> bool:
    return row.expires_at <= timezone.now() and row.state in {
        State.READING,
        *_REVIEWABLE,
    }


def _waits_on_design_reading(
    row: HarnessSourceReview, owner: HostedHarnessJob | None
) -> bool:
    from simulate.services.harness_design_review import READING, stored_review

    if row.owner_kind != Owner.BUILD_JOB or owner is None:
        return False
    metadata = (owner.payload or {}).get("metadata") or {}
    review = stored_review(owner)
    return (
        owner.state == HostedHarnessJob.State.RECEIVED
        and metadata.get("source_review_id") == str(row.id)
        and review is not None
        and review.get("status") == READING
    )


def restart_build_review_window(owner: HostedHarnessJob) -> None:
    review_id = ((owner.payload or {}).get("metadata") or {}).get("source_review_id")
    if not review_id or not _build_selection(owner, Owner.BUILD_JOB):
        return
    HarnessSourceReview.objects.filter(
        pk=review_id,
        owner=owner,
        owner_kind=Owner.BUILD_JOB,
        state__in=[State.READING, *_REVIEWABLE],
    ).update(
        expires_at=timezone.now()
        + timedelta(seconds=sources.IMPORT_REF_MAX_AGE_SECONDS)
    )


@transaction.atomic
def _expire(row: HarnessSourceReview) -> HarnessSourceReview:
    stale = row.state == State.ACCEPTING and _acceptance_stale(row)
    if not stale and not _due(row):
        return row
    owner = (
        HostedHarnessJob.no_workspace_objects.select_for_update()
        .filter(pk=row.owner_id)
        .first()
    )
    # A worker lost mid-acceptance never runs its failure path; give the review back for a retry.
    if stale:
        _fail_acceptance(row.id, _attempt(row), "source_acceptance_timed_out")
        row.refresh_from_db()
    if _due(row):
        if _waits_on_design_reading(row, owner):
            return row
        expired = HarnessSourceReview.objects.filter(
            pk=row.id, revision=row.revision, expires_at=row.expires_at
        ).update(state=State.EXPIRED, revision=row.revision + 1, preview={})
        if expired:
            _notify_review_state(
                row.organization_id,
                row.workspace_id,
                row.owner_id,
                row.id,
                State.EXPIRED,
            )
        row.refresh_from_db()
        if row.state == State.EXPIRED:
            _end_parked_owner(row)
    return row


def public_review(row: HarnessSourceReview) -> dict:
    result = {
        "id": str(row.id),
        "state": row.state,
        "revision": row.revision,
        "scope": {
            "kind": row.owner_kind,
            "id": str(row.owner_id),
            **_without_refresh(row.basis),
        },
        "draft_digest": row.draft_digest or None,
        "preview": public_source_preview(row.preview),
        "receipt": row.receipt,
        "expires_at": row.expires_at,
        # Why the last acceptance failed; the review is back to ready for a retry.
        "acceptance_error": (row.acceptance or {}).get("error"),
    }
    if is_refresh(row):
        # Set once the refresh's versions were made, or left open for the Save bar.
        result["refresh"] = (row.receipt or {}).get("refresh")
        result["scenario_generation"] = None
    elif row.owner_kind == Owner.ENVIRONMENT and row.state == State.ACCEPTED:
        from simulate.services.harness_source_generation import summary

        generation = HarnessSourceScenarioGeneration.objects.filter(review=row).first()
        result["scenario_generation"] = (
            summary(generation) if generation is not None else None
        )
    return result


@contextmanager
def _accepting_review(review_id, scope):
    with transaction.atomic():
        row = _expire(_find(review_id, scope, lock=True))
        if row.state != State.EXPIRED:
            yield row
            return
    raise _conflict("The source review expired. Prepare the sources again.")


def get_review(request, review_id) -> dict:
    scope = require_source_scope(request, write=False)
    row = _expire(_find(review_id, scope))
    resolve_legacy_filenames([row], scope)
    return public_review(row)


def reprepare_review(
    request,
    review_id,
    *,
    expected_revision,
    idempotency_key,
    target_table=None,
    schema_repairs=(),
    environment=None,
    expected_draft=None,
    redact_text_sources=(),
    synthetic_text_sources=(),
    keep_text_sources=(),
):
    scope = require_source_scope(request, write=True)
    if environment:
        scope["owner_id"] = environment.id
    repair_request = schema_digest(
        {
            "key": idempotency_key,
            "expected_revision": expected_revision,
            "redact_text_sources": sorted(redact_text_sources),
            **(
                {"synthetic_text_sources": sorted(synthetic_text_sources)}
                if synthetic_text_sources
                else {}
            ),
            **(
                {"keep_text_sources": sorted(keep_text_sources)}
                if keep_text_sources
                else {}
            ),
            "target_table": target_table,
            "schema_repairs": schema_repairs,
        }
    )
    with _accepting_review(review_id, scope) as row:
        if environment and (
            row.owner_kind != Owner.ENVIRONMENT
            or row.basis["draft"] != sources._ref_value(expected_draft)
        ):
            raise _conflict()
        if row.state == State.READING and row.staged_digest:
            # The same repair, asked again while it is still being prepared.
            pending = _read_staging(row).get("pending") or {}
            if pending.get("repair_request") == repair_request:
                return public_review(row)
            raise _conflict()
        if row.state not in _REVIEWABLE or not row.staged_digest:
            raise _conflict()
        staged = _read_staging(row)
        if staged["review_id"] != str(row.id):
            raise _conflict()
        if staged.get("repair_request") == repair_request:
            return public_review(row)
        if row.owner_kind == Owner.ENVIRONMENT:
            # Before the source processor reads the sources again.
            _require_no_unsaved_scenario_edits(row.owner)
        if (
            (
                row.state != State.NEEDS_REPAIR
                and not (target_table and row.preview.get("destination_tables"))
            )
            or row.revision != expected_revision
            or not staged.get("retained_inputs")
        ):
            raise _conflict(
                "This source preview changed. Reload it before choosing a repair."
            )
        _required_basis(row, row.owner)
        captured = _captured(staged["retained_inputs"])
        kb_files = defaultdict(set)
        for item in captured:
            if item.origin.get("kind") == "knowledge_base":
                kb_files[item.origin["kb_id"]].add(item.origin["file_id"])
        for kb_id, file_ids in kb_files.items():
            kb = authorized_knowledge_base(request, kb_id)
            if kb.files.filter(pk__in=file_ids).count() != len(file_ids):
                raise _not_found()
        privacy_sources = (
            set(redact_text_sources)
            | set(synthetic_text_sources)
            | set(keep_text_sources)
        )
        if privacy_sources:
            flagged = {
                issue.get("span", {}).get("source_id")
                for issue in row.preview.get("diagnostics", [])
                if issue["code"] == "source_privacy_unresolved"
            }
            if privacy_sources - flagged:
                raise _conflict("Select a source with a privacy finding.")
        if row.owner_kind == Owner.ENVIRONMENT and (target_table or privacy_sources):
            scope = {
                **row.basis,
                "expected_draft": row.basis["draft"],
                "target_table": target_table or row.basis.get("target_table"),
            }
            basis, schema = _owner_basis(
                row.owner,
                Owner.ENVIRONMENT,
                scope,
                records=row.basis.get("record_mapping_required", True),
            )
        elif _build_selection(row.owner, row.owner_kind):
            basis, schema = _build_basis(
                row.owner,
                row.owner_kind,
                target_table or row.basis.get("target_table"),
                captured,
            )
            if schema_repairs and schema is not None:
                raise _conflict("Schema repairs require an inferred simulation schema.")
        elif privacy_sources:
            basis, schema = _owner_basis(row.owner, row.owner_kind, row.basis)
        else:
            raise _conflict("This review does not support that repair.")
        # A failed repair puts this back, so the earlier draft keeps its own basis.
        previous = {
            "staged_digest": row.staged_digest,
            "preview": row.preview,
            "basis": row.basis,
        }
        row.basis = basis
        row.state = State.READING
        row.save(update_fields=["state", "basis"])
        return public_review(
            _stage(
                row,
                lambda: captured,
                schema,
                _merged_repairs(
                    staged.get("prepare_options", {}).get("schema_repairs", ()),
                    schema_repairs,
                ),
                repair_request=repair_request,
                previous=previous,
                synthetic_text_sources=sorted(
                    set(synthetic_text_sources)
                    | set(
                        staged.get("prepare_options", {}).get(
                            "synthetic_text_sources", ()
                        )
                    )
                ),
                redact_text_sources=sorted(
                    set(redact_text_sources)
                    | set(
                        staged.get("prepare_options", {}).get("redact_text_sources", ())
                    )
                ),
                keep_text_sources=sorted(
                    set(keep_text_sources)
                    | set(
                        staged.get("prepare_options", {}).get("keep_text_sources", ())
                    )
                ),
            )
        )


def cancel_review(
    request, review_id, *, expected_revision, expected_draft_digest
) -> dict:
    with transaction.atomic():
        row = _expire(
            _find(review_id, require_source_scope(request, write=True), lock=True)
        )
        if row.state == State.CANCELLED:
            return public_review(row)
        # Cancelling an acceptance in flight: its late finishing write is refused on state.
        if row.state not in {State.READING, State.ACCEPTING, *_REVIEWABLE} or (
            expected_revision,
            expected_draft_digest or "",
        ) != (row.revision, row.draft_digest):
            raise _conflict()
        row.state = State.CANCELLED
        row.revision += 1
        row.preview = {}
        row.save(update_fields=["state", "revision", "preview"])
        _end_parked_owner(row)
        return public_review(row)


def _read_staging(row: HarnessSourceReview) -> dict:
    try:
        body = sources._get_private(_staging_key(row))
    except S3Error:
        raise _conflict("The prepared sources are no longer available.") from None
    if hashlib.sha256(body).hexdigest() != row.staged_digest:
        raise _conflict()
    staged = json.loads(body)
    if not isinstance(staged, dict):
        raise _conflict("The prepared source review is invalid.")
    return staged


def _acceptance_digest(decisions, revision, draft_digest) -> str:
    return hashlib.sha256(
        sources._canonical(
            {"review": decisions, "revision": revision, "draft_digest": draft_digest}
        )
    ).hexdigest()


def _accept(
    request,
    row,
    *,
    expected_revision,
    expected_draft_digest,
    decisions,
    idempotency_key,
):
    """Validate and record an acceptance, then hand the sandbox apply to a background task."""
    from simulate.services.harness_designs import design_base_url

    if is_refresh(row):
        raise _conflict("A source refresh is accepted from its Review changes drawer.")
    digest = _acceptance_digest(decisions, expected_revision, expected_draft_digest)
    if row.state == State.ACCEPTED:
        if row.acceptance_key == idempotency_key and row.acceptance_digest == digest:
            if row.owner_kind == Owner.ENVIRONMENT:
                from simulate.services.harness_source_generation import reserve

                reserve(row, request.user, refuse_unsaved_edits=True)
            if _build_selection(row.owner, row.owner_kind):
                from simulate.services.harness_designs import schedule_reviewed_design

                schedule_reviewed_design(row.owner, design_base_url(request))
            return row
        raise _conflict("This source review has already been accepted.")
    if row.state == State.ACCEPTING:
        if row.acceptance_key == idempotency_key and row.acceptance_digest == digest:
            return row
        raise _conflict("This source review is already being accepted.")
    if (
        row.state not in _REVIEWABLE
        or not row.draft_digest
        or not row.staged_digest
        or (row.revision, row.draft_digest)
        != (expected_revision, expected_draft_digest)
    ):
        raise _conflict()
    return _begin_acceptance(
        row,
        decisions,
        reviewer_id=str(request.user.id),
        request=request,
        return_state=row.state,
        base_url=design_base_url(request)
        if _build_selection(row.owner, row.owner_kind)
        else None,
        key=idempotency_key,
        digest=digest,
    )


def _begin_acceptance(
    row,
    decisions,
    *,
    reviewer_id: str,
    request,
    return_state: str,
    base_url: str | None,
    key: str,
    digest: str,
):
    """Check a reviewable row's decisions and record its acceptance; the one writer of it.

    Without a request the Knowledge Base access re-check is skipped: a source refresh ran it
    on the upstream file when it was asked for.
    """
    owner = row.owner
    if row.owner_kind == Owner.ENVIRONMENT:
        # Before the acceptance is recorded, so no job is queued and nothing is spent.
        _require_no_unsaved_scenario_edits(owner)
    _required_basis(row, owner)
    if row.owner_kind == Owner.BUILD_JOB and design_review_waiting(owner):
        raise _conflict("Approve these sources with the design on its review page.")
    if _build_selection(owner, row.owner_kind):
        from simulate.services.harness_usage import require_harness_authoring

        require_harness_authoring(str(owner.organization_id))
    if (
        row.owner_kind != Owner.ENVIRONMENT
        and HarnessSourceReview.objects.filter(
            owner=owner,
            owner_kind=row.owner_kind,
            basis=row.basis,
            state__in=[State.ACCEPTING, State.ACCEPTED],
        ).exists()
    ):
        raise _conflict("A source review was already accepted for this checkpoint.")
    # Refuse bad decisions and lost Knowledge Base access now, not in the background.
    sources._checked_review(request, _read_staging(row), decisions)
    # A refresh generates no scenarios, so it needs no generation capacity.
    if row.owner_kind == Owner.ENVIRONMENT and not is_refresh(row):
        from simulate.services.harness_source_generation import (
            acceptance_generates_scenarios,
            require_environment_generation_capacity,
        )

        if acceptance_generates_scenarios(row.preview, decisions):
            from simulate.services.harness_usage import require_harness_authoring

            require_environment_generation_capacity(owner, exclude_review_id=row.pk)
            require_harness_authoring(str(owner.organization_id))
    row.acceptance = {
        "decisions": decisions,
        "reviewer_id": reviewer_id,
        "base_url": base_url,
        "return_state": return_state,
        "started_at": timezone.now().isoformat(),
        # Fences each finishing write to this acceptance: a retry with the same decisions,
        # and so the same digest, is a new attempt a timed-out one cannot complete.
        "attempt": uuid4().hex,
    }
    row.acceptance_key = key
    row.acceptance_digest = digest
    row.state = State.ACCEPTING
    row.save(
        update_fields=["acceptance", "acceptance_key", "acceptance_digest", "state"]
    )
    _start_after_commit(dispatch_acceptance, row.id, _attempt(row))
    row.refresh_from_db()
    return row


def _attempt(row: HarnessSourceReview) -> str | None:
    return (row.acceptance or {}).get("attempt")


def _fail_acceptance(review_id, attempt: str | None, code: str) -> bool:
    """Put the review back where it was accepted from, with the error, ready for a retry."""
    with transaction.atomic():
        row = (
            HarnessSourceReview.objects.filter(
                pk=review_id, state=State.ACCEPTING, acceptance__attempt=attempt
            )
            .only(
                "id",
                "organization_id",
                "workspace_id",
                "owner_id",
                "owner_kind",
                "acceptance",
            )
            .first()
        )
        if row is None:
            return False
        if row.owner_kind == Owner.BUILD_JOB:
            # Lock the owner before updating the review to match approve/_expire lock order.
            HostedHarnessJob.no_workspace_objects.select_for_update().filter(
                pk=row.owner_id
            ).first()
        return_state = (row.acceptance or {}).get("return_state") or State.READY
        updated = bool(
            HarnessSourceReview.objects.filter(
                pk=row.pk, state=State.ACCEPTING, acceptance__attempt=attempt
            ).update(
                state=return_state,
                acceptance_key="",
                acceptance_digest="",
                acceptance={"error": code},
            )
        )
        if updated:
            _notify_review_state(
                row.organization_id,
                row.workspace_id,
                row.owner_id,
                row.id,
                return_state,
            )
        if updated and row.owner_kind == Owner.BUILD_JOB:
            from simulate.services.harness_design_review import (
                reopen_after_sources_refused,
            )

            reopen_after_sources_refused(row.owner_id, row.id)
        return updated


def dispatch_acceptance(review_id, attempt: str | None) -> bool:
    from simulate.tasks.environment_source_imports import (
        accept_environment_source_review,
    )

    try:
        accept_environment_source_review.apply_async(
            args=[str(review_id)],
            task_id=f"environment-source-accept-{review_id}-{uuid4().hex}",
            id_conflict_policy=WorkflowIDConflictPolicy.USE_EXISTING,
            dispatch_timeout_seconds=30,
        )
    except (OSError, RuntimeError, TemporalError):
        _fail_acceptance(review_id, attempt, _ACCEPT_DISPATCH_ERROR)
        return False
    return True


def process_acceptance(review_id, *, retry_available=False) -> None:
    """Run the sandbox accept outside any transaction, then record it in a short one."""
    row = (
        HarnessSourceReview.objects.select_related("owner")
        .filter(pk=review_id, state=State.ACCEPTING)
        .first()
    )
    if row is None:
        return
    attempt = _attempt(row)
    try:
        pending = row.acceptance or {}
        user = get_user_model().objects.get(pk=pending["reviewer_id"])
        staged = _read_staging(row)
        applied: Any
        if row.owner_kind == Owner.ENVIRONMENT:
            applied = sources.apply_environment_review(
                user, row.owner, staged, pending["decisions"]
            )
        else:
            applied = sources.accept_checkpoint_review(
                user, row.owner, staged, pending["decisions"]
            )
        _record_acceptance(row.id, attempt, user, staged, applied)
    except Exception as exc:
        code, retryable = _failure_code(exc)
        logger.warning(
            "Environment source review %s acceptance failed: %s (%s)",
            row.id,
            code,
            type(exc).__name__,
            exc_info=not isinstance(exc, (HostedHarnessError, DataError)),
        )
        if retryable and retry_available:
            raise
        _fail_acceptance(row.id, attempt, code)
        if retryable:
            raise


@transaction.atomic
def _record_acceptance(review_id, attempt, user, staged, applied) -> None:
    row = (
        HarnessSourceReview.objects.select_related("owner")
        .select_for_update()
        .get(pk=review_id)
    )
    if row.state != State.ACCEPTING or _attempt(row) != attempt:
        return
    owner = row.owner
    _required_basis(row, owner)
    pending = row.acceptance or {}
    decisions = pending["decisions"]
    base_url = pending["base_url"]
    if row.owner_kind == Owner.ENVIRONMENT:
        result, artifact_digest = sources.record_environment_review(
            user, owner, row.basis, applied
        )
    else:
        result, artifact_digest = applied
    accepted_at = timezone.now().isoformat()
    text_privacy = staged.get("text_privacy", {})
    kept = sorted(
        {
            *(sid for sid, mode in text_privacy.items() if mode == "keep"),
            *(
                review["source_id"]
                for review in decisions.get("record_reviews", [])
                if review.get("personal_data_mode") == "keep"
            ),
        }
    )
    row.receipt = {
        **result,
        "review_id": str(row.id),
        "accepted_revision": row.revision,
        # Consent record: who chose to store detected personal data unchanged.
        **(
            {
                "personal_data_kept": {
                    "source_ids": kept,
                    "accepted_by": str(user.id),
                    "accepted_at": accepted_at,
                }
            }
            if kept
            else {}
        ),
    }
    from simulate.services.harness_source_generation import (
        decision_choices,
        resolved_source_visibility,
    )

    choices = decision_choices(decisions)
    for source in row.preview.get("sources", []):
        decision = choices.get(source["pin"]["source_id"], {})
        source["updated_at"] = accepted_at
        privacy = text_privacy.get(source["pin"]["source_id"])
        # Redacted text holds no personal data, so it reads back as "none".
        mode = decision.get("personal_data_mode") or (
            "none" if privacy == "redact" else privacy
        )
        if mode:
            source["personal_data_mode"] = mode
        if "audience" in decision:
            visibility = resolved_source_visibility(source, decision)
            if visibility is not None:
                source["visibility"] = visibility
        if "rules" in decision:
            source["accepted_rule_ids"] = [
                rule["proposal"]["rule_id"]
                for rule in decision["rules"]
                if rule.get("decision") == "accepted"
                and isinstance(rule.get("proposal"), dict)
                and "rule_id" in rule["proposal"]
            ]
        if "fields" in decision:
            source["accepted_mappings"] = [
                {
                    key: field[key]
                    for key in (
                        "source_field",
                        "target_field",
                        "data_type",
                        "is_stable_id",
                    )
                    if key in field
                }
                for field in decision["fields"]
            ]
    row.snapshot_digest = result["snapshot_digest"]
    row.accepted_artifact_digest = artifact_digest
    row.state = State.ACCEPTED
    row.revision += 1
    row.acceptance = None
    row.save(
        update_fields=[
            "acceptance",
            "receipt",
            "snapshot_digest",
            "acceptance_key",
            "acceptance_digest",
            "accepted_artifact_digest",
            "preview",
            "state",
            "revision",
        ]
    )
    # A refresh's finish step makes its versions instead of generating scenarios.
    if row.owner_kind == Owner.ENVIRONMENT and not is_refresh(row):
        from simulate.services.harness_source_generation import reserve

        reserve(row, user)
    if _build_selection(owner, row.owner_kind):
        from simulate.services.harness_designs import (
            PENDING_DISPATCH,
            schedule_reviewed_design,
        )

        pin_key = (
            "design_source_pin"
            if row.owner_kind == Owner.DESIGN
            else "build_source_pin"
        )
        owner.payload["metadata"][pin_key] = {
            "owner_id": str(owner.id),
            "review_id": str(row.id),
            "id": result["snapshot_id"],
            "digest": row.snapshot_digest,
            **(
                {"schema_digest": row.basis["schema_digest"]}
                if row.owner_kind == Owner.BUILD_JOB
                else {}
            ),
        }
        owner.current_stage = PENDING_DISPATCH
        owner.save(update_fields=["payload", "current_stage", "updated_at"])
        schedule_reviewed_design(owner, base_url)


def accept_review(
    request,
    review_id,
    *,
    expected_revision,
    expected_draft_digest,
    expected_schema_digest,
    decisions,
    idempotency_key,
) -> dict:
    scope = require_source_scope(request, write=True)
    with _accepting_review(review_id, scope) as row:
        if row.basis["schema_digest"] != expected_schema_digest:
            raise _conflict("The reviewed destination schema changed.")
        return public_review(
            _accept(
                request,
                row,
                expected_revision=expected_revision,
                expected_draft_digest=expected_draft_digest,
                decisions=decisions,
                idempotency_key=idempotency_key,
            )
        )


def accept_environment_review(
    request,
    owner,
    review_id,
    *,
    version_id,
    draft,
    draft_digest,
    decisions,
    revision=None,
    idempotency_key=None,
) -> dict:
    scope = {
        "owner_id": owner.id,
        "organization_id": owner.organization_id,
        "workspace_id": owner.workspace_id,
    }
    request_scope = require_source_scope(request, write=True)
    if any(
        request_scope[key] != scope[key] for key in ("organization_id", "workspace_id")
    ):
        raise _not_found()
    with _accepting_review(review_id, scope) as row:
        if row.owner_kind != Owner.ENVIRONMENT or (
            row.basis["environment_version_id"],
            row.basis["draft"],
        ) != (
            str(version_id),
            {
                "id": str(draft["id"]) if draft["id"] else None,
                "revision": draft["revision"],
            },
        ):
            raise _conflict()
        expected_revision = (
            revision
            if revision is not None
            else row.revision - (row.state == State.ACCEPTED)
        )
        row = _accept(
            request,
            row,
            expected_revision=expected_revision,
            expected_draft_digest=draft_digest,
            decisions=decisions,
            idempotency_key=idempotency_key or str(review_id),
        )
        if row.state == State.ACCEPTING:
            # Applied in the background: poll the review for its receipt.
            return {"review_id": str(row.id), "state": row.state}
        if not isinstance(row.receipt, dict):
            raise _conflict("The accepted source review receipt is missing.")
        return row.receipt


def accepted_source_snapshot(
    review_id, *, owner: HostedHarnessJob, owner_kind: str
) -> tuple[bytes, dict]:
    """Read a scoped immutable ALK envelope for the sandbox, never for browser serialization."""
    row = _find(
        review_id,
        {
            "owner_id": owner.id,
            "organization_id": owner.organization_id,
            "workspace_id": owner.workspace_id,
            "owner_kind": owner_kind,
            "state": State.ACCEPTED,
        },
    )
    snapshot, receipt = sources.read_accepted_snapshot(
        owner, row.accepted_artifact_digest
    )
    if receipt["review_id"] != str(row.id):
        raise _conflict()
    return snapshot, receipt
