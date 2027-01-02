import base64
import binascii
import io
import json
import os
import re
import subprocess

# from pydub import AudioSegment
import tempfile
import time
import traceback
import uuid
import wave
from datetime import timedelta
from io import BytesIO
from urllib.parse import urljoin, urlparse

import numpy as np
from evaluations.usage_step import usage_event_id_kwargs
from tfc.utils.lazy_extras import av
from tfc.utils.lazy_extras import soundfile as sf
import structlog
from PIL import Image
from tfc.utils import storage_client
from tfc.utils.media_tools import MediaToolUnavailable, require_ffmpeg
from tfc.utils.media_url_redaction import redact_media_error, redact_media_url
from tfc.utils.private_storage import (
    PrivateStorageConfigurationError,
    legacy_fallback_enabled,
    list_private_objects,
    presign_private_object,
    put_private_object,
    resolve_private_bucket,
    upload_bucket_name,
)

# from pydub import AudioSegment
from requests.exceptions import ChunkedEncodingError, ConnectionError, RequestException

logger = structlog.get_logger(__name__)
from tfc.settings.settings import UPLOAD_BUCKET_NAME  # noqa: E402
from tfc.utils.error_codes import get_error_message
from tfc.utils.ssrf_guard import SsrfBlocked, safe_fetch
from tfc.utils.storage_client import (
    ensure_bucket,
    extract_object_key,
    get_object_url,
    get_presigned_object_url,
    get_storage_client,
    names_valid_port,
    on_own_storage_host,
    own_bucket_path,
    storage_endpoint_address,
)

MAX_VIDEO_FILE_SIZE = 200 * 1024 * 1024
# safe_fetch default max_bytes is 25 MiB (a general safety cap); real
# images/documents are routinely larger, so pass explicit caps to preserve
# pre-SSRF-refactor behavior without leaving payloads unbounded.
MAX_IMAGE_FILE_SIZE = 50 * 1024 * 1024
MAX_DOCUMENT_FILE_SIZE = 100 * 1024 * 1024

# Generated keys of uploaded files: <prefix>/<uuid4>.<ext>.
UPLOAD_KEY_PREFIX = "tempcust"


def upload_key_prefix(org_id=None) -> str:
    """The prefix for an upload's generated key: under the uploader's
    organization when it is known (``tempcust/<org_id>``), so a reader can
    tell which organization uploaded the object from its key alone."""
    return f"{UPLOAD_KEY_PREFIX}/{org_id}" if org_id else UPLOAD_KEY_PREFIX


# The first segment of a key that names its owner in the second: an upload
# under its organization (``tempcust/<organization>/<uuid>.<ext>``), audio
# under its organization (``tempaudio/<organization>/...``), and a rehosted
# call recording under its project
# (``call-recordings/<project>/<provider>/<call>/<kind>.<ext>``).
_KEY_OWNER_SEGMENTS: dict[str, str] = {
    "tempcust": "organization",
    "tempaudio": "organization",
    "call-recordings": "project",
}


def _canonical_uuid(value: object) -> str | None:
    try:
        return str(uuid.UUID(str(value)))
    except (TypeError, ValueError, AttributeError):
        return None


def own_storage_key_in_scope(
    object_key: str,
    *,
    organization_id: str | uuid.UUID | None,
    project_id: str | uuid.UUID | None = None,
) -> bool:
    """Whether a platform-storage object may be read for ``organization_id``:
    an upload or audio under that organization, or a call recording under
    ``project_id`` when a project is given. Nothing is in scope without an
    organization. A key that names no owner is refused: an upload without an
    organization (``tempcust/<uuid>.<ext>``), audio without one
    (``tempaudio/<uuid>``), a recording kept under its call
    (``call-recordings/<call>/...``, ``alk-sim/recordings/<call>/...``), and
    every other feature's file."""
    owners: dict[str, str | None] = {
        "organization": _canonical_uuid(organization_id),
        "project": _canonical_uuid(project_id),
    }
    key: str = str(object_key or "")
    if owners["organization"] is None or "%" in key or "\\" in key:
        return False
    parts: list[str] = key.split("/")
    if len(parts) < 3 or any(part in ("", ".", "..") for part in parts):
        return False
    owner_id: str | None = owners.get(_KEY_OWNER_SEGMENTS.get(parts[0], ""))
    return owner_id is not None and parts[1] == owner_id


# A rehosted call recording is kept at exactly five segments,
# ``call-recordings/<project>/<provider>/<call>/<kind>.<ext>``, with
# ``unknown-project`` when the call had no project
# (``simulate.temporal.utils.async_storage``). The LiveKit and Vapi writers keep
# ``call-recordings/<organization>/<call>/<file>``, or
# ``call-recordings/<call>/<file>`` when they know no organization.
_PROJECT_RECORDING_SEGMENTS: int = 5
_NO_PROJECT_SEGMENT: str = "unknown-project"


def _organization_of_project(project_id: str | None) -> str | None:
    """The organization of the project ``project_id``, counting deleted and
    simulation projects, or None when no project has that id."""
    if project_id is None:
        return None
    from tracer.models.project import Project

    organization_id: uuid.UUID | None = (
        Project.with_simulation.filter(id=project_id)
        .values_list("organization_id", flat=True)
        .first()
    )
    return str(organization_id) if organization_id else None


def _organization_of_dataset(dataset_id: str | None) -> str | None:
    """The organization of the dataset ``dataset_id``, counting deleted
    datasets and every workspace, or None when no dataset has that id."""
    if dataset_id is None:
        return None
    from model_hub.models.develop_dataset import Dataset

    organization_id: uuid.UUID | None = (
        Dataset._base_manager.filter(id=dataset_id)
        .values_list("organization_id", flat=True)
        .first()
    )
    return str(organization_id) if organization_id else None


def _organization_of_call(call_id: str | None) -> str | None:
    """The organization of the simulated call ``call_id``, through its test
    run, counting deleted calls, or None when no call has that id."""
    if call_id is None:
        return None
    from simulate.models.test_execution import CallExecution

    organization_id: uuid.UUID | None = (
        CallExecution._base_manager.filter(id=call_id)
        .values_list("test_execution__run_test__organization_id", flat=True)
        .first()
    )
    return str(organization_id) if organization_id else None


# The namespaces of the upload bucket that the audio readers
# (``audio_bytes_from_url_or_base64``) take as input, by their leading
# segments, each with the kind of owner its next segment names:
#   tempcust/<organization>/...           uploads (upload_key_prefix)
#   tempaudio/<organization>/...          audio cut for evaluations
#   call-recordings/<project>/...         call recordings
#   alk-harness/<organization>/<job>/...  hosted harness call recordings
#   alk-sim/recordings/<call>/...         recordings an SDK run uploads
#   audio/<dataset>/<uuid>                a dataset's audio cells
# No other namespace is read by them: the private ones
# (``tfc.utils.storage_client.PRIVATE_PREFIXES``), the files of other features
# (documents, images, knowledge bases, dataset files, comparisons, Falcon
# attachments, harness archives and contracts), and any prefix not listed.
_MEDIA_NAMESPACES: dict[tuple[str, ...], str] = {
    ("tempcust",): "organization",
    ("tempaudio",): "organization",
    ("call-recordings",): "project",
    ("alk-harness",): "organization",
    ("alk-sim", "recordings"): "call",
    ("audio",): "dataset",
}
# Media namespaces written before their keys named an owner, so a key there
# may name none: ``tempcust/<uuid>.<ext>``, ``tempaudio/<uuid>``,
# ``call-recordings/<call>/<file>``. In the others every key names its owner.
_UNOWNED_KEY_NAMESPACES: frozenset[tuple[str, ...]] = frozenset(
    {("tempcust",), ("tempaudio",), ("call-recordings",)}
)


def _media_namespace(parts: list[str]) -> tuple[tuple[str, ...], str] | None:
    """The media namespace of a key split into segments, with the kind of
    owner it names, or None when the key is in no media namespace. A key is in
    a namespace only with a segment after it: an object named ``tempcust`` or
    ``alk-sim/recordings`` at the bucket's root is in none."""
    for prefix, owner_kind in _MEDIA_NAMESPACES.items():
        if len(parts) > len(prefix) and tuple(parts[: len(prefix)]) == prefix:
            return prefix, owner_kind
    return None


def _organization_of_owner(owner_kind: str, owner: str | None) -> str | None:
    """The organization an owner segment of ``owner_kind`` belongs to."""
    if owner_kind == "project":
        return _organization_of_project(owner)
    if owner_kind == "dataset":
        return _organization_of_dataset(owner)
    if owner_kind == "call":
        return _organization_of_call(owner)
    return owner


def own_storage_key_of_other_org(
    object_key: str, organization_id: str | uuid.UUID | None
) -> bool:
    """Whether a platform-storage key in a media namespace names an owner
    other than ``organization_id``.

    In ``tempcust/``, ``tempaudio/`` and ``call-recordings/`` that is an
    upload or audio under another organization, or a call recording under a
    project of another organization. The second segment of
    ``call-recordings/<id>/...`` is a project when a project has that id.
    When none does, it is a call in any form but the rehosted one, and in the
    rehosted (five-segment) form a project that does not exist, counted as
    another organization's unless it is ``unknown-project``. Keys there that
    name no owner are not another organization's: ``tempcust/<uuid>.<ext>``,
    ``tempaudio/<uuid>``, ``call-recordings/<call>/<file>``.

    In ``alk-harness/``, ``alk-sim/recordings/`` and ``audio/`` every key is
    written under its owner (an organization, a simulated call, a dataset),
    so a key is another organization's unless its owner is found and belongs
    to ``organization_id``.

    False for a key in no media namespace (``own_storage_audio_refused``
    refuses those) and when ``organization_id`` is not an organization id."""
    organization: str | None = _canonical_uuid(organization_id)
    if organization is None:
        return False
    parts: list[str] = str(object_key or "").split("/")
    namespace: tuple[tuple[str, ...], str] | None = _media_namespace(parts)
    if namespace is None:
        return False
    prefix, owner_kind = namespace
    rest: list[str] = parts[len(prefix) :]
    owner: str | None = _canonical_uuid(rest[0]) if len(rest) > 1 else None
    if prefix not in _UNOWNED_KEY_NAMESPACES:
        if owner is None:
            return True
        return _organization_of_owner(owner_kind, owner) != organization
    if len(parts) < 3:
        return False
    if owner_kind == "organization":
        return owner is not None and owner != organization
    project_organization: str | None = _organization_of_project(owner)
    if project_organization is not None:
        return project_organization != organization
    if len(parts) != _PROJECT_RECORDING_SEGMENTS:
        return False
    return parts[1] != _NO_PROJECT_SEGMENT


def reader_organization_id(organization: object) -> str | None:
    """The canonical id of the organization an audio reader was given: an id
    (a UUID or its text in any spelling), or an ``Organization`` given as
    itself, by its primary key. None for anything else, which is not an
    organization (an organization's name, an empty string, another model)."""
    from accounts.models.organization import Organization

    if isinstance(organization, Organization):
        return _canonical_uuid(organization.pk)
    if isinstance(organization, str | uuid.UUID):
        return _canonical_uuid(organization)
    return None


def own_storage_audio_refused(object_key: str, organization_id: object) -> bool:
    """Whether the audio readers must not read this platform-storage key.

    A key outside the media namespaces (``_MEDIA_NAMESPACES``) is refused
    whether or not an organization is known. Without an organization
    (``None``), a key in a media namespace is read as before. Any other
    ``organization_id`` is read by ``reader_organization_id``: the key is
    allowed only when ``own_storage_key_organization`` resolves its owner to
    that exact organization, so keys naming another organization or no
    resolvable owner are refused."""
    parts: list[str] = str(object_key or "").split("/")
    if _media_namespace(parts) is None:
        return True
    if organization_id is None:
        return False
    organization: str | None = reader_organization_id(organization_id)
    if organization is None:
        return True
    return own_storage_key_organization(object_key) != organization


def _ownerless_upload_key(object_key: str) -> bool:
    """Whether a key is ``tempcust/<uuid>.<ext>``: generated speech and older
    uploads, which name no organization and are served to anyone by their
    link."""
    parts: list[str] = str(object_key or "").split("/")
    return (
        len(parts) == 2
        and parts[0] == UPLOAD_KEY_PREFIX
        and _canonical_uuid(parts[1].split(".", 1)[0]) is not None
    )


def _organization_exists(organization_id: str) -> bool:
    """Whether an organization has the id ``organization_id``."""
    from accounts.models.organization import Organization

    return Organization.objects.filter(id=organization_id).exists()


# ``call-recordings/<provider call id>/<file>`` as its writers spelled it. No
# other character is taken: a link that spells an id another way (percent-encoded,
# cut at a ``#``) would name one key here and fetch another.
_PROVIDER_RECORDING_KEY: re.Pattern[str] = re.compile(
    r"call-recordings/([A-Za-z0-9_-]+)/[A-Za-z0-9_-]+\.[A-Za-z0-9]+"
)


def is_unowned_recording_key(object_key: str | None) -> bool:
    """Whether a key is ``call-recordings/<provider call id>/<file>`` with an id
    that is no project, no simulated call and no organization of ours: older
    recordings, filed under the voice provider's own call id. Nothing in the key
    says whose they are, so they are fetched only by their link, never with the
    platform's credentials. False when the id is anybody's, the reader's too:
    those keys keep their owner check."""
    match: re.Match[str] | None = _PROVIDER_RECORDING_KEY.fullmatch(
        str(object_key or "")
    )
    if match is None or match[1] == _NO_PROJECT_SEGMENT:
        return False
    owner: str | None = _canonical_uuid(match[1])
    return owner is None or (
        _organization_of_project(owner) is None
        and _organization_of_call(owner) is None
        and not _organization_exists(owner)
    )


