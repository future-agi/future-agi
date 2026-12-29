"""Environment designs (`environment-releases.md` §7.9).

A design is a hosted job in which the environment's builder designs a test environment from a
person's requirements, optionally starting from a root release (a template) and their uploaded
documents, and seals it into an environment release and base suite. The platform registers both
as the organization's own releases; from then on the design offers what a prebuilt environment
does: use it with your agent (adaptation), run our agent on it, or customize it again.

A design has no agent and no source. Its payload carries `metadata.design`, written here only,
and its launch stages the template's archives, the documents and, for a design continued after
it parked at an unanswered question, the checkpointed workspace.
"""

from __future__ import annotations

import hashlib
import io
import json
import logging
import os
import re
import shlex
import tarfile
import tempfile
import zipfile
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path
from typing import Any, cast

from django.conf import settings
from django.db import transaction
from django.db.models import Exists, OuterRef, Q, QuerySet
from django.utils import timezone

from simulate.constants.harness_environment import (
    AGENT_TYPE_CHAT,
    AGENT_TYPE_VOICE,
    STATUS_AWAITING_APPROVAL,
    STATUS_DESIGNING,
    SYNTHETIC_MODALITIES,
    SYNTHETIC_MODALITY_SPEECH_ASR,
)
from simulate.models import (
    HarnessDesignDocument,
    HarnessEnvironmentRelease,
    HarnessSourceReview,
    HarnessSuiteRelease,
    HostedHarnessConversation,
    HostedHarnessConversationMessage,
    HostedHarnessJob,
)
from simulate.services.harness_releases import (
    _chain,
    _download,
    _error,
    _release_archives,
    _visible,
    copy_modality,
    design_world_outputs,
    index_suite_release_scenarios,
    register_release,
    scenario_document_path,
)
from simulate.services.harness_storage import put_private, read_private
from simulate.services.hosted_harness import HostedHarnessError

logger = logging.getLogger(__name__)

DESIGN_OUTPUT = "/work/authoring/design-output"
# A design's output is its sealed releases, as a copy's is: more is not its output.
DESIGN_OUTPUT_MAX_BYTES = 64 * 1024 * 1024
# Synthetic modality corpora bundle binary PNG/WAV Parquet shards (100-2000 items).
SYNTHETIC_DESIGN_OUTPUT_MAX_BYTES = 512 * 1024 * 1024
DESIGN_OUTPUT_MEMBERS_MAX = 10_000
DOCUMENTS_ROOT = "/work/documents"
DOCUMENTS_ARCHIVE = "/work/documents.tar.gz"
CONTAINER_IMAGE_INSPECTION = "/work/container-image.json"
PRIVATE_SNAPSHOT = "/run/futureagi/design-snapshot.json"
PRIVATE_CONTROLLER_JOB = "/run/futureagi/reviewed-source-job.json"
AWAITING_REVIEW = "awaiting_source_review"
PENDING_DISPATCH = "source_review_dispatch_pending"
# Codes a design that can be continued ends with: it parked at an unanswered question, or ran
# out of its authoring time with its last checkpoint kept.
CONTINUABLE = frozenset({"design_waiting", "design_unfinished"})
# What one attempt leaves when it ends, relative to the workspace. A later turn's checkpoint
# can carry it, and a continued design would read it as its own result and stop at once.
ATTEMPT_TERMINAL = ("design-output", ".futureagi-build-finished.json")

DOCUMENT_MAX_BYTES = 25 * 1024 * 1024
IMAGE_DOCUMENT_MAX_BYTES = 20 * 1024 * 1024
DESIGN_DOCUMENTS_MAX = 100
DESIGN_DOCUMENTS_MAX_BYTES = 200 * 1024 * 1024
# A docx or xlsx is a zip; one that would expand past these is refused before it is stored.
_UNZIPPED_MAX_BYTES = 200 * 1024 * 1024
_ZIP_MEMBERS_MAX = 10_000
_ZIP_RATIO_MAX = 100
_TEXT_TYPES = {
    ".csv": "text/csv",
    ".tsv": "text/tab-separated-values",
    ".json": "application/json",
    ".jsonl": "application/jsonl",
    ".txt": "text/plain",
    ".md": "text/markdown",
}
_ZIP_TYPES = {
    ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    ".xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
}
# suffix -> (content type, does the body carry that format's signature)
_AUDIO = {
    ".wav": ("audio/wav", lambda b: b[:4] == b"RIFF" and b[8:12] == b"WAVE"),
    ".mp3": (
        "audio/mpeg",
        lambda b: (
            b[:3] == b"ID3" or (len(b) > 1 and b[0] == 0xFF and b[1] & 0xE0 == 0xE0)
        ),
    ),
    ".m4a": ("audio/mp4", lambda b: b[4:8] == b"ftyp"),
}
_IMAGE = {
    ".png": ("image/png", lambda b: b.startswith(b"\x89PNG\r\n\x1a\n")),
    ".jpg": ("image/jpeg", lambda b: b.startswith(b"\xff\xd8\xff")),
    ".jpeg": ("image/jpeg", lambda b: b.startswith(b"\xff\xd8\xff")),
}
_SLUG = re.compile(r"[^a-z0-9]+")


# --- documents -----------------------------------------------------------------------------------


def document_type(name: str, body: bytes) -> str:
    """The document's content type, decided by its signature and checked before it is stored:
    a PDF, a docx or xlsx whose zip would not expand too far, a wav, mp3 or m4a, or UTF-8 text."""
    suffix = Path(name).suffix.lower()
    if body.startswith(b"%PDF-"):
        if suffix != ".pdf":
            raise _error("document_unsupported", f"{name} is a PDF; name it .pdf", 415)
        return "application/pdf"
    if body.startswith(b"PK\x03\x04"):
        if suffix not in _ZIP_TYPES:
            raise _error(
                "document_unsupported", f"{name}: a zip that is not .docx or .xlsx", 415
            )
        try:
            with zipfile.ZipFile(io.BytesIO(body)) as archive:
                members = archive.infolist()
        except zipfile.BadZipFile as exc:
            raise _error(
                "document_unsupported", f"{name} is not a valid {suffix}", 415
            ) from exc
        unzipped = sum(member.file_size for member in members)
        if (
            len(members) > _ZIP_MEMBERS_MAX
            or unzipped > _UNZIPPED_MAX_BYTES
            or unzipped / max(1, len(body)) > _ZIP_RATIO_MAX
        ):
            raise _error(
                "document_unsupported", f"{name} expands too far to be read safely", 415
            )
        return _ZIP_TYPES[suffix]
    if suffix in _AUDIO:
        content_type, is_audio = _AUDIO[suffix]
        if not is_audio(body):
            raise _error(
                "document_unsupported",
                f"{name} is not a valid {suffix} audio file",
                415,
            )
        return content_type
    if suffix in _IMAGE:
        if len(body) > IMAGE_DOCUMENT_MAX_BYTES:
            raise _error(
                "document_too_large", "an image document may be at most 20 MB", 413
            )
        content_type, is_image = _IMAGE[suffix]
        if not is_image(body):
            raise _error(
                "document_unsupported",
                f"{name} is not a valid {suffix} image file",
                415,
            )
        return content_type
    if suffix in _TEXT_TYPES:
        try:
            body.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise _error(
                "document_unsupported", f"{name} is not UTF-8 text", 415
            ) from exc
        return _TEXT_TYPES[suffix]
    raise _error(
        "document_unsupported",
        f"{name}: upload a PDF, DOCX, XLSX, CSV, TSV, JSON, JSONL, TXT, Markdown, PNG, JPG, WAV, MP3 or M4A file",
        415,
    )


def store_design_document(
    organization, workspace, user, *, name: str, body: bytes
) -> HarnessDesignDocument:
    if len(body) > DOCUMENT_MAX_BYTES:
        raise _error("document_too_large", "a document may be at most 25 MB", 413)
    name = Path(name.replace("\\", "/")).name[:255]
    if not name or name.startswith("."):
        raise _error("document_unsupported", "the document has no file name", 415)
    content_type = document_type(name, body)
    document = HarnessDesignDocument(
        organization=organization,
        workspace=workspace,
        uploaded_by=user if getattr(user, "is_authenticated", False) else None,
        name=name,
        content_type=content_type,
        sha256=hashlib.sha256(body).hexdigest(),
        size=len(body),
    )
    document.object_key = f"harness-design-documents/{organization.id}/{document.id}{Path(name).suffix.lower()}"
    put_private(document.object_key, body, content_type)
    document.save()
    return document


def serialize_document(document: HarnessDesignDocument) -> dict[str, Any]:
    return {
        "id": str(document.id),
        "name": document.name,
        "content_type": document.content_type,
        "sha256": document.sha256,
        "size": document.size,
    }


def design_source_basis(job, target_table, captured):
    from simulate.services.harness_releases import template_source_columns
    from simulate.services.harness_source_reviews import (
        _data_type,
        schema_digest,
        table_choices,
    )

    template = ((job.payload.get("metadata") or {}).get("design") or {}).get("template")
    basis = {"revision": 1, "schema_digest": None}
    if not template:
        if target_table:
            raise _error(
                "source_schema_invalid", "Scratch designs have no template table.", 422
            )
        return basis, None
    ref = template["environment"][0]["digest"]
    basis["template_digest"] = ref
    if not any(item.role == "seed_records" for item in captured) and not target_table:
        return basis, None
    release = _visible(HarnessEnvironmentRelease, job.organization, ref)
    if release is None:
        raise _error("release_not_found", "Template environment not found.", 404)
    tables = template_source_columns(release)
    if not tables:
        raise _error(
            "source_destination_unavailable",
            "This template has no record tables. Choose another template or start a scratch design.",
            422,
        )
    if len(tables) > 1:
        fields = {
            name: {column.casefold() for column, _, _ in columns}
            for name, columns in tables.items()
        }
        basis.update(table_choices(captured, fields))
        if target_table is None:
            return basis, None
    table = target_table or next(iter(tables))
    if table not in tables:
        raise _error(
            "source_schema_invalid", "Choose a table from the pinned template.", 422
        )
    schema = {
        "fields": [
            {"name": name, "data_type": _data_type(kind), "required": bool(required)}
            for name, kind, required in sorted(tables[table])
        ]
    }
    return {
        **basis,
        "schema_digest": schema_digest(schema),
        "target_table": table,
    }, schema


