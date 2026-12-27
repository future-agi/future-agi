"""Authenticated delivery of files belonging to a knowledge-base collection."""

import mimetypes
import re
from uuid import UUID

from django.utils.http import content_disposition_header
from minio.error import S3Error
from rest_framework.exceptions import NotFound, PermissionDenied, ValidationError

from accounts.models.organization_membership import OrganizationMembership
from accounts.models.workspace import WorkspaceMembership
from accounts.stream_access import IncrementalStreamingHttpResponse, recheck_access
from model_hub.models.choices import StatusType
from model_hub.models.develop_dataset import KnowledgeBaseFile
from tfc.constants.levels import Level
from tfc.utils.private_storage import get_private_object
from tfc.utils.storage_client import get_storage_client


class _StorageDownload:
    def __init__(self, response, still_allowed):
        self.response = response
        self.still_allowed = still_allowed

    def __iter__(self):
        # The body stops once the requester can no longer open the file.
        return recheck_access(self.response.stream(64 * 1024), self.still_allowed)

    def close(self):
        try:
            self.response.close()
        finally:
            self.response.release_conn()


def authorized_knowledge_base(request, kb_id):
    """Return one authorized collection without disclosing cross-scope existence."""
    try:
        kb_id = UUID(str(kb_id))
    except (ValueError, TypeError) as exc:
        raise ValidationError("Invalid knowledge base ID.") from exc

    org = getattr(request, "organization", None)
    workspace = getattr(request, "workspace", None)
    if org is None or workspace is None or workspace.organization_id != org.id:
        raise PermissionDenied("Access denied to this knowledge base.")
    for header, selected in (
        ("X-Organization-Id", org.id),
        ("X-Workspace-Id", workspace.id),
    ):
        if request.headers.get(header) and request.headers[header] != str(selected):
            raise PermissionDenied("Access denied to this knowledge base.")

    membership = OrganizationMembership.no_workspace_objects.filter(
        user=request.user,
        user__is_active=True,
        organization=org,
        is_active=True,
        deleted=False,
    ).first()
    if membership is None or not workspace.is_active or workspace.deleted:
        raise PermissionDenied("Access denied to this knowledge base.")
    if membership.level_or_legacy < Level.VIEWER:
        raise PermissionDenied("Access denied to this knowledge base.")
    if membership.level_or_legacy < Level.ADMIN:
        workspace_membership = WorkspaceMembership.no_workspace_objects.filter(
            user=request.user,
            workspace=workspace,
            is_active=True,
            deleted=False,
        ).first()
        if (
            workspace_membership is None
            or (
                workspace_membership.level
                if workspace_membership.level is not None
                else Level.STRING_TO_LEVEL.get(workspace_membership.role, 0)
            )
            < Level.WORKSPACE_VIEWER
        ):
            raise PermissionDenied("Access denied to this knowledge base.")

    # The file UI uses KnowledgeBaseFile, not the separate KnowledgeBase model.
    kb = KnowledgeBaseFile.no_workspace_objects.filter(
        id=kb_id,
        organization=org,
        deleted=False,
    ).first()
    if kb is None or (
        kb.workspace_id != workspace.id
        and not (kb.workspace_id is None and workspace.is_default)
    ):
        raise PermissionDenied("Access denied to this knowledge base.")
    return kb


def authorized_knowledge_base_file(request, kb_id, file_id):
    kb = authorized_knowledge_base(request, kb_id)
    file = (
        kb.files.filter(id=file_id, deleted=False)
        .exclude(status=StatusType.DELETING.value)
        .first()
    )
    if file is None:
        raise NotFound("Knowledge base file not found.")
    return kb, file


def knowledge_base_object_key(kb, file) -> str:
    """The server-derived object key for an authorized KB file."""
    extension = file.name.rsplit(".", 1)[-1].lower()
    if not re.fullmatch(r"[a-z0-9]{1,10}", extension):
        raise NotFound("Knowledge base file not found.")
    return f"knowledge-base/{kb.id}/{file.id}.{extension}"


def download_knowledge_base_file(request, kb_id, file_id):
    """Authorize the collection and its file before touching object storage."""
    kb, file = authorized_knowledge_base_file(request, kb_id, file_id)

    extension = file.name.rsplit(".", 1)[-1].lower()
    filename = file.name.replace("\\", "/").rsplit("/", 1)[-1]
    filename = "".join(
        char for char in filename if ord(char) >= 32 and ord(char) != 127
    )
    filename = filename or f"download.{extension}"
    key = knowledge_base_object_key(kb, file)
    try:
        stored = get_private_object(key, client=get_storage_client())
    except S3Error as exc:
        if exc.code in {"NoSuchKey", "NoSuchObject", "NoSuchBucket"}:
            raise NotFound("Knowledge base file not found.") from exc
        raise

    def still_allowed() -> bool:
        try:
            authorized_knowledge_base_file(request, kb_id, file_id)
        except (NotFound, PermissionDenied):
            return False
        return True

    # Sent a chunk at a time under ASGI too: memory stays bounded by the chunk
    # size and the access re-check runs while the file is being sent.
    response = IncrementalStreamingHttpResponse(
        _StorageDownload(stored, still_allowed),
        content_type=mimetypes.guess_type(filename)[0] or "application/octet-stream",
    )
    disposition = content_disposition_header(True, filename)
    assert disposition is not None  # The sanitized filename is nonempty.
    response["Content-Disposition"] = disposition
    # no-transform: the stored bytes, with no saved URL in them rewritten.
    response["Cache-Control"] = "private, no-store, no-transform"
    response["X-Content-Type-Options"] = "nosniff"
    return response
