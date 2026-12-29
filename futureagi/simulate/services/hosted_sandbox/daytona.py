from __future__ import annotations

import hashlib
import ipaddress
import logging
import os
import re
import shlex
import tempfile
from collections.abc import Callable, Collection, Iterator
from pathlib import Path
from typing import Any
from uuid import UUID

from django.conf import settings
from django.core.cache import cache

from .base import (
    SandboxCapacityError,
    SandboxCommandNotSentError,
    SandboxCommandRequest,
    SandboxConflictError,
    SandboxFileNotFoundError,
    SandboxIsolationUnavailable,
    SandboxLaunchSpec,
    SandboxNotFoundError,
    SandboxPreview,
    SandboxProviderConfigurationError,
    SandboxProviderError,
    SandboxProviderUnavailableError,
    SandboxRuntimeProvider,
)

_DNS_LABEL = r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
_ALLOWED_DOMAIN_PATTERN = re.compile(rf"^(?:\*\.)?(?:{_DNS_LABEL}\.)+{_DNS_LABEL}$")
logger = logging.getLogger(__name__)
_DOCKERFILE_SNAPSHOT_PREFIX = "alk-df-"
_DOCKERFILE_SNAPSHOT_CACHE_TTL_SECONDS = 300
_READY_SNAPSHOT_STATES = frozenset({"active", "ready", ""})


def _dockerfile_snapshot_name(
    dockerfile_path: str, *, cpu: int, memory_gb: int, disk_gb: int
) -> str | None:
    """Return a deterministic snapshot name from Dockerfile bytes and resource profile."""
    try:
        content = Path(dockerfile_path).read_bytes()
    except OSError:
        return None
    digest = hashlib.sha256()
    digest.update(content)
    digest.update(f"\0{cpu}:{memory_gb}:{disk_gb}".encode())
    return f"{_DOCKERFILE_SNAPSHOT_PREFIX}{digest.hexdigest()[:16]}"


def _snapshot_cache_key(snapshot_name: str) -> str:
    return f"daytona:dockerfile_snapshot:{snapshot_name}"


_DAYTONA_MAX_EGRESS_DOMAINS = 20


def _validate_daytona_allowed_domains(domains: tuple[str, ...]) -> tuple[str, ...]:
    """Validate, deduplicate, and bound egress domains before comma-joining for Daytona."""
    validated: list[str] = []
    seen: set[str] = set()
    for raw in domains:
        domain = raw.strip().lower().rstrip(".")
        if not domain or "," in raw or domain != raw.lower().rstrip("."):
            raise SandboxProviderConfigurationError(
                f"invalid Daytona egress domain {raw!r}"
            )
        is_wildcard = domain.startswith("*.")
        host = domain[2:] if is_wildcard else domain
        try:
            ipaddress.ip_address(host)
            is_ip = True
        except ValueError:
            is_ip = False
        if is_ip:
            if is_wildcard:
                raise SandboxProviderConfigurationError(
                    f"invalid Daytona egress domain {raw!r}"
                )
            if domain not in seen:
                seen.add(domain)
                validated.append(domain)
            continue
        if (
            len(host) > 253
            or not _ALLOWED_DOMAIN_PATTERN.fullmatch(domain)
            or host.rsplit(".", 1)[-1].isdigit()
        ):
            raise SandboxProviderConfigurationError(
                f"invalid Daytona egress domain {raw!r}"
            )
        if domain not in seen:
            seen.add(domain)
            validated.append(domain)

    wildcard_suffixes = tuple(
        entry[1:] for entry in validated if entry.startswith("*.")
    )
    if wildcard_suffixes:
        validated = [
            entry
            for entry in validated
            if entry.startswith("*.") or not entry.endswith(wildcard_suffixes)
        ]

    if len(validated) > _DAYTONA_MAX_EGRESS_DOMAINS:
        raise SandboxProviderConfigurationError(
            f"Daytona supports at most {_DAYTONA_MAX_EGRESS_DOMAINS} egress domains, "
            f"got {len(validated)}; reduce security.allowed_egress_domains or browser.allowed_sites"
        )
    return tuple(validated)


