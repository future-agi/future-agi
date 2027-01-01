"""
Async storage utilities for Temporal activities.

Provides async versions of storage operations to avoid thread pool exhaustion
in high-concurrency scenarios.

Uses httpx for async HTTP operations (already available in the project).
"""

import base64
import re
from collections.abc import Callable
from typing import Optional
from urllib.parse import urljoin, urlparse

import httpx
import structlog

from tfc.utils.ssrf_guard import BodyTooLarge, safe_fetch

logger = structlog.get_logger(__name__)

# Max file size: 100MB
MAX_AUDIO_FILE_SIZE = 100 * 1024 * 1024

# Timeout settings
DOWNLOAD_TIMEOUT = 200.0  # seconds


_AUDIO_FORMAT_TO_EXTENSION = {
    "mp3": "mp3",
    "mpeg": "mp3",
    "wav": "wav",
    "ogg": "ogg",
    "opus": "ogg",
    "flac": "flac",
    "aac": "aac",
    "m4a": "m4a",
    "mp4": "m4a",
    "mov": "m4a",
    "webm": "webm",
    "matroska": "webm",
    "wma": "wma",
    "asf": "wma",
    "aiff": "aiff",
    "au": "au",
}

# The extension is deliberately part of the object key: browser audio players
# use it as a fallback when the storage backend does not preserve content-type.
_REHOST_AUDIO_EXTENSIONS = tuple(dict.fromkeys(_AUDIO_FORMAT_TO_EXTENSION.values()))
_PROVIDER_CALL_ID_RE = re.compile(r"[A-Za-z0-9_-]+")
_KNOWN_RECORDING_PROVIDERS = frozenset(
    {
        "vapi",
        "retell",
        "bland",
        "eleven_labs",
        "livekit",
        "twilio",
        "others",
    }
)


class _UnsupportedAudioFormatError(ValueError):
    """Raised when downloaded recording bytes have no supported audio container."""