def design_base_url(request) -> str:
    """Where the gateway workflow reaches the platform: the configured public URL,
    never the request's Host."""
    from simulate.services.hosted_harness_ingress import _public_base_url

    return _public_base_url(request)


def schedule_reviewed_design(job, base_url):
    """Persist acceptance before the workflow starts; a repeated accept retries failed dispatch."""
    if job.current_stage != PENDING_DISPATCH:
        return
    transaction.on_commit(lambda: dispatch_reviewed_design(job.id, base_url))


def recover_reviewed_designs(base_url):
    """Deliver durable approvals left pending by a scheduler outage or process restart."""
    pending = (
        HostedHarnessJob.no_workspace_objects.filter(
            current_stage=PENDING_DISPATCH,
            state=HostedHarnessJob.State.QUEUED,
            deleted=False,
        )
        .order_by("updated_at")
        .values_list("id", flat=True)[:50]
    )
    count = 0
    for job_id in list(pending):
        try:
            dispatch_reviewed_design(job_id, base_url)
            count += 1
        except HostedHarnessError:
            logger.warning("reviewed_design_dispatch_pending job=%s", job_id)
    return count


@transaction.atomic
def dispatch_reviewed_design(job_id, base_url):
    from temporalio.exceptions import TemporalError, WorkflowAlreadyStartedError

    from simulate.temporal.client import start_hosted_harness_gateway_workflow

    job = HostedHarnessJob.no_workspace_objects.select_for_update().get(pk=job_id)
    # PENDING_DISPATCH marks one approval waiting to start; dispatching it moves the
    # job on, so each approval starts the build once.
    if (
        job.current_stage != PENDING_DISPATCH
        or job.state != HostedHarnessJob.State.QUEUED
    ):
        return
    # The build's gateway workflow may have run before even with no attempt on
    # record, since a run can end before it registers one. So every approval asks
    # first: while that run is still returning, starting the same workflow id would
    # attach to it and launch nothing, so the approval stays pending. Once no run is
    # open, the start may replay a closed one. The stage check above, under the row
    # lock, starts each approval once, so only a new approval can replay the run.
    from simulate.services.harness_build_retry import _refuse_while_workflow_exits

    _refuse_while_workflow_exits(job)
    retry = job.payload["retry"]
    try:
        start_hosted_harness_gateway_workflow(
            str(job.id),
            base_url,
            retry["max_infrastructure_attempts"],
            retry["initial_backoff_seconds"],
            retry["max_backoff_seconds"],
            allow_completed_replay=True,
        )
    except WorkflowAlreadyStartedError:
        pass
    except (OSError, RuntimeError, TemporalError):
        raise HostedHarnessError(
            "source_dispatch_unavailable",
            "The approved design could not be scheduled. Retry acceptance.",
            status_code=503,
            retryable=True,
        ) from None
    job.current_stage = "queued"
    job.deadline_at = timezone.now() + timedelta(
        seconds=job.payload["runtime"]["max_duration_seconds"]
    )
    job.save(update_fields=["current_stage", "deadline_at", "updated_at"])


def _documents(
    organization, ids: list[Any], *, workspace_id=None, allow_duplicate_names=False
) -> list[HarnessDesignDocument]:
    wanted = [str(one) for one in ids]
    if len(set(wanted)) != len(wanted):
        raise _error("design_invalid", "a document is listed twice")
    if len(wanted) > DESIGN_DOCUMENTS_MAX:
        raise _error(
            "design_invalid", f"a design takes at most {DESIGN_DOCUMENTS_MAX} documents"
        )
    found = {
        str(one.id): one
        for one in HarnessDesignDocument.no_workspace_objects.filter(
            organization=organization,
            workspace_id=workspace_id,
            id__in=wanted,
            deleted=False,
        )
    }
    if missing := [one for one in wanted if one not in found]:
        raise _error(
            "document_not_found", f"documents not found: {', '.join(missing)}", 404
        )
    documents = [found[one] for one in wanted]
    names = [one.name for one in documents]
    if not allow_duplicate_names and (
        repeated := sorted({name for name in names if names.count(name) > 1})
    ):
        # The sandbox stages each document under its name, so one would replace the other.
        raise _error(
            "design_documents_duplicate_name",
            f"documents share a name: {', '.join(repeated)}; rename one and upload it again",
        )
    if allow_duplicate_names:
        media_names = [
            one.name
            for one in documents
            if str(one.content_type or "").startswith(("audio/", "image/"))
        ]
        if repeated_media := sorted(
            {name for name in media_names if media_names.count(name) > 1}
        ):
            raise _error(
                "design_documents_duplicate_name",
                f"media documents share a name: {', '.join(repeated_media)}; rename one and upload it again",
            )
    if sum(one.size for one in documents) > DESIGN_DOCUMENTS_MAX_BYTES:
        raise _error(
            "design_invalid", "a design's documents may total at most 200 MiB", 413
        )
    return documents


# --- the job -------------------------------------------------------------------------------------


def is_design(metadata: dict[str, Any]) -> bool:
    # A customize copy also carries `design` (its template); it is launched and finished as a
    # copy. A design with an agent connected onto it (`release_composition`) is an environment.
    return (
        isinstance(metadata.get("design"), dict)
        and not metadata.get("customization")
        and not metadata.get("release_composition")
    )


# The same test, for a queryset.
DESIGN_JOBS = (
    Q(payload__metadata__has_key="design")
    & ~Q(payload__metadata__has_key="customization")
    & ~Q(payload__metadata__has_key="release_composition")
)


def design_of(job: HostedHarnessJob) -> dict[str, Any] | None:
    metadata = (job.payload or {}).get("metadata") or {}
    return metadata["design"] if is_design(metadata) else None


# ALK's approve option, as `chosen_option` matches it: its id, label, or flattened card text.
_APPROVALS = (
    "approve",
    "Build this",
    "Build this: Approve the design and start building",
)
_ENDED = frozenset(
    {
        HostedHarnessJob.State.COMPLETED,
        HostedHarnessJob.State.FAILED,
        HostedHarnessJob.State.CANCELED,
    }
)


def _proposals(job_ref) -> QuerySet[HostedHarnessConversation]:
    return HostedHarnessConversation.no_workspace_objects.filter(
        job=job_ref, blocking_input__has_key="design_proposal"
    )


def _approvals(job_ref) -> QuerySet[HostedHarnessConversationMessage]:
    return HostedHarnessConversationMessage.no_workspace_objects.filter(
        conversation__job=job_ref,
        role=HostedHarnessConversationMessage.Role.USER,
        reply_to__isnull=False,
        content__in=_APPROVALS,
    )


def annotate_design_phase(
    queryset: QuerySet[HostedHarnessJob],
) -> QuerySet[HostedHarnessJob]:
    """What `design_phase` reads, for a page of jobs in the same query."""
    return queryset.annotate(
        design_proposal_open=Exists(_proposals(OuterRef("pk"))),
        design_approved=Exists(_approvals(OuterRef("pk"))),
    )


class _Unset:
    pass


_UNSET = _Unset()


def design_phase(
    job: HostedHarnessJob,
    *,
    source_review: HarnessSourceReview | None | _Unset = _UNSET,
) -> str | None:
    """Whether an unfinished design is waiting on the person or still being drafted, else None.

    Waiting: its sources are ready for review, or its design proposal is open. Reading or
    failed/needs-repair sources block awaiting_approval. Drafting: the person has not yet
    chosen "Build this", so nothing is built. After that it is building like any job.
    shortcut: an approval ALK refuses (the proposal still has open dependencies) reads as
    building until the builder proposes again; ALK records no approval the platform can read.
    """
    design = design_of(job)
    if job.state in _ENDED or design is None:
        return None
    if job.current_stage == AWAITING_REVIEW:
        from simulate.services.harness_environment import (
            _source_review_status_for_job,
            _sources_are_accepting,
        )

        if not isinstance(source_review, _Unset):
            gated = _source_review_status_for_job(job, source_review=source_review)
            accepting = _sources_are_accepting(job, source_review=source_review)
        else:
            gated = _source_review_status_for_job(job)
            accepting = _sources_are_accepting(job)
        if gated:
            return gated
        if accepting:
            return None
        return STATUS_AWAITING_APPROVAL
    if job.current_stage == PENDING_DISPATCH:
        # Accepted sources, launch not started yet: the stage the chat is held back on.
        return None
    proposal_open = getattr(job, "design_proposal_open", None)
    approved = getattr(job, "design_approved", None)
    if proposal_open is None:
        proposal_open = _proposals(job.pk).exists()
    if approved is None:
        approved = _approvals(job.pk).exists()
    if proposal_open:
        return STATUS_AWAITING_APPROVAL
    return None if approved or design.get("approved") else STATUS_DESIGNING


def _was_approved(job: HostedHarnessJob) -> bool:
    """Whether the person approved this design here or in the design it continues."""
    return bool((design_of(job) or {}).get("approved")) or _approvals(job).exists()


def design_slug(name: str) -> str:
    """The sealed environment's name: ALK's release slug, from the person's own name for it."""
    slug = _SLUG.sub("_", name.lower()).strip("_")[:60]
    if not slug or not slug[0].isalpha():
        slug = f"env_{slug}".rstrip("_")
    return slug