def own_storage_key_organization(object_key: str) -> str | None:
    """The organization that owns a platform-storage key in a media
    namespace, or None when no owner resolves.

    The owner is the segment after the namespace: an organization, or a
    project, call or dataset looked up to its organization. A recording kept
    as ``call-recordings/<id>/...`` belongs to the project with that id, else
    to the simulated call with that id, else ``id`` is the organization itself
    (the LiveKit and Vapi writers file a recording under it). One rehosted
    without a project (``call-recordings/unknown-project/<provider>/<call>/...``)
    belongs to the simulated call it names. None for a key in no media
    namespace, a key that names no owner (``tempcust/<uuid>.<ext>``), and a
    project, call or dataset that does not exist. An organization's id is
    returned as the key names it, so callers must compare the result with the
    reader's own organization. Unlike ``own_storage_key_of_other_org``, a key
    whose owner does not resolve is never counted as the reader's."""
    parts: list[str] = str(object_key or "").split("/")
    namespace: tuple[tuple[str, ...], str] | None = _media_namespace(parts)
    if namespace is None:
        return None
    prefix, owner_kind = namespace
    if (
        prefix == ("call-recordings",)
        and len(parts) == _PROJECT_RECORDING_SEGMENTS
        and parts[1] == _NO_PROJECT_SEGMENT
    ):
        return _canonical_uuid(_organization_of_call(_canonical_uuid(parts[3])))
    rest: list[str] = parts[len(prefix) :]
    owner: str | None = _canonical_uuid(rest[0]) if len(rest) > 1 else None
    if owner is None:
        return None
    found: str | None
    if prefix == ("call-recordings",):
        found = _organization_of_project(owner)
        if found is None:
            found = _organization_of_call(owner)
        if found is None:
            found = owner
    else:
        found = _organization_of_owner(owner_kind, owner)
    return _canonical_uuid(found)


def is_own_storage_url(value, bucket_name):
    """True if the URL names our own S3/GCS/MinIO bucket.

    The URL is read by ``tfc.utils.storage_client.own_bucket_path``, the same
    reading ``extract_object_key`` takes keys from: an S3 host
    ``<bucket>.s3.<...>.amazonaws.com``, GCS ``storage.googleapis.com/<bucket>``,
    or a configured MinIO / S3-compatible endpoint (MINIO_URL, S3_ENDPOINT_URL,
    S3_ENDPOINT) with the same host, IDNA applied, on any port, the bucket
    first in the path or after the endpoint's own path prefix. A URL on
    another port of that host names the bucket too, so it is not downloaded
    as an external file; ``extract_object_key`` gives no key for it. Stored
    artifact URLs can use either endpoint (for example ``localhost:9005``
    outside Docker and ``minio:9000`` between services). A host that only
    contains the bucket
    name (``https://<bucket>.example.net/x``, ``https://example.net/<bucket>/x``)
    does not match.
    """
    return own_bucket_path(value, bucket_name, any_port=True) is not None


def _ssrf_safe_get(
    url,
    *,
    headers=None,
    timeout=20,
    max_bytes=None,
    follow_redirects=True,
    refuse_storage=False,
):
    """SSRF-guarded GET.

    SsrfBlocked (permanent rejection: private IP, bad scheme, blocked redirect)
    propagates unchanged so retry loops can catch it and fail fast. Other
    ValueErrors from safe_fetch (transient network / body-size / bad redirect)
    become RequestException so existing retry blocks treat them as transient.
    Without ``follow_redirects`` a 3xx response comes back as it is. With
    ``refuse_storage`` no hop connects to an address and port a configured
    storage endpoint listens on
    (``tfc.utils.storage_client.storage_endpoint_address``): SsrfBlocked.
    """
    kwargs = {"method": "GET", "timeout": timeout, "headers": headers}
    if max_bytes is not None:
        kwargs["max_bytes"] = max_bytes
    if not follow_redirects:
        kwargs["follow_redirects"] = False
    if refuse_storage:
        kwargs["refuse_address"] = storage_endpoint_address
    try:
        return safe_fetch(url, **kwargs)
    except SsrfBlocked:
        raise
    except ValueError as e:
        raise RequestException(redact_media_error(e, raw_url=url)) from None


def get_compare_local_root():
    return os.getenv("COMPARE_DATASET_LOCAL_ROOT") or os.path.join("media", "compare")


def get_compare_local_dir(compare_id):
    return os.path.join(get_compare_local_root(), str(compare_id))


def get_compare_metadata_path(compare_id):
    return os.path.join(get_compare_local_dir(compare_id), "metadata.json")


# Map raw format names from detect_audio_format() (ffmpeg) to proper MIME types.
# Shared by upload_audio_to_s3() and upload_audio_to_s3_duration().
_FORMAT_TO_MIME = {
    "mp3": "audio/mpeg",
    "mpeg": "audio/mpeg",
    "wav": "audio/wav",
    "ogg": "audio/ogg",
    "opus": "audio/opus",
    "flac": "audio/flac",
    "aac": "audio/aac",
    "m4a": "audio/mp4",
    "webm": "audio/webm",
    "wma": "audio/x-ms-wma",
    "aiff": "audio/aiff",
    "aif": "audio/aiff",
    "au": "audio/basic",
}

# Reverse map: prefer the canonical extension for each MIME type. Used
# to append a .ext to MinIO object keys so the frontend (which detects
# media by extension regex) can render the URL as an image/audio/video
# instead of a plain link.
_MIME_TO_EXT = {
    # audio
    "audio/mpeg": "mp3",
    "audio/wav": "wav",
    "audio/x-wav": "wav",
    "audio/ogg": "ogg",
    "audio/opus": "opus",
    "audio/flac": "flac",
    "audio/aac": "aac",
    "audio/mp4": "m4a",
    "audio/webm": "webm",
    "audio/x-ms-wma": "wma",
    "audio/aiff": "aiff",
    "audio/basic": "au",
    # image
    "image/jpeg": "jpg",
    "image/jpg": "jpg",
    "image/png": "png",
    "image/gif": "gif",
    "image/webp": "webp",
    "image/svg+xml": "svg",
    # video
    "video/mp4": "mp4",
    "video/webm": "webm",
    "video/quicktime": "mov",
    "video/x-msvideo": "avi",
    # docs
    "application/pdf": "pdf",
    "application/msword": "doc",
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document": "docx",
    "application/vnd.ms-excel": "xls",
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet": "xlsx",
    "application/vnd.ms-powerpoint": "ppt",
    "application/vnd.openxmlformats-officedocument.presentationml.presentation": "pptx",
    "text/plain": "txt",
    "text/rtf": "rtf",
    "application/rtf": "rtf",
    "text/csv": "csv",
    "text/html": "html",
    "application/xml": "xml",
    "text/xml": "xml",
    "application/json": "json",
}


def _ext_from_mime(content_type: str | None) -> str:
    """Map a MIME type to a canonical file extension (no dot). Returns
    an empty string for unknown types."""
    if not content_type:
        return ""
    return _MIME_TO_EXT.get(content_type.split(";")[0].strip().lower(), "")


def _append_ext_if_missing(object_key: str, ext: str) -> str:
    """Append ``.<ext>`` when ``object_key``'s final segment carries no extension."""
    if not object_key or not ext:
        return object_key
    leaf = object_key.rsplit("/", 1)[-1]
    if "." in leaf and not leaf.endswith("."):
        return object_key
    return f"{object_key}.{ext.lstrip('.')}"


# Maximum audio file size (50MB) - prevents memory exhaustion attacks
MAX_AUDIO_FILE_SIZE = 50 * 1024 * 1024


def _wav_duration_seconds(audio_bytes: bytes) -> float | None:
    """Compute WAV duration using Python's stdlib ``wave`` module (no PyAV/ffmpeg)."""
    if not audio_bytes or len(audio_bytes) < 12:
        return None
    if not (audio_bytes[:4] == b"RIFF" and audio_bytes[8:12] == b"WAVE"):
        return None
    try:
        with wave.open(BytesIO(audio_bytes), "rb") as wf:
            framerate = wf.getframerate()
            if framerate <= 0:
                return None
            return wf.getnframes() / float(framerate)
    except (wave.Error, EOFError, OSError):
        return None


def _sniff_audio_format(audio_bytes: bytes) -> str | None:
    """Detect natively supported audio container headers without ffmpeg."""
    if not audio_bytes:
        return None
    if _wav_duration_seconds(audio_bytes) is not None:
        return "wav"
    if audio_bytes.startswith(b"ID3") or (
        len(audio_bytes) >= 2
        and audio_bytes[0] == 0xFF
        and (audio_bytes[1] & 0xE0) == 0xE0
        and (audio_bytes[1] & 0x18) != 0x08
        and (audio_bytes[1] & 0x06) == 0x02
    ):
        return "mp3"
    if audio_bytes.startswith(b"OggS") and b"OpusHead" in audio_bytes[:64]:
        return "opus"
    return None


def get_audio_duration(audio_bytes: bytes) -> float:
    """
    Get audio duration in seconds using stdlib wave for WAV or PyAV with fallbacks.
    """
    if not audio_bytes:
        return 0.0

    wav_duration = _wav_duration_seconds(audio_bytes)
    if wav_duration is not None:
        return wav_duration

    try:
        with io.BytesIO(audio_bytes) as buf:
            container = av.open(buf)
            try:
                # 1. Try container duration (most reliable)
                if container.duration and container.duration > 0:
                    return container.duration / 1_000_000.0

                # 2. Fallback to stream duration if container duration is not available
                if container.streams.audio:
                    audio_stream = container.streams.audio[0]
                    if audio_stream.duration and audio_stream.time_base:
                        return float(audio_stream.duration * audio_stream.time_base)

                    # 3. Last resort: decode frames and calculate from sample rate
                    if audio_stream.rate:
                        total_frames = 0
                        try:
                            for packet in container.demux(audio_stream):
                                for frame in packet.decode():
                                    total_frames += frame.samples
                            if total_frames > 0:
                                return total_frames / float(audio_stream.rate)
                        except Exception as frame_err:
                            logger.warning(
                                f"[Audio] Error during frame decoding for duration: {frame_err}"
                            )

                logger.warning(
                    "[Audio] Could not determine duration from container, stream, or frames."
                )
                return 0.0

            finally:
                container.close()
    except ImportError:
        logger.warning(
            "audio_duration_unavailable_missing_av",
            missing_extra="audio",
        )
        return 0.0
    except Exception as e:
        logger.warning(f"[Audio] Failed to determine duration with PyAV: {e}")
        return 0.0


# def is_valid_url(url: str) -> bool:
#     """
#     Validates if the given string is a valid URL.
#     Supports both HTTP(S) URLs and data URLs.
#     """
#     try:
#         # Check if it's a data URL (base64 encoded)
#         if url.startswith('data:'):
#             return True

#         # Check if it's a valid HTTP(S) URL
#         parsed = urlparse(url)
#         if parsed.scheme not in ('http', 'https'):
#             return False

#         # Basic URL validation
#         if not all([parsed.scheme, parsed.netloc]):
#             return False

#         # Add more comprehensive headers to mimic a browser request
#         headers = {
#             'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/91.0.4472.124 Safari/537.36',
#             'Accept': 'text/html,application/xhtml+xml,application/xml;q=0.9,image/webp,*/*;q=0.8',
#             'Accept-Language': 'en-US,en;q=0.5',
#             'Connection': 'keep-alive',
#         }

#         # Try GET request directly instead of HEAD
#         response = requests.get(url, stream=True, timeout=5, allow_redirects=True, headers=headers)
#         print(f"Status code: {response.status_code}")  # Debug print

#         # Accept any status code that isn't an error (4xx or 5xx)
#         return response.status_code < 400

#     except Exception as e:
#         print(f"URL validation error: {str(e)}")  # Logging for debugging
#         return False


def get_storage_error_message(error_code):
    """Returns a human-readable error message for a given error code."""
    error_messages = {
        "INVALID_URL": "The provided URL is not valid.",
        "CORRUPTED_AUDIO": "Could not process the file. Check if the file is valid/not corrupted",
        "UNSUPPORTED_IMAGE_FORMAT": "The provided image format is not supported.",
        "INVALID_BASE64_AUDIO": "Invalid Base64 audio format.",
        "ERROR_AUDIO_UPLOAD": "Audio upload failed. Try again.",
        "INACCESSIBLE_LINK": "The link you provided is not accessible. Please check the link and try again.",
        "INVALID_AUDIO_FORMAT": "The provided audio format is not supported.",
        "UNABLE_TO_PROCESS_AUDIO": "Unable to Process Audio at this time, Please try again later.",
        "UNSUPPORTED_AUDIO_FORMAT": "The provided audio format is not supported.",
        "EMPTY_AUDIO_DATA": "The provided audio data is empty.",
        "INVALID_FILE_TYPE": "The provided file type is not supported.",
    }
    return error_messages.get(error_code, "An unknown error occurred.")


def is_valid_url(url: str) -> bool:
    """
    Validates if the given string is a valid URL (syntax + scheme).
    """
    try:
        # Check if it's a data URL
        if url.startswith("data:"):
            return True

        parsed = urlparse(url)
        if parsed.scheme not in ("http", "https"):
            return False

        if not all([parsed.scheme, parsed.netloc]):
            return False

        # Based on syntax check, return True
        return True

    except Exception:
        return False


