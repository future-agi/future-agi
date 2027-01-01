"""Vapi recording + call-log service."""

from __future__ import annotations

import gzip
import io
import json
import logging
import math
import os
import uuid
import zlib
from contextlib import nullcontext
from datetime import UTC, datetime
from typing import Any, Iterable, Optional
from urllib.parse import quote, urlparse

import httpx
import structlog

from simulate.temporal.utils.async_storage import MAX_AUDIO_FILE_SIZE
from tfc.utils.ssrf_guard import SsrfBlocked, safe_fetch
from tfc.utils.ssrf_httpx import (
    pinned_async_client,
    pinned_client,
    refuse_internal_name,
)
from tfc.utils.storage_client import storage_endpoint_address

logger = structlog.get_logger(__name__)


VAPI_API_BASE_URL = "https://api.vapi.ai"


class VapiArtifactType(str):
    """Path segments for /call/{id}/{artifact}."""

    MONO = "mono-recording"
    STEREO = "stereo-recording"
    CUSTOMER = "customer-recording"
    ASSISTANT = "assistant-recording"
    VIDEO = "video-recording"
    CALL_LOGS = "call-logs"
    PCAP = "pcap"


_URL_TYPE_TO_ARTIFACT: dict[str, str] = {
    "mono_combined": VapiArtifactType.MONO,
    "mono_customer": VapiArtifactType.CUSTOMER,
    "mono_assistant": VapiArtifactType.ASSISTANT,
    "stereo": VapiArtifactType.STEREO,
    # Legacy EE persist_audio_to_s3() names.
    "recording": VapiArtifactType.MONO,
    "stereo_recording": VapiArtifactType.STEREO,
    "customer_recording": VapiArtifactType.CUSTOMER,
    "assistant_recording": VapiArtifactType.ASSISTANT,
}


DEFAULT_TIMEOUT_SECONDS = 60.0
VAPI_RETRY_AFTER_CAP_SECONDS = 300.0


def _vapi_path_segment(value: str, name: str) -> str:
    """Validate and percent-encode a single Vapi API URL path segment."""
    if not isinstance(value, str) or not value or value in (".", ".."):
        raise ValueError(f"Invalid Vapi {name}.")
    if any(
        ch in "/\\?#%" or ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in value
    ):
        raise ValueError(f"Invalid Vapi {name}.")
    return quote(value, safe="")


def _parse_retry_after_seconds(
    response, *, cap_seconds: float = VAPI_RETRY_AFTER_CAP_SECONDS
) -> float | None:
    """Parse numeric ``Retry-After`` seconds from a 429 response, capped."""
    headers = getattr(response, "headers", None)
    if not headers:
        return None
    raw = headers.get("Retry-After")
    if raw is None:
        return None
    try:
        seconds = float(raw)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(seconds) or seconds < 0:
        return None
    return min(seconds, cap_seconds)


class VapiArtifactHTTPError(Exception):
    """An artifact response with a provider-specific failure meaning."""

    def __init__(self, *args: object, status_code: int | None = None) -> None:
        super().__init__(*args)
        self.status_code = status_code


class VapiAuthError(VapiArtifactHTTPError):
    """401 or 403 from Vapi."""


class VapiArtifactNotReadyError(VapiArtifactHTTPError):
    """404 from Vapi."""


class VapiRateLimitError(VapiArtifactHTTPError):
    """429 from Vapi."""

    def __init__(
        self,
        message: str,
        *,
        retry_after: float | None = None,
        status_code: int | None = None,
    ) -> None:
        super().__init__(message, status_code=status_code)
        self.retry_after = retry_after


class CallLogFetchError(RuntimeError):
    """Sanitized, user-facing failure while fetching provider call logs."""

    def __init__(self, user_message: str, *, status_code: int | None = None):
        super().__init__(user_message)
        self.user_message = user_message
        self.status_code = status_code


