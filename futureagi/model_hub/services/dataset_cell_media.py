"""Store an uploaded document, image or audio cell value.

One writer for the classic cell edit and for Save version: a staged ``data:``
value goes to storage and the cell keeps the stored URL, with the same
``value_infos`` keys either way.
"""

import json
import uuid

import structlog

from model_hub.models.choices import DataTypeChoices
from tfc.settings.settings import UPLOAD_BUCKET_NAME
from tfc.utils import storage as storage_module
from tfc.utils.storage import (
    upload_audio_to_s3_duration,
    upload_document_to_s3,
    upload_image_to_s3,
)

logger = structlog.get_logger(__name__)

BUCKET = UPLOAD_BUCKET_NAME
MEDIA_TYPES = frozenset(
    {
        DataTypeChoices.DOCUMENT.value,
        DataTypeChoices.IMAGE.value,
        DataTypeChoices.IMAGES.value,
        DataTypeChoices.AUDIO.value,
    }
)


def is_staged_media(data_type, value):
    """True when a value for this column type still has to be uploaded."""
    if data_type not in MEDIA_TYPES or not isinstance(value, str):
        return False
    text = value.strip()
    if text.startswith("data:"):
        return True
    return data_type == DataTypeChoices.IMAGES.value and "data:" in text


def _infos(existing):
    try:
        infos = json.loads(existing) if isinstance(existing, str) else existing
    except ValueError:
        infos = {}
    return dict(infos) if isinstance(infos, dict) else {}


def _record_upload(uploaded, url, bucket, key):
    """Note an object this write created; never a pass-through URL.

    The media uploaders hand an existing own-bucket URL back unchanged, and
    may append a detected file extension when ``key`` carried none. Only a
    returned URL ending in ``/{key}`` or ``/{key}.<ext>`` counts as new.
    """
    if uploaded is None or not isinstance(url, str):
        return
    if url.endswith(f"/{key}"):
        uploaded.append((bucket, key))
        return
    prefix = f"/{key}."
    idx = url.rfind(prefix)
    if idx != -1:
        ext = url[idx + len(prefix) :]
        if ext and "/" not in ext and "?" not in ext and "#" not in ext:
            uploaded.append((bucket, f"{key}.{ext}"))


def store_document(
    value, dataset_id, name, existing_infos=None, upload=None, uploaded=None
):
    key = f"documents/{dataset_id}/{uuid.uuid4()}"
    url = (upload or upload_document_to_s3)(
        value, bucket_name=UPLOAD_BUCKET_NAME, object_key=key
    )
    _record_upload(uploaded, url, UPLOAD_BUCKET_NAME, key)
    infos = _infos(existing_infos)
    infos["document_url"] = url
    infos["document_name"] = (name or "")[:400]
    return url, infos


def store_image(value, dataset_id, upload=None, uploaded=None):
    key = f"images/{dataset_id}/{uuid.uuid4()}"
    url = (upload or upload_image_to_s3)(
        value, bucket_name=UPLOAD_BUCKET_NAME, object_key=key
    )
    # The image uploader always writes to the upload bucket.
    _record_upload(uploaded, url, UPLOAD_BUCKET_NAME, key)
    return url, {}


def store_audio(
    value,
    dataset_id,
    duration_seconds=None,
    existing_infos=None,
    upload=None,
    uploaded=None,
):
    key = f"audio/{dataset_id}/{uuid.uuid4()}"
    url, _duration = (upload or upload_audio_to_s3_duration)(
        value,
        bucket_name=UPLOAD_BUCKET_NAME,
        object_key=key,
        duration_seconds=duration_seconds,
    )
    _record_upload(uploaded, url, UPLOAD_BUCKET_NAME, key)
    infos = _infos(existing_infos)
    infos["audio_url"] = url
    return url, infos


def discard_stored(objects):
    """Best-effort removal of objects uploaded by a write that did not commit.

    ``objects`` holds the ``(bucket, key)`` pairs that write created, as
    collected through the ``uploaded`` argument of the store functions. Never
    raises and never logs an object key: a failed removal only leaves the
    object where it was, and the caller's own error stays the one reported.
    """
    failed = 0
    for bucket, key in objects:
        try:
            storage_module.get_storage_client().remove_object(bucket, key)
        except Exception:  # noqa: BLE001
            failed += 1
    if failed:
        logger.warning("orphaned_media_cleanup_incomplete", objects=failed)


def store_images(items, dataset_id, uploaded=None):
    urls = []
    created: list = []
    try:
        for item in items:
            if item:
                urls.append(store_image(item, dataset_id, uploaded=created)[0])
    except BaseException:
        discard_stored(created)
        raise
    if uploaded is not None:
        uploaded.extend(created)
    if not urls and items != []:
        raise ValueError("Invalid images value")
    return json.dumps(urls), {}


def data_url_name(value):
    """The file name a ``data:...;name=<x>;base64,`` URL carries, if any."""
    from urllib.parse import unquote

    for part in value.split(",", 1)[0].split(";")[1:]:
        if part.startswith("name="):
            return unquote(part[5:])
    return ""


def store_staged_value(column, value, dataset_id, existing_infos=None, uploaded=None):
    """Upload a staged value; returns ``(stored_value, value_infos)``.

    Raises ``ValueError`` for a value storage refuses (wrong type, too large).
    ``uploaded`` collects ``(bucket, key)`` for each object this call created.
    """
    data_type = column.data_type
    if data_type == DataTypeChoices.DOCUMENT.value:
        return store_document(
            value, dataset_id, data_url_name(value), existing_infos, uploaded=uploaded
        )
    if data_type == DataTypeChoices.IMAGE.value:
        return store_image(value, dataset_id, uploaded=uploaded)
    if data_type == DataTypeChoices.AUDIO.value:
        duration = (column.metadata or {}).get("audio_duration_seconds")
        return store_audio(
            value, dataset_id, duration, existing_infos, uploaded=uploaded
        )
    try:
        items = json.loads(value)
    except ValueError:
        items = [value]
    return store_images(
        items if isinstance(items, list) else [str(items)], dataset_id, uploaded
    )