class _RecordingRehostSkipped(Exception):
    """Raised internally when a recording artifact cannot be rehosted cleanly."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


def _safe_provider(provider: str | None) -> str:
    return provider if provider in _KNOWN_RECORDING_PROVIDERS else "unknown"


def _log_rehost_skipped(reason: str, url_type: str, provider: str | None) -> None:
    logger.warning(
        "recording_rehost_skipped",
        reason=reason,
        artifact_type=url_type,
        provider=_safe_provider(provider),
    )


def _log_rehost_failure(exc: Exception, url_type: str, provider: str | None) -> None:
    if isinstance(exc, _RecordingRehostSkipped):
        _log_rehost_skipped(exc.reason, url_type, provider)
        return
    if isinstance(exc, _UnsupportedAudioFormatError):
        _log_rehost_skipped("unsupported_format", url_type, provider)
        return
    if isinstance(exc, BodyTooLarge):
        _log_rehost_skipped("too_large", url_type, provider)
        return

    from tracer.utils.vapi_recording import VapiArtifactHTTPError

    status: int | None = None
    if isinstance(exc, VapiArtifactHTTPError):
        status = exc.status_code
    elif isinstance(exc, httpx.HTTPStatusError) and exc.response is not None:
        status = exc.response.status_code

    # Do not log free-form provider values, exception text, or the response URL
    # (which may contain a signature).
    logger.error(
        "recording_rehost_failed",
        artifact_type=url_type,
        provider=_safe_provider(provider),
        status_code=status,
        error_type=type(exc).__name__,
    )


def _validate_provider_call_id(value: object) -> str:
    if not isinstance(value, str) or not _PROVIDER_CALL_ID_RE.fullmatch(value):
        raise ValueError(
            "provider_call_id must contain only ASCII letters, digits, '_' and '-'"
        )
    return value


def _rehost_object_key_base(
    call_id: str,
    url_type: str,
    project_id: Optional[str],
    provider: Optional[str],
    provider_call_id: str | None = None,
    organization_id: str | None = None,
) -> str:
    """Return the deterministic extension-less key for a recording artifact.

    ``provider_call_id`` is the provider call a simulated run initiated. When
    given, it prefixes the final segment, so a rerun that reuses the call
    execution gets its own object; callers that omit it keep their keys. The
    key always has five segments, with the project (or organization fallback)
    second, which is the shape the insights media scope check reads.
    """
    # Callers in the observability path always provide these values. Keeping a
    # stable fallback makes this helper backwards-compatible for direct users,
    # while still preventing an omitted value from masquerading as Vapi data.
    project_segment = (
        str(project_id)
        if project_id
        else (str(organization_id) if organization_id else "unknown-project")
    )
    provider_segment = str(provider).lower() if provider else "unknown-provider"
    base = f"call-recordings/{project_segment}/{provider_segment}/{call_id}"
    if provider_call_id is not None:
        safe_provider_call_id = _validate_provider_call_id(provider_call_id)
        return f"{base}/{safe_provider_call_id}-{url_type}"
    return f"{base}/{url_type}"


def _rehost_object_key(object_key_base: str, extension: str) -> str:
    return f"{object_key_base}.{extension}"


def _existing_rehosted_audio(
    object_key_base: str,
) -> Optional[tuple[str, int]]:
    """Return a pre-existing durable recording URL and its stored byte size.

    The source URL on a later poll does not reliably retain an extension, so
    look up the small supported extension set instead of assuming MP3.
    """
    try:
        from tfc.settings.settings import UPLOAD_BUCKET_NAME
        from tfc.utils.storage_client import get_object_url, get_storage_client

        storage_client = get_storage_client()
    except Exception:
        return None
    for extension in _REHOST_AUDIO_EXTENSIONS:
        object_key = _rehost_object_key(object_key_base, extension)
        try:
            stat = storage_client.stat_object(UPLOAD_BUCKET_NAME, object_key)
            return get_object_url(UPLOAD_BUCKET_NAME, object_key), int(stat.size)
        except Exception:
            # A missing candidate is expected. Storage failures remain
            # best-effort as well: download/upload below gets a chance to run.
            continue
    return None


def _is_fagi_storage_url(url: Optional[str]) -> bool:
    """Use the canonical own-storage validation rather than hostname guesses."""
    from tracer.utils.vapi_recording import VapiRecordingService

    return bool(url) and VapiRecordingService.is_fagi_s3_url(url)


def _detected_audio_extension(audio_bytes: bytes) -> str:
    """Detect a supported audio extension without relabelling media as MP3."""
    from tfc.utils.storage import detect_audio_format

    detected_format = detect_audio_format(audio_bytes)
    # ffmpeg can return comma-separated format aliases (for example, mp4/m4a).
    for candidate in (detected_format or "").lower().split(","):
        extension = _AUDIO_FORMAT_TO_EXTENSION.get(candidate.strip())
        if extension:
            return extension
    raise _UnsupportedAudioFormatError(
        f"Unsupported or undetected audio format: {detected_format!r}"
    )


async def download_audio_from_url_async(
    audio_url: Optional[str],
    max_retries: int = 5,
    timeout: float = DOWNLOAD_TIMEOUT,
    *,
    provider: Optional[str] = None,
    api_key: Optional[str] = None,
    call_id: Optional[str] = None,
    artifact_type: Optional[str] = None,
    pinned: bool = False,
    refuse_address: Callable[[str, int], bool] | None = None,
) -> bytes:
    """
    Async version of download_audio_from_url using httpx.

    Downloads audio file from URL with retries and size limits.
    Does NOT do audio format conversion (that would need sync code).

    Args:
        audio_url: URL to download audio from
        max_retries: Number of retry attempts
        timeout: Request timeout in seconds
        pinned: Connect only to a public address, checked as each connection
            is made and connected to as checked, with no proxy from the
            environment (``tfc.utils.ssrf_httpx.pinned_async_client``).

    Returns:
        bytes: Raw audio data

    Raises:
        HostNotResolved: If the pinned host has no address after all attempts
        httpx.HTTPError: On download failure after retries
        ValueError: If file exceeds size limit
    """
    from tfc.utils.ssrf_guard import HostNotResolved
    from tfc.utils.ssrf_httpx import pinned_async_client
    from tracer.utils.vapi_recording import VapiRecordingService

    authenticated = VapiRecordingService.is_authenticated_download(
        provider, api_key, call_id, artifact_type
    )
    if not audio_url and not authenticated:
        raise ValueError("audio_url is required for unauthenticated download")

    last_error = None
    retry_on = (
        (HostNotResolved,)
        if authenticated
        else (HostNotResolved, httpx.HTTPError, httpx.StreamError)
    )
    if refuse_address is not None and not pinned:
        raise ValueError("refuse_address requires pinned=True")
    if pinned:
        client_cm = pinned_async_client(
            timeout=timeout,
            follow_redirects=authenticated,
            refuse_address=refuse_address,
        )
    else:
        client_cm = httpx.AsyncClient(timeout=timeout, follow_redirects=authenticated)
    async with client_cm as client:
        for attempt in range(max_retries):
            try:
                if authenticated:
                    return await VapiRecordingService.download_artifact_async(
                        call_id=call_id,
                        artifact_type=artifact_type,
                        api_key=api_key,
                        client=client,
                    )

                if not audio_url:
                    raise ValueError(
                        "audio_url is required for unauthenticated download"
                    )
                async with client.stream("GET", audio_url) as response:
                    response.raise_for_status()

                    chunks = []
                    total_size = 0

                    async for chunk in response.aiter_bytes(chunk_size=8192):
                        chunks.append(chunk)
                        total_size += len(chunk)

                        if total_size > MAX_AUDIO_FILE_SIZE:
                            raise ValueError(
                                f"Audio file exceeds maximum size of "
                                f"{MAX_AUDIO_FILE_SIZE / (1024 * 1024):.1f}MB"
                            )

                    audio_data = b"".join(chunks)
                    return audio_data

            except retry_on as e:
                last_error = e
                logger.warning(
                    "recording_download_failed",
                    attempt=attempt + 1,
                    error_type=type(e).__name__,
                )
                if attempt < max_retries - 1:
                    # Exponential backoff
                    import asyncio

                    await asyncio.sleep(2**attempt)
                continue

    raise last_error or httpx.HTTPError("Failed to download recording")


async def _convert_audio_url_to_s3_async_with_size(
    call_id: str,
    audio_url: Optional[str],
    url_type: str = "audio",
    *,
    provider: Optional[str] = None,
    api_key: Optional[str] = None,
    vapi_call_id: Optional[str] = None,
    artifact_type: Optional[str] = None,
    project_id: Optional[str] = None,
    provider_call_id: str | None = None,
) -> tuple[str | None, int]:
    """Internal worker that does the download + upload and reports size.

    Returns (s3_url_or_original_on_failure, artifact_bytes). Existing
    deterministic objects return their stored size so a failed billing emit
    can be retried safely with the same idempotency key.
    """
    from tracer.utils.vapi_recording import VapiRecordingService

    # ``call_id`` positional is the S3-object-key ID. ``vapi_call_id`` kwarg
    # is the provider-side call ID used for the authenticated endpoint. In
    # the observability rehost path the two happen to be equal, so callers
    # that don't split them fall back to positional.
    auth_call_id = vapi_call_id or call_id
    vapi_authenticated = VapiRecordingService.is_authenticated_download(
        provider, api_key, auth_call_id, artifact_type
    )
    has_audio_url = isinstance(audio_url, str) and bool(audio_url.strip())
    if not has_audio_url and not vapi_authenticated:
        return audio_url, 0

    # Only skip URLs verified as belonging to our configured storage. Provider
    # signed URLs can legitimately be hosted on S3 too.
    if _is_fagi_storage_url(audio_url):
        return audio_url, 0

    try:
        import asyncio

        from simulate.temporal.utils.rehost_admission import (
            require_recording_rehost_admission,
        )

        admission = require_recording_rehost_admission
        if not project_id:
            from functools import partial

            # Async simulation callers pass the canonical CallExecution ID as
            # call_id even when their optional observability project is absent.
            admission = partial(admission, call_execution_id=call_id)
        loop = asyncio.get_running_loop()
        object_key_base = _rehost_object_key_base(
            call_id, url_type, project_id, provider, provider_call_id
        )
        # A copy that exists stores nothing new: a later poll keeps returning it.
        existing = _existing_rehosted_audio(object_key_base)
        if existing:
            return existing
        # Resolve the tenant and check the pause before any download. Run
        # synchronous DB/Redis admission off the activity event-loop thread.
        await loop.run_in_executor(None, admission, project_id)

        # Check provider-supplied URLs before downloading. Authenticated downloads
        # start at a fixed endpoint; both paths check each new connection, including
        # connections made for redirects. Pinning is opt-in on the raw downloader
        # because LiveKit egress uses it to fetch from internal storage.
        if audio_url and not vapi_authenticated:
            from tfc.utils.ssrf_guard import assert_url_host_public

            await loop.run_in_executor(None, assert_url_host_public, audio_url)

        from tfc.utils.storage_client import storage_endpoint_address

        # Async download
        audio_bytes = await download_audio_from_url_async(
            audio_url,
            provider=provider,
            api_key=api_key,
            call_id=auth_call_id,
            artifact_type=artifact_type,
            pinned=True,
            refuse_address=storage_endpoint_address,
        )
        if not audio_bytes:
            raise _RecordingRehostSkipped("empty_body")
        object_key = _rehost_object_key(
            object_key_base, _detected_audio_extension(audio_bytes)
        )

        def do_upload():
            from tfc.utils.storage import upload_audio_to_s3

            # A download may outlive a cap change. Recheck with the byte count
            # immediately before storage, not merely before its ledger event.
            admission(project_id, amount=len(audio_bytes))
            # Deterministic key per (call_id, url_type) so retries overwrite
            # the same object instead of creating orphans. Required for
            # idempotent rehost.
            audio_data = {"bytes": audio_bytes}
            return upload_audio_to_s3(audio_data, object_key=object_key)

        # Run upload in thread pool (small operation compared to download)
        s3_url = await loop.run_in_executor(None, do_upload)

        return s3_url, len(audio_bytes)

    except Exception as e:
        _log_rehost_failure(e, url_type, provider)
        # Return original URL on failure
        return audio_url, 0


async def convert_audio_url_to_s3_async(
    call_id: str,
    audio_url: Optional[str],
    url_type: str = "audio",
    *,
    provider: Optional[str] = None,
    api_key: Optional[str] = None,
    vapi_call_id: Optional[str] = None,
    artifact_type: Optional[str] = None,
    project_id: Optional[str] = None,
) -> str | None:
    """
    Async version of convert_audio_url_to_s3.

    Downloads audio from URL and uploads to S3/MinIO.

    Note: The S3 upload is still sync (minio client), but the download
    is async which is typically the bigger bottleneck.

    Args:
        call_id: Call ID for organizing S3 path
        audio_url: Source URL to download from
        url_type: Type for logging ("recording", "stereo_recording", etc.)

    Returns:
        str: S3 URL or original URL if conversion fails
    """
    s3_url, _ = await _convert_audio_url_to_s3_async_with_size(
        call_id,
        audio_url,
        url_type,
        provider=provider,
        api_key=api_key,
        vapi_call_id=vapi_call_id,
        artifact_type=artifact_type,
        project_id=project_id,
    )
    return s3_url


async def convert_audio_url_to_s3_async_with_size(
    call_id: str,
    audio_url: Optional[str],
    url_type: str = "audio",
    *,
    provider: Optional[str] = None,
    api_key: Optional[str] = None,
    vapi_call_id: Optional[str] = None,
    artifact_type: Optional[str] = None,
    project_id: Optional[str] = None,
    provider_call_id: str | None = None,
) -> tuple[str | None, int]:
    """Like `convert_audio_url_to_s3_async` but also reports uploaded bytes.

    Returns (s3_url_or_original_on_failure, artifact_bytes). Existing
    deterministic objects return their stored size for safe billing retries.
    ``provider_call_id`` adds the run's provider call to the object key.
    """
    return await _convert_audio_url_to_s3_async_with_size(
        call_id,
        audio_url,
        url_type,
        provider=provider,
        api_key=api_key,
        vapi_call_id=vapi_call_id,
        artifact_type=artifact_type,
        project_id=project_id,
        provider_call_id=provider_call_id,
    )


_PROVIDER_AUTH_HOSTS: dict[str, str] = {
    "eleven_labs": "api.elevenlabs.io",
    "twilio": "api.twilio.com",
}


def _is_provider_https_host(url: str, expected_host: str) -> bool:
    """Return True only for default-port HTTPS URLs targeting ``expected_host``."""
    try:
        parsed = urlparse(url)
        port = parsed.port
    except ValueError:
        return False
    return (
        parsed.scheme == "https"
        and (parsed.hostname or "").lower() == expected_host
        and port in (None, 443)
    )


def _provider_auth_headers(
    provider: str | None,
    audio_url: str,
    api_key: str | None,
) -> dict[str, str] | None:
    """Build host-scoped auth headers for providers whose media URLs require them."""
    if not provider or not api_key or not api_key.strip():
        return None
    provider_key = provider.lower()
    expected_host = _PROVIDER_AUTH_HOSTS.get(provider_key)
    if not expected_host or not _is_provider_https_host(audio_url, expected_host):
        return None
    key = api_key.strip()
    if provider_key == "eleven_labs":
        return {"xi-api-key": key}
    if provider_key == "twilio":
        if ":" not in key:
            return None
        account_sid, auth_token = key.split(":", 1)
        if not account_sid or not auth_token:
            return None
        raw_pair = f"{account_sid}:{auth_token}".encode()
        encoded = base64.b64encode(raw_pair).decode("ascii")
        return {"Authorization": f"Basic {encoded}"}
    return None


def _fetch_audio_sync(
    audio_url: str,
    *,
    provider: str | None,
    api_key: str | None,
    refuse_address: Callable[[str, int], bool] | None,
) -> bytes:
    """Download recording bytes via ``safe_fetch``, scoping auth to provider hosts."""
    auth_headers = _provider_auth_headers(provider, audio_url, api_key)
    if not auth_headers:
        response = safe_fetch(
            audio_url,
            method="GET",
            timeout=DOWNLOAD_TIMEOUT,
            follow_redirects=True,
            max_bytes=MAX_AUDIO_FILE_SIZE,
            refuse_address=refuse_address,
        )
        response.raise_for_status()
        return bytes(response.content)

    expected_host = _PROVIDER_AUTH_HOSTS[(provider or "").lower()]
    current_url = audio_url
    for _ in range(5):
        if not _is_provider_https_host(current_url, expected_host):
            response = safe_fetch(
                current_url,
                method="GET",
                timeout=DOWNLOAD_TIMEOUT,
                follow_redirects=True,
                max_bytes=MAX_AUDIO_FILE_SIZE,
                refuse_address=refuse_address,
            )
            response.raise_for_status()
            return bytes(response.content)

        response = safe_fetch(
            current_url,
            method="GET",
            headers=auth_headers,
            timeout=DOWNLOAD_TIMEOUT,
            follow_redirects=False,
            max_bytes=MAX_AUDIO_FILE_SIZE,
            refuse_address=refuse_address,
        )
        if response.status_code in (301, 302, 303, 307, 308):
            location = response.headers.get("Location") or response.headers.get(
                "location"
            )
            if not isinstance(location, str) or not location.strip():
                raise ValueError("Redirect with no Location header.")
            current_url = urljoin(current_url, location)
            continue
        response.raise_for_status()
        return bytes(response.content)

    raise ValueError("Too many redirects.")


def convert_audio_url_to_s3_sync(
    call_id: str,
    audio_url: Optional[str],
    url_type: str = "audio",
    *,
    provider: Optional[str] = None,
    api_key: Optional[str] = None,
    vapi_call_id: Optional[str] = None,
    artifact_type: Optional[str] = None,
    project_id: Optional[str] = None,
) -> tuple[str | None, int]:
    """Sync mirror of ``_convert_audio_url_to_s3_async_with_size``.

    Downloads audio through the shared outbound URL guard and uploads to
    S3/MinIO. Best-effort: on any exception the original URL is returned with
    0 bytes.

    Returns (s3_url_or_original_on_failure, artifact_bytes). Existing
    deterministic objects return their stored size for safe billing retries.
    """
    from tracer.utils.vapi_recording import VapiRecordingService

    auth_call_id = vapi_call_id or call_id
    vapi_authenticated = VapiRecordingService.is_authenticated_download(
        provider, api_key, auth_call_id, artifact_type
    )

    has_audio_url = isinstance(audio_url, str) and bool(audio_url.strip())
    if not has_audio_url and not vapi_authenticated:
        return audio_url, 0

    if _is_fagi_storage_url(audio_url):
        return audio_url, 0

    try:
        from simulate.temporal.utils.rehost_admission import (
            require_recording_rehost_admission,
        )

        object_key_base = _rehost_object_key_base(
            call_id, url_type, project_id, provider
        )
        # A copy that exists stores nothing new: a later poll keeps returning it.
        existing = _existing_rehosted_audio(object_key_base)
        if existing:
            return existing
        require_recording_rehost_admission(project_id)

        if vapi_authenticated:
            audio_bytes = VapiRecordingService.download_artifact_sync(
                call_id=auth_call_id,
                artifact_type=artifact_type,
                api_key=api_key,
            )
        else:
            if not audio_url:
                return "", 0
            # Sync download via shared outbound URL guard with size limit
            from tfc.utils.storage_client import storage_endpoint_address

            audio_bytes = _fetch_audio_sync(
                audio_url,
                provider=provider,
                api_key=api_key,
                refuse_address=storage_endpoint_address,
            )

        if not audio_bytes:
            raise _RecordingRehostSkipped("empty_body")
        object_key = _rehost_object_key(
            object_key_base, _detected_audio_extension(audio_bytes)
        )

        # Recheck admission with the actual byte size immediately before upload.
        require_recording_rehost_admission(project_id, amount=len(audio_bytes))

        # Upload to S3
        from tfc.utils.storage import upload_audio_to_s3

        s3_url = upload_audio_to_s3({"bytes": audio_bytes}, object_key=object_key)

        return s3_url, len(audio_bytes)

    except Exception as e:
        _log_rehost_failure(e, url_type, provider)
        return audio_url, 0