class VapiRecordingService:
    """Single entry point for Vapi recording and call-log operations."""

    _FAGI_S3_BUCKETS: tuple[str, ...] = tuple(
        b.strip()
        for b in os.getenv(
            "OWN_S3_BUCKETS",
            "fi-customer-data,fi-customer-data-dev,fi-content,fi-content-dev",
        ).split(",")
        if b.strip()
    )

    @classmethod
    def build_artifact_url(cls, call_id: str, artifact_type: VapiArtifactType) -> str:
        """Build the authenticated endpoint URL for a call artifact."""
        safe_call_id = _vapi_path_segment(call_id, "call_id")
        safe_artifact_type = _vapi_path_segment(artifact_type, "artifact_type")
        return f"{VAPI_API_BASE_URL}/call/{safe_call_id}/{safe_artifact_type}"

    @classmethod
    def artifact_for_url_type(cls, url_type: str) -> Optional[str]:
        """Map url_type to Vapi artifact path; None if unknown."""
        return _URL_TYPE_TO_ARTIFACT.get(url_type)

    @classmethod
    def is_authenticated_download(
        cls,
        provider: Optional[str],
        api_key: Optional[str],
        call_id: Optional[str],
        artifact_type: Optional[str],
    ) -> bool:
        """True when provider is Vapi and all download-context kwargs are present."""
        if not (api_key and call_id and artifact_type):
            return False
        from tracer.models.observability_provider import ProviderChoices

        return provider == ProviderChoices.VAPI

    @classmethod
    def is_fagi_s3_url(cls, url: Optional[str]) -> bool:
        """True if ``url`` is an S3/MinIO URL owned by FutureAGI.

        Delegates to :func:`tfc.utils.storage.is_own_storage_url` which
        validates the bucket name and host pattern against the
        ``OWN_S3_BUCKETS`` env-var list — not a blind substring match.
        """
        from tfc.utils.storage import is_own_storage_url

        if not url:
            return False
        return any(is_own_storage_url(url, bucket) for bucket in cls._FAGI_S3_BUCKETS)

    @classmethod
    def get_api_key_for_project(cls, project_id: Any) -> Optional[str]:
        """Resolve the Vapi api_key for a project; None on failure."""
        if project_id is None:
            return None

        try:
            provider = cls._get_vapi_provider_for_project(project_id)
        except Exception:
            logger.exception(
                "vapi_recording_service.get_api_key_project_lookup_failed",
                project_id=str(project_id),
            )
            return None

        org_id = provider.organization_id if provider is not None else None

        if provider is not None:
            key = cls._api_key_from_provider_row(provider)
            if key:
                return key

        try:
            return cls._api_key_from_any_agent_on_project(project_id, org_id)
        except Exception:
            logger.exception(
                "vapi_recording_service.get_api_key_agent_lookup_failed",
                project_id=str(project_id),
            )
            return None

    @classmethod
    def get_api_key_for_agent_definition(
        cls, agent_definition_id: Any
    ) -> Optional[str]:
        """Resolve the Vapi api_key for an AgentDefinition by id; None on failure."""
        if agent_definition_id is None:
            return None
        try:
            uuid.UUID(str(agent_definition_id))
        except (ValueError, AttributeError):
            return None
        try:
            from simulate.models.agent_definition import AgentDefinition

            agent_def = AgentDefinition.objects.get(id=agent_definition_id)
            return cls._api_key_from_agent_definition(agent_def)
        except Exception:
            logger.exception(
                "vapi_recording_service.get_api_key_agent_definition_lookup_failed",
                agent_definition_id=str(agent_definition_id),
            )
            return None

    @classmethod
    def _get_vapi_provider_for_project(cls, project_id: Any):
        from tracer.models.observability_provider import (
            ObservabilityProvider,
            ProviderChoices,
        )

        return ObservabilityProvider.objects.filter(
            project_id=project_id,
            provider=ProviderChoices.VAPI,
            enabled=True,
        ).first()

    @classmethod
    def _api_key_from_provider_row(cls, provider) -> Optional[str]:
        agent_def = None
        try:
            agent_def = provider.agent_definition
        except Exception:
            agent_def = None
        if agent_def is None:
            return None
        return cls._api_key_from_agent_definition(agent_def)

    @classmethod
    def _api_key_from_any_agent_on_project(
        cls, project_id: Any, org_id: Optional[Any] = None
    ) -> Optional[str]:
        try:
            from simulate.models.agent_definition import AgentDefinition
            from tracer.models.observability_provider import ProviderChoices
        except Exception:
            return None

        agent_def = (
            AgentDefinition.objects.filter(
                observability_provider__project_id=project_id,
                provider=ProviderChoices.VAPI,
                organization_id=org_id,
            )
            .exclude(api_key__isnull=True)
            .exclude(api_key="")
            .only("id", "api_key")
            .first()
        )
        if agent_def is None:
            return None
        return cls._api_key_from_agent_definition(agent_def)

    @classmethod
    def _api_key_from_agent_definition(cls, agent_def) -> Optional[str]:
        """Resolve Vapi api_key through the canonical ProviderCredentials chain."""
        from simulate.services.agent_definition import resolve_api_key_for_version

        version = agent_def.active_version or agent_def.latest_version
        if version is None:
            return None
        return resolve_api_key_for_version(version)

    @classmethod
    async def download_artifact_async(
        cls,
        call_id: str,
        artifact_type: str,
        api_key: str,
        *,
        timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
        client: httpx.AsyncClient | None = None,
    ) -> bytes:
        """Download a Vapi artifact, using the caller's client when supplied."""
        cls._require_download_args(call_id, artifact_type, api_key)
        url = cls.build_artifact_url(call_id, artifact_type)
        headers = {"Authorization": f"Bearer {api_key}"}

        session = (
            nullcontext(client)
            if client is not None
            else pinned_async_client(
                follow_redirects=True,
                timeout=timeout_seconds,
                refuse_address=storage_endpoint_address,
            )
        )
        async with session as http_client:
            try:
                async with http_client.stream("GET", url, headers=headers) as response:
                    cls._raise_for_artifact_response(response, call_id, artifact_type)
                    return await cls._read_artifact_stream_async(response)
            except httpx.HTTPError as exc:
                logger.warning(
                    "vapi_artifact_download_transport_error",
                    call_id=call_id,
                    artifact_type=artifact_type,
                    error_type=type(exc).__name__,
                    status_code=(
                        exc.response.status_code
                        if isinstance(exc, httpx.HTTPStatusError)
                        else None
                    ),
                )
                raise

    @classmethod
    def download_artifact_sync(
        cls,
        call_id: str,
        artifact_type: str,
        api_key: str,
        *,
        timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
    ) -> bytes:
        """Sync variant of download_artifact_async."""
        cls._require_download_args(call_id, artifact_type, api_key)
        url = cls.build_artifact_url(call_id, artifact_type)
        headers = {"Authorization": f"Bearer {api_key}"}

        with pinned_client(
            follow_redirects=True,
            timeout=timeout_seconds,
            refuse_address=storage_endpoint_address,
        ) as client:
            try:
                with client.stream("GET", url, headers=headers) as response:
                    cls._raise_for_artifact_response(response, call_id, artifact_type)
                    return cls._read_artifact_stream_sync(response)
            except httpx.HTTPError as exc:
                logger.warning(
                    "vapi_artifact_download_transport_error",
                    call_id=call_id,
                    artifact_type=artifact_type,
                    error_type=type(exc).__name__,
                    status_code=(
                        exc.response.status_code
                        if isinstance(exc, httpx.HTTPStatusError)
                        else None
                    ),
                )
                raise

    @staticmethod
    def _require_download_args(call_id: str, artifact_type: str, api_key: str) -> None:
        if not call_id:
            raise ValueError("call_id is required")
        if not artifact_type:
            raise ValueError("artifact_type is required")
        if not api_key:
            raise ValueError("api_key is required")

    @staticmethod
    def _raise_for_artifact_response(
        response, call_id: str, artifact_type: str
    ) -> None:
        status = response.status_code
        if status in (401, 403):
            logger.warning(
                "vapi_artifact_download_auth_failed",
                call_id=call_id,
                artifact_type=artifact_type,
                status=status,
            )
            raise VapiAuthError(
                f"Vapi returned {status} for {artifact_type} on {call_id}",
                status_code=status,
            )
        if status == 404:
            raise VapiArtifactNotReadyError(
                f"Vapi returned 404 for {artifact_type} on {call_id}",
                status_code=status,
            )
        if status == 429:
            retry_after = _parse_retry_after_seconds(response)
            raise VapiRateLimitError(
                f"Vapi returned 429 for {artifact_type} on {call_id}",
                retry_after=retry_after,
                status_code=status,
            )
        response.raise_for_status()

    @staticmethod
    async def _read_artifact_stream_async(response) -> bytes:
        chunks = []
        total_size = 0
        async for chunk in response.aiter_bytes(chunk_size=8192):
            total_size += len(chunk)
            if total_size > MAX_AUDIO_FILE_SIZE:
                raise ValueError(
                    f"Vapi artifact exceeds maximum size of "
                    f"{MAX_AUDIO_FILE_SIZE / (1024 * 1024):.1f}MB"
                )
            chunks.append(chunk)
        return b"".join(chunks)

    @staticmethod
    def _read_artifact_stream_sync(response) -> bytes:
        chunks = []
        total_size = 0
        for chunk in response.iter_bytes(chunk_size=8192):
            total_size += len(chunk)
            if total_size > MAX_AUDIO_FILE_SIZE:
                raise ValueError(
                    f"Vapi artifact exceeds maximum size of "
                    f"{MAX_AUDIO_FILE_SIZE / (1024 * 1024):.1f}MB"
                )
            chunks.append(chunk)
        return b"".join(chunks)

    @staticmethod
    def _coerce_call_id(call_id: Any) -> str | None:
        if not isinstance(call_id, str) or not call_id.strip():
            return None
        return call_id

    @staticmethod
    def _coerce_org_uuid(organization_id: Any) -> uuid.UUID | None:
        if isinstance(organization_id, uuid.UUID):
            return organization_id
        if isinstance(organization_id, str):
            raw = organization_id.strip()
            if not raw:
                return None
            try:
                return uuid.UUID(raw)
            except ValueError:
                return None
        return None

    @staticmethod
    def _row_has_verified_vapi_call_id(row: Any, call_id: str) -> bool:
        if getattr(row, "service_provider_call_id", None) != call_id:
            return False
        provider_call_data = getattr(row, "provider_call_data", None)
        if not isinstance(provider_call_data, dict):
            return False
        vapi_payload = provider_call_data.get("vapi")
        if not isinstance(vapi_payload, dict):
            return False
        verified_call_id = vapi_payload.get("id")
        return isinstance(verified_call_id, str) and verified_call_id == call_id

    @classmethod
    def mirror_s3_url_to_consumer_fields(
        cls,
        *,
        attrs: dict[str, Any] | None,
        call_id: str | None,
        s3_url_by_url_type: dict[str, str],
        organization_id: Any = None,
    ) -> dict[str, Any]:
        """Propagate S3 URLs to span_attributes flat aliases + CallExecution + CallExecutionSnapshot."""
        attrs = dict(attrs or {})

        mono_s3 = s3_url_by_url_type.get("mono_combined")
        stereo_s3 = s3_url_by_url_type.get("stereo")

        if mono_s3 and not cls.is_fagi_s3_url(attrs.get("recording_url")):
            attrs["recording_url"] = mono_s3
        if stereo_s3 and not cls.is_fagi_s3_url(attrs.get("stereo_recording_url")):
            attrs["stereo_recording_url"] = stereo_s3

        verified_call_id = cls._coerce_call_id(call_id)
        org_uuid = cls._coerce_org_uuid(organization_id)
        if verified_call_id and org_uuid is not None and (mono_s3 or stereo_s3):
            cls._mirror_to_call_execution(
                verified_call_id,
                mono_s3,
                stereo_s3,
                organization_id=org_uuid,
            )
            cls._mirror_to_call_execution_snapshot(
                verified_call_id,
                mono_s3,
                stereo_s3,
                organization_id=org_uuid,
            )

        return attrs

    @classmethod
    def _mirror_to_call_execution(
        cls,
        call_id: str | None,
        mono_s3: str | None,
        stereo_s3: str | None,
        *,
        organization_id: Any = None,
    ) -> None:
        verified_call_id = cls._coerce_call_id(call_id)
        org_uuid = cls._coerce_org_uuid(organization_id)
        if verified_call_id is None or org_uuid is None:
            return
        try:
            from simulate.models.test_execution import CallExecution
        except Exception:
            return

        # Provider call IDs are not DB-unique; update one verified execution in the org.
        row = (
            CallExecution.objects.filter(
                service_provider_call_id=verified_call_id,
                test_execution__run_test__organization_id=org_uuid,
                provider_call_data__vapi__id=verified_call_id,
            )
            .only(
                "id",
                "service_provider_call_id",
                "provider_call_data",
                "recording_url",
                "stereo_recording_url",
            )
            .first()
        )
        if row is None:
            return
        if not cls._row_has_verified_vapi_call_id(row, verified_call_id):
            return

        update_fields: list[str] = []
        if mono_s3 and not cls.is_fagi_s3_url(row.recording_url or ""):
            row.recording_url = mono_s3
            update_fields.append("recording_url")
        if stereo_s3 and not cls.is_fagi_s3_url(row.stereo_recording_url or ""):
            row.stereo_recording_url = stereo_s3
            update_fields.append("stereo_recording_url")
        if update_fields:
            row.save(update_fields=update_fields)

    @classmethod
    def _mirror_to_call_execution_snapshot(
        cls,
        call_id: str | None,
        mono_s3: str | None,
        stereo_s3: str | None,
        *,
        organization_id: Any = None,
    ) -> None:
        verified_call_id = cls._coerce_call_id(call_id)
        org_uuid = cls._coerce_org_uuid(organization_id)
        if verified_call_id is None or org_uuid is None:
            return
        try:
            from simulate.models.test_execution import CallExecutionSnapshot
        except Exception:
            return

        # Multiple historical snapshots may share a verified call ID within an org.
        rows = list(
            CallExecutionSnapshot.objects.filter(
                service_provider_call_id=verified_call_id,
                call_execution__test_execution__run_test__organization_id=org_uuid,
                provider_call_data__vapi__id=verified_call_id,
            ).only(
                "id",
                "service_provider_call_id",
                "provider_call_data",
                "recording_url",
                "stereo_recording_url",
            )
        )
        for row in rows:
            if not cls._row_has_verified_vapi_call_id(row, verified_call_id):
                continue
            update_fields: list[str] = []
            if mono_s3 and not cls.is_fagi_s3_url(row.recording_url or ""):
                row.recording_url = mono_s3
                update_fields.append("recording_url")
            if stereo_s3 and not cls.is_fagi_s3_url(row.stereo_recording_url or ""):
                row.stereo_recording_url = stereo_s3
                update_fields.append("stereo_recording_url")
            if update_fields:
                row.save(update_fields=update_fields)

    @classmethod
    def fetch_and_parse_call_logs(
        cls,
        call_id: Optional[str],
        api_key: Optional[str],
        *,
        legacy_url: Optional[str] = None,
        timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
        verify_ssl: bool = True,
        raise_on_error: bool = False,
    ) -> Optional[list[dict[str, Any]]]:
        """Fetch and parse gzip-JSONL call logs (Tier 1 auth then Tier 2 legacy fallback)."""
        content = cls._fetch_call_logs_content(
            call_id=call_id,
            api_key=api_key,
            legacy_url=legacy_url,
            timeout_seconds=timeout_seconds,
            verify_ssl=verify_ssl,
            raise_on_error=raise_on_error,
        )
        if content is None:
            return None
        try:
            return cls.parse_call_log_content(content)
        except Exception:
            logger.warning(
                "vapi_call_logs_parse_failed", call_id=call_id, exc_info=True
            )
            return None

    @classmethod
    def fetch_call_logs_content(
        cls,
        call_id: Optional[str],
        api_key: Optional[str],
        *,
        legacy_url: Optional[str] = None,
        timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
        verify_ssl: bool = True,
    ) -> Optional[bytes]:
        """Fetch raw gzip-JSONL call-log bytes (Tier 1 auth then Tier 2 legacy fallback)."""
        return cls._fetch_call_logs_content(
            call_id=call_id,
            api_key=api_key,
            legacy_url=legacy_url,
            timeout_seconds=timeout_seconds,
            verify_ssl=verify_ssl,
        )

    @classmethod
    def _fetch_call_logs_content(
        cls,
        call_id: Optional[str],
        api_key: Optional[str],
        legacy_url: Optional[str],
        timeout_seconds: float,
        verify_ssl: bool,
        *,
        raise_on_error: bool = False,
    ) -> Optional[bytes]:
        del verify_ssl  # TLS certificate verification is always enforced.
        last_error: CallLogFetchError | None = None
        if call_id and api_key:
            try:
                url = cls.build_artifact_url(call_id, VapiArtifactType.CALL_LOGS)
                headers = {"Authorization": f"Bearer {api_key}"}
                response = safe_fetch(
                    url,
                    method="GET",
                    headers=headers,
                    timeout=timeout_seconds,
                    max_bytes=MAX_AUDIO_FILE_SIZE,
                    follow_redirects=True,
                    refuse_address=storage_endpoint_address,
                )
                if response.status_code in (401, 403):
                    logger.warning(
                        "vapi_call_logs_auth_failed_falling_back",
                        call_id=call_id,
                        status=response.status_code,
                    )
                    last_error = CallLogFetchError(
                        f"Provider rejected credentials while fetching call logs (HTTP {response.status_code}).",
                        status_code=response.status_code,
                    )
                else:
                    if response.status_code >= 400:
                        last_error = CallLogFetchError(
                            f"Provider returned HTTP {response.status_code} while fetching call logs.",
                            status_code=response.status_code,
                        )
                    response.raise_for_status()
                    return bytes(response.content)
            except Exception:
                logger.warning(
                    "vapi_call_logs_tier1_failed_falling_back",
                    call_id=call_id,
                    exc_info=True,
                )
                if last_error is None:
                    last_error = CallLogFetchError(
                        "Could not reach provider to fetch call logs."
                    )

        if legacy_url:
            try:
                refuse_internal_name(urlparse(legacy_url).hostname or "")
                response = safe_fetch(
                    legacy_url,
                    method="GET",
                    timeout=timeout_seconds,
                    max_bytes=MAX_AUDIO_FILE_SIZE,
                    follow_redirects=True,
                    refuse_address=storage_endpoint_address,
                )
                if response.status_code in (401, 403):
                    last_error = CallLogFetchError(
                        f"Provider rejected credentials while fetching call logs (HTTP {response.status_code}).",
                        status_code=response.status_code,
                    )
                elif response.status_code >= 400:
                    last_error = CallLogFetchError(
                        f"Provider returned HTTP {response.status_code} while fetching call logs.",
                        status_code=response.status_code,
                    )
                response.raise_for_status()
                return bytes(response.content)
            except SsrfBlocked:
                logger.warning("vapi_call_logs_tier2_blocked", call_id=call_id)
                last_error = CallLogFetchError(
                    "Provider log URL was blocked by network safety policy."
                )
            except Exception:
                logger.warning(
                    "vapi_call_logs_tier2_failed",
                    call_id=call_id,
                    exc_info=True,
                )
                if last_error is None:
                    last_error = CallLogFetchError(
                        "Could not reach provider to fetch call logs."
                    )
        if raise_on_error and last_error is not None:
            raise last_error
        return None

    @classmethod
    def parse_call_log_content(cls, content: bytes) -> list[dict[str, Any]]:
        """Decode gzipped JSONL bytes into the ``call_logs`` list schema
        (compact records with severity, category, body, attributes).
        """
        entries: list[dict[str, Any]] = []
        buffer = io.BytesIO(content)
        with gzip.GzipFile(fileobj=buffer) as gz:
            for raw_line in gz:
                line = raw_line.decode("utf-8").strip()
                if not line:
                    continue
                try:
                    payload = json.loads(line)
                except json.JSONDecodeError:
                    logger.warning(
                        "vapi_call_logs_line_json_decode_failed",
                        line_length=len(line),
                    )
                    payload = {"raw_line": line}
                entries.append(cls._normalise_call_log_entry(payload))
        return entries

    @classmethod
    def iter_parsed_call_log_records(
        cls,
        call_id: Optional[str],
        api_key: Optional[str],
        *,
        legacy_url: Optional[str] = None,
        timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
        verify_ssl: bool = True,
        raise_on_error: bool = False,
    ) -> Iterable[dict[str, Any]]:
        """Yield RAW parsed JSON records from the gzip-JSONL log file.

        Preserves the original per-line dict (each line is one JSON
        record produced by the provider) without post-processing. Used
        by call-log ingestion pipelines that need the original schema.
        """
        content = cls._fetch_call_logs_content(
            call_id=call_id,
            api_key=api_key,
            legacy_url=legacy_url,
            timeout_seconds=timeout_seconds,
            verify_ssl=verify_ssl,
            raise_on_error=raise_on_error,
        )
        if content is None:
            return

        buffer = io.BytesIO(content)
        gz = gzip.GzipFile(fileobj=buffer)
        try:
            while True:
                try:
                    raw_line = gz.readline()
                    if not raw_line:
                        break
                    line = raw_line.decode("utf-8").strip()
                except (OSError, EOFError, zlib.error, UnicodeDecodeError) as exc:
                    # Truncated, corrupt or non-gzip bodies surface as a
                    # sanitized fetch error instead of an unhandled crash.
                    logger.warning("vapi_call_logs_malformed", call_id=call_id)
                    if raise_on_error:
                        raise CallLogFetchError(
                            "Provider returned a malformed compressed call log."
                        ) from exc
                    raise
                if not line:
                    continue
                try:
                    yield json.loads(line)
                except json.JSONDecodeError:
                    logger.warning(
                        "vapi_call_logs_line_json_decode_failed",
                        call_id=call_id,
                    )
                    yield {"raw_line": line}
        finally:
            gz.close()

    @staticmethod
    def _normalise_call_log_entry(payload: dict[str, Any]) -> dict[str, Any]:
        level_value = payload.get("level")
        try:
            level = int(level_value) if level_value is not None else 0
        except (TypeError, ValueError):
            level = 0

        severity_text = payload.get("severityText") or ""
        body = payload.get("body") or ""
        attributes = payload.get("attributes") or {}
        if not isinstance(attributes, dict):
            attributes = {}
        category = attributes.get("category") or ""
        logged_at = VapiRecordingService.coerce_log_datetime(payload)

        return {
            "id": str(uuid.uuid4()),
            "logged_at": logged_at.isoformat() if logged_at else None,
            "level": level,
            "severity_text": str(severity_text)[:32],
            "category": str(category)[:128],
            "body": str(body)[:1024],
            "attributes": attributes,
            "payload": payload,
        }

    @staticmethod
    def coerce_log_datetime(payload: dict[str, Any]) -> datetime | None:
        """Vapi log time: `time` (epoch ms), `timestamp` (epoch ns), then `ts` (ISO)."""
        for key, divisor in (("time", 1_000), ("timestamp", 1_000_000_000)):
            value = payload.get(key)
            if isinstance(value, (int, float)) and not isinstance(value, bool):
                try:
                    return datetime.fromtimestamp(value / divisor, tz=UTC)
                except (OverflowError, OSError, ValueError):
                    logger.warning("vapi_call_log_time_unparseable", field=key)
        iso_value = payload.get("ts")
        if isinstance(iso_value, str):
            try:
                parsed = datetime.fromisoformat(iso_value.replace("Z", "+00:00"))
            except ValueError:
                logger.warning("vapi_call_log_time_unparseable", field="ts")
                return None
            return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)
        return None
