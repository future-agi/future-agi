from __future__ import annotations

import hashlib
import json
import uuid
from types import SimpleNamespace
from typing import Any

import structlog
from django.db import transaction
from django.db.models import Q

from simulate.models import HarnessSourceReview, HostedHarnessJob
from simulate.services.harness_source_summary import resolve_legacy_filenames
from simulate.services.hosted_harness import HostedHarnessError

logger = structlog.get_logger(__name__)

SELECTION_KEY = "build_source_selection"
REVIEW_ID_KEY = "source_review_id"
FIRST_IDEMPOTENCY_KEY = "build-selection"
RETRY_IDEMPOTENCY_KEY = "build-retry"


def _selection(job: HostedHarnessJob) -> dict[str, Any] | None:
    selection = ((job.payload or {}).get("metadata") or {}).get(SELECTION_KEY)
    return selection if isinstance(selection, dict) else None


def _kb_entries(selection: dict[str, Any]) -> list[dict[str, Any]]:
    return [one for one in selection.get("knowledge_base") or [] if one.get("kb_id")]


def _file_names(
    job: HostedHarnessJob, document_ids: list[str], entries: list[dict[str, Any]]
) -> dict[tuple[str, ...], str]:
    origins: list[tuple[str, ...]] = [("document", one) for one in document_ids] + [
        ("kb", str(entry["kb_id"]), str(file_id))
        for entry in entries
        for file_id in entry.get("file_ids") or []
    ]
    found: list[dict[str, Any]] = [
        {
            "origin": (
                {"document_id": origin[1]}
                if origin[0] == "document"
                else {"kb_id": origin[1], "file_id": origin[2]}
            )
        }
        for origin in origins
    ]
    resolve_legacy_filenames(
        [SimpleNamespace(preview={"sources": found})],
        {"organization_id": job.organization_id, "workspace_id": job.workspace_id},
    )
    return {
        origin: source["filename"]
        for origin, source in zip(origins, found, strict=True)
        if source.get("filename")
    }


def source_items(job: HostedHarnessJob) -> list[dict[str, str]]:
    """Each file and Knowledge Base item the build was asked to read, named."""
    from model_hub.models.develop_dataset import KnowledgeBaseFile

    selection = _selection(job)
    if selection is None:
        return []
    document_ids = [str(one) for one in selection.get("document_ids") or []]
    entries = _kb_entries(selection)
    in_workspace = Q(workspace_id=job.workspace_id)
    if job.workspace is None or job.workspace.is_default:
        in_workspace |= Q(workspace_id__isnull=True)
    collections = dict(
        KnowledgeBaseFile.no_workspace_objects.filter(
            in_workspace,
            organization_id=job.organization_id,
            id__in=[str(one["kb_id"]) for one in entries],
        ).values_list("id", "name")
    )
    named = _file_names(job, document_ids, entries)
    kbs = {str(key): value for key, value in collections.items()}
    purposes = selection.get("document_purposes") or {}
    items = [
        {
            "key": f"document:{one}",
            "kind": "document",
            "name": named.get(("document", one)) or "A file that was removed",
            **({"purpose": purpose} if (purpose := purposes.get(one)) else {}),
        }
        for one in document_ids
    ]
    for entry in entries:
        kb_id = str(entry["kb_id"])
        kb_name = kbs.get(kb_id) or "Knowledge Base"
        if not entry.get("file_ids"):
            items.append(
                {"key": f"kb:{kb_id}", "kind": "knowledge_base", "name": kb_name}
            )
            continue
        items.extend(
            {
                "key": f"kb:{kb_id}:{file_id}",
                "kind": "knowledge_base_file",
                "name": named.get(("kb", kb_id, file_id)) or f"A file in {kb_name}",
            }
            for file_id in (str(one) for one in entry["file_ids"])
        )
    return items


def _without(selection: dict[str, Any], key: str) -> dict[str, Any] | None:
    kind, _, rest = key.partition(":")
    documents = [str(one) for one in selection.get("document_ids") or []]
    purposes = dict(selection.get("document_purposes") or {})
    entries = [dict(one) for one in _kb_entries(selection)]
    if kind == "document" and rest in documents:
        documents.remove(rest)
        purposes.pop(rest, None)
    elif kind == "kb":
        kb_id, _, file_id = rest.partition(":")
        entry = next((one for one in entries if str(one["kb_id"]) == kb_id), None)
        if entry is None:
            return None
        if not file_id:
            if entry.get("file_ids"):
                return None
            entries.remove(entry)
        else:
            kept = [str(one) for one in entry.get("file_ids") or []]
            if file_id not in kept:
                return None
            kept.remove(file_id)
            if kept:
                entry["file_ids"] = kept
            else:
                entries.remove(entry)
    else:
        return None
    return {
        **selection,
        "document_ids": documents,
        "document_purposes": purposes,
        "knowledge_base": entries,
    }