def _parse_retry_after(headers: Any) -> float | None:
    if not isinstance(headers, dict) and not hasattr(headers, "items"):
        return None
    for key, value in headers.items():
        if str(key).lower() == "retry-after":
            try:
                seconds = float(str(value).strip())
            except ValueError:
                return None
            return seconds if seconds >= 0 else None
    return None


def _translate_error(exc: Exception) -> SandboxProviderError | None:
    import daytona

    not_found = getattr(daytona, "DaytonaNotFoundError", None)
    conflict = getattr(daytona, "DaytonaConflictError", None)
    rate_limit = getattr(daytona, "DaytonaRateLimitError", None)
    base_error = getattr(daytona, "DaytonaError", None)

    status_code = getattr(exc, "status_code", None)
    if not_found is not None and isinstance(exc, not_found):
        return SandboxNotFoundError(str(exc), status_code=status_code)
    if conflict is not None and isinstance(exc, conflict):
        return SandboxConflictError(str(exc), status_code=status_code)
    if (rate_limit is not None and isinstance(exc, rate_limit)) or (
        base_error is not None and isinstance(exc, base_error) and status_code == 429
    ):
        return SandboxCapacityError(
            str(exc),
            status_code=429,
            retry_after_seconds=_parse_retry_after(getattr(exc, "headers", None)),
        )
    if base_error is not None and isinstance(exc, base_error):
        return SandboxProviderError(str(exc), status_code=status_code)
    return None


