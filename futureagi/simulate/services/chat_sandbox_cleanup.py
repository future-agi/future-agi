"""Cleanup for chat sandboxes whose start no longer owns a lease."""

from __future__ import annotations

import io
import logging
from collections.abc import Callable
from uuid import UUID

from django.conf import settings
from django.core.signing import BadSignature, Signer
from minio.error import S3Error

from tfc.settings.settings import UPLOAD_BUCKET_NAME
from tfc.utils.storage_client import ensure_bucket, get_storage_client

logger = logging.getLogger(__name__)
# Outside the per-organization workspace trees: forgetting a chat must not
# remove its outstanding stops. Only server-issued names authorize a stop.
_PREFIX = "harness-conversations/pending-stops/"


def _stop_key(
    conversation_id: UUID | str,
    provider_ref: str,
    *,
    signing_key: str | bytes | None = None,
) -> str:
    signer = Signer(key=signing_key, salt=_PREFIX)
    return _PREFIX + signer.sign_object([str(conversation_id), provider_ref])


def _put_stop_marker(key: str) -> bool:
    try:
        client = get_storage_client()
        ensure_bucket(client, UPLOAD_BUCKET_NAME)
        client.put_object(UPLOAD_BUCKET_NAME, key, io.BytesIO(b""), 0)
        return True
    except Exception:
        logger.exception("Could not retain a pending sandbox stop")
        return False


def retain_pending_sandbox_stop(
    conversation_id: UUID | str,
    provider_ref: str,
) -> bool:
    """Record a signed pending-stop marker for the sweep without dispatching Temporal."""
    return _put_stop_marker(_stop_key(conversation_id, provider_ref))


def stop_detached_sandbox(
    conversation_id: UUID | str,
    provider_ref: str,
    *,
    delete_now: Callable[[], bool] | None = None,
) -> None:
    """Retain the immutable target until the provider confirms it is gone."""
    from simulate.tasks.harness_nudges import schedule_sandbox_stop

    key = _stop_key(conversation_id, provider_ref)
    recorded = _put_stop_marker(key)

    if delete_now is not None and delete_now():
        if recorded:
            _remove_stop(key)
        return
    try:
        schedule_sandbox_stop(conversation_id, provider_ref)
    except Exception:
        if not recorded:
            raise  # No durable owner; do not report a successful handoff.
        logger.exception("Pending sandbox stop will be dispatched by the sweep")


def clear_completed_sandbox_stop(conversation_id: str, provider_ref: str) -> None:
    from simulate.services.sandbox_admission import release_slot_by_provider_ref

    release_slot_by_provider_ref(provider_ref, reason="deleted")
    # Clear names signed before a key rotation too: the sweep accepts them.
    for signing_key in (None, *settings.SECRET_KEY_FALLBACKS):
        _remove_stop(_stop_key(conversation_id, provider_ref, signing_key=signing_key))


def _remove_stop(key: str) -> None:
    try:
        get_storage_client().remove_object(UPLOAD_BUCKET_NAME, key)
    except Exception:
        # Repeating a stop by the same sandbox ID is safe.
        logger.exception("Could not clear a completed sandbox stop")


def retry_pending_sandbox_stops() -> None:
    """Redispatch retained targets even if their job, chat, and lease are gone."""
    from simulate.tasks.harness_nudges import schedule_sandbox_stop

    signer = Signer(salt=_PREFIX)
    pending: list[tuple[str, str]] = []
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
            pending.append((str(conversation_id), str(provider_ref)))
    except S3Error as exc:
        if exc.code != "NoSuchBucket":
            raise
        return
    for index, (conversation_id, provider_ref) in enumerate(pending):
        try:
            schedule_sandbox_stop(conversation_id, provider_ref)
        except Exception:
            logger.exception(
                "Could not redispatch pending sandbox stop skipped=%d",
                len(pending) - index - 1,
            )
            break