def design_payload(
    organization,
    *,
    name: str,
    requirements: str,
    modality: str | None,
    synthesis: dict[str, Any] | None = None,
    template_suite: HarnessSuiteRelease | None = None,
    document_ids: list[Any] | None = None,
    source_selection: dict | None = None,
    target_table: str | None = None,
    personal_data_mode: str | None = None,
    workspace_id=None,
    resume_from: HostedHarnessJob | None = None,
) -> dict[str, Any]:
    """The validated hosted job payload of a design. A template must be a root release: a
    customization is a new root, and an extension cannot be one (decision 2)."""
    from simulate.serializers.harness_job import HarnessDesignCreateSerializer

    template = None
    if template_suite is not None:
        if template_suite.organization_id not in (None, organization.id):
            raise _error("release_not_found", "suite release not found", 404)
        chain = _chain(template_suite)
        if len(chain) != 1:
            raise _error(
                "design_template_invalid",
                f"{chain[-1].name} extends {chain[0].name}; customize a root release",
                422,
            )
        template = {
            "environment": [
                {"digest": one.digest, "name": one.name, "object_key": one.object_key}
                for one in chain
            ],
            "suite": {
                "digest": template_suite.digest,
                "name": template_suite.name,
                "object_key": template_suite.object_key,
            },
        }
    documents = _documents(
        organization,
        source_selection["document_ids"] if source_selection else document_ids or [],
        workspace_id=workspace_id,
        allow_duplicate_names=bool(source_selection),
    )
    serializer = HarnessDesignCreateSerializer(
        data={
            "artifacts": {"level": "full"},
            "scenario_count": len(template_suite.personas) if template_suite else 10,
            "metadata": {"name": name},
        }
    )
    if not serializer.is_valid():
        raise _error("design_invalid", json.dumps(serializer.errors, default=str))
    payload = serializer.validated_data
    payload["metadata"]["design"] = {
        "name": design_slug(name),
        "requirements": requirements,
        "modality": modality
        or (copy_modality(template_suite.environment) if template_suite else None),
        "template": template,
        "documents": [serialize_document(one) for one in documents],
        "resume_from": str(resume_from.id) if resume_from is not None else None,
    }
    if synthesis is not None:
        payload["metadata"]["design"]["synthesis"] = synthesis
    if personal_data_mode and (source_selection or document_ids):
        payload["metadata"]["design"]["personal_data_mode"] = personal_data_mode
    if source_selection:
        payload["metadata"]["design_source_selection"] = {
            **source_selection,
            "target_table": target_table,
        }
    return cast(dict[str, Any], json.loads(json.dumps(payload, default=str)))


def continued_payload(
    organization,
    job: HostedHarnessJob,
    *,
    document_ids: list[Any] | None = None,
) -> dict[str, Any]:
    """A new design that resumes `job` from its last checkpoint, with the same request."""
    design = design_of(job)
    if design is None or job.organization_id != organization.id:
        raise _error("design_not_found", "design not found", 404)
    code = str((job.failure or {}).get("code") or "")
    if job.state != HostedHarnessJob.State.FAILED or code not in CONTINUABLE:
        raise _error(
            "design_not_continuable",
            "only a design that stopped waiting for an answer or out of time can be continued",
            409,
        )
    conversation = HostedHarnessConversation.no_workspace_objects.filter(
        job=job
    ).first()
    if conversation is None or not conversation.latest_workspace_object_key:
        raise _error(
            "design_not_continuable", "this design has no saved checkpoint", 409
        )
    template = design.get("template")
    existing_docs = list(design.get("documents") or [])
    new_docs: list[dict[str, Any]] = []
    if document_ids:
        existing_ids = {str(one.get("id")) for one in existing_docs if one.get("id")}
        existing_names = {
            str(one.get("name")) for one in existing_docs if one.get("name")
        }
        existing_bytes = sum(int(one.get("size") or 0) for one in existing_docs)
        added_ids = [str(one) for one in document_ids if str(one) not in existing_ids]
        if added_ids:
            loaded = _documents(
                organization, added_ids, workspace_id=job.workspace_id
            )
            if len(existing_docs) + len(loaded) > DESIGN_DOCUMENTS_MAX:
                raise _error(
                    "design_invalid",
                    f"a design takes at most {DESIGN_DOCUMENTS_MAX} documents",
                )
            if repeated := sorted(
                {one.name for one in loaded if one.name in existing_names}
            ):
                raise _error(
                    "design_documents_duplicate_name",
                    f"documents share a name: {', '.join(repeated)}; rename one and upload it again",
                )
            if (
                existing_bytes + sum(one.size for one in loaded)
                > DESIGN_DOCUMENTS_MAX_BYTES
            ):
                raise _error(
                    "design_invalid",
                    "a design's documents may total at most 200 MiB",
                    413,
                )
            new_docs = [serialize_document(one) for one in loaded]
    payload = design_payload(
        organization,
        name=str((job.payload.get("metadata") or {}).get("name") or design["name"]),
        requirements=str(design.get("requirements") or ""),
        modality=design.get("modality"),
        synthesis=design.get("synthesis"),
        template_suite=(
            _visible(HarnessSuiteRelease, organization, template["suite"]["digest"])
            if template
            else None
        ),
        document_ids=[],
        workspace_id=job.workspace_id,
        resume_from=job,
    )
    payload["metadata"]["design"]["documents"] = existing_docs + new_docs
    if design.get("personal_data_mode"):
        payload["metadata"]["design"]["personal_data_mode"] = design[
            "personal_data_mode"
        ]
    if design.get("container_image"):
        payload["metadata"]["design"]["container_image"] = design["container_image"]
    if isinstance(design.get("materialization_config"), Mapping):
        payload["metadata"]["design"]["materialization_config"] = dict(
            design["materialization_config"]
        )
    if _was_approved(job):
        # Its checkpoint holds the approved design, so it builds rather than drafts.
        payload["metadata"]["design"]["approved"] = True
    else:
        from simulate.services.harness_design_edits import EDITS_KEY, carried_edits

        carried = carried_edits(job)
        if carried is not None:
            payload["metadata"][EDITS_KEY] = carried
    previous = job.payload["metadata"]
    if previous.get("design_source_selection"):
        if not previous.get("design_source_pin"):
            raise _error(
                "source_review_required",
                "Accept the source review before continuing.",
                409,
            )
        if new_docs:
            raise _error(
                "source_review_required",
                "Adding new documents to a source-reviewed design requires a new source review.",
                409,
            )
        for key in ("design_source_selection", "design_source_pin", "source_review_id"):
            payload["metadata"][key] = previous[key]
    elif new_docs and (
        previous.get("design_source_pin") or previous.get("source_review_id")
    ):
        raise _error(
            "source_review_required",
            "Adding new documents to a source-reviewed design requires a new source review.",
            409,
        )
    return payload


def with_design_attempt(metadata, attempt_id):
    """`metadata` naming the attempt its design control process runs for: agent-learning-kit's
    `DesignJob` requires it, and the design's result and markers carry it back."""
    return {
        **metadata,
        "design": {**metadata["design"], "attempt_id": str(attempt_id)},
    }


@dataclass(frozen=True)
class DesignLaunch:
    """What the gateway puts in a design job's sandbox, and the process it runs there."""

    uploads: tuple[tuple[str, bytes], ...]
    prepare_command: str
    command: str
    receipt: dict | None = None
    documents: tuple = ()
    output_dir: str = DESIGN_OUTPUT
    env: tuple[tuple[str, str], ...] = ()
    egress_hosts: tuple[str, ...] = ()
    execution_target: str = "e2b"
    template_reference: str | None = None

    def guest_metadata(self, metadata, attempt_id):
        return with_design_attempt(metadata, attempt_id)

    def controller_job(self, shared):
        metadata = shared["metadata"]
        return {
            **shared,
            "metadata": {
                **metadata,
                "design": {**metadata["design"], "documents": self.documents},
                "source_review_receipt": self.receipt,
            },
        }


ALLOWED_TTS_BACKENDS: frozenset[str] = frozenset(
    {"auto", "vertex", "gemini", "cartesia"}
)
HOSTED_RESOLVED_TTS_BACKENDS: frozenset[str] = frozenset(
    {"cartesia", "vertex", "gemini"}
)
EXCLUDED_TTS_BACKENDS: frozenset[str] = frozenset(
    {"elevenlabs", "eleven_labs", "eleven-labs", "11labs", "eleven", "xi"}
)
ELEVENLABS_REFUSAL_MESSAGE = "ElevenLabs is excluded due to Terms of Service prohibiting ML dataset/training use."
TTS_EGRESS_HOST_BY_BACKEND: dict[str, str] = {
    "vertex": "texttospeech.googleapis.com",
    "gemini": "generativelanguage.googleapis.com",
    "cartesia": "api.cartesia.ai",
}
CARTESIA_PREFERRED_LANGUAGES: frozenset[str] = frozenset(
    {"hi", "hi-in", "en-in", "hinglish"}
)
TTS_PREFER_ENV_VAR = "ALK_SYNTH_TTS_PREFER"
_VERTEX_TTS_AUTH_ENV_VARS: tuple[str, ...] = (
    "VERTEX_TTS_ACCESS_TOKEN",
    "GOOGLE_CLOUD_TTS_ACCESS_TOKEN",
    "GOOGLE_CLOUD_TTS_API_KEY",
)
_VERTEX_TTS_OAUTH_SCOPES: tuple[str, ...] = (
    "https://www.googleapis.com/auth/cloud-platform",
)
_TTS_META_MAX_LEN = 128
_TTS_SECRET_ENV_VARS: tuple[str, ...] = (
    "CARTESIA_API_KEY",
    "SIMULATOR_CARTESIA_API_KEY",
    "VERTEX_TTS_ACCESS_TOKEN",
    "GOOGLE_CLOUD_TTS_ACCESS_TOKEN",
    "GOOGLE_CLOUD_TTS_API_KEY",
    "GEMINI_API_KEY",
    "GOOGLE_API_KEY",
)


