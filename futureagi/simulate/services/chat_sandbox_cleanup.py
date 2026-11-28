"""Cleanup for chat sandboxes whose start no longer owns a lease."""

from __future__ import annotations

import io
import logging
from collections.abc import Callable
from uuid import UUID

from django.core.signing import BadSignature, Signer
from minio.error import S3Error

from tfc.settings.settings import UPLOAD_BUCKET_NAME
from tfc.utils.storage_client import ensure_bucket, get_storage_client

logger = logging.getLogger(__name__)
# Outside the per-organization workspace trees: forgetting a chat must not
# remove its outstanding stops. Only server-issued names authorize a stop.
_PREFIX = "harness-conversations/pending-stops/"


def stop_detached_sandbox(
    conversation_id: UUID,
    provider_ref: str,
    *,
    delete_now: Callable[[], bool] | None = None,
) -> None:
    """Retain the immutable target until deletion or an accepted stop workflow."""
    from simulate.tasks.harness_nudges import schedule_sandbox_stop

    target = Signer(salt=_PREFIX).sign_object([str(conversation_id), provider_ref])
    key = _PREFIX + target
    recorded = False
    try:
        client = get_storage_client()
        ensure_bucket(client, UPLOAD_BUCKET_NAME)
        client.put_object(UPLOAD_BUCKET_NAME, key, io.BytesIO(b""), 0)
        recorded = True
    except Exception:
        # The provider or scheduler can still take the sandbox off our hands.
        logger.exception("Could not retain a pending sandbox stop")

    if delete_now is None or not delete_now():
        try:
            schedule_sandbox_stop(conversation_id, provider_ref)
        except Exception:
            if not recorded:
                raise  # No durable owner; do not report a successful handoff.
            logger.exception("Pending sandbox stop will be dispatched by the sweep")
            return
    if recorded:
        _remove_stop(key)


def _remove_stop(key: str) -> None:
    try:
        get_storage_client().remove_object(UPLOAD_BUCKET_NAME, key)
    except Exception:
        # Repeating a stop by the same sandbox ID is safe.
        logger.exception("Could not clear a completed sandbox stop handoff")


def retry_pending_sandbox_stops() -> None:
    """Redispatch retained targets even if their job, chat, and lease are gone."""
    from simulate.tasks.harness_nudges import schedule_sandbox_stop

    signer = Signer(salt=_PREFIX)
    try:
        for item in get_storage_client().list_objects(
            UPLOAD_BUCKET_NAME, prefix=_PREFIX, recursive=True
        ):
            key = item.object_name
            if not key or not key.startswith(_PREFIX):
                continue
            try:
                target = key.removeprefix(_PREFIX)
                conversation_id, provider_ref = signer.unsign_object(target)
            except BadSignature:
                logger.warning("Ignoring an unrecognized pending sandbox stop")
                continue
            try:
                schedule_sandbox_stop(conversation_id, provider_ref)
            except Exception:
                logger.exception("Could not redispatch pending sandbox stop")
                continue
            _remove_stop(key)
    except S3Error as exc:
        if exc.code != "NoSuchBucket":
            raise
