"""Customer harness inputs stored in the dedicated private object-storage bucket."""

import io
from datetime import timedelta

from tfc.utils.private_storage import (
    get_private_object,
    presign_private_object,
    put_private_object,
    remove_private_object,
)
from tfc.utils.storage_client import (
    DEFAULT_PRESIGN_EXPIRY,
    PRIVATE_PREFIXES,
    get_presigned_object_url,
    get_storage_client,
)

TRIAL_MEDIA_PREFIX = "harness-trial-media/"


def _private(key: str) -> str:
    if not key.startswith(PRIVATE_PREFIXES):
        raise ValueError(f"{key} is not under a private storage prefix")
    return key


def put_private(key: str, body: bytes, content_type: str) -> None:
    put_private_object(
        _private(key),
        io.BytesIO(body),
        len(body),
        content_type=content_type,
        client=get_storage_client(),
    )


def read_private(key: str) -> bytes:
    response = get_private_object(key, client=get_storage_client())
    try:
        return response.read()
    finally:
        response.close()
        response.release_conn()


def remove_private(key: str) -> None:
    remove_private_object(key, client=get_storage_client())


def presigned_private_url(
    key: str, *, expires: timedelta = DEFAULT_PRESIGN_EXPIRY
) -> str:
    """Mint a short-lived signed read URL for an object under a private harness prefix."""
    return presign_private_object(
        _private(key),
        expires=expires,
        client=get_storage_client(),
        presigner=get_presigned_object_url,
    )