def is_excluded_tts_backend(backend: Any) -> bool:
    """Return True if ``backend`` (raw string or nested mapping/sequence) names an excluded TTS provider.

    Operates on raw input BEFORE length or control-character filtering so oversized
    strings, control characters (e.g. ``"eleven\\nlabs"``), aliases (``"eleven"``, ``"xi"``),
    and nested structures (e.g. ``{"name": "elevenlabs"}``) are always refused.
    """
    if isinstance(backend, Mapping):
        return any(
            is_excluded_tts_backend(k) or is_excluded_tts_backend(v)
            for k, v in backend.items()
        )
    if isinstance(backend, (list, tuple, set, frozenset)):
        return any(is_excluded_tts_backend(item) for item in backend)
    if not isinstance(backend, str):
        return False
    cleaned = backend.strip().lower()
    if not cleaned:
        return False
    normalized = re.sub(r"[^a-z0-9]", "", cleaned)
    return (
        cleaned in EXCLUDED_TTS_BACKENDS
        or normalized in EXCLUDED_TTS_BACKENDS
        or "elevenlabs" in normalized
        or "11labs" in normalized
    )


def _env_or_setting(env_name: str, setting_name: str | None = None) -> str:
    val = str(os.environ.get(env_name) or "").strip()
    if val:
        return val
    if setting_name:
        return str(getattr(settings, setting_name, "") or "").strip()
    return ""


def _mint_vertex_tts_access_token() -> str | None:
    """Mint a short-lived Google OAuth2 access token on the Platform host.

    Uses ``google.auth.default`` (backed by ``GOOGLE_APPLICATION_CREDENTIALS`` or host
    ADC/Workload Identity) so host filesystem credential paths are never forwarded into
    E2B sandboxes. Returns ``None`` cleanly when credentials are unavailable.
    """
    creds_path = _env_or_setting("GOOGLE_APPLICATION_CREDENTIALS")
    project = _env_or_setting("GOOGLE_CLOUD_PROJECT") or _env_or_setting(
        "VERTEX_PROJECT_ID"
    )
    if not creds_path and not project:
        return None
    try:
        import google.auth
        import google.auth.transport.requests

        credentials, _detected_project = google.auth.default(
            scopes=_VERTEX_TTS_OAUTH_SCOPES
        )
        if not credentials.valid or not getattr(credentials, "token", None):
            credentials.refresh(google.auth.transport.requests.Request())
        token = str(getattr(credentials, "token", "") or "").strip()
        return token or None
    except Exception:  # noqa: BLE001 - unconfigured or unavailable host GCP creds
        return None


def _vertex_tts_env() -> dict[str, str]:
    """Build sandbox-safe Vertex TTS env vars without forwarding host credential paths."""
    env: dict[str, str] = {}
    project = _env_or_setting("GOOGLE_CLOUD_PROJECT") or _env_or_setting(
        "VERTEX_PROJECT_ID"
    )
    if project:
        env["GOOGLE_CLOUD_PROJECT"] = project
    location = _env_or_setting("GOOGLE_CLOUD_LOCATION") or _env_or_setting(
        "VERTEX_LOCATION"
    )
    if location:
        env["GOOGLE_CLOUD_LOCATION"] = location
    for var in (
        "VERTEX_TTS_ACCESS_TOKEN",
        "GOOGLE_CLOUD_TTS_ACCESS_TOKEN",
        "GOOGLE_CLOUD_TTS_API_KEY",
    ):
        val = _env_or_setting(var)
        if val:
            env[var] = val
    if not any(
        k in env
        for k in (
            "VERTEX_TTS_ACCESS_TOKEN",
            "GOOGLE_CLOUD_TTS_ACCESS_TOKEN",
            "GOOGLE_CLOUD_TTS_API_KEY",
        )
    ):
        minted = _mint_vertex_tts_access_token()
        if minted:
            env["VERTEX_TTS_ACCESS_TOKEN"] = minted
    return env


def _gemini_tts_env() -> dict[str, str]:
    env: dict[str, str] = {}
    gemini_key = _env_or_setting("GEMINI_API_KEY")
    if gemini_key:
        env["GEMINI_API_KEY"] = gemini_key
    google_key = _env_or_setting("GOOGLE_API_KEY")
    if google_key and "GEMINI_API_KEY" not in env:
        env["GOOGLE_API_KEY"] = google_key
    return env


def _has_vertex_tts_auth(env: Mapping[str, str]) -> bool:
    return any(bool(str(env.get(k) or "").strip()) for k in _VERTEX_TTS_AUTH_ENV_VARS)


def _cartesia_tts_env() -> dict[str, str]:
    """Resolve Cartesia API key from ``CARTESIA_API_KEY`` or ``SIMULATOR_CARTESIA_API_KEY``
    environment variables (falling back to ``settings.CARTESIA_API_KEY``) and export
    ``CARTESIA_API_KEY`` into the child sandbox env.
    """
    key = (
        _env_or_setting("CARTESIA_API_KEY")
        or _env_or_setting("SIMULATOR_CARTESIA_API_KEY")
        or _env_or_setting("CARTESIA_API_KEY", "CARTESIA_API_KEY")
    )
    return {"CARTESIA_API_KEY": key} if key else {}


def _normalize_language_tag(value: Any) -> str:
    if not isinstance(value, str):
        return ""
    return value.strip().lower().replace("_", "-")


def prefers_cartesia_for_languages(languages: Iterable[str] | None) -> bool:
    """Return True when design languages intersect Indic/Hinglish locales."""
    if not languages:
        return False
    return any(
        _normalize_language_tag(lang) in CARTESIA_PREFERRED_LANGUAGES
        for lang in languages
    )


