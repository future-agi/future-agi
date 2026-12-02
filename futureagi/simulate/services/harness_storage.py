"""Customer harness inputs, kept in the upload bucket under prefixes it never serves anonymously."""

import io

from django.conf import settings

from tfc.utils.storage_client import PRIVATE_PREFIXES, ensure_bucket, get_storage_client


def _private(key: str) -> str:
    if not key.startswith(PRIVATE_PREFIXES):
        raise ValueError(f"{key} is not under a private storage prefix")
    return key


def put_private(key: str, body: bytes, content_type: str) -> None:
    client = get_storage_client()
    ensure_bucket(client, settings.UPLOAD_BUCKET_NAME)
    client.put_object(
        settings.UPLOAD_BUCKET_NAME,
        _private(key),
        io.BytesIO(body),
        len(body),
        content_type=content_type,
    )


def read_private(key: str) -> bytes:
    response = get_storage_client().get_object(settings.UPLOAD_BUCKET_NAME, key)
    try:
        return response.read()
    finally:
        response.close()
        response.release_conn()


def remove_private(key: str) -> None:
    get_storage_client().remove_object(settings.UPLOAD_BUCKET_NAME, key)
