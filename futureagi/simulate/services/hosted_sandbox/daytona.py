from __future__ import annotations

import ipaddress
import re
import shlex
from collections.abc import Callable, Collection
from typing import Any
from uuid import UUID

from django.conf import settings

from .base import (
    SandboxCapacityError,
    SandboxCommandNotSentError,
    SandboxCommandRequest,
    SandboxConflictError,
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


def _validate_daytona_allowed_domains(domains: tuple[str, ...]) -> tuple[str, ...]:
    """Validate egress domain entries before comma-joining for Daytona."""
    validated: list[str] = []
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
        validated.append(domain)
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


class DaytonaSandbox:
    def __init__(self, sandbox: Any) -> None:
        self._sandbox = sandbox
        self.id = str(sandbox.id)
        self.fs = DaytonaToolboxProxy(sandbox.fs)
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
            create_params = CreateSandboxFromImageParams(
                image=Image.from_dockerfile(self.dockerfile),
                resources=Resources(
                    cpu=spec.cpu_units,
                    memory=max(4, (spec.memory_mb + 1023) // 1024),
                    disk=spec.disk_gb,
                ),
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