def _clean_tts_backend(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    cleaned = value.strip().lower()
    return cleaned or None


def _design_materialization_config(job: HostedHarnessJob) -> Mapping[str, Any] | None:
    metadata = (job.payload or {}).get("metadata") or {}
    design = design_of(job) or {}
    for candidate in (
        design.get("materialization_config"),
        metadata.get("materialization_config"),
    ):
        if isinstance(candidate, Mapping):
            return candidate
    return None


def _design_languages(
    job: HostedHarnessJob,
    *,
    suite_materialization_config: Mapping[str, Any] | None = None,
) -> list[str]:
    design = design_of(job) or {}
    synth_cfg = design.get("synthesis")
    mat_cfg = _design_materialization_config(job)
    found: list[str] = []
    seen: set[str] = set()
    for cfg in (suite_materialization_config, mat_cfg, synth_cfg):
        if not isinstance(cfg, Mapping):
            continue
        raw_langs = cfg.get("languages")
        candidates: list[Any] = []
        if isinstance(raw_langs, (list, tuple)):
            candidates.extend(raw_langs)
        elif isinstance(raw_langs, str):
            candidates.append(raw_langs)
        if cfg.get("language") is not None:
            candidates.append(cfg.get("language"))
        for item in candidates:
            norm = _normalize_language_tag(item)
            if norm and norm not in seen:
                seen.add(norm)
                found.append(norm)
    return found


def _requested_design_tts_backend(
    job: HostedHarnessJob,
    *,
    suite_materialization_config: Mapping[str, Any] | None = None,
) -> str:
    """Resolve requested ``tts_backend`` from ``materialization_config`` and ``design.synthesis``.

    An explicit non-``"auto"`` value always wins over ``"auto"`` or omitted values.
    """
    design = design_of(job) or {}
    synth_cfg = design.get("synthesis")
    mat_cfg = _design_materialization_config(job)

    raw_candidates = [
        suite_materialization_config.get("tts_backend")
        if isinstance(suite_materialization_config, Mapping)
        else None,
        mat_cfg.get("tts_backend") if isinstance(mat_cfg, Mapping) else None,
        synth_cfg.get("tts_backend") if isinstance(synth_cfg, Mapping) else None,
    ]
    for raw in raw_candidates:
        if is_excluded_tts_backend(raw):
            raise HostedHarnessError(
                "excluded_tts_backend", ELEVENLABS_REFUSAL_MESSAGE, status_code=400
            )
    candidates = [_clean_tts_backend(raw) for raw in raw_candidates]
    for candidate in candidates:
        if candidate and candidate != "auto":
            return candidate
    for candidate in candidates:
        if candidate:
            return candidate
    return "auto"


def platform_tts_env_and_egress(
    tts_backend: str = "auto",
    *,
    languages: Iterable[str] | None = None,
) -> tuple[dict[str, str], list[str]]:
    """Resolve Future AGI's existing platform TTS env vars and egress hosts.

    - Under ``"auto"``: forwards ALL configured TTS provider envs and egress hosts
      (Cartesia, Vertex when usable auth exists, and Gemini) with Cartesia-first
      ordering and ``ALK_SYNTH_TTS_PREFER="cartesia"`` whenever Cartesia is configured
      (so speech designs—especially Indic/Hinglish locales—match natural Sonic voices,
      while still letting ALK select or fall back to Vertex/Gemini).
    - Under an explicit non-``"auto"`` backend (``"cartesia"``, ``"vertex"``, ``"gemini"``):
      forwards only that provider and fails closed with
      ``HostedHarnessError("tts_backend_unavailable", ...)`` if credentials are absent.
    - Never includes ElevenLabs or OpenAI keys/hosts, and never forwards host filesystem
      paths (like ``GOOGLE_APPLICATION_CREDENTIALS``).
    """
    if is_excluded_tts_backend(tts_backend):
        raise HostedHarnessError(
            "excluded_tts_backend", ELEVENLABS_REFUSAL_MESSAGE, status_code=400
        )
    if tts_backend is not None and not isinstance(tts_backend, str):
        raise HostedHarnessError(
            "invalid_tts_backend",
            f"Unsupported tts_backend; expected one of {sorted(ALLOWED_TTS_BACKENDS)}.",
            status_code=400,
        )
    cleaned = str(tts_backend or "auto").strip().lower()
    if is_excluded_tts_backend(cleaned):
        raise HostedHarnessError(
            "excluded_tts_backend", ELEVENLABS_REFUSAL_MESSAGE, status_code=400
        )
    if cleaned not in ALLOWED_TTS_BACKENDS:
        raise HostedHarnessError(
            "invalid_tts_backend",
            f"Unsupported tts_backend {tts_backend!r}; expected one of {sorted(ALLOWED_TTS_BACKENDS)}.",
            status_code=400,
        )

    if cleaned == "cartesia":
        cartesia_env = _cartesia_tts_env()
        if not cartesia_env:
            raise HostedHarnessError(
                "tts_backend_unavailable",
                "Requested tts_backend 'cartesia' is unavailable: configure CARTESIA_API_KEY or SIMULATOR_CARTESIA_API_KEY.",
                status_code=400,
            )
        return (
            {**cartesia_env, TTS_PREFER_ENV_VAR: "cartesia"},
            [TTS_EGRESS_HOST_BY_BACKEND["cartesia"]],
        )
    if cleaned == "vertex":
        vertex_env = _vertex_tts_env()
        if not _has_vertex_tts_auth(vertex_env):
            raise HostedHarnessError(
                "tts_backend_unavailable",
                "Requested tts_backend 'vertex' is unavailable: configure Vertex TTS credentials.",
                status_code=400,
            )
        return (
            {**vertex_env, TTS_PREFER_ENV_VAR: "vertex"},
            [TTS_EGRESS_HOST_BY_BACKEND["vertex"]],
        )
    if cleaned == "gemini":
        gemini_env = _gemini_tts_env()
        if not gemini_env:
            raise HostedHarnessError(
                "tts_backend_unavailable",
                "Requested tts_backend 'gemini' is unavailable: configure GEMINI_API_KEY or GOOGLE_API_KEY.",
                status_code=400,
            )
        return (
            {**gemini_env, TTS_PREFER_ENV_VAR: "gemini"},
            [TTS_EGRESS_HOST_BY_BACKEND["gemini"]],
        )

    # Auto mode: forward ALL configured providers + egress hosts, prioritizing Cartesia first.
    _ = languages  # Kept for explicit language-aware callers; Cartesia-first applies whenever configured.
    cartesia_env = _cartesia_tts_env()
    vertex_env = _vertex_tts_env()
    has_vertex_auth = _has_vertex_tts_auth(vertex_env)
    gemini_env = _gemini_tts_env()

    env: dict[str, str] = {}
    hosts: list[str] = []

    if cartesia_env:
        env.update(cartesia_env)
        hosts.append(TTS_EGRESS_HOST_BY_BACKEND["cartesia"])
    if has_vertex_auth:
        env.update(vertex_env)
        hosts.append(TTS_EGRESS_HOST_BY_BACKEND["vertex"])
    if gemini_env:
        env.update(gemini_env)
        hosts.append(TTS_EGRESS_HOST_BY_BACKEND["gemini"])

    if cartesia_env:
        # Prefer Cartesia Sonic whenever configured (critical for Indic/Hinglish locales
        # and consistent with natural Sonic voices across all speech designs).
        env[TTS_PREFER_ENV_VAR] = "cartesia"

    return env, hosts


def design_tts_env_and_egress(
    job: HostedHarnessJob,
) -> tuple[dict[str, str], list[str]]:
    """Lightweight TTS env + egress resolver for speech_asr design jobs.

    Unlike ``design_launch_for``, this never downloads source snapshots, template
    archives, document bundles, container images, or resume checkpoints.
    """
    design = design_of(job)
    if design is None:
        return {}, []
    modality = str(design.get("modality") or "").strip()
    mat_cfg = _design_materialization_config(job)
    if not modality and isinstance(mat_cfg, Mapping):
        modality = str(mat_cfg.get("modality") or "").strip()
    if modality != SYNTHETIC_MODALITY_SPEECH_ASR:
        return {}, []
    raw_tts_backend = _requested_design_tts_backend(job)
    languages = _design_languages(job)
    return platform_tts_env_and_egress(raw_tts_backend, languages=languages)


def design_output_dir_for(job: HostedHarnessJob) -> str:
    """Return the sandbox output directory for ``job`` (unified across all modalities)."""
    return DESIGN_OUTPUT


def design_output_max_bytes_for(job: HostedHarnessJob) -> int:
    """Return the output archive byte ceiling for ``job`` (512 MiB for media-heavy modalities)."""
    design = design_of(job)
    modality = str((design or {}).get("modality") or "").strip()
    if modality in SYNTHETIC_MODALITIES:
        return SYNTHETIC_DESIGN_OUTPUT_MAX_BYTES
    return DESIGN_OUTPUT_MAX_BYTES


def _review_owner(job, pin):
    owner = job
    visited = set()
    while str(owner.id) != pin["owner_id"]:
        parent_id = (design_of(owner) or {}).get("resume_from")
        if parent_id is None or parent_id in visited:
            raise _error(
                "source_snapshot_changed",
                "The source review belongs to another design.",
                409,
            )
        visited.add(parent_id)
        owner = HostedHarnessJob.no_workspace_objects.filter(
            pk=parent_id,
            organization_id=job.organization_id,
            workspace_id=job.workspace_id,
            deleted=False,
        ).first()
        if owner is None or owner.payload["metadata"].get("design_source_pin") != pin:
            raise _error(
                "source_snapshot_changed",
                "The continued source review is unavailable.",
                409,
            )
    return owner


def _documents_archive(job: HostedHarnessJob, listed: list[dict[str, Any]]) -> bytes:
    documents = _documents(
        job.organization, [one["id"] for one in listed], workspace_id=job.workspace_id
    )
    raw = io.BytesIO()
    with tarfile.open(fileobj=raw, mode="w:gz") as archive:
        for document in documents:
            body = read_private(document.object_key)
            if hashlib.sha256(body).hexdigest() != document.sha256:
                raise _error(
                    "document_changed",
                    f"{document.name} no longer matches its upload",
                    409,
                )
            info = tarfile.TarInfo(document.name)
            info.size, info.mode = len(body), 0o444
            archive.addfile(info, io.BytesIO(body))
    return raw.getvalue()


def restorable_design_checkpoint(checkpoint: bytes) -> bytes:
    """The checkpoint with the previous attempt's result and finished marker left out."""
    raw = io.BytesIO()
    with (
        tarfile.open(fileobj=io.BytesIO(checkpoint), mode="r:gz") as source,
        tarfile.open(fileobj=raw, mode="w:gz") as target,
    ):
        for member in source.getmembers():
            top = member.name.removeprefix("./").split("/", 1)[0]
            if top in ATTEMPT_TERMINAL:
                continue
            target.addfile(
                member, source.extractfile(member) if member.isfile() else None
            )
    return raw.getvalue()


def reviewed_design_sources(job: HostedHarnessJob):
    """Stage the approved private source snapshot for a design or a ready copy."""
    metadata = job.payload["metadata"]
    uploads: list[tuple[str, bytes]] = []
    prepare: list[str] = []
    receipt = None
    if metadata.get("design_source_selection"):
        from simulate.services.harness_source_reviews import accepted_source_snapshot

        pin = metadata.get("design_source_pin")
        if not pin:
            raise _error(
                "source_review_required",
                "Accept the selected sources before launching.",
                409,
            )
        owner = _review_owner(job, pin)
        snapshot, receipt = accepted_source_snapshot(
            pin["review_id"], owner=owner, owner_kind="design"
        )
        if (receipt["snapshot_id"], receipt["snapshot_digest"]) != (
            pin["id"],
            pin["digest"],
        ):
            raise _error(
                "source_snapshot_changed", "The source review no longer matches.", 409
            )
        uploads.append((PRIVATE_SNAPSHOT, snapshot))
        prepare.insert(
            0,
            f"chown svc-control:svc-control {PRIVATE_SNAPSHOT} {PRIVATE_CONTROLLER_JOB} && chmod 0600 {PRIVATE_SNAPSHOT} {PRIVATE_CONTROLLER_JOB}",
        )
    return uploads, prepare, receipt


def design_launch_for(job: HostedHarnessJob) -> DesignLaunch | None:
    design = design_of(job)
    if design is None:
        return None
    uploads, prepare, receipt = reviewed_design_sources(job)
    if design.get("template"):
        template_uploads, extract = _release_archives(
            job.organization,
            design["template"]["environment"],
            design["template"]["suite"],
        )
        uploads += template_uploads
        prepare.append(extract)
    root = shlex.quote(DOCUMENTS_ROOT)
    raw_docs = list(design.get("documents") or ())
    if receipt is None:
        staged_docs = raw_docs
    else:
        # Reviewed text/PDF/CSV/DOCX documents remain exclusively inside PRIVATE_SNAPSHOT (0600);
        # raw sample media (audio/* and image/*) are staged read-only into /work/documents.
        staged_docs = [
            doc
            for doc in raw_docs
            if str(doc.get("content_type") or "").startswith(("audio/", "image/"))
        ]
    if staged_docs:
        uploads.append(
            (
                DOCUMENTS_ARCHIVE,
                _documents_archive(job, staged_docs),
            )
        )
        prepare.append(
            f"mkdir -p {root} && tar -xzf {shlex.quote(DOCUMENTS_ARCHIVE)} -C {root} && "
            f"rm {shlex.quote(DOCUMENTS_ARCHIVE)} && chmod -R a-w {root}"
        )
    if ref := design.get("container_image"):
        from simulate.services.harness_image_worlds import image_world_launch_bytes

        uploads.append(
            (
                CONTAINER_IMAGE_INSPECTION,
                image_world_launch_bytes(job.organization, ref),
            )
        )
    if design.get("resume_from"):
        from simulate.services.hosted_harness_conversation import load_workspace_archive

        previous = HostedHarnessJob.no_workspace_objects.filter(
            id=design["resume_from"],
            organization=job.organization,
            workspace=job.workspace_id,
        ).first()
        conversation = (
            HostedHarnessConversation.no_workspace_objects.filter(job=previous).first()
            if previous is not None
            else None
        )
        checkpoint = (
            load_workspace_archive(conversation) if conversation is not None else None
        )
        if checkpoint is None:
            raise _error(
                "design_checkpoint_missing", "the design's checkpoint is gone", 409
            )
        # The gateway extracts /work/authoring.tar.gz into the workspace before anything runs.
        uploads.append(
            ("/work/authoring.tar.gz", restorable_design_checkpoint(checkpoint))
        )
    tts_env, tts_hosts = design_tts_env_and_egress(job)
    return DesignLaunch(
        uploads=tuple(uploads),
        prepare_command=" && ".join(prepare) or "true",
        command=(
            f"python -m fi.alk.harness.design hosted --job {PRIVATE_CONTROLLER_JOB if receipt is not None else '/work/job.json'} "
            f"--releases /work/releases --workspace /work/authoring --documents {root}"
            + (
                f" --reviewed-snapshot {PRIVATE_SNAPSHOT}"
                if receipt is not None
                else ""
            )
        ),
        receipt=receipt,
        documents=tuple(design.get("documents") or ()) if receipt is not None else (),
        env=tuple(sorted(tts_env.items())),
        egress_hosts=tuple(tts_hosts),
    )


# --- completion ----------------------------------------------------------------------------------


def _design_failure(code: str, message: str) -> dict[str, Any]:
    return {
        "domain": "environment",
        "stage": "designing",
        "code": code,
        "message": message[:1000],
    }


def _tts_secret_values(attempt_id: Any = None) -> tuple[str, ...]:
    """Collect active TTS env secrets and any cached attempt redaction values."""
    secrets: list[str] = []
    for env_name in _TTS_SECRET_ENV_VARS:
        val = _env_or_setting(env_name)
        if val:
            secrets.append(val)
    setting_key = _env_or_setting("CARTESIA_API_KEY", "CARTESIA_API_KEY")
    if setting_key:
        secrets.append(setting_key)
    if attempt_id is not None:
        from simulate.services.hosted_harness_diagnostics import (
            cached_attempt_redaction_values,
        )

        cached = cached_attempt_redaction_values(attempt_id)
        if cached:
            secrets.extend(str(v) for v in cached if v)
    # Exclude short non-secret strings (< 8 chars) and known TTS backend names so
    # values like "cartesia" (length 8) in redaction caches do not mask backend names.
    return tuple(
        dict.fromkeys(
            s
            for s in secrets
            if len(s) >= 8 and s.strip().lower() not in ALLOWED_TTS_BACKENDS
        )
    )


def _contains_secret(text: str, secret_values: Iterable[str]) -> bool:
    return any(secret and secret in text for secret in secret_values)


def _safe_tts_label(value: Any, *, secret_values: Iterable[str] = ()) -> str | None:
    if not isinstance(value, str):
        return None
    cleaned = value.strip()
    if not cleaned or len(cleaned) > _TTS_META_MAX_LEN:
        return None
    if "\n" in cleaned or "\r" in cleaned or "\x00" in cleaned:
        return None
    if _contains_secret(cleaned, secret_values):
        return None
    return cleaned


def _append_unique(
    target: list[str],
    seen: set[str],
    value: Any,
    *,
    lower: bool = False,
    secret_values: Iterable[str] = (),
) -> None:
    cleaned = _safe_tts_label(value, secret_values=secret_values)
    if not cleaned:
        return
    if lower:
        cleaned = cleaned.lower()
    if cleaned not in seen:
        seen.add(cleaned)
        target.append(cleaned)


def _path_has_symlink_under(root: Path, target: Path) -> bool:
    try:
        rel = target.relative_to(root)
    except ValueError:
        return True
    current = root
    if current.is_symlink():
        return True
    for part in rel.parts:
        current = current / part
        if current.is_symlink():
            return True
    return False


def _load_suite_json_object(
    suite_dir: Path, path: Path, *, label: str
) -> Mapping[str, Any]:
    """Strictly load a JSON object inside ``suite_dir``, failing closed on symlinks, escapes, or bad JSON."""
    if _path_has_symlink_under(suite_dir, path) or not path.is_file():
        raise HostedHarnessError(
            "tts_fallback",
            f"{label} is missing, symlinked, or unreadable.",
            status_code=422,
        )
    try:
        resolved_root = suite_dir.resolve()
        resolved_path = path.resolve()
        if not resolved_path.is_relative_to(resolved_root):
            raise HostedHarnessError(
                "tts_fallback",
                f"{label} resolves outside the sealed suite.",
                status_code=422,
            )
        loaded = json.loads(resolved_path.read_text(encoding="utf-8"))
    except HostedHarnessError:
        raise
    except (OSError, ValueError) as exc:
        raise HostedHarnessError(
            "tts_fallback",
            f"{label} is not valid JSON.",
            status_code=422,
        ) from exc
    if not isinstance(loaded, Mapping):
        raise HostedHarnessError(
            "tts_fallback",
            f"{label} must be a JSON object.",
            status_code=422,
        )
    return loaded


def _validate_raw_tts_backend_request(raw: Any, *, source_label: str) -> str | None:
    """Validate a requested ``tts_backend`` value from design or sealed materialization config."""
    if raw is None:
        return None
    if is_excluded_tts_backend(raw):
        raise HostedHarnessError(
            "excluded_tts_backend", ELEVENLABS_REFUSAL_MESSAGE, status_code=400
        )
    if not isinstance(raw, str):
        raise HostedHarnessError(
            "tts_fallback",
            f"{source_label} specifies an invalid tts_backend.",
            status_code=422,
        )
    cleaned = raw.strip()
    if (
        not cleaned
        or len(cleaned) > _TTS_META_MAX_LEN
        or "\n" in cleaned
        or "\r" in cleaned
        or "\x00" in cleaned
    ):
        raise HostedHarnessError(
            "tts_fallback",
            f"{source_label} specifies an invalid tts_backend.",
            status_code=422,
        )
    normalized = cleaned.lower()
    if is_excluded_tts_backend(normalized):
        raise HostedHarnessError(
            "excluded_tts_backend", ELEVENLABS_REFUSAL_MESSAGE, status_code=400
        )
    if normalized not in ALLOWED_TTS_BACKENDS:
        raise HostedHarnessError(
            "tts_fallback",
            f"{source_label} specifies an unsupported tts_backend.",
            status_code=422,
        )
    return normalized


def _validate_scenario_tts_backend(
    meta: Mapping[str, Any],
    *,
    scenario_label: str,
    secret_values: tuple[str, ...],
) -> str:
    """Validate a single sealed scenario's resolved TTS backend.

    Runs ``is_excluded_tts_backend`` on raw values BEFORE length/control-char filtering
    and requires the resolved backend to be in ``HOSTED_RESOLVED_TTS_BACKENDS``.
    """
    for raw_key in ("tts_backend", "tts_backend_resolved", "tts_backends_resolved"):
        if raw_key in meta and is_excluded_tts_backend(meta.get(raw_key)):
            raise HostedHarnessError(
                "excluded_tts_backend", ELEVENLABS_REFUSAL_MESSAGE, status_code=400
            )

    def _parse_hosted_backend(raw: Any) -> str:
        if is_excluded_tts_backend(raw):
            raise HostedHarnessError(
                "excluded_tts_backend", ELEVENLABS_REFUSAL_MESSAGE, status_code=400
            )
        cleaned = _safe_tts_label(raw, secret_values=secret_values)
        if not cleaned:
            raise HostedHarnessError(
                "tts_fallback",
                f"Scenario {scenario_label!r} has missing or invalid tts_backend metadata.",
                status_code=422,
            )
        normalized = cleaned.lower()
        if is_excluded_tts_backend(normalized):
            raise HostedHarnessError(
                "excluded_tts_backend", ELEVENLABS_REFUSAL_MESSAGE, status_code=400
            )
        if normalized not in HOSTED_RESOLVED_TTS_BACKENDS:
            raise HostedHarnessError(
                "tts_fallback",
                f"Scenario {scenario_label!r} resolved an unsupported hosted tts_backend.",
                status_code=422,
            )
        return normalized

    primary_raw = (
        meta["tts_backend"]
        if "tts_backend" in meta
        else meta.get("tts_backend_resolved")
    )
    resolved = _parse_hosted_backend(primary_raw)

    if (
        "tts_backend" in meta
        and "tts_backend_resolved" in meta
        and meta.get("tts_backend_resolved") is not None
    ):
        secondary = _parse_hosted_backend(meta.get("tts_backend_resolved"))
        if secondary != resolved:
            raise HostedHarnessError(
                "tts_fallback",
                f"Scenario {scenario_label!r} reported conflicting tts_backend values ({resolved!r} vs {secondary!r}).",
                status_code=422,
            )

    raw_list = meta.get("tts_backends_resolved")
    if raw_list is not None:
        if not isinstance(raw_list, (list, tuple)) or not raw_list:
            raise HostedHarnessError(
                "tts_fallback",
                f"Scenario {scenario_label!r} has invalid tts_backends_resolved metadata.",
                status_code=422,
            )
        for item in raw_list:
            if _parse_hosted_backend(item) != resolved:
                raise HostedHarnessError(
                    "tts_fallback",
                    f"Scenario {scenario_label!r} reported conflicting tts_backends_resolved values.",
                    status_code=422,
                )

    return resolved


def _collect_tts_non_backend_fields(
    source: Mapping[str, Any],
    *,
    voices: list[str],
    voices_seen: set[str],
    models: list[str],
    models_seen: set[str],
    languages: list[str],
    languages_seen: set[str],
    secret_values: tuple[str, ...],
) -> None:
    for key in ("tts_voice", "voice", "voice_id"):
        _append_unique(
            voices, voices_seen, source.get(key), secret_values=secret_values
        )
    for key in ("tts_voices", "voices", "speaker_voices"):
        raw_voices = source.get(key)
        if isinstance(raw_voices, (list, tuple)):
            for item in raw_voices:
                _append_unique(
                    voices, voices_seen, item, secret_values=secret_values
                )
        elif isinstance(raw_voices, Mapping):
            for _speaker, item in sorted(raw_voices.items(), key=lambda kv: str(kv[0])):
                _append_unique(
                    voices, voices_seen, item, secret_values=secret_values
                )

    for key in ("tts_model_id", "model_id"):
        _append_unique(
            models, models_seen, source.get(key), secret_values=secret_values
        )
    raw_models = source.get("tts_models")
    if isinstance(raw_models, (list, tuple)):
        for item in raw_models:
            _append_unique(models, models_seen, item, secret_values=secret_values)

    for key in ("tts_language", "language"):
        val = _normalize_language_tag(source.get(key))
        if val:
            _append_unique(
                languages, languages_seen, val, secret_values=secret_values
            )
    raw_langs = source.get("tts_languages")
    if isinstance(raw_langs, (list, tuple)):
        for item in raw_langs:
            val = _normalize_language_tag(item)
            if val:
                _append_unique(
                    languages, languages_seen, val, secret_values=secret_values
                )


def _iter_sealed_suite_scenarios(suite_dir: Path) -> list[tuple[str, Path]]:
    """Enumerate all sealed scenario.json paths from ``suite.json`` manifest and ``scenarios/``."""
    if suite_dir.is_symlink():
        raise HostedHarnessError(
            "tts_fallback", "Sealed suite directory is a symlink.", status_code=422
        )
    if not suite_dir.is_dir():
        return []

    collected: list[tuple[str, Path]] = []
    seen_rel: set[str] = set()

    manifest_path = suite_dir / "suite.json"
    if manifest_path.exists() or manifest_path.is_symlink():
        manifest = _load_suite_json_object(
            suite_dir, manifest_path, label="Sealed suite.json"
        )
        entries = manifest.get("scenarios")
        if not isinstance(entries, list):
            raise HostedHarnessError(
                "tts_fallback",
                "Sealed suite.json has an invalid scenarios list.",
                status_code=422,
            )
        for idx, entry in enumerate(entries):
            if not isinstance(entry, Mapping):
                raise HostedHarnessError(
                    "tts_fallback",
                    f"Sealed suite.json scenario entry #{idx} must be an object.",
                    status_code=422,
                )
            key = str(entry.get("key") or "").strip()
            raw_path = entry.get("path")
            if isinstance(raw_path, str) and raw_path.strip():
                rel = scenario_document_path(entry)
            elif key:
                rel = f"scenarios/{key}/scenario.json"
            else:
                raise HostedHarnessError(
                    "tts_fallback",
                    f"Sealed suite.json scenario entry #{idx} is missing path and key.",
                    status_code=422,
                )
            rel_path = Path(rel)
            if rel_path.is_absolute() or ".." in rel_path.parts:
                raise HostedHarnessError(
                    "tts_fallback",
                    f"Sealed suite.json scenario entry {key or idx!r} has an unsafe path.",
                    status_code=422,
                )
            norm_rel = rel_path.as_posix()
            if norm_rel not in seen_rel:
                seen_rel.add(norm_rel)
                collected.append((key or norm_rel, suite_dir / rel_path))

    scenarios_dir = suite_dir / "scenarios"
    if scenarios_dir.is_symlink():
        raise HostedHarnessError(
            "tts_fallback",
            "Sealed suite scenarios directory is a symlink.",
            status_code=422,
        )
    if scenarios_dir.is_dir():
        for scenario_dir in sorted(scenarios_dir.iterdir(), key=lambda p: p.name):
            if scenario_dir.is_symlink():
                raise HostedHarnessError(
                    "tts_fallback",
                    f"Sealed scenario directory {scenario_dir.name!r} is a symlink.",
                    status_code=422,
                )
            if not scenario_dir.is_dir():
                continue
            rel_path = Path("scenarios") / scenario_dir.name / "scenario.json"
            norm_rel = rel_path.as_posix()
            if norm_rel not in seen_rel:
                seen_rel.add(norm_rel)
                collected.append((scenario_dir.name, suite_dir / rel_path))

    return collected


def _extract_and_validate_design_tts_metadata(
    job: HostedHarnessJob,
    output: Path,
    result: Mapping[str, Any],
    *,
    attempt_id: Any = None,
) -> dict[str, Any]:
    """Extract allowlisted public TTS metadata from sealed suite files and enforce TTS policy.

    - Never lets unsealed ``result.json["modality"]`` override trusted ``design["modality"]``.
    - Gathers verification evidence strictly from sealed ``suite/`` files
      (``suite.json``, ``materialization_config.json``, and every ``scenario.json``),
      never from unsealed ``result.json``.
    - Enforces ``is_excluded_tts_backend`` on raw values before length/control-char filtering.
    - Requires every scenario in a ``speech_asr`` suite to report a valid hosted backend
      in ``HOSTED_RESOLVED_TTS_BACKENDS`` (``cartesia``, ``vertex``, ``gemini``), and when
      an explicit non-``"auto"`` backend is requested, requires every scenario to match it.
    - Drops any metadata string matching an env secret or cached attempt redaction value.
    """
    design = design_of(job) or {}
    trusted_modality = str(design.get("modality") or "").strip()
    result_modality = str(result.get("modality") or "").strip()
    suite_dir = output / "suite"

    mat_cfg_path = suite_dir / "materialization_config.json"
    suite_mat_cfg: Mapping[str, Any] | None = None
    suite_mat_cfg_present = (
        suite_dir.is_dir()
        and not suite_dir.is_symlink()
        and (mat_cfg_path.exists() or mat_cfg_path.is_symlink())
    )
    if suite_mat_cfg_present:
        try:
            suite_mat_cfg = _load_suite_json_object(
                suite_dir, mat_cfg_path, label="Sealed materialization_config.json"
            )
        except HostedHarnessError:
            if trusted_modality == SYNTHETIC_MODALITY_SPEECH_ASR:
                raise
            suite_mat_cfg = None

    suite_modality = (
        str(suite_mat_cfg.get("modality") or "").strip()
        if isinstance(suite_mat_cfg, Mapping)
        else ""
    )

    synth_cfg = design.get("synthesis")
    mat_cfg = _design_materialization_config(job)
    raw_request_sources: list[tuple[str, Any]] = [
        (
            "design.synthesis.tts_backend",
            synth_cfg.get("tts_backend") if isinstance(synth_cfg, Mapping) else None,
        ),
        (
            "design.materialization_config.tts_backend",
            mat_cfg.get("tts_backend") if isinstance(mat_cfg, Mapping) else None,
        ),
        (
            "suite/materialization_config.json tts_backend",
            suite_mat_cfg.get("tts_backend")
            if isinstance(suite_mat_cfg, Mapping)
            else None,
        ),
    ]

    # Always check raw request fields for excluded providers (even if modality is non-speech).
    for _label, raw in raw_request_sources:
        if is_excluded_tts_backend(raw):
            raise HostedHarnessError(
                "excluded_tts_backend", ELEVENLABS_REFUSAL_MESSAGE, status_code=400
            )

    has_explicit_request = any(
        raw is not None and str(raw).strip().lower() not in ("", "auto")
        for _label, raw in raw_request_sources
    )
    is_speech_design = (
        trusted_modality == SYNTHETIC_MODALITY_SPEECH_ASR
        or suite_modality == SYNTHETIC_MODALITY_SPEECH_ASR
        or (not trusted_modality and result_modality == SYNTHETIC_MODALITY_SPEECH_ASR)
        or has_explicit_request
    )
    if not is_speech_design:
        return {}

    # Re-validate suite/materialization_config.json strictly if it was unreadable on an open-modality speech design.
    if suite_mat_cfg_present and suite_mat_cfg is None:
        _load_suite_json_object(
            suite_dir, mat_cfg_path, label="Sealed materialization_config.json"
        )

    validated_requests: list[str] = []
    for source_label, raw in raw_request_sources:
        validated = _validate_raw_tts_backend_request(raw, source_label=source_label)
        if validated and validated != "auto" and validated not in validated_requests:
            validated_requests.append(validated)

    if len(validated_requests) > 1:
        raise HostedHarnessError(
            "tts_fallback",
            (
                "Conflicting explicit tts_backend values across design and "
                f"materialization_config: {', '.join(validated_requests)}."
            ),
            status_code=422,
        )
    expected: str | None = validated_requests[0] if validated_requests else None

    scenario_entries = _iter_sealed_suite_scenarios(suite_dir)
    if expected and not scenario_entries:
        raise HostedHarnessError(
            "tts_fallback",
            f"Requested tts_backend {expected!r} could not be verified: no sealed scenarios found.",
            status_code=422,
        )

    secret_values = _tts_secret_values(attempt_id)
    backends: list[str] = []
    backends_seen: set[str] = set()
    voices: list[str] = []
    voices_seen: set[str] = set()
    models: list[str] = []
    models_seen: set[str] = set()
    languages: list[str] = []
    languages_seen: set[str] = set()

    for scenario_label, scenario_path in scenario_entries:
        scenario_doc = _load_suite_json_object(
            suite_dir, scenario_path, label=f"Scenario {scenario_label!r}"
        )
        meta = scenario_doc.get("metadata")
        if not isinstance(meta, Mapping):
            raise HostedHarnessError(
                "tts_fallback",
                f"Scenario {scenario_label!r} is missing valid metadata.",
                status_code=422,
            )
        resolved = _validate_scenario_tts_backend(
            meta, scenario_label=scenario_label, secret_values=secret_values
        )
        if expected and resolved != expected:
            raise HostedHarnessError(
                "tts_fallback",
                f"Requested tts_backend {expected!r}, but scenario {scenario_label!r} resolved {resolved!r}.",
                status_code=422,
            )
        if resolved not in backends_seen:
            backends_seen.add(resolved)
            backends.append(resolved)
        _collect_tts_non_backend_fields(
            meta,
            voices=voices,
            voices_seen=voices_seen,
            models=models,
            models_seen=models_seen,
            languages=languages,
            languages_seen=languages_seen,
            secret_values=secret_values,
        )

    out: dict[str, Any] = {}
    if backends:
        out["tts_backend_resolved"] = backends[0]
        out["tts_backends_resolved"] = backends
    if voices:
        out["tts_voice"] = voices[0]
        out["tts_voices"] = voices
    if models:
        out["tts_models"] = models
    if languages:
        out["tts_languages"] = languages
    return out


def _register(
    job: HostedHarnessJob, output: Path, attempt_id
) -> tuple[dict[str, Any], dict | None]:
    try:
        result = json.loads((output / "result.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}, _design_failure(
            "design_result_missing", "the design wrote no result.json"
        )
    if result.get("attempt_id") != str(attempt_id):
        return {}, _design_failure(
            "design_attempt_mismatch", "The design output belongs to another attempt."
        )
    if result.get("status") == "failed":
        failure = result.get("failure") or {}
        return {}, _design_failure(
            str(failure.get("code") or "design_failed"),
            str(failure.get("message") or "the design failed"),
        )
    if result.get("status") != "completed":
        return {}, _design_failure(
            "design_result_invalid", "result.json has no final status"
        )
    tts_metadata = _extract_and_validate_design_tts_metadata(
        job, output, result, attempt_id=attempt_id
    )
    # Both digests are recomputed and every file checked before anything is stored; the
    # release is the organization's, never a system release.
    environment, suite = register_release(
        output / "environment",
        output / "suite",
        organization=job.organization,
        workspace=job.workspace,
        expected_design=_expected_design(job, result),
    )
    design_result: dict[str, Any] = {
        "environment": {
            "id": str(environment.id),
            "digest": environment.digest,
            "name": environment.name,
        },
        "suite": {
            "id": str(suite.id),
            "digest": suite.digest,
            "name": suite.name,
            "scenarios": len(suite.personas),
        },
        # The modality the builder settled on; absent from an older ALK's result.
        "modality": result.get("modality")
        if result.get("modality")
        in (AGENT_TYPE_CHAT, AGENT_TYPE_VOICE, *SYNTHETIC_MODALITIES)
        else None,
    }
    if tts_metadata:
        design_result.update(tts_metadata)
    return design_result, None


def _expected_design(job, result):
    metadata = job.payload["metadata"]
    pin = metadata.get("design_source_pin")
    if metadata.get("design_source_selection") and not pin:
        raise _error(
            "source_review_required", "The design has no accepted source pin.", 409
        )
    if pin:
        from simulate.models import HarnessSourceReview

        owner = _review_owner(job, pin)
        if not HarnessSourceReview.objects.filter(
            pk=pin["review_id"],
            owner=owner,
            workspace_id=job.workspace_id,
            organization_id=job.organization_id,
            owner_kind="design",
            state="accepted",
            snapshot_digest=pin["digest"],
            receipt__snapshot_id=pin["id"],
        ).exists():
            raise _error(
                "source_snapshot_changed",
                "The design source approval is unavailable.",
                409,
            )
    return {
        "source": {"id": pin["id"], "digest": pin["digest"]} if pin else None,
        "container_image": (metadata.get("design") or {}).get("container_image"),
        "digests": tuple(
            (result.get(key) or {}).get("digest") for key in ("environment", "suite")
        ),
    }


@transaction.atomic
def complete_design(attempt, output: Path | None) -> HostedHarnessJob:
    """Finish a design job from its `design-output` (contract §7.9). A completed design registers
    its environment and suite as the organization's releases and records
    `metadata.design_result`; anything else fails the job with the reason, which is never
    retried: every exception is caught here, because a poll that re-entered would register
    twice."""
    job = HostedHarnessJob.no_workspace_objects.select_for_update().get(
        pk=attempt.job_id
    )
    if job.current_attempt_number != attempt.attempt_number or job.terminal_at:
        return job
    design_result: dict[str, Any] = {}
    failure: dict | None
    if output is None:
        failure = _design_failure("design_result_missing", "the design left no output")
    else:
        try:
            design_result, failure = _register(job, Path(output), attempt.id)
        except HostedHarnessError as exc:
            failure = _design_failure(exc.code, exc.message)
        except Exception as exc:  # noqa: BLE001 - recorded on the job, which then fails
            failure = _design_failure(
                "design_registration_failed", f"{type(exc).__name__}: {exc}"
            )
    world: list[dict[str, Any]] = []
    if design_result:
        has_contract = any(
            isinstance(item, dict) and item.get("kind") == "contract"
            for item in (job.stage_outputs or [])
        )
        try:
            world = design_world_outputs(
                HarnessEnvironmentRelease.no_workspace_objects.select_related(
                    "parent"
                ).get(id=design_result["environment"]["id"]),
                include_contract=not has_contract,
                modality=design_result.get("modality"),
            )
        except Exception:  # noqa: BLE001 - the world view is a convenience; the seal stands
            logger.warning(
                "design world view unavailable job=%s", job.id, exc_info=True
            )
    now = timezone.now()
    payload = dict(job.payload)
    payload["metadata"] = {
        **(payload.get("metadata") or {}),
        "design_result": design_result or None,
    }
    if design_result.get("modality"):
        payload["metadata"]["design"] = {
            **payload["metadata"]["design"],
            "modality": design_result["modality"],
        }
    job.payload = payload
    if world:
        # The workspace shows the sealed world beside what the session checkpointed.
        replaced_kinds = {
            item.get("kind")
            for item in world
            if isinstance(item, dict) and item.get("kind")
        }
        job.stage_outputs = [
            output
            for output in (job.stage_outputs or [])
            if output.get("kind") not in replaced_kinds
        ] + world
    sealed_scenarios = (design_result.get("suite") or {}).get("scenarios")
    if isinstance(sealed_scenarios, int) and sealed_scenarios >= 0:
        job.scenario_count = sealed_scenarios
    job.state = (
        HostedHarnessJob.State.FAILED if failure else HostedHarnessJob.State.COMPLETED
    )
    job.current_stage = job.state
    job.failure = failure
    job.terminal_at = now
    job.content_updated_at = now
    job.save(
        update_fields=[
            "payload",
            "stage_outputs",
            "scenario_count",
            "state",
            "current_stage",
            "failure",
            "terminal_at",
            "content_updated_at",
            "updated_at",
        ]
    )
    from simulate.services.hosted_harness_key_retirement import (
        schedule_job_sandbox_key_retirement,
    )

    schedule_job_sandbox_key_retirement(job.id)
    if design_result and (design_result.get("suite") or {}).get("id"):
        from simulate.models import HarnessSuiteRelease

        try:
            with transaction.atomic():
                suite_release = HarnessSuiteRelease.no_workspace_objects.get(
                    id=design_result["suite"]["id"]
                )
                index_suite_release_scenarios(job, suite_release, prune=True)
        except Exception:  # noqa: BLE001 - savepoint rolls back partial writes; seal stands
            logger.warning(
                "design scenario indexing unavailable job=%s", job.id, exc_info=True
            )
    # The builder has finished; nothing it asked is left to answer here. A parked
    # question is asked again by the design that continues this one.
    # Its sandbox is gone too, so a turn cut off mid-reply no longer reads as running.
    HostedHarnessConversation.no_workspace_objects.filter(job=job).update(
        blocking_input=None,
        state=HostedHarnessConversation.State.COLD,
        updated_at=now,
    )
    if (
        ((job.payload or {}).get("metadata") or {})
        .get("design", {})
        .get("container_image")
    ):
        from simulate.services.harness_image_worlds import settle_image_world_build

        settle_image_world_build(job)
    return job


def unpack_output(
    body: bytes, *, max_bytes: int | None = None
) -> tempfile.TemporaryDirectory[str]:
    """The design-output archive in a fresh directory. Links and paths outside it are
    refused.

    An archive that would unpack to more than `max_bytes` (defaulting to the
    current module-level `DESIGN_OUTPUT_MAX_BYTES`), or that holds
    more than `DESIGN_OUTPUT_MEMBERS_MAX` entries, is refused with a `tarfile.TarError`
    before anything is written. One that can't be read raises what reading it raised
    (`tarfile.TarError`, `OSError`, `EOFError` or `zlib.error`) and leaves nothing
    behind."""
    limit = DESIGN_OUTPUT_MAX_BYTES if max_bytes is None else max_bytes
    with tarfile.open(fileobj=io.BytesIO(body), mode="r:gz") as archive:
        total = 0
        for count, member in enumerate(archive, start=1):
            total += member.size
            if total > limit or count > DESIGN_OUTPUT_MEMBERS_MAX:
                raise tarfile.TarError("the design output is larger than allowed")
        scratch = tempfile.TemporaryDirectory(prefix="design-output-")
        try:
            archive.extractall(scratch.name, filter="data")
        except BaseException:
            scratch.cleanup()
            raise
    return scratch


def publish_design(job: HostedHarnessJob) -> tuple[Any, Any]:
    """Register a completed design's sealed releases again as system releases, so every
    organization sees it as a prebuilt environment. An operator decides this (the
    `register_harness_release --from-design` command); a design itself never publishes beyond
    its organization. The archives are the ones the design registered, so both digests and
    every file are checked again on the way."""
    result = (job.payload or {}).get("metadata", {}).get("design_result") or {}
    if job.state != HostedHarnessJob.State.COMPLETED or not result:
        raise _error(
            "design_not_sealed", "only a completed design can be published", 409
        )
    environment = HarnessEnvironmentRelease.no_workspace_objects.get(
        id=result["environment"]["id"]
    )
    suite = HarnessSuiteRelease.no_workspace_objects.get(id=result["suite"]["id"])
    with tempfile.TemporaryDirectory(prefix="design-publish-") as scratch:
        root = Path(scratch)
        for name, record in (("environment", environment), ("suite", suite)):
            with tarfile.open(
                fileobj=io.BytesIO(_download(record.object_key)), mode="r:gz"
            ) as tar:
                tar.extractall(root / name, filter="data")
        return register_release(
            root / "environment",
            root / "suite",
            organization=None,
            expected_design=_expected_design(job, result),
        )