def _call(operation: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
    try:
        return operation(*args, **kwargs)
    except Exception as exc:
        translated = _translate_error(exc)
        if translated is None:
            raise
        raise translated from exc


class DaytonaToolboxProxy:
    def __init__(self, toolbox: Any) -> None:
        self._toolbox = toolbox

    def __getattr__(self, name: str) -> Any:
        value = getattr(self._toolbox, name)
        if not callable(value):
            return value

        def translated(*args: Any, **kwargs: Any) -> Any:
            return _call(value, *args, **kwargs)

        return translated


class DaytonaProcessProxy(DaytonaToolboxProxy):
    def recover_command_id(
        self,
        session_id: str,
        _token: UUID,
        *,
        request_timeout: int,
        legacy_others: Collection[str] | None = None,
    ) -> str | None:
        # Launch creates a dedicated session for its one entrypoint command, so a
        # command submitted before recovery tokens existed is found the same way.
        session = self.get_session(session_id, request_timeout=request_timeout)
        return session.commands[0].id if session.commands else None

    def execute_session_command(
        self, session_id: str, request: SandboxCommandRequest
    ) -> Any:
        if request.require_isolation:
            raise SandboxIsolationUnavailable("provider cannot isolate")

        try:
            from daytona import SessionExecuteRequest

            command = request.command
            if request.env:
                exports = " ".join(
                    f"{name}={shlex.quote(value)}"
                    for name, value in sorted(request.env.items())
                )
                command = f"export {exports} && {command}"
            daytona_request = SessionExecuteRequest(
                command=command,
                run_async=request.run_async,
                suppress_input_echo=request.suppress_input_echo,
            )
        except Exception as exc:
            # Nothing was sent. The message is fixed: the command carries secrets.
            raise SandboxCommandNotSentError(
                "session command could not be built"
            ) from exc
        return _call(
            self._toolbox.execute_session_command,
            session_id,
            daytona_request,
        )


_DAYTONA_STREAM_CHUNK_BYTES = 64 * 1024


class DaytonaFileSystemProxy(DaytonaToolboxProxy):
    def download_file_stream(
        self, path: str, timeout: int | None = None
    ) -> Iterator[bytes]:
        native = getattr(self._toolbox, "download_file_stream", None)
        if callable(native):
            stream = _call(native, path, timeout)
            try:
                yield from stream
            except Exception as exc:
                translated = _translate_error(exc)
                if translated is None:
                    raise
                if isinstance(translated, SandboxNotFoundError):
                    raise SandboxFileNotFoundError(str(exc)) from exc
                raise translated from exc
            finally:
                close = getattr(stream, "close", None)
                if close is not None:
                    close()
            return

        # Fallback when the installed Daytona SDK only exposes download_file:
        # stream via a temp file when local_path is supported, else chunk bytes.
        tmp_path: str | None = None
        try:
            with tempfile.NamedTemporaryFile(delete=False) as tmp:
                tmp_path = tmp.name
            try:
                data = _call(
                    self._toolbox.download_file,
                    path,
                    local_path=tmp_path,
                    timeout=timeout,
                )
            except TypeError:
                data = _call(self._toolbox.download_file, path, timeout=timeout)
            except SandboxNotFoundError as exc:
                raise SandboxFileNotFoundError(str(exc)) from exc

            if isinstance(data, (bytes, bytearray)):
                view = memoryview(data)
                for offset in range(0, len(view), _DAYTONA_STREAM_CHUNK_BYTES):
                    yield bytes(view[offset : offset + _DAYTONA_STREAM_CHUNK_BYTES])
                return

            with open(tmp_path, "rb") as handle:
                while chunk := handle.read(_DAYTONA_STREAM_CHUNK_BYTES):
                    yield chunk
        finally:
            if tmp_path is not None:
                try:
                    os.unlink(tmp_path)
                except OSError:
                    pass


class DaytonaSandbox:
    def __init__(self, sandbox: Any) -> None:
        self._sandbox = sandbox
        self.id = str(sandbox.id)
        self.fs = DaytonaFileSystemProxy(sandbox.fs)
        self.process = DaytonaProcessProxy(sandbox.process)

    def delete(self) -> None:
        _call(self._sandbox.delete)

    def create_signed_preview_url(self, port: int, *, expires_in_seconds: int) -> Any:
        return _call(
            self._sandbox.create_signed_preview_url,
            port,
            expires_in_seconds=expires_in_seconds,
        )


class DaytonaSandboxRuntimeProvider(SandboxRuntimeProvider):
    supports_adjustments = False
    name = "daytona"
    max_egress_domains = 20
    create_timeout_seconds = 300
    supports_public_ingress = True
    # The lifetime is fixed at create; renew_ttl is the base no-op.
    supports_lease_renewal = False
    supports_memory_pause = False

    def __init__(self) -> None:
        try:
            from daytona import Daytona, DaytonaConfig
        except ImportError as exc:
            # The Daytona SDK is the optional `sandbox` extra: the default
            # backend image does not ship it.
            raise SandboxProviderUnavailableError("Daytona", "daytona") from exc

        api_key = getattr(settings, "DAYTONA_API_KEY", "")
        self.snapshot = getattr(settings, "ALK_DAYTONA_SNAPSHOT", "")
        self.dockerfile = getattr(settings, "ALK_DAYTONA_DOCKERFILE", "")
        if not api_key or not (self.snapshot or self.dockerfile):
            raise SandboxProviderConfigurationError(
                "DAYTONA_API_KEY and either ALK_DAYTONA_SNAPSHOT or "
                "ALK_DAYTONA_DOCKERFILE are required"
            )
        self.supports_adjustments = bool(self.dockerfile)
        self.create_timeout_seconds = 1200 if self.dockerfile else 300
        self.runtime_name = (
            "direct-image-adjustments-v1" if self.dockerfile else self.snapshot
        )
        self.runtime_digest = getattr(settings, "ALK_DAYTONA_SNAPSHOT_DIGEST", "")
        self._client = Daytona(
            DaytonaConfig(
                api_key=api_key,
                api_url=getattr(settings, "DAYTONA_API_URL", None),
                target=getattr(settings, "DAYTONA_TARGET", None),
                organization_id=getattr(settings, "DAYTONA_ORGANIZATION_ID", None),
            )
        )

    def _resolve_dockerfile_snapshot(
        self,
        *,
        cpu: int,
        memory_gb: int,
        disk_gb: int,
        resources: Any,
        image_cls: Any,
    ) -> str | None:
        import daytona

        snapshot_service = getattr(self._client, "snapshot", None)
        create_snapshot_params = getattr(daytona, "CreateSnapshotParams", None)
        if (
            snapshot_service is None
            or create_snapshot_params is None
            or not callable(getattr(snapshot_service, "get", None))
            or not callable(getattr(snapshot_service, "create", None))
        ):
            return None

        snapshot_name = _dockerfile_snapshot_name(
            self.dockerfile, cpu=cpu, memory_gb=memory_gb, disk_gb=disk_gb
        )
        if snapshot_name is None:
            return None

        cache_key = _snapshot_cache_key(snapshot_name)
        try:
            if cache.get(cache_key):
                return snapshot_name
        except Exception:
            logger.debug("daytona snapshot cache get failed", exc_info=True)

        try:
            existing = _call(snapshot_service.get, snapshot_name)
            state = str(getattr(existing, "state", "") or "").lower()
            if state in _READY_SNAPSHOT_STATES:
                self._mark_snapshot_cached(cache_key)
                return snapshot_name
            logger.info(
                "daytona snapshot %s is in non-ready state %r; falling back to direct image build",
                snapshot_name,
                state,
            )
            return None
        except SandboxNotFoundError:
            pass
        except Exception:
            logger.warning(
                "daytona snapshot lookup failed for %s; falling back to direct image build",
                snapshot_name,
                exc_info=True,
            )
            return None

        try:
            params = create_snapshot_params(
                name=snapshot_name,
                image=image_cls.from_dockerfile(self.dockerfile),
                resources=resources,
            )
            created = _call(snapshot_service.create, params)
            created_state = str(getattr(created, "state", "") or "").lower()
            if created_state not in _READY_SNAPSHOT_STATES:
                return None
        except SandboxConflictError:
            # Another worker created the same snapshot name concurrently; re-query
            # to confirm it is actually ready before reusing or caching it.
            try:
                conflicting = _call(snapshot_service.get, snapshot_name)
                conflict_state = str(getattr(conflicting, "state", "") or "").lower()
            except Exception:  # noqa: BLE001
                logger.warning(
                    "daytona snapshot conflict re-query failed for %s; falling back to direct image build",
                    snapshot_name,
                    exc_info=True,
                )
                return None
            if conflict_state not in _READY_SNAPSHOT_STATES:
                return None
        except Exception:
            logger.warning(
                "daytona snapshot create failed for %s; falling back to direct image build",
                snapshot_name,
                exc_info=True,
            )
            return None

        self._mark_snapshot_cached(cache_key)
        return snapshot_name

    @staticmethod
    def _mark_snapshot_cached(cache_key: str) -> None:
        try:
            cache.set(cache_key, True, timeout=_DOCKERFILE_SNAPSHOT_CACHE_TTL_SECONDS)
        except Exception:
            logger.debug("daytona snapshot cache set failed", exc_info=True)

    @staticmethod
    def _evict_snapshot_cached(snapshot_name: str) -> None:
        try:
            cache.delete(_snapshot_cache_key(snapshot_name))
        except Exception:
            logger.debug("daytona snapshot cache delete failed", exc_info=True)

    def create(self, spec: SandboxLaunchSpec, *, timeout: int) -> DaytonaSandbox:
        from daytona import (
            CreateSandboxFromImageParams,
            CreateSandboxFromSnapshotParams,
            Image,
            Resources,
        )

        ttl_minutes = max(1, (spec.ttl_seconds + 59) // 60)
        allowed_domains = (
            ()
            if spec.unrestricted_egress
            else _validate_daytona_allowed_domains(spec.allowed_domains)
        )
        domain_allow_list = (
            None if spec.unrestricted_egress else ",".join(allowed_domains) or None
        )
        network_block_all = False if spec.unrestricted_egress else not domain_allow_list
        create_params: CreateSandboxFromImageParams | CreateSandboxFromSnapshotParams
        if self.dockerfile:
            memory_gb = max(4, (spec.memory_mb + 1023) // 1024)
            resources = Resources(
                cpu=spec.cpu_units,
                memory=memory_gb,
                disk=spec.disk_gb,
            )
            cached_snapshot = self._resolve_dockerfile_snapshot(
                cpu=spec.cpu_units,
                memory_gb=memory_gb,
                disk_gb=spec.disk_gb,
                resources=resources,
                image_cls=Image,
            )
            if cached_snapshot is not None:
                snapshot_params = CreateSandboxFromSnapshotParams(
                    snapshot=cached_snapshot,
                    language="python",
                    os_user=spec.os_user,
                    labels=spec.labels,
                    network_block_all=network_block_all,
                    domain_allow_list=domain_allow_list,
                    ephemeral=True,
                    ttl_minutes=ttl_minutes,
                    auto_delete_interval=ttl_minutes,
                )
                try:
                    sandbox = _call(
                        self._client.create, snapshot_params, timeout=timeout
                    )
                    return DaytonaSandbox(sandbox)
                except SandboxNotFoundError:
                    self._evict_snapshot_cached(cached_snapshot)
            create_params = CreateSandboxFromImageParams(
                image=Image.from_dockerfile(self.dockerfile),
                resources=resources,
                language="python",
                os_user=spec.os_user,
                labels=spec.labels,
                network_block_all=network_block_all,
                domain_allow_list=domain_allow_list,
                ephemeral=True,
                ttl_minutes=ttl_minutes,
                auto_delete_interval=ttl_minutes,
            )
        else:
            create_params = CreateSandboxFromSnapshotParams(
                snapshot=spec.runtime_name or self.snapshot,
                language="python",
                os_user=spec.os_user,
                labels=spec.labels,
                network_block_all=network_block_all,
                domain_allow_list=domain_allow_list,
                ephemeral=True,
                ttl_minutes=ttl_minutes,
                auto_delete_interval=ttl_minutes,
            )
        sandbox = _call(self._client.create, create_params, timeout=timeout)
        return DaytonaSandbox(sandbox)

    def get(
        self,
        sandbox_id: str,
        *,
        request_timeout: int | None = None,
        fail_fast_429: bool = False,
    ) -> DaytonaSandbox:
        del fail_fast_429
        sandbox = _call(
            self._client.get,
            sandbox_id,
            request_timeout=request_timeout,
        )
        return DaytonaSandbox(sandbox)

    def delete(self, sandbox: DaytonaSandbox, *, timeout: int, wait: bool) -> bool:
        _call(
            self._client.delete,
            sandbox._sandbox,
            timeout=timeout,
            wait=wait,
        )
        return True

    def create_preview_url(
        self, sandbox: DaytonaSandbox, port: int, *, expires_in_seconds: int
    ) -> SandboxPreview:
        preview = sandbox.create_signed_preview_url(
            port, expires_in_seconds=expires_in_seconds
        )
        return SandboxPreview(url=str(getattr(preview, "url", "") or ""))

    def pause(
        self,
        sandbox: DaytonaSandbox,
        *,
        keep_memory: bool = False,
        retention_seconds: int | None = None,
    ) -> bool:
        if keep_memory:
            raise SandboxProviderConfigurationError(
                "Daytona does not support memory-preserving pause"
            )
        if retention_seconds is not None:
            raise SandboxProviderConfigurationError(
                "Daytona does not support paused retention configuration"
            )
        _call(sandbox._sandbox.pause)
        return True

    def resume(
        self,
        sandbox_id: str,
        *,
        timeout: int = 60,
        request_timeout: int | None = None,
    ) -> DaytonaSandbox:
        sandbox = self.get(sandbox_id, request_timeout=request_timeout)
        _call(sandbox._sandbox.start, timeout=timeout)
        return sandbox