def download_document_from_url(doc_url, max_retries=5, timeout=20):
    """
    Downloads PDF from the provided URL with retries and error handling.
    """
    headers = {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/91.0.4472.124 Safari/537.36"
        )
    }

    valid_doc_types = {
        "application/pdf",
        "application/msword",  # .doc
        "application/vnd.openxmlformats-officedocument.wordprocessingml.document",  # .docx
        "application/vnd.ms-excel",  # .xls
        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",  # .xlsx
        "application/vnd.ms-powerpoint",  # .ppt
        "application/vnd.openxmlformats-officedocument.presentationml.presentation",  # .pptx
        "text/plain",  # .txt
        "application/rtf",  # .rtf
        "text/rtf",  # Alternative RTF MIME type
        "text/csv",  # .csv
    }

    format_to_doc_mime = {
        "pdf": "application/pdf",
        "doc": "application/msword",
        "docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    }

    file_signatures = {
        b"%PDF": "pdf",
        b"\xd0\xcf\x11\xe0": "doc",  # DOC signature
        b"PK\x03\x04": "docx",  # DOCX signature (ZIP-based)
        # RTF and TXT don't have specific binary signatures, rely on MIME type
    }

    for attempt in range(max_retries):
        try:
            response = _ssrf_safe_get(
                doc_url,
                headers=headers,
                timeout=timeout,
                max_bytes=MAX_DOCUMENT_FILE_SIZE,
            )

            if response.status_code == 200:
                # Get the content
                doc_bytes = response.content

                # Basic validation - check if we got actual content
                if len(doc_bytes) == 0:
                    raise ValueError("Downloaded file is empty")

                # Validate content type from headers
                content_type = response.headers.get("Content-Type", "").lower()
                content_type_main = content_type.split(";")[0].strip()

                # Check file signature (magic bytes) for additional validation
                is_valid_doc = False
                detected_format = None

                # Check magic bytes
                for signature, format_type in file_signatures.items():
                    if doc_bytes.startswith(signature):
                        is_valid_doc = True
                        detected_format = format_type
                        break

                # If no magic bytes match, check content type
                if not is_valid_doc and content_type_main in valid_doc_types:
                    is_valid_doc = True
                    detected_format = content_type_main

                # Additional validation for pdf formats
                if detected_format == "pdf":
                    # Basic PDF validation - check for PDF trailer
                    if b"%%EOF" not in doc_bytes[-1024:]:
                        logger.warning("PDF file may be incomplete or corrupted")

                if is_valid_doc:
                    resolved_content_type = (
                        content_type_main
                        if content_type_main in valid_doc_types
                        else (
                            format_to_doc_mime.get(detected_format, content_type_main)
                            if detected_format is not None
                            else content_type_main
                        )
                    )
                    logger.info(
                        f"Successfully downloaded document (format: {detected_format}, size: {len(doc_bytes)} bytes)"
                    )
                    return doc_bytes, resolved_content_type

                else:
                    raise ValueError(
                        f"Invalid document data (Content-Type: {content_type})"
                    )

            elif 500 <= response.status_code < 600:
                logger.warning(
                    f"Server error {response.status_code}, retrying in {2**attempt} seconds..."
                )
                time.sleep(2**attempt)
            else:
                raise ValueError(
                    f"Unable to process link. Status Code: {response.status_code}"
                )

        except SsrfBlocked as e:
            # Permanent rejection (private IP, bad scheme, redirect to blocked
            # target). Retrying will not help — surface immediately.
            safe_err = redact_media_error(e, raw_url=doc_url)
            logger.warning("document_download_ssrf_blocked", error=safe_err)
            raise ValueError(f"ERROR_DOWNLOADING_DOCUMENT: {safe_err}") from e
        except RequestException as e:
            safe_err = redact_media_error(e, raw_url=doc_url)
            logger.error(
                "document_download_attempt_failed",
                attempt=attempt + 1,
                error=safe_err,
            )
            if attempt < max_retries - 1:
                time.sleep(2**attempt)

    raise ValueError("ERROR_DOWNLOADING_DOCUMENT: Max retries exceeded")


def upload_document_to_s3(
    file_url,
    bucket_name=os.getenv("MINIO_BUCKET_NAME"),
    object_key=None,
    org_id=None,
    key_prefix=UPLOAD_KEY_PREFIX,
    usage_event_id: str | None = None,
):
    """
    Uploads a document to S3 bucket.
    Supports multiple document formats: PDF, DOCX, DOC, TXT, RTF, etc.
    """
    try:
        if not file_url:
            raise ValueError(get_error_message("EMPTY_DATA"))

        _generated_object_key = object_key is None

        bucket_name = UPLOAD_BUCKET_NAME

        if is_own_storage_url(file_url, bucket_name):
            return file_url

        # Supported document formats
        supported_document_types = {
            "application/pdf",  # PDF
            "application/vnd.openxmlformats-officedocument.wordprocessingml.document",  # DOCX
            "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",  # XLSX
            "application/vnd.openxmlformats-officedocument.presentationml.presentation",  # PPTX
            "application/msword",  # DOC
            "application/vnd.ms-excel",  # XLS
            "application/vnd.ms-powerpoint",  # PPT
            "text/plain",  # TXT
            "text/rtf",  # RTF
            "application/rtf",  # RTF alternative
            "text/csv",  # CSV
        }

        parsed_url = urlparse(file_url)
        if parsed_url.scheme in ("http", "https"):
            # Check if the provided URL is valid
            if is_valid_url(file_url):
                doc_bytes, content_type = download_document_from_url(file_url)
                if content_type not in supported_document_types:
                    raise ValueError(get_storage_error_message("INVALID_FILE_TYPE"))
            else:
                raise ValueError(get_storage_error_message("INVALID_URL"))
        else:
            # Handle base64 input
            if file_url.startswith("data:"):
                if "," not in file_url:
                    raise ValueError(get_error_message("INVALID_BASE64_STRING"))
                # Split the data URI to get the metadata and base64 data
                header, base64_data = file_url.split(",", 1)

                # Extract and normalize content type from header ("data:content/type;...")
                content_type = (
                    header.removeprefix("data:").split(";", 1)[0].strip().lower()
                )
                if content_type not in supported_document_types:
                    raise ValueError(get_storage_error_message("INVALID_FILE_TYPE"))

                try:
                    doc_bytes = base64.b64decode(base64_data)
                except binascii.Error as e:
                    raise ValueError(get_error_message("INVALID_BASE64_STRING")) from e
                except Exception as e:
                    traceback.print_exc()
                    raise ValueError(get_error_message("INVALID_BASE64_STRING")) from e
            else:
                # Plain base64 without data URI prefix - decode first to detect content type
                try:
                    doc_bytes = base64.b64decode(file_url)
                except binascii.Error as e:
                    raise ValueError(get_error_message("INVALID_BASE64_STRING")) from e
                except Exception as e:
                    traceback.print_exc()
                    raise ValueError(get_error_message("INVALID_BASE64_STRING")) from e

                # Try to detect content type from magic bytes
                file_signatures = {
                    b"%PDF": "application/pdf",
                    b"\xd0\xcf\x11\xe0": "application/msword",  # DOC signature
                    b"PK\x03\x04": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",  # DOCX signature (ZIP-based)
                }

                # Check magic bytes to detect content type
                content_type = None
                for signature, detected_type in file_signatures.items():
                    if doc_bytes.startswith(signature):
                        content_type = detected_type
                        break

                # Default to text/plain if no magic bytes match (for plain text input)
                if content_type is None:
                    content_type = "text/plain"

                # Validate the detected/default content type
                if content_type not in supported_document_types:
                    raise ValueError(get_storage_error_message("INVALID_FILE_TYPE"))

            if len(doc_bytes) > MAX_DOCUMENT_FILE_SIZE:
                raise ValueError(
                    f"Document exceeds maximum size of {MAX_DOCUMENT_FILE_SIZE // (1024 * 1024)} MB"
                )

        if content_type == "application/pdf" and not doc_bytes.lstrip(
            b"\xef\xbb\xbf \t\r\n"
        ).startswith(b"%PDF"):
            raise ValueError(get_storage_error_message("INVALID_FILE_TYPE"))

        ext = _ext_from_mime(content_type) or "bin"
        if _generated_object_key:
            object_key = f"{key_prefix}/{uuid.uuid4()}.{ext}"
        elif object_key:
            object_key = _append_ext_if_missing(object_key, ext)

        minio_client = get_storage_client()
        ensure_bucket(minio_client, bucket_name)
        # Upload the document bytes to S3
        minio_client.put_object(
            bucket_name=bucket_name,
            object_name=object_key,
            data=BytesIO(doc_bytes),
            length=len(doc_bytes),
            content_type=content_type,
        )

        # Generate and return the public URL of the uploaded document
        url = get_object_url(bucket_name, object_key)

        if org_id:
            try:
                try:
                    from ee.usage.schemas.event_types import BillingEventType
                except ImportError:
                    BillingEventType = None
                try:
                    from ee.usage.schemas.events import UsageEvent
                except ImportError:
                    UsageEvent = None
                try:
                    from ee.usage.services.emitter import emit
                except ImportError:
                    emit = None

                if (
                    emit is not None
                    and UsageEvent is not None
                    and BillingEventType is not None
                ):
                    emit(
                        UsageEvent(
                            org_id=str(org_id),
                            event_type=BillingEventType.OBSERVE_ADD,
                            amount=len(doc_bytes),
                            properties={"source": "dataset_document"},
                            **usage_event_id_kwargs(usage_event_id),
                        )
                    )
            except ImportError:
                pass

        return url
    except ValueError as e:
        traceback.print_exc()
        raise e
    except Exception as e:
        logger.error(f"Error uploading document to S3: {str(e)}")
        traceback.print_exc()
        raise ValueError(
            get_error_message("ERROR_DOCUMENT_UPLOAD").format(str(e))
        ) from e


def upload_image_to_s3(
    img_base64_str,
    bucket_name=os.getenv("MINIO_BUCKET_NAME"),
    object_key=None,
    org_id=None,
    key_prefix: str | None = None,
    usage_event_id: str | None = None,
    inline_counted: bool = False,
):
    # ``inline_counted``: data sent inline is already counted with the request
    # that carried it, so only bytes fetched from elsewhere are counted here.
    fetched = False
    try:
        # Supported image formats
        supported_formats = {
            "jpeg": "image/jpeg",
            "jpg": "image/jpg",
            "png": "image/png",
            "gif": "image/gif",
            "webp": "image/webp",
        }
        if not img_base64_str:
            raise ValueError(get_error_message("EMPTY_DATA"))

        # Defer object_key generation until we know the format so the
        # URL carries an extension (.png/.jpg/...). Frontend renderers
        # detect media by extension, so a key like "tempcust/{uuid}"
        # without one would render as a plain link.
        _generated_object_key = object_key is None

        bucket_name = UPLOAD_BUCKET_NAME

        if isinstance(img_base64_str, Image.Image):
            in_mem_file = io.BytesIO()
            img_base64_str.save(in_mem_file, format=img_base64_str.format)
            img_bytes = in_mem_file.getvalue()

        else:
            if is_own_storage_url(img_base64_str, bucket_name):
                return img_base64_str

            # Check if the input is already a URL
            parsed_url = urlparse(img_base64_str)
            if parsed_url.scheme in ("http", "https"):
                # Check if the provided URL is valid
                if is_valid_url(img_base64_str):
                    img_bytes = download_image_from_url(img_base64_str)
                    fetched = True
                else:
                    raise ValueError(get_storage_error_message("INVALID_URL"))
            else:
                # Handle base64 input
                try:
                    # If it's a data URI, extract the base64 part
                    if img_base64_str.startswith("data:"):
                        img_base64_str = img_base64_str.split(",")[1]

                    # Decode the base64 string back to bytes
                    img_bytes = base64.b64decode(img_base64_str)

                except binascii.Error as e:
                    raise ValueError(get_error_message("INVALID_BASE64_STRING")) from e
                except Exception as e:
                    traceback.print_exc()
                    raise ValueError(get_error_message("INVALID_BASE64_STRING")) from e

        try:
            img = Image.open(BytesIO(img_bytes))
        except Image.UnidentifiedImageError as e:
            logger.warning(
                f"Skipping image upload: payload is not a valid image file: {str(e)}"
            )
            raise ValueError(get_error_message("INVALID_IMAGE")) from e
        format_detected = img.format
        if format_detected:
            format_detected = format_detected.lower()

        if not format_detected or format_detected not in supported_formats:
            in_mem_file = io.BytesIO()
            img.convert("RGB").save(in_mem_file, format="JPEG")
            in_mem_file.seek(0)
            img_bytes = in_mem_file.getvalue()
            format_detected = "jpeg"

        if _generated_object_key:
            # Under the uploader's organization when it is known
            # (upload_key_prefix), unless the caller names the prefix.
            prefix: str = key_prefix or upload_key_prefix(org_id)
            object_key = f"{prefix}/{uuid.uuid4()}.{format_detected}"
        elif object_key:
            object_key = _append_ext_if_missing(object_key, format_detected)

        minio_client = get_storage_client()
        ensure_bucket(minio_client, bucket_name)
        # Upload the image bytes to S3
        minio_client.put_object(
            bucket_name=bucket_name,
            object_name=object_key,
            data=BytesIO(img_bytes),
            length=len(img_bytes),
            content_type=supported_formats[format_detected],
        )

        if org_id and (fetched or not inline_counted):
            try:
                from ee.usage.schemas.event_types import BillingEventType
            except ImportError:
                BillingEventType = None
            try:
                from ee.usage.schemas.events import UsageEvent
            except ImportError:
                UsageEvent = None
            try:
                from ee.usage.services.emitter import emit
            except ImportError:
                emit = None

            if (
                emit is not None
                and UsageEvent is not None
                and BillingEventType is not None
            ):
                emit(
                    UsageEvent(
                        org_id=str(org_id),
                        event_type=BillingEventType.OBSERVE_ADD,
                        amount=len(img_bytes),
                        properties={"source": "trace_image"},
                        **usage_event_id_kwargs(usage_event_id),
                    )
                )

        # Generate and return the public URL of the uploaded image
        url = get_object_url(bucket_name, object_key)

        return url
    except ValueError as e:
        raise e
    except Exception as e:
        logger.error(f"Error uploading image to S3: {str(e)}")
        traceback.print_exc()
        raise ValueError(get_error_message("ERROR_IMAGE_UPLOAD").format(str(e))) from e


def detect_audio_format(audio_bytes):
    require_ffmpeg("audio format detection")
    process = subprocess.Popen(
        ["ffmpeg", "-i", "-", "-f", "ffmetadata", "-"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )

    try:
        stdout, stderr = process.communicate(input=audio_bytes, timeout=10)
    except subprocess.TimeoutExpired as e:
        process.kill()
        process.communicate()
        raise TimeoutError("Audio format detection timed out (exceeded 10s)") from e

    if process.returncode != 0:
        raise Exception(f"FFmpeg Error: {stderr.decode('utf-8')}")

    output = stderr.decode("utf-8")
    format_name = None
    for line in output.split("\n"):
        if "Input #0" in line:
            format_name = line.split(",")[1].strip().split(" ")[-1]
            break

    if format_name == "ogg" and (
        "Audio: opus" in output
        or (
            isinstance(audio_bytes, (bytes, bytearray))
            and audio_bytes.startswith(b"OggS")
            and b"OpusHead" in audio_bytes[:64]
        )
    ):
        return "opus"

    return format_name


def convert_to_mp3(audio_bytes):
    try:
        require_ffmpeg("audio conversion to MP3")
        process = subprocess.Popen(
            [
                "ffmpeg",
                "-i",
                "-",
                "-f",
                "mp3",
                "-acodec",
                "libmp3lame",
                "-ab",
                "192k",
                "-",
            ],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )

        try:
            stdout, stderr = process.communicate(input=audio_bytes, timeout=60)
        except subprocess.TimeoutExpired as e:
            process.kill()
            process.communicate()
            raise TimeoutError(
                "Audio conversion timed out (exceeded 60s for 50MB max input)"
            ) from e

        if process.returncode != 0:
            raise Exception(f"FFmpeg Conversion Error: {stderr.decode('utf-8')}")

        return stdout, "mp3"
    except (TimeoutError, MediaToolUnavailable):
        raise
    except Exception as e:
        traceback.print_exc()
        raise ValueError(get_storage_error_message("UNABLE_TO_PROCESS_AUDIO")) from e


def upload_audio_to_s3_duration(
    audio_base64_str,
    bucket_name=os.getenv("MINIO_BUCKET_NAME"),
    object_key=None,
    duration_seconds=None,
    org_id=None,
    key_prefix=UPLOAD_KEY_PREFIX,
    newly_counted: bool = False,
    usage_event_id: str | None = None,
    count_storage: bool = True,
):
    # ``org_id`` names whose file it may read, and whose storage it counts as;
    # ``count_storage=False`` stores the audio without counting it as the
    # organization's storage usage. ``newly_counted``: earlier releases did not
    # count this audio, so a plan from before Pricing V2 does not begin to pay
    # for it.
    try:
        bucket_name = UPLOAD_BUCKET_NAME
        _generated_object_key = object_key is None
        audio_format = None
        supported_formats = {"mp3", "wav", "mpeg", "opus"}
        if audio_base64_str in (None, "", "None"):
            raise ValueError(get_storage_error_message("EMPTY_AUDIO_DATA"))
        if isinstance(audio_base64_str, dict):
            audio_array = audio_base64_str["array"]
            sampling_rate = audio_base64_str["sampling_rate"]
            try:
                with io.BytesIO() as buffer:
                    sf.write(
                        buffer,
                        audio_array,
                        samplerate=sampling_rate,
                        format="WAV",
                        subtype="PCM_16",
                    )
                    audio_bytes = buffer.getvalue()
            except ImportError as e:
                # soundfile is in the optional `audio` extra: name the extra
                # instead of "Unable to Process Audio at this time".
                raise ValueError(str(e)) from e

            if audio_base64_str["path"]:
                audio_format = audio_base64_str["path"].split(".")[-1]
            if not audio_format or audio_format not in supported_formats:
                audio_bytes, audio_format = convert_to_mp3(audio_bytes)

        else:
            if is_own_storage_url(audio_base64_str, bucket_name):
                if not duration_seconds:
                    if is_valid_url(audio_base64_str):
                        # A key that parses is read with the storage client,
                        # after the organization check the audio readers use; an
                        # upload that names no organization is measured for any
                        # reader, since its link already serves it. A recording
                        # that names nobody is downloaded by its link, also
                        # from a self-hosted store with a public address. Any
                        # other URL on our host is downloaded, and no hop
                        # connects to a storage endpoint's address.
                        own_key = extract_object_key(audio_base64_str, bucket_name)
                        if not own_key:
                            if not on_own_storage_host(audio_base64_str, bucket_name):
                                audio_bytes = _read_own_storage_object(
                                    audio_base64_str,
                                    bucket_name,
                                    organization_id=org_id,
                                )
                            else:
                                audio_bytes = download_audio_from_url(audio_base64_str)
                        elif is_unowned_recording_key(own_key):
                            audio_bytes = download_audio_from_url(
                                audio_base64_str, allow_storage_address=True
                            )
                        elif not _ownerless_upload_key(
                            own_key
                        ) and own_storage_audio_refused(own_key, org_id):
                            raise OwnStorageAudioRefused(
                                "Audio file is not available to this organization"
                            )
                        else:
                            audio_bytes = _read_own_storage_object(
                                audio_base64_str, bucket_name
                            )

                    # Get duration using the new utility function
                    duration_seconds = get_audio_duration(audio_bytes)
                return audio_base64_str, (
                    float(duration_seconds) if duration_seconds is not None else None
                )

            # Check if the input is already a URL
            parsed_url = urlparse(audio_base64_str)
            if parsed_url.scheme in ("http", "https"):
                # Check if the provided URL is valid
                if is_valid_url(audio_base64_str):
                    audio_bytes = download_audio_from_url(audio_base64_str)
                else:
                    raise ValueError(get_storage_error_message("INVALID_URL"))
            else:
                try:
                    # If it's a data URI, extract the base64 part
                    if audio_base64_str.startswith("data:"):
                        audio_base64_str = audio_base64_str.split(",")[1]

                    # Decode the base64 string back to bytes
                    audio_bytes = base64.b64decode(audio_base64_str)

                except binascii.Error as e:
                    raise ValueError(
                        get_storage_error_message("CORRUPTED_AUDIO")
                    ) from e
                except Exception as e:
                    logger.exception(f"Error decoding audio: {e}")
                    raise ValueError(
                        get_storage_error_message("CORRUPTED_AUDIO")
                    ) from e

        wav_duration = _wav_duration_seconds(audio_bytes)
        if wav_duration is not None:
            duration_seconds = wav_duration
            if not audio_format:
                audio_format = "wav"
        else:
            try:
                container = av.open(BytesIO(audio_bytes))

                # Get duration in seconds
                if container.duration:
                    # Container duration is in microseconds
                    duration_seconds = container.duration / 1000000.0
                else:
                    # Fallback to stream duration
                    audio_stream = container.streams.audio[0]
                    if audio_stream.duration and audio_stream.time_base:
                        duration_seconds = float(
                            audio_stream.duration * audio_stream.time_base
                        )
                    else:
                        # Last resort: decode and calculate
                        total_frames = 0
                        for packet in container.demux(audio_stream):
                            for frame in packet.decode():
                                total_frames += frame.samples
                        duration_seconds = total_frames / float(audio_stream.rate)

                container.close()

            except ImportError:
                # PyAV is in the optional `audio` extra; gracefully skip
                # duration extraction instead of failing uploads or logging
                # install instructions.
                logger.warning(
                    "audio_duration_unavailable_missing_av",
                    missing_extra="audio",
                )
                duration_seconds = None
            except Exception as e:
                logger.exception(f"Error decoding audio: {e}")
                raise ValueError(get_storage_error_message("CORRUPTED_AUDIO")) from e

        if not audio_format:
            audio_format = _sniff_audio_format(audio_bytes)

        if not audio_format:
            audio_format = detect_audio_format(audio_bytes)

            if not audio_format or audio_format not in supported_formats:
                audio_bytes, audio_format = convert_to_mp3(audio_bytes)

        # Set bucket name based on environment

        minio_client = get_storage_client()
        ensure_bucket(minio_client, bucket_name)

        # Upload the audio bytes to S3
        content_type = _FORMAT_TO_MIME.get(audio_format, "audio/mpeg")

        ext = _ext_from_mime(content_type) or audio_format or "mp3"
        if _generated_object_key:
            object_key = f"{key_prefix}/{uuid.uuid4()}.{ext}"
        elif object_key:
            object_key = _append_ext_if_missing(object_key, ext)

        minio_client.put_object(
            bucket_name=bucket_name,
            object_name=object_key,
            data=BytesIO(audio_bytes),
            length=len(audio_bytes),
            content_type=content_type,
        )

        # Generate and return the public URL of the uploaded audio
        url = get_object_url(bucket_name, object_key)

        if org_id and count_storage:
            try:
                try:
                    from ee.usage.schemas.event_types import BillingEventType
                except ImportError:
                    BillingEventType = None
                try:
                    from ee.usage.schemas.events import UsageEvent
                except ImportError:
                    UsageEvent = None
                try:
                    from ee.usage.services.emitter import emit
                except ImportError:
                    emit = None

                if (
                    emit is not None
                    and UsageEvent is not None
                    and BillingEventType is not None
                ):
                    emit(
                        UsageEvent(
                            org_id=str(org_id),
                            event_type=BillingEventType.OBSERVE_ADD,
                            amount=len(audio_bytes),
                            properties={
                                "source": "dataset_audio",
                                **({"newly_counted": True} if newly_counted else {}),
                            },
                            **usage_event_id_kwargs(usage_event_id),
                        )
                    )
            except ImportError:
                pass

        return url, duration_seconds
    except ValueError as e:
        raise e
    except Exception as e:
        logger.error(f"Error uploading audio to S3: {str(e)}")
        traceback.print_exc()
        raise ValueError(get_storage_error_message("UNABLE_TO_PROCESS_AUDIO")) from e


# # Example usage
# bucket_name = 'your-bucket-name'
# object_key = 'path/to/your/image.jpg'
# img_base64_str = to_byte_image(image)  # Assuming you have this function defined

# public_url = upload_image_to_s3(img_base64_str, bucket_name, object_key)
# if public_url:
#     print(f"Image public URL: {public_url}")

# def download_image_from_url(image_url, max_retries=3, timeout=10):
#     """Downloads an image from the provided URL with retries and error handling."""
#     headers = {
#         "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/91.0.4472.124 Safari/537.36"
#     }

#     for attempt in range(max_retries):
#         try:
#             response = requests.get(image_url, headers=headers, timeout=timeout)
#             print(f' ===== response : {response} ===== ')
#             if response.status_code == 200:
#                 # Check if the content is an image
#                 content_type = response.headers.get("Content-Type", "")
#                 print(f' ===== content_type : {content_type} ===== ')
#                 if "image" in content_type:
#                     print(f' ===== if "image" in content_type: ===== ')
#                     return response.content
#                 else:
#                     raise ValueError(f"Invalid content type: {content_type}")

#             elif 500 <= response.status_code < 600:  # Handle server errors
#                 print(f' ===== 500 <= response.status_code < 600: ===== ')
#                 time.sleep(2 ** attempt)  # Exponential backoff

#             else:
#                 raise ValueError(f"Failed to download image, Status Code: {response.status_code}")

#         except RequestException as e:
#             print(f"Attempt {attempt + 1} failed: {e}")
#             time.sleep(2 ** attempt)  # Exponential backoff

#     raise ValueError("ERROR_DOWNLOADING_IMAGE: Max retries exceeded")


def download_image_from_url(image_url, max_retries=5, timeout=20):
    """
    Downloads an image from the provided URL with retries and error handling.
    Tries to validate whether the downloaded bytes are actually an image using Pillow.
    """
    headers = {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/91.0.4472.124 Safari/537.36"
        )
    }

    redacted_url = redact_media_url(image_url)
    logger.info("download_image_from_url_started", url=redacted_url)

    for attempt in range(max_retries):
        try:
            logger.info(
                "download_image_attempt",
                attempt=attempt + 1,
                max_retries=max_retries,
                url=redacted_url,
            )
            with _ssrf_safe_get(
                image_url,
                headers=headers,
                timeout=timeout,
                max_bytes=MAX_IMAGE_FILE_SIZE,
            ) as response:
                logger.info(
                    "download_image_response",
                    status_code=response.status_code,
                    url=redacted_url,
                )

                if response.status_code == 200:
                    # Attempt to verify if the response is an image by using Pillow
                    # rather than relying solely on the Content-Type header.
                    try:
                        img_bytes = response.content
                        # Try opening the image in-memory
                        with Image.open(io.BytesIO(img_bytes)) as img:
                            img.verify()  # verify the image is not corrupt
                        # If no exception is thrown by Pillow, then it's valid image data
                        return img_bytes
                    except Exception:
                        # If Pillow fails to open/verify the image, it's probably not a valid image
                        content_type = response.headers.get("Content-Type", "")
                        raise ValueError(  # noqa: B904
                            f"Invalid image data (Content-Type: {content_type})"
                        )

                elif 500 <= response.status_code < 600 or response.status_code == 429:
                    # Server error: wait and retry (exponential backoff)
                    time.sleep(2**attempt)
                else:
                    logger.error(
                        "download_image_unexpected_status",
                        status_code=response.status_code,
                        url=redacted_url,
                    )
                    raise ValueError(
                        f"Unable to process link. Status Code: {response.status_code}"
                    )

        except SsrfBlocked as e:
            safe_err = redact_media_error(e, raw_url=image_url)
            logger.warning("image_download_ssrf_blocked", error=safe_err)
            raise ValueError(f"ERROR_DOWNLOADING_IMAGE: {safe_err}") from e
        except RequestException as e:
            safe_err = redact_media_error(e, raw_url=image_url)
            logger.error(
                "download_image_attempt_failed",
                attempt=attempt + 1,
                error=safe_err,
                url=redacted_url,
            )
            time.sleep(2**attempt)  # Exponential backoff

    logger.error("download_image_max_retries_exceeded", url=redacted_url)
    raise ValueError("ERROR_DOWNLOADING_IMAGE: Max retries exceeded")


def convert_image_from_url_to_base64(image_url, max_retries=5, timeout=120):
    for attempt in range(max_retries):
        try:
            response = _ssrf_safe_get(
                image_url, timeout=timeout, max_bytes=MAX_IMAGE_FILE_SIZE
            )

            if response.status_code == 200:
                # Attempt to verify if the response is an image by using Pillow
                # rather than relying solely on the Content-Type header.
                try:
                    img_bytes = response.content
                    # Try opening the image in-memory
                    with Image.open(io.BytesIO(img_bytes)) as img:
                        img.verify()  # verify the image is not corrupt
                    content_type = response.headers.get("Content-Type", "image/jpeg")
                    encoded_string = base64.b64encode(img_bytes).decode("utf-8")
                    data_url = f"data:{content_type};base64,{encoded_string}"

                    return data_url
                except Exception:
                    # If Pillow fails to open/verify the image, it's probably not a valid image
                    content_type = response.headers.get("Content-Type", "")
                    raise ValueError(  # noqa: B904
                        f"Invalid image data (Content-Type: {content_type})"
                    )

            elif 500 <= response.status_code < 600:
                # Server error: wait and retry (exponential backoff)
                time.sleep(2**attempt)
            else:
                raise ValueError(
                    f"Unable to process link. Status Code: {response.status_code}"
                )

        except SsrfBlocked as e:
            safe_err = redact_media_error(e, raw_url=image_url)
            logger.warning("image_base64_download_ssrf_blocked", error=safe_err)
            raise ValueError(f"ERROR_DOWNLOADING_IMAGE: {safe_err}") from e
        except RequestException as e:
            safe_err = redact_media_error(e, raw_url=image_url)
            logger.error(
                "image_base64_download_attempt_failed",
                attempt=attempt + 1,
                error=safe_err,
            )
            time.sleep(2**attempt)  # Exponential backoff

    raise ValueError("ERROR_DOWNLOADING_IMAGE: Max retries exceeded")


def image_bytes_from_url_or_base64(img_str):
    """
    Opens an image from a URL or a base64-encoded string.

    Args:
        img_str (str): The input string, either a URL or a base64-encoded image.

    Returns:
        PIL.Image.Image: An opened PIL Image object.

    Raises:
        ValueError: If the input is an invalid URL or unsupported format.
    """
    parsed_url = urlparse(img_str)
    supported_formats = {"jpeg", "jpg", "png", "gif"}

    if parsed_url.scheme in ("http", "https"):
        # Handle as a URL
        if is_valid_url(img_str):
            img_bytes = download_image_from_url(img_str)
            return img_bytes
        else:
            raise ValueError(get_storage_error_message("INVALID_URL"))
    else:
        # Handle as a base64-encoded string
        if img_str.startswith("data:"):
            # Extract format from data URI
            try:
                format_detected = img_str.split(";")[0].split("/")[1]
                if format_detected not in supported_formats:
                    raise ValueError(
                        get_error_message("UNSUPPORTED_IMAGE_FORMAT")
                        + f" {format_detected}"
                    )
                # Extract base64 data
                img_str = img_str.split(",")[1]
            except IndexError as e:
                raise ValueError(get_error_message("UNSUPPORTED_IMAGE_FORMAT")) from e
        try:
            img_bytes = base64.b64decode(img_str)
            return img_bytes
        except Exception as e:
            raise ValueError(f"Failed to decode base64 string: {e}")  # noqa: B904


def delete_compare_folder(compare_id, bucket_name=os.getenv("MINIO_BUCKET_NAME")):
    # delete the compare folder from s3 bucket
    bucket_name = UPLOAD_BUCKET_NAME
    minio_client = get_storage_client()
    try:
        # if the folder exists in the bucket, delete it
        if minio_client.bucket_exists(bucket_name):
            # List all objects in the bucket with the specified prefix
            objects = minio_client.list_objects(
                bucket_name, prefix=f"compare/{compare_id}/", recursive=True
            )
            for obj in objects:
                minio_client.remove_object(bucket_name, obj.object_name)

        return True

    except Exception as e:
        logger.exception(f"Error deleting compare folder: {str(e)}")
        raise ValueError(get_error_message("ERROR_FOLDER_DELETE").format(str(e))) from e


def upload_compare_json_to_s3(
    compare_json, compare_id, page_name, bucket_name=os.getenv("MINIO_BUCKET_NAME")
):
    # upload the compare files which is json to s3 bucket
    bucket_name = UPLOAD_BUCKET_NAME
    minio_client = get_storage_client()
    ensure_bucket(minio_client, bucket_name)

    try:
        # compare_json is a dictionary, convert it to bytes
        file_bytes = json.dumps(compare_json).encode("utf-8")
        if not page_name:
            return None
        object_key = f"compare/{compare_id}/{page_name}"
        # Upload the file bytes to S3
        minio_client.put_object(
            bucket_name=bucket_name,
            object_name=object_key,
            data=BytesIO(file_bytes),  # Wrap bytes in BytesIO for streaming
            length=len(file_bytes),
            content_type="application/json",
        )

        url = get_object_url(bucket_name, object_key)
        return url

    except Exception as e:
        logger.exception(f"Error uploading file to S3: {str(e)}")
        raise ValueError(get_error_message("ERROR_FILE_UPLOAD").format(str(e))) from e


def download_json_from_s3(object_key, bucket_name=os.getenv("MINIO_BUCKET_NAME")):
    bucket_name = UPLOAD_BUCKET_NAME
    # Download the JSON file from S3 and return its content as a dictionary
    minio_client = get_storage_client()

    try:
        response = minio_client.get_object(bucket_name, object_key)
        json_data = response.read()
        return json.loads(json_data.decode("utf-8"))
    except Exception as e:
        logger.exception(f"Error downloading JSON from S3: {str(e)}")
        raise ValueError(get_error_message("ERROR_FILE_DOWNLOAD").format(str(e))) from e


def upload_file_to_s3(
    filepath=None,
    kb_id=None,
    file_id=None,
    bucket_name=os.getenv("MINIO_BUCKET_NAME"),
    file_bytes=None,
    file_name=None,
):
    """
    Upload a file to S3 for Knowledge Base.

    Can be called with either:
    - filepath: Path to local file (reads file from disk)
    - file_bytes + file_name: File content as bytes with filename (uploads directly from memory)

    Counts no usage: the caller reports it once the file's rows are stored
    (emit_kb_storage_usage).

    Args:
        filepath: Path to local file (optional if file_bytes provided)
        kb_id: Knowledge Base ID
        file_id: File record ID
        bucket_name: S3 bucket name (defaults to UPLOAD_BUCKET_NAME)
        file_bytes: File content as bytes (optional if filepath provided)
        file_name: Original filename when using file_bytes

    Returns:
        str: The S3 URL of the uploaded file
    """
    minio_client = get_storage_client()

    try:
        # Get file bytes and filename from either filepath or direct bytes
        if file_bytes is not None and file_name is not None:
            # Direct bytes upload (for K8s environments without shared filesystem)
            original_filename = file_name
        elif filepath is not None:
            # Read from local file
            with open(filepath, "rb") as file_obj:
                file_bytes = file_obj.read()
            original_filename = os.path.basename(filepath)
        else:
            raise ValueError(
                "Either filepath or (file_bytes + file_name) must be provided"
            )

        # Determine content type based on file extension
        extension = original_filename.split(".")[-1].lower()
        content_type_map = {
            "pdf": "application/pdf",
            "txt": "text/plain",
            "doc": "application/msword",
            "docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        }
        content_type = content_type_map.get(extension, "application/octet-stream")

        # Build object key
        s3_file_name = f"{file_id}.{extension}"
        object_key = f"knowledge-base/{kb_id}/{s3_file_name}"

        # Upload the file bytes to the private storage bucket
        bucket_name = put_private_object(
            object_key,
            BytesIO(file_bytes),
            len(file_bytes),
            content_type=content_type,
            part_size=10 * 1024 * 1024,
            client=minio_client,
        )

        # Return the object URL of the uploaded file; models and users read
        # knowledge base files through signed links or the download route.
        url = get_object_url(bucket_name, object_key)
        return url

    except PrivateStorageConfigurationError:
        raise
    except Exception as e:
        logger.exception(f"Error uploading file to S3: {str(e)}")
        raise ValueError(get_error_message("ERROR_FILE_UPLOAD").format(str(e))) from e


def emit_kb_storage_usage(
    org_id: object,
    kb_id: object,
    file_id: object,
    size: int,
    workspace_id: object = None,
) -> None:
    """Count the stored bytes of one knowledge base file, once per file."""
    try:
        from ee.usage.schemas.event_types import BillingEventType
        from ee.usage.schemas.events import UsageEvent
        from ee.usage.services.emitter import emit
    except ImportError:
        return

    emit(
        UsageEvent(
            event_id=str(
                uuid.uuid5(uuid.NAMESPACE_URL, f"futureagi:kb-file:{file_id}")
            ),
            org_id=str(org_id),
            event_type=BillingEventType.KB_STORAGE,
            amount=size,
            properties={
                "source": "kb_upload",
                "kb_id": str(kb_id) if kb_id else None,
                "workspace_id": str(workspace_id or ""),
            },
        )
    )


def _parse_uuid(value: object) -> uuid.UUID | None:
    ref: object = getattr(value, "pk", value)
    if isinstance(ref, uuid.UUID):
        return ref
    if not isinstance(ref, str):
        return None
    try:
        return uuid.UUID(ref)
    except ValueError:
        return None


def _log_unresolved_kb(
    kb_id: object,
    kb_uuid: uuid.UUID | None,
    *,
    has_org: bool,
) -> None:
    ref: object = getattr(kb_id, "pk", kb_id)
    if ref is None or (isinstance(ref, str) and not ref.strip()):
        return
    logger.warning(
        "knowledge_base_scope_unresolved",
        kb_id=str(kb_uuid) if kb_uuid is not None else None,
        has_org=has_org,
    )


def resolve_owned_kb_id(
    kb_id: object,
    *,
    organization_id: object,
    workspace_id: object = None,
) -> uuid.UUID | None:
    """Return the canonical KB UUID when the caller's organization owns it.

    When ``workspace_id`` is given, the KB must be visible from that active
    workspace in ``organization_id``. When ``workspace_id`` is ``None``, the
    KB is checked against the organization's active default workspace (including
    legacy null-workspace KBs), or only null-workspace KBs if the organization
    has no active default workspace.
    """
    kb_uuid = _parse_uuid(kb_id)
    org_uuid = _parse_uuid(organization_id)
    has_org = org_uuid is not None
    if kb_uuid is None or org_uuid is None:
        _log_unresolved_kb(kb_id, kb_uuid, has_org=has_org)
        return None

    from accounts.models.workspace import Workspace
    from model_hub.models.develop_dataset import KnowledgeBaseFile
    from model_hub.utils.workspace_scope import workspace_filter

    queryset = KnowledgeBaseFile.no_workspace_objects.filter(
        id=kb_uuid,
        organization_id=org_uuid,
        deleted=False,
    )

    if workspace_id is not None:
        ws_uuid = _parse_uuid(workspace_id)
        if ws_uuid is None:
            _log_unresolved_kb(kb_id, kb_uuid, has_org=True)
            return None
        workspace = Workspace.no_workspace_objects.filter(
            pk=ws_uuid,
            organization_id=org_uuid,
            is_active=True,
        ).first()
        if workspace is None:
            _log_unresolved_kb(kb_id, kb_uuid, has_org=True)
            return None
        queryset = queryset.filter(workspace_filter(workspace))
    else:
        default_workspace = Workspace.no_workspace_objects.filter(
            organization_id=org_uuid,
            is_active=True,
            is_default=True,
        ).first()
        if default_workspace is not None:
            queryset = queryset.filter(workspace_filter(default_workspace))
        else:
            queryset = queryset.filter(workspace__isnull=True)

    if not queryset.exists():
        _log_unresolved_kb(kb_id, kb_uuid, has_org=True)
        return None
    return kb_uuid


# Knowledge base files are private: models read them through signed links that
# stay valid for an hour, long enough for a multi-stage evaluation; users read
# them through the authenticated download route.
KB_FILE_URL_EXPIRY = timedelta(hours=1)


def kb_file_url(key):
    """A short-lived signed read link for one knowledge base object key."""
    return presign_private_object(
        key,
        expires=KB_FILE_URL_EXPIRY,
        client=get_storage_client(),
        presigner=get_presigned_object_url,
    )


def list_kb_object_keys(kb_id, *, organization_id, workspace_id=None):
    """Object keys of a knowledge base's files, when the caller owns the KB.

    Returns an empty list when the KB does not resolve for ``organization_id``
    (and ``workspace_id``, see :func:`resolve_owned_kb_id`). Raises
    ``ValueError`` when the bucket is missing or the listing fails.
    """
    owned_kb_id = resolve_owned_kb_id(
        kb_id,
        organization_id=organization_id,
        workspace_id=workspace_id,
    )
    if owned_kb_id is None:
        return []

    private_bucket = resolve_private_bucket()
    legacy_bucket = upload_bucket_name()
    minio_client = get_storage_client()
    if storage_client.STORAGE_BACKEND != "gcs" and callable(
        getattr(minio_client, "bucket_exists", None)
    ):
        from minio.error import S3Error

        def _bucket_exists_or_forbidden(name: str) -> bool:
            try:
                return bool(minio_client.bucket_exists(name))
            except S3Error as exc:
                if exc.code in {"AccessDenied", "Forbidden"}:
                    return True
                raise

        has_private = _bucket_exists_or_forbidden(private_bucket)
        has_legacy = (
            not has_private
            and legacy_fallback_enabled()
            and bool(legacy_bucket)
            and private_bucket.lower() != legacy_bucket.lower()
            and _bucket_exists_or_forbidden(legacy_bucket)
        )
        if not has_private and not has_legacy:
            raise ValueError("Bucket does not exist")

    try:
        # List all objects in the knowledge-base/kb_id/ prefix
        object_prefix = f"knowledge-base/{owned_kb_id}/"
        objects = list_private_objects(
            object_prefix, recursive=True, client=minio_client
        )
        return [obj.object_name for obj in objects]
    except Exception as e:
        logger.exception(f"Error retrieving files from S3: {str(e)}")
        raise ValueError("Error retrieving files from S3") from e


def get_file_from_s3(
    kb_id,
    bucket_name=os.getenv("MINIO_BUCKET_NAME"),
    *,
    organization_id=None,
    workspace_id=None,
):
    """``(object_key, signed_url)`` for each file of a KB the caller owns.

    The key identifies the file (for de-duplication and its format); the
    signed URL is what a model is given to read it.
    """
    keys = list_kb_object_keys(
        kb_id,
        organization_id=organization_id,
        workspace_id=workspace_id,
    )
    try:
        return [(key, kb_file_url(key)) for key in keys]
    except Exception as e:
        logger.exception("kb_file_url_signing_failed")
        raise ValueError("Error retrieving files from S3") from e


def audio_bytes_from_url_or_base64(
    audio_input,
    min_duration_seconds: float | None = 1.0,
    pad_silence: bool = True,
    timeout: int = 60,
    *,
    organization_id: str | uuid.UUID | None = None,
):
    """
    Opens an audio file from a URL, a base64-encoded string, or a dict payload,
    with validation for format and size. A URL into the platform's own bucket
    is read only for a key in a media namespace and, with ``organization_id``,
    not naming another organization: see ``own_storage_audio_refused``.
    """
    audio_bytes = None
    supported_formats = {"mp3", "wav", "ogg", "opus", "m4a", "mpeg"}

    try:
        if isinstance(audio_input, dict):
            if audio_input.get("bytes") and isinstance(
                audio_input["bytes"], (bytes, bytearray)
            ):
                audio_bytes = bytes(audio_input["bytes"])
            elif audio_input.get("data"):
                audio_bytes = base64.b64decode(str(audio_input["data"]))
            elif audio_input.get("url"):
                audio_bytes = _audio_bytes_from_url(
                    str(audio_input["url"]),
                    min_duration_seconds=min_duration_seconds,
                    pad_silence=pad_silence,
                    timeout=timeout,
                    organization_id=organization_id,
                )
        elif isinstance(audio_input, str):
            s = audio_input.strip()
            if s.startswith(("http://", "https://")):
                audio_bytes = _audio_bytes_from_url(
                    s,
                    min_duration_seconds=min_duration_seconds,
                    pad_silence=pad_silence,
                    timeout=timeout,
                    organization_id=organization_id,
                )
            elif s.startswith("data:"):
                try:
                    header, encoded = s.split(",", 1)
                    format_detected = header.split(";")[0].split("/")[1]
                except (IndexError, ValueError) as e:
                    raise ValueError(
                        get_error_message("UNSUPPORTED_AUDIO_FORMAT")
                    ) from e
                if format_detected not in supported_formats:
                    logger.warning(
                        "unknown_audio_format_in_data_uri",
                        format=format_detected,
                    )
                audio_bytes = base64.b64decode(encoded)
            else:
                audio_bytes = base64.b64decode(s, validate=True)

    except binascii.Error as e:
        raise ValueError(get_error_message("UNSUPPORTED_AUDIO_FORMAT")) from e
    except ValueError:
        raise
    except Exception as e:
        logger.error("failed_to_process_audio_input", error=str(e))
        raise

    if not audio_bytes:
        raise ValueError("Failed to extract audio bytes from input")

    # Size check for non-URL inputs (download_audio_from_url has its own check)
    is_url = (
        isinstance(audio_input, str)
        and audio_input.startswith("http")
        or isinstance(audio_input, dict)
        and audio_input.get("url")
    )

    if not is_url and len(audio_bytes) > MAX_AUDIO_FILE_SIZE:
        raise ValueError(
            f"Audio file exceeds maximum size of {MAX_AUDIO_FILE_SIZE / (1024 * 1024):.1f}MB"
        )

    if min_duration_seconds and pad_silence:
        audio_bytes = _ensure_min_duration(audio_bytes, float(min_duration_seconds))

    return audio_bytes


def _verify_own_storage_key_owner(object_key: str, organization_id: str) -> None:
    """Refuse reading an own-bucket object key unless it resolves to ``organization_id``."""
    parts = [part for part in object_key.strip("/").split("/") if part]
    if "\\" in object_key or any(part in (".", "..") for part in parts):
        raise PermissionError("Storage object key contains invalid path segments.")
    org_str = str(organization_id)
    if len(parts) < 2:
        raise PermissionError("Storage object key does not identify an organization.")
    if parts[1] == org_str:
        return
    if parts[0] == "call-recordings":
        try:
            from tracer.models.project import Project

            if Project.no_workspace_objects.filter(
                id=parts[1], organization_id=org_str
            ).exists():
                return
        except (ValueError, TypeError):
            logger.debug("Invalid project identifier in storage object key.")
    if parts[0] == "audio":
        try:
            from model_hub.models.develop_dataset import Dataset

            if Dataset.objects.filter(id=parts[1], organization_id=org_str).exists():
                return
        except (ValueError, TypeError):
            logger.debug("Invalid dataset identifier in storage object key.")
    raise PermissionError(
        "Storage object does not belong to the caller's organization."
    )


_DEFAULT_OWN_STORAGE_READ_TIMEOUT_SECONDS = 30.0


def _apply_response_socket_timeout(response, remaining: float) -> None:
    """Propagate remaining read budget to an underlying urllib3/HTTPResponse socket."""
    fp = getattr(response, "_fp", None)
    raw = getattr(fp, "fp", None)
    sock = getattr(raw, "_sock", None) or getattr(
        getattr(response, "_connection", None), "sock", None
    )
    settimeout = getattr(sock, "settimeout", None)
    if callable(settimeout):
        settimeout(remaining)


def _read_own_storage_object(
    file_url: str,
    bucket_name: str,
    *,
    organization_id: str | None = None,
    total_timeout: float = _DEFAULT_OWN_STORAGE_READ_TIMEOUT_SECONDS,
) -> bytes:
    """Read a verified first-party object without making an HTTP request.

    Internal object-store hostnames correctly fail the generic SSRF guard.
    For URLs that match one of our configured storage endpoints and the exact
    upload bucket, use the authenticated storage client instead. This keeps
    arbitrary/private URLs behind ``safe_fetch`` while allowing workers to
    consume artifacts that the platform itself produced.
    """
    if not is_own_storage_url(file_url, bucket_name):
        raise ValueError("URL is not a trusted platform storage URL")
    if total_timeout <= 0:
        raise ValueError("total_timeout must be positive")

    object_key = extract_object_key(file_url, bucket_name)
    if not object_key:
        raise ValueError("Storage URL does not contain an object key")
    if organization_id is not None:
        _verify_own_storage_key_owner(object_key, organization_id)

    deadline = time.monotonic() + total_timeout
    response = get_storage_client().get_object(bucket_name, object_key)
    chunks = []
    total = 0
    try:
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("Storage media read time budget exceeded.")
            _apply_response_socket_timeout(response, remaining)
            chunk = response.read(8192)
            if not chunk:
                break
            if time.monotonic() >= deadline:
                raise TimeoutError("Storage media read time budget exceeded.")
            total += len(chunk)
            if total > MAX_AUDIO_FILE_SIZE:
                raise ValueError(
                    f"Audio file exceeds maximum size of {MAX_AUDIO_FILE_SIZE / (1024 * 1024):.1f}MB"
                )
            chunks.append(chunk)
    finally:
        response.close()
        release_conn = getattr(response, "release_conn", None)
        if callable(release_conn):
            release_conn()
    return b"".join(chunks)


class OwnStorageAudioRefused(ValueError):
    """Audio at a URL into the platform's own bucket that the audio readers do
    not read: its key does not parse, is in no media namespace, or names
    another organization. The message names no key."""


def names_own_storage(url: str) -> bool:
    """Whether ``url`` points into the platform's own upload bucket, on any
    port or as a proxy may serve it (``on_own_storage_host``)."""
    return on_own_storage_host(url, UPLOAD_BUCKET_NAME)


def read_own_storage_media(url: str, organization_id: object) -> bytes:
    """Media at a URL into the platform's own upload bucket, read by key with
    the storage client, never over HTTP. It is read only when the key's owner
    resolves to the reader's organization (``own_storage_key_organization``):
    it is refused before any read (``OwnStorageAudioRefused``) when no
    organization is given, when the key does not parse, when it is in no media
    namespace, when its owner does not resolve, or when the owner is another
    organization."""
    object_key: str = extract_object_key(url, UPLOAD_BUCKET_NAME) or ""
    reader: str | None = reader_organization_id(organization_id)
    if (
        reader is None
        or not object_key
        or own_storage_key_organization(object_key) != reader
    ):
        raise OwnStorageAudioRefused("Media file is not available to this organization")
    return _read_own_storage_object(url, UPLOAD_BUCKET_NAME)


def _is_mp3_bytes(audio_bytes: bytes) -> bool:
    """Probe raw audio bytes via PyAV to determine whether they are MP3."""
    if not audio_bytes:
        return False
    audio_input = BytesIO(audio_bytes)
    try:
        container = av.open(audio_input)
        try:
            return container.format.name == "mp3" or bool(
                container.streams.audio
                and container.streams.audio[0].codec_context.name in ("mp3", "mp3float")
            )
        finally:
            container.close()
    except Exception:
        return False
    finally:
        audio_input.close()


def read_own_storage_audio(
    file_url: str,
    bucket_name: str = UPLOAD_BUCKET_NAME,
    *,
    organization_id: object = None,
    min_duration_seconds: float | None = None,
    pad_silence: bool = False,
    convert_non_mp3: bool = True,
) -> bytes:
    """Read an own-bucket audio object, verify org ownership on the upload
    bucket, and probe its bytes via PyAV before skipping MP3 conversion."""
    if bucket_name == UPLOAD_BUCKET_NAME:
        audio_bytes: bytes = read_own_storage_media(file_url, organization_id)
    else:
        audio_bytes = _read_own_storage_object(
            file_url,
            bucket_name,
            organization_id=reader_organization_id(organization_id),
        )
    if convert_non_mp3 and not _is_mp3_bytes(audio_bytes):
        audio_bytes, _ = convert_to_mp3(audio_bytes)
    if min_duration_seconds and pad_silence:
        audio_bytes = _ensure_min_duration(audio_bytes, float(min_duration_seconds))
    return audio_bytes


def _audio_bytes_from_url(
    audio_url: str,
    *,
    min_duration_seconds: float | None,
    pad_silence: bool,
    timeout: int,
    organization_id: str | uuid.UUID | None = None,
) -> bytes:
    """Audio at ``audio_url``. A URL naming a port that is not one (0, above
    65535, not a number) is refused first. A URL into the platform's own
    bucket on any port, also once its path is read as a proxy may serve it
    (``on_own_storage_host``), is read with the storage client, never
    downloaded over HTTP. It is refused before any read
    (``OwnStorageAudioRefused``) when its key does not parse, when the key is
    in no media namespace, or, with ``organization_id``, when the key names
    another organization (``own_storage_audio_refused``). Any other URL is
    downloaded with every redirect hop checked the same way and no hop
    connecting to a storage endpoint's address (``download_audio_from_url``
    with ``refuse_own_storage``)."""
    if not names_valid_port(audio_url):
        raise ValueError("Audio URL does not name a valid port")
    if on_own_storage_host(audio_url, UPLOAD_BUCKET_NAME):
        object_key: str = extract_object_key(audio_url, UPLOAD_BUCKET_NAME) or ""
        if not object_key:
            raise OwnStorageAudioRefused("Storage URL does not contain an object key")
        if own_storage_audio_refused(object_key, organization_id):
            raise OwnStorageAudioRefused(
                "Audio file is not available to this organization"
            )
        return _read_own_storage_object(audio_url, UPLOAD_BUCKET_NAME)
    return download_audio_from_url(
        audio_url=audio_url,
        min_duration_seconds=min_duration_seconds,
        pad_silence=pad_silence,
        timeout=timeout,
        refuse_own_storage=True,
    )


# Redirect statuses the audio reader follows one hop at a time
# (_audio_response), and how many hops it follows.
_REDIRECT_STATUSES: frozenset[int] = frozenset({301, 302, 303, 307, 308})
_AUDIO_REDIRECT_HOPS: int = 5


def _audio_response(
    audio_url: str,
    *,
    timeout: int,
    refuse_own_storage: bool,
    allow_storage_address: bool = False,
):
    """The SSRF-guarded GET of ``audio_url``. No hop connects to a storage
    endpoint's address (``refuse_storage``) unless ``allow_storage_address``
    is given without ``refuse_own_storage``: only the usage helper's download
    of the URL its own upload returned (``process_audio`` in
    ``ee.usage.utils.usage_entries``) and the duration probe's download of a
    recording that names nobody (``is_unowned_recording_key``) pass it. A
    private address is refused either way. With ``refuse_own_storage``
    redirects are followed here, one hop at a
    time: a hop into the platform's own bucket (``on_own_storage_host``) is
    refused before it is requested (``OwnStorageAudioRefused``), and every
    other hop gets the same checks as the first URL. Without it,
    ``safe_fetch`` follows them."""
    if not refuse_own_storage:
        return _ssrf_safe_get(
            audio_url,
            timeout=timeout,
            max_bytes=MAX_AUDIO_FILE_SIZE,
            refuse_storage=not allow_storage_address,
        )
    url: str = audio_url
    for _ in range(_AUDIO_REDIRECT_HOPS + 1):
        response = _ssrf_safe_get(
            url,
            timeout=timeout,
            max_bytes=MAX_AUDIO_FILE_SIZE,
            follow_redirects=False,
            refuse_storage=True,
        )
        location = response.headers.get("Location")
        if response.status_code not in _REDIRECT_STATUSES or not location:
            return response
        url = urljoin(url, str(location))
        if on_own_storage_host(url, UPLOAD_BUCKET_NAME):
            raise OwnStorageAudioRefused(
                "Audio file is not available to this organization"
            )
    raise RequestException("Too many redirects.")


def download_audio_from_url(
    audio_url,
    max_retries=5,
    timeout=200,
    min_duration_seconds: float | None = 1.0,
    pad_silence: bool = True,
    *,
    provider: str | None = None,
    api_key: str | None = None,
    call_id: str | None = None,
    artifact_type: str | None = None,
    refuse_own_storage: bool = False,
    allow_storage_address: bool = False,
):
    """Download an audio file and return MP3 bytes; routes Vapi through the auth endpoint.

    No hop connects to a storage endpoint's address (``_audio_response``).
    ``allow_storage_address`` lifts that for the URL ``upload_audio_to_s3``
    returned to the usage helper (``process_audio``) and for a recording that
    names nobody (``is_unowned_recording_key``), and for no other caller;
    it has no effect with ``refuse_own_storage``. With
    ``refuse_own_storage`` (the audio readers' path) redirects are followed
    one hop at a time with the same checks as the first URL."""
    from tracer.utils.vapi_recording import (
        VapiArtifactNotReadyError,
        VapiAuthError,
        VapiRateLimitError,
        VapiRecordingService,
    )

    redacted_url = redact_media_url(audio_url)
    if VapiRecordingService.is_authenticated_download(
        provider, api_key, call_id, artifact_type
    ):
        try:
            return VapiRecordingService.download_artifact_sync(
                call_id=call_id,
                artifact_type=artifact_type,
                api_key=api_key,
                timeout_seconds=timeout,
            )
        except (VapiAuthError, VapiArtifactNotReadyError, VapiRateLimitError):
            raise
        except Exception as exc:
            logger.warning(
                "vapi_authenticated_download_failed_falling_back",
                audio_url=redacted_url,
                call_id=call_id,
                artifact_type=artifact_type,
                error=redact_media_error(exc, raw_url=audio_url),
            )

    for attempt in range(max_retries):
        audio_data = b""  # Reset audio_data for each attempt
        try:
            with _audio_response(
                audio_url,
                timeout=timeout,
                refuse_own_storage=refuse_own_storage,
                allow_storage_address=allow_storage_address,
            ) as response:
                if response.status_code == 200:
                    # Stream the content in chunks to handle large files and avoid IncompleteRead errors
                    try:
                        for chunk in response.iter_content(chunk_size=8192):
                            if chunk:
                                audio_data += chunk
                                # Check if file size exceeds the maximum allowed
                                if len(audio_data) > MAX_AUDIO_FILE_SIZE:
                                    raise ValueError(
                                        f"Audio file exceeds maximum size of {MAX_AUDIO_FILE_SIZE / (1024 * 1024):.1f}MB"
                                    )
                    except (ConnectionError, ChunkedEncodingError) as stream_error:
                        # Connection aborted during streaming - log and re-raise to trigger retry
                        safe_err = redact_media_error(stream_error, raw_url=audio_url)
                        logger.warning(
                            "connection_error_during_streaming",
                            attempt=attempt + 1,
                            audio_url=redacted_url,
                            error=safe_err,
                        )
                        # Reset audio_data since streaming was incomplete
                        audio_data = b""
                        raise RequestException(
                            f"Connection error during streaming: {safe_err}"
                        ) from None

                    # Probe the downloaded bytes rather than trusting the URL extension.
                    audio_input = BytesIO(audio_data)
                    is_mp3 = _is_mp3_bytes(audio_data)
                    if is_mp3:
                        logger.debug(
                            "audio_already_mp3",
                            audio_url=redacted_url,
                            content_type=response.headers.get("Content-Type"),
                        )

                    # If it's already MP3, potentially validate duration
                    if is_mp3:
                        try:
                            if min_duration_seconds and pad_silence:
                                # ensure minimum duration by padding if needed
                                audio_input.seek(0)
                                audio_data = _ensure_min_duration(
                                    audio_input.read(), float(min_duration_seconds)
                                )
                        finally:
                            audio_input.close()
                        return audio_data

                    # Convert the audio to MP3 format
                    try:
                        # Reset the file pointer
                        # with gsub.patch():
                        # Use PyAV to convert to MP3
                        audio_input.seek(0)
                        audio_output = BytesIO()

                        # PyAV replacement for pydub
                        input_container = av.open(audio_input)
                        output_container = av.open(audio_output, mode="w", format="mp3")

                        # Get the first audio stream
                        input_stream = input_container.streams.audio[0]

                        # Create output stream - let PyAV handle the codec configuration
                        output_stream = output_container.add_stream(
                            "mp3", rate=input_stream.rate
                        )

                        # Decode and re-encode
                        for packet in input_container.demux(input_stream):
                            for frame in packet.decode():
                                for packet in output_stream.encode(frame):
                                    output_container.mux(packet)

                        # Flush encoder
                        for packet in output_stream.encode():
                            output_container.mux(packet)

                        # Close containers
                        output_container.close()
                        input_container.close()

                        # Get the converted data
                        converted_data = audio_output.getvalue()

                        if min_duration_seconds and pad_silence:
                            converted_data = _ensure_min_duration(
                                converted_data, float(min_duration_seconds)
                            )

                        audio_input.close()
                        audio_output.close()
                        return converted_data
                    except Exception as e:
                        logger.error(
                            f"Error converting audio (download_audio_from_url) : {e}"
                        )
                        # If conversion fails, return the original data
                        if audio_input:
                            audio_input.close()
                        if audio_output:
                            audio_output.close()

                        return audio_data

                elif response.status_code == 429:
                    logger.error(
                        f"Server error (status {response.status_code}). Retrying in {2**attempt} seconds..."
                    )
                    time.sleep(2**attempt)
                else:
                    raise ValueError(
                        f"Failed to download audio. Status Code: {response.status_code}"
                    )

        except SsrfBlocked as e:
            safe_err = redact_media_error(e, raw_url=audio_url)
            logger.warning("audio_download_ssrf_blocked", error=safe_err)
            raise ValueError(f"ERROR_DOWNLOADING_AUDIO: {safe_err}") from e
        except RequestException as e:
            safe_err = redact_media_error(e, raw_url=audio_url)
            logger.error(
                "download_audio_retry",
                attempt=attempt + 1,
                max_retries=max_retries,
                audio_url=redacted_url,
                error=safe_err,
            )
            # Don't sleep on the last attempt
            if attempt < max_retries - 1:
                time.sleep(2**attempt)

    raise ValueError("ERROR_DOWNLOADING_AUDIO: Max retries exceeded")


def _ensure_min_duration(audio_bytes: bytes, min_duration_seconds: float) -> bytes:
    """Pads audio with silence to ensure at least min_duration_seconds. Returns MP3 bytes."""
    from tfc.utils.lazy_extras import load_extra

    librosa = load_extra("librosa", "audio")  # lazy — pulls scipy (~300MB)

    buf = None
    wav_buf = None
    y = None
    y_padded = None
    silence = None

    try:
        buf = BytesIO(audio_bytes)
        y, sr = librosa.load(buf, sr=None, mono=True)

        if y is None or sr is None:
            return audio_bytes

        duration = float(len(y)) / float(sr)
        if duration >= float(min_duration_seconds):
            return audio_bytes

        pad_needed = int(max(0.0, float(min_duration_seconds) - duration) * sr)
        if pad_needed <= 0:
            return audio_bytes

        silence = np.zeros(pad_needed, dtype=np.float32)
        y_padded = np.concatenate([y.astype(np.float32), silence])

        wav_buf = BytesIO()
        sf.write(wav_buf, y_padded, sr, format="WAV", subtype="PCM_16")
        wav_bytes = wav_buf.getvalue()

        # Explicitly delete large arrays before conversion to free memory
        del y, y_padded, silence

        mp3_bytes, _ = convert_to_mp3(wav_bytes)
        return mp3_bytes

    except Exception as e:
        logger.warning(f"_ensure_min_duration failed: {e}", exc_info=True)
        return audio_bytes

    finally:
        # Clean up all resources
        if buf:
            try:
                buf.close()
            except Exception:
                pass

        if wav_buf:
            try:
                wav_buf.close()
            except Exception:
                pass

        # Explicitly delete numpy arrays if they still exist
        try:
            if y is not None:
                del y
            if y_padded is not None:
                del y_padded
            if silence is not None:
                del silence
        except Exception:
            pass


def upload_audio_to_s3(
    audio_data,
    bucket_name=os.getenv("MINIO_BUCKET_NAME"),
    object_key=None,
    org_id=None,
    usage_event_id: str | None = None,
    inline_counted: bool = False,
):
    # ``inline_counted``: data sent inline is already counted with the request
    # that carried it, so only bytes fetched from elsewhere are counted here.
    fetched = False
    try:
        # Defer object_key generation until we know the audio format so
        # the URL carries a .mp3/.wav/etc. suffix that frontend renderers
        # can detect.
        _generated_object_key = object_key is None

        bucket_name = UPLOAD_BUCKET_NAME
        logger.info(
            "upload_audio_to_s3: ENTRY",
            resolved_bucket=bucket_name,
            upload_bucket_name_env=os.getenv("UPLOAD_BUCKET_NAME"),
            minio_bucket_name_env=os.getenv("MINIO_BUCKET_NAME"),
            object_key=object_key,
            audio_data_type=type(audio_data).__name__,
            org_id=org_id,
            storage_backend=os.getenv("STORAGE_BACKEND"),
            s3_endpoint=os.getenv("S3_ENDPOINT") or os.getenv("S3_ENDPOINT_URL"),
        )

        if isinstance(audio_data, str) and is_own_storage_url(audio_data, bucket_name):
            return audio_data

        # Handle string representation of dictionary
        if (
            isinstance(audio_data, str)
            and audio_data.strip().startswith("{")
            and audio_data.strip().endswith("}")
        ):
            try:
                # Try to parse as JSON
                import json

                dict_data = json.loads(audio_data)
                if isinstance(dict_data, dict) and "bytes" in dict_data:
                    return upload_audio_to_s3(
                        dict_data,
                        bucket_name,
                        object_key,
                        org_id,
                        inline_counted=inline_counted,
                    )
            except json.JSONDecodeError:
                try:
                    # Try to parse as Python literal
                    import ast

                    dict_data = ast.literal_eval(audio_data)
                    if isinstance(dict_data, dict) and "bytes" in dict_data:
                        return upload_audio_to_s3(
                            dict_data,
                            bucket_name,
                            object_key,
                            org_id,
                            inline_counted=inline_counted,
                        )
                except MediaToolUnavailable:
                    raise
                except (ValueError, SyntaxError):
                    pass

        # Handle dictionary input with bytes
        content_type = None
        if isinstance(audio_data, dict) and "bytes" in audio_data:
            audio_bytes = audio_data["bytes"]
        elif isinstance(audio_data, bytes):
            audio_bytes = audio_data
        else:
            # Check if the input is already a URL
            parsed_url = urlparse(str(audio_data))
            if parsed_url.scheme in ("http", "https"):
                # Check if the provided URL is valid
                if is_valid_url(str(audio_data)):
                    audio_bytes = download_audio_from_url(str(audio_data))
                    fetched = True
                    content_type = "audio/mpeg"  # Default content type for URLs
                else:
                    raise ValueError(get_error_message("INVALID_URL"))

            # Handle local file paths - simplified to only check exact path
            elif "." in str(audio_data) and os.path.splitext(str(audio_data))[
                1
            ].lower() in [
                ".mp3",
                ".wav",
                ".ogg",
                ".opus",
                ".m4a",
                ".aac",
                ".flac",
                ".wma",
            ]:
                file_path = str(audio_data)

                # Check if file exists
                if not os.path.isfile(file_path):
                    raise ValueError(f"Audio file not found at path: {file_path}")

                try:
                    # Read the file directly
                    with open(file_path, "rb") as f:
                        audio_bytes = f.read()
                    fetched = True

                    # Determine content type based on extension
                    file_ext = os.path.splitext(file_path)[1].lower().lstrip(".")
                    content_type = _FORMAT_TO_MIME.get(file_ext, "audio/mpeg")

                except Exception as e:
                    raise ValueError(  # noqa: B904
                        f"Error reading audio file at {file_path}: {str(e)}"
                    )

            # Handle data URIs
            elif str(audio_data).startswith("data:"):
                try:
                    # First, detect the format more reliably
                    format_detected = str(audio_data).split(";")[0].split("/")[1]
                    if format_detected not in _FORMAT_TO_MIME:
                        raise ValueError(
                            f"{get_error_message('UNSUPPORTED_AUDIO_FORMAT')}: {format_detected}"
                        )
                    content_type = _FORMAT_TO_MIME[format_detected]

                    # Check specifically for base64 encoding in the URI
                    if ";base64," in str(audio_data):
                        # Extract the base64 part more reliably
                        base64_data = str(audio_data).split(";base64,")[1]
                        try:
                            # Use validate=True for better error detection
                            audio_bytes = base64.b64decode(base64_data, validate=True)
                        except Exception as e:
                            raise ValueError(  # noqa: B904
                                f"Failed to decode base64 data from URI: {str(e)}"
                            )
                    else:
                        # Handle non-base64 encoded data URIs if needed
                        raise ValueError(
                            get_error_message("UNSUPPORTED_AUDIO_FORMAT")
                            + ": Missing base64 encoding"
                        )

                except IndexError as e:
                    raise ValueError(
                        get_error_message("UNSUPPORTED_AUDIO_FORMAT")
                    ) from e
            else:
                try:
                    # As a last resort, try to decode as base64
                    audio_bytes = base64.b64decode(str(audio_data))
                    content_type = "audio/mpeg"  # Default content type
                except Exception as e:
                    raise ValueError(  # noqa: B904
                        f"Could not process audio data. If this is a file path, the file was not found: {str(e)}"
                    )

        # For bytes/dict inputs, detect format and resolve MIME type
        if content_type is None:
            detected_format = detect_audio_format(audio_bytes)
            content_type = (
                _FORMAT_TO_MIME.get(detected_format, "audio/mpeg")
                if detected_format
                else "audio/mpeg"
            )

        ext = _ext_from_mime(content_type) or "mp3"
        if _generated_object_key:
            object_key = f"{upload_key_prefix(org_id)}/{uuid.uuid4()}.{ext}"
        elif object_key:
            object_key = _append_ext_if_missing(object_key, ext)

        minio_client = get_storage_client()
        logger.info(
            "upload_audio_to_s3: about to ensure_bucket + put_object",
            bucket=bucket_name,
            object_key=object_key,
            bytes=len(audio_bytes),
            client_host=getattr(minio_client, "_base_url", None),
        )
        ensure_bucket(minio_client, bucket_name)

        # Upload the audio bytes to S3
        logger.info(
            "s3_upload_start",
            bucket=bucket_name,
            object_key=object_key,
            bytes=len(audio_bytes),
        )
        with BytesIO(audio_bytes) as audio_buffer:
            minio_client.put_object(
                bucket_name=bucket_name,
                object_name=object_key,
                data=audio_buffer,
                length=len(audio_bytes),
                content_type=content_type,
            )
        logger.info(
            "upload_audio_to_s3: put_object OK",
            bucket=bucket_name,
            object_key=object_key,
        )

        if org_id and (fetched or not inline_counted):
            try:
                from ee.usage.schemas.event_types import BillingEventType
            except ImportError:
                BillingEventType = None
            try:
                from ee.usage.schemas.events import UsageEvent
            except ImportError:
                UsageEvent = None
            try:
                from ee.usage.services.emitter import emit
            except ImportError:
                emit = None

            if (
                emit is not None
                and UsageEvent is not None
                and BillingEventType is not None
            ):
                emit(
                    UsageEvent(
                        org_id=str(org_id),
                        event_type=BillingEventType.OBSERVE_ADD,
                        amount=len(audio_bytes),
                        properties={"source": "trace_audio"},
                        **usage_event_id_kwargs(usage_event_id),
                    )
                )

        # Generate and return the public URL of the uploaded audio
        url = get_object_url(bucket_name, object_key)

        return url

    except MediaToolUnavailable:
        raise
    except Exception as e:
        error_code = str(e.code) if hasattr(e, "code") else str(e)
        logger.error(
            "s3_upload_failed",
            bucket=bucket_name,
            object_key=object_key,
            error_code=error_code,
            exc_info=True,
        )
        raise ValueError(get_error_message("ERROR_AUDIO_UPLOAD").format(str(e))) from e


# S3 multipart upload part size (must be >= 5 MB for S3)
_S3_STREAM_PART_SIZE = 10 * 1024 * 1024  # 10 MB


def upload_stream_to_s3(
    readable: io.RawIOBase | io.BufferedIOBase,
    object_key: str,
    content_type: str = "audio/mpeg",
    bucket_name: str | None = None,
) -> str:
    """Upload a streaming readable to S3 without loading the full payload in memory.

    Uses ``put_object`` with ``length=-1`` for streaming multipart upload.
    Only *_S3_STREAM_PART_SIZE* bytes are buffered at a time, making this
    safe for arbitrarily large files on memory-constrained workers.

    Args:
        readable: Any object with a ``read(size)`` method (file, pipe,
            HTTP response, ``io.BytesIO``, etc.).
        object_key: S3 object key (path inside the bucket).
        content_type: MIME type for the uploaded object.
        bucket_name: Target bucket. Defaults to ``UPLOAD_BUCKET_NAME``.

    Returns:
        The public URL of the uploaded object.
    """
    bucket_name = bucket_name or UPLOAD_BUCKET_NAME

    minio_client = get_storage_client()
    ensure_bucket(minio_client, bucket_name)

    minio_client.put_object(
        bucket_name=bucket_name,
        object_name=object_key,
        data=readable,
        length=-1,
        part_size=_S3_STREAM_PART_SIZE,
        content_type=content_type,
    )

    return get_object_url(bucket_name, object_key)


# Function to fetch an image from a URL and open it
def open_image_from_url(image_url, save_as=None):
    try:
        # Process image input
        img_bytes = image_bytes_from_url_or_base64(image_url)
        if img_bytes is None:
            raise ValueError("Image bytes for are None")

        img = BytesIO(img_bytes)
        return Image.open(img)

    except Exception as e:
        logger.error(
            "open_image_from_url_failed",
            error=redact_media_error(e, raw_url=image_url),
        )
        return None


def open_audio_from_url(audio_url):
    """
    Downloads and opens an audio file from a URL, returning the loaded audio data.
    Similar to open_image_from_url but specialized for audio processing using librosa.

    Args:
        audio_url (str): URL of the audio file to download

    Returns:
        tuple: (audio_waveform, sampling_rate) from librosa, or None if there's an error
    """
    from tfc.utils.lazy_extras import load_extra

    librosa = load_extra("librosa", "audio")  # lazy — pulls scipy (~300MB)

    try:
        # Process audio input using the existing download_audio_from_url function
        audio_bytes = download_audio_from_url(audio_url)
        if audio_bytes is None:
            raise ValueError("Audio bytes are None")

        # Create a BytesIO object from the audio bytes
        audio_buffer = BytesIO(audio_bytes)

        # Load audio from the buffer
        audio_waveform, sampling_rate = librosa.load(audio_buffer)

        if audio_waveform is None:
            raise ValueError("Failed to load audio data with librosa")

        return audio_waveform, sampling_rate

    except Exception as e:  # noqa: BLE001 - best-effort open; no URL traceback
        logger.error(
            "open_audio_from_url_failed",
            error=redact_media_error(e, raw_url=audio_url),
        )
        return None


def upload_video_to_s3(
    video_data,
    bucket_name=os.getenv("MINIO_BUCKET_NAME"),
    object_key=None,
    thumbnail=False,
    org_id=None,
    usage_event_id: str | None = None,
    inline_counted: bool = False,
):
    # ``inline_counted``: data sent inline is already counted with the request
    # that carried it, so only bytes fetched from elsewhere are counted here.
    fetched = False
    try:
        _generated_object_key = object_key is None

        bucket_name = UPLOAD_BUCKET_NAME

        if isinstance(video_data, str) and is_own_storage_url(video_data, bucket_name):
            return video_data

        if isinstance(video_data, bytes):
            video_bytes = video_data
            content_type = "video/mp4"
        elif is_valid_url(video_data):
            response = _ssrf_safe_get(
                video_data, timeout=30, max_bytes=MAX_VIDEO_FILE_SIZE
            )
            response.raise_for_status()
            video_bytes = response.content
            fetched = True
            content_type = response.headers.get("Content-Type", "video/mp4")
        elif str(video_data).startswith("data:video"):
            header, encoded = str(video_data).split(",", 1)
            content_type = header.split(":")[1].split(";")[0]
            video_bytes = base64.b64decode(encoded)
        else:
            try:
                video_bytes = base64.b64decode(video_data)
                content_type = "video/mp4"
            except (binascii.Error, TypeError):
                raise ValueError("Invalid video data provided.")  # noqa: B904

        metered = org_id and (fetched or not inline_counted)

        # Generated keys, the thumbnail's too, sit under the uploader's
        # organization when it is known (upload_key_prefix).
        prefix: str = upload_key_prefix(org_id)
        if _generated_object_key:
            ext = _ext_from_mime(content_type) or "mp4"
            object_key = f"{prefix}/{uuid.uuid4()}.{ext}"

        minio_client = get_storage_client()
        ensure_bucket(minio_client, bucket_name)

        minio_client.put_object(
            bucket_name=bucket_name,
            object_name=object_key,
            data=BytesIO(video_bytes),
            length=len(video_bytes),
            content_type=content_type,
        )

        url = get_object_url(bucket_name, object_key)

        if thumbnail:
            try:
                thumbnail_bytes = extract_video_thumbnail(video_bytes)
                thumbnail_object_key = f"{prefix}/{uuid.uuid4()}.jpg"

                minio_client.put_object(
                    bucket_name=bucket_name,
                    object_name=thumbnail_object_key,
                    data=BytesIO(thumbnail_bytes),
                    length=len(thumbnail_bytes),
                    content_type="image/jpeg",
                )

                if metered:
                    try:
                        from ee.usage.schemas.event_types import BillingEventType
                    except ImportError:
                        BillingEventType = None
                    try:
                        from ee.usage.schemas.events import UsageEvent
                    except ImportError:
                        UsageEvent = None
                    try:
                        from ee.usage.services.emitter import emit
                    except ImportError:
                        emit = None

                    if (
                        emit is not None
                        and UsageEvent is not None
                        and BillingEventType is not None
                    ):
                        emit(
                            UsageEvent(
                                org_id=str(org_id),
                                event_type=BillingEventType.OBSERVE_ADD,
                                amount=len(video_bytes) + len(thumbnail_bytes),
                                properties={"source": "trace_video"},
                                **usage_event_id_kwargs(usage_event_id),
                            )
                        )

                thumbnail_url = get_object_url(bucket_name, thumbnail_object_key)
                return url, thumbnail_url
            except Exception as e:
                logger.warning(f"Failed to extract thumbnail: {str(e)}")
                if metered:
                    try:
                        from ee.usage.schemas.event_types import BillingEventType
                    except ImportError:
                        BillingEventType = None
                    try:
                        from ee.usage.schemas.events import UsageEvent
                    except ImportError:
                        UsageEvent = None
                    try:
                        from ee.usage.services.emitter import emit
                    except ImportError:
                        emit = None

                    if (
                        emit is not None
                        and UsageEvent is not None
                        and BillingEventType is not None
                    ):
                        emit(
                            UsageEvent(
                                org_id=str(org_id),
                                event_type=BillingEventType.OBSERVE_ADD,
                                amount=len(video_bytes),
                                properties={"source": "trace_video"},
                                **usage_event_id_kwargs(usage_event_id),
                            )
                        )
                return url, None
        else:
            if metered:
                try:
                    from ee.usage.schemas.event_types import BillingEventType
                except ImportError:
                    BillingEventType = None
                try:
                    from ee.usage.schemas.events import UsageEvent
                except ImportError:
                    UsageEvent = None
                try:
                    from ee.usage.services.emitter import emit
                except ImportError:
                    emit = None

                if (
                    emit is not None
                    and UsageEvent is not None
                    and BillingEventType is not None
                ):
                    emit(
                        UsageEvent(
                            org_id=str(org_id),
                            event_type=BillingEventType.OBSERVE_ADD,
                            amount=len(video_bytes),
                            properties={"source": "trace_video"},
                            **usage_event_id_kwargs(usage_event_id),
                        )
                    )
            return url
    except Exception as e:
        logger.exception(f"Error uploading video to S3: {str(e)}")
        raise ValueError(get_error_message("ERROR_FILE_UPLOAD").format(str(e))) from e


def extract_video_thumbnail(video_bytes):
    """
    Extract a thumbnail from video bytes using ffmpeg.
    Returns the thumbnail as JPEG bytes.
    """
    require_ffmpeg("video thumbnail extraction")
    try:
        # Create a temporary file for the video
        with tempfile.NamedTemporaryFile(suffix=".mp4", delete=False) as temp_video:
            temp_video.write(video_bytes)
            temp_video_path = temp_video.name

        # Create a temporary file for the thumbnail with unique name
        thumbnail_path = os.path.join(
            tempfile.gettempdir(), f"thumb_{uuid.uuid4()}.jpg"
        )

        try:
            cmd = [
                "ffmpeg",
                "-i",
                temp_video_path,
                "-ss",
                "00:00:01",
                "-vframes",
                "1",
                "-vf",
                "scale=320:240",
                "-f",
                "image2",
                "-y",
                thumbnail_path,
            ]

            result = subprocess.run(cmd, capture_output=True, text=True, timeout=30)

            if result.returncode != 0:
                raise Exception(f"FFmpeg failed: {result.stderr}")

            with open(thumbnail_path, "rb") as f:
                thumbnail_bytes = f.read()

            return thumbnail_bytes

        finally:
            if os.path.exists(temp_video_path):
                os.unlink(temp_video_path)
            if os.path.exists(thumbnail_path):
                os.unlink(thumbnail_path)

    except Exception as e:
        logger.error(f"Error extracting thumbnail: {str(e)}")
        raise e
