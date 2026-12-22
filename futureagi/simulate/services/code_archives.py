import hashlib
import io
import uuid
from uuid import UUID

import structlog
from django.db import IntegrityError, transaction
from django.db.models import Case, Q, Value, When
from minio.error import S3Error
from urllib3.exceptions import HTTPError

from simulate.models import CodeArchive
from simulate.services.agent_fix_tree_counts import (
    TreeSize,
    archive_size_key,
    keep_size,
)
from simulate.services.voice_binding import workspace_id_scope_q
from tfc.utils.private_storage import (
    get_private_object,
    put_private_object,
    remove_private_object,
)
from tfc.utils.storage_client import get_storage_client

logger = structlog.get_logger(__name__)

_STORAGE_ERRORS = (S3Error, HTTPError)


def archive_scope_q(organization_id: UUID, workspace_id: UUID | None) -> Q:
    if workspace_id is None:
        return Q(workspace__isnull=True) | Q(
            workspace__is_default=True, workspace__organization_id=organization_id
        )
    return workspace_id_scope_q(workspace_id, organization_id)


def commit_archive_record(
    *,
    organization_id: UUID,
    workspace_id: UUID | None,
    repository: str,
    commit_sha: str,
) -> CodeArchive | None:
    return (
        CodeArchive.no_workspace_objects.filter(
            organization_id=organization_id,
            repository=repository.lower(),
            commit_sha=commit_sha.lower(),
        )
        .filter(archive_scope_q(organization_id, workspace_id))
        .order_by(
            Case(When(Q(workspace_id=workspace_id), then=Value(0)), default=Value(1))
        )
        .first()
    )


def stored_commit_archive(
    *,
    organization_id: UUID,
    workspace_id: UUID | None,
    repository: str,
    commit_sha: str,
) -> bytes | None:
    archive = commit_archive_record(
        organization_id=organization_id,
        workspace_id=workspace_id,
        repository=repository,
        commit_sha=commit_sha,
    )
    return read_commit_archive(archive) if archive is not None else None


def read_commit_archive(archive: CodeArchive) -> bytes | None:
    response = None
    try:
        response = get_private_object(archive.object_key, client=get_storage_client())
        body = response.read()
    except _STORAGE_ERRORS:
        logger.warning(
            "code_archive_unreadable", code_archive_id=str(archive.id), exc_info=True
        )
        return None
    finally:
        if response is not None:
            response.close()
            response.release_conn()
    if hashlib.sha256(body).hexdigest() != archive.sha256:
        logger.warning("code_archive_digest_mismatch", code_archive_id=str(archive.id))
        return None
    return body


def store_commit_archive(
    *,
    organization_id: UUID,
    workspace_id: UUID | None,
    repository: str,
    commit_sha: str,
    body: bytes,
    counts: TreeSize | None = None,
) -> bool:
    key = f"code-archives/{organization_id}/{uuid.uuid4()}.tar.gz"
    client = get_storage_client()
    try:
        put_private_object(
            key,
            io.BytesIO(body),
            len(body),
            content_type="application/gzip",
            client=client,
        )
    except _STORAGE_ERRORS:
        logger.warning("code_archive_not_stored", repository=repository, exc_info=True)
        return False
    if counts is not None:
        # Read only through the scoped record that points to this exact object.
        keep_size(archive_size_key(key), counts)
    identity = {
        "organization_id": organization_id,
        "workspace_id": workspace_id,
        "repository": repository.lower(),
        "commit_sha": commit_sha.lower(),
    }
    contents = {
        "object_key": key,
        "sha256": hashlib.sha256(body).hexdigest(),
        "size_bytes": len(body),
        "deleted": False,
        "deleted_at": None,
    }
    try:
        with transaction.atomic():
            existing = (
                CodeArchive._base_manager.select_for_update().filter(**identity).first()
            )
            if existing is None:
                # Insert without post_save signals so an explicit workspace_id=None
                # stays NULL even when a workspace context is active.
                CodeArchive._base_manager.bulk_create(
                    [CodeArchive(**identity, **contents)]
                )
                return True
            replaced_key = existing.object_key
            for field, value in contents.items():
                setattr(existing, field, value)
            existing.save(update_fields=[*contents, "updated_at"])
    except IntegrityError:
        replaced_key = key
    _remove_object(client, replaced_key)
    return True


def _remove_object(client, key: str) -> None:
    try:
        remove_private_object(key, client=client)
    except _STORAGE_ERRORS:
        logger.warning("code_archive_orphan_left", object_key=key, exc_info=True)