def _locked_waiting(job: HostedHarnessJob) -> HostedHarnessJob:
    from simulate.services.harness_design_review import has_review_sources
    from simulate.services.harness_source_reviews import design_review_waiting

    locked = HostedHarnessJob.no_workspace_objects.select_for_update().get(id=job.id)
    if not design_review_waiting(locked):
        raise HostedHarnessError(
            "design_sources_closed",
            "These sources can only change while the design waits for approval",
            status_code=409,
        )
    if not has_review_sources(locked):
        raise HostedHarnessError(
            "design_sources_none",
            "This build has no sources left to read; it is built from the agent alone",
            status_code=409,
        )
    return locked


def _current_review(job: HostedHarnessJob) -> HarnessSourceReview | None:
    review_id = ((job.payload or {}).get("metadata") or {}).get(REVIEW_ID_KEY)
    if review_id is None:
        return None
    return HarnessSourceReview.objects.filter(
        pk=review_id, owner=job, owner_kind=HarnessSourceReview.Owner.BUILD_JOB
    ).first()


def _create(
    request: Any,
    job: HostedHarnessJob,
    idempotency_key: str | None,
    *,
    retry_failed: bool = False,
) -> str:
    from simulate.services.harness_source_reviews import create_review

    selection = _selection(job) or {}
    review = create_review(
        request,
        scope={"kind": HarnessSourceReview.Owner.BUILD_JOB, "id": str(job.id)},
        idempotency_key=idempotency_key,
        document_ids=selection.get("document_ids") or [],
        document_purposes=selection.get("document_purposes") or {},
        knowledge_base=selection.get("knowledge_base") or [],
        retry_failed=retry_failed,
    )
    return str(review["id"])


def retry_sources(request: Any, job: HostedHarnessJob) -> str:
    """Read the sources again after a failed read."""
    from simulate.services.harness_source_reviews import require_source_scope

    require_source_scope(request, write=True)
    with transaction.atomic():
        locked = _locked_waiting(job)
        row = _current_review(locked)
        if row is None:
            raise HostedHarnessError(
                "design_sources_none",
                "This build has no sources left to read; it is built from the agent alone",
                status_code=409,
            )
        review_id = _create(request, locked, row.idempotency_key, retry_failed=True)
    logger.info("design_review_sources_retried", environment_id=str(job.id))
    return review_id


def _next_key(selection: dict[str, Any]) -> str:
    digest = hashlib.sha256(
        json.dumps(selection, sort_keys=True, default=str).encode()
    ).hexdigest()
    return f"{FIRST_IDEMPOTENCY_KEY}:{digest[:32]}"


def remove_source(request: Any, job: HostedHarnessJob, key: str) -> str | None:
    """Drop one item from the build's sources and read what is left; with none left the
    build is reviewed from the agent alone."""
    from simulate.services.harness_source_reviews import (
        close_owner_review,
        require_source_scope,
    )

    require_source_scope(request, write=True)
    with transaction.atomic():
        locked = _locked_waiting(job)
        selection = _selection(locked) or {}
        remaining = _without(selection, key)
        if remaining is None:
            raise HostedHarnessError(
                "design_source_not_found",
                "That source is not part of this build",
                status_code=404,
            )
        close_owner_review(locked)
        metadata = dict(locked.payload.get("metadata") or {})
        if remaining["document_ids"] or remaining["knowledge_base"]:
            metadata[SELECTION_KEY] = remaining
        else:
            metadata.pop(SELECTION_KEY, None)
            metadata.pop(REVIEW_ID_KEY, None)
        locked.payload = {**locked.payload, "metadata": metadata}
        locked.save(update_fields=["payload", "updated_at"])
        review_id = (
            _create(request, locked, _next_key(remaining))
            if SELECTION_KEY in metadata
            else None
        )
    logger.info(
        "design_review_source_removed",
        environment_id=str(job.id),
        sources_left=review_id is not None,
    )
    return review_id


def read_sources_again(request: Any, job: HostedHarnessJob) -> str | None:
    from simulate.services.harness_source_reviews import close_owner_review

    if _selection(job) is None:
        return None
    close_owner_review(job)
    return _create(request, job, f"{RETRY_IDEMPOTENCY_KEY}:{uuid.uuid4().hex}")
