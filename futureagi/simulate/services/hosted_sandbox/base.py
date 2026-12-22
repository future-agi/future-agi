from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any
from uuid import UUID


@dataclass(frozen=True)
class SandboxLaunchSpec:
    cpu_units: int
    memory_mb: int
    disk_gb: int
    ttl_seconds: int
    os_user: str
    labels: dict[str, str]
    allowed_domains: tuple[str, ...] = ()
    allowed_cidrs: tuple[str, ...] = ()
    unrestricted_egress: bool = False
    runtime_name: str | None = None
    bounded_lease: bool = False


@dataclass(frozen=True)
class SandboxCommandStep:
    """One step of a session command. A harness step is an agent-learning-kit entrypoint that
    runs each customer process as its own OS user; only a harness step may hold the means.
    ``env`` sets step-scoped environment variables without granting ambient capabilities."""

    command: str
    harness: bool = False
    env: tuple[tuple[str, str], ...] = ()


@dataclass(frozen=True)
class SandboxCommandRequest:
    command: str
    env: dict[str, str] | None = None
    run_async: bool = False
    suppress_input_echo: bool = False
    # The command's steps, when its customer processes should run as their own OS users where the
    # provider and its image can; a provider that cannot runs ``command``, the steps joined by &&.
    steps: tuple[SandboxCommandStep, ...] = ()
    require_isolation: bool = False
    recovery_token: UUID | None = None
    # When False, the isolated root wrapper skips recursive `chmod -R go-rwx /work`
    # for a session joining an already locked-down sandbox (so repeat launches or
    # concurrent builds do not strip handler group read bits on `/work/source`).
    lock_work: bool = True
    # Optional extra shell probe required alongside `/opt/alk/process-isolation`
    # before granting ambient isolation capabilities to harness steps.
    isolation_probe: str | None = None

    def __post_init__(self) -> None:
        if self.require_isolation and not self.steps:
            raise ValueError("require_isolation needs steps")
        if self.steps and self.command != " && ".join(
            step.command for step in self.steps
        ):
            raise ValueError("a command with steps must be its steps joined by &&")


@dataclass(frozen=True)
class SandboxExecResult:
    exit_code: int
    result: str
    stdout: str = ""
    stderr: str = ""


@dataclass(frozen=True)
class SandboxCommand:
    cmd_id: str
    exit_code: int | None = None
    status: str | None = None


@dataclass(frozen=True)
class SandboxCommandLogs:
    output: str
    stdout: str = ""
    stderr: str = ""


@dataclass(frozen=True)
class SandboxPreview:
    url: str
    # Headers needed by a platform relay. These are never returned to the guest.
    headers: Mapping[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class SandboxSummary:
    """Provider-level metadata summary for an active sandbox."""

    id: str
    metadata: Mapping[str, str] = field(default_factory=dict)
    started_at: datetime | None = None
    state: str | None = None


@dataclass(frozen=True)
class SandboxSnapshotInfo:
    """Metadata describing a provider runtime snapshot."""

    id: str
    name: str | None = None
    names: tuple[str, ...] = ()
    mode: str | None = None
    created_at: str | None = None


class SandboxProviderError(RuntimeError):
    def __init__(
        self,
        message: str,
        *,
        status_code: int | None = None,
        unverified_sandbox_id: str | None = None,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.unverified_sandbox_id = unverified_sandbox_id


class SandboxProviderRetryableError(SandboxProviderError):
    """Transient provider capacity/rate-limit (429) or 5xx error safe to retry."""

    def __init__(
        self,
        message: str,
        *,
        status_code: int | None = None,
        retry_after: float | None = None,
        unverified_sandbox_id: str | None = None,
    ) -> None:
        super().__init__(
            message,
            status_code=status_code,
            unverified_sandbox_id=unverified_sandbox_id,
        )
        self.retry_after = retry_after


class SandboxCapacityError(SandboxProviderRetryableError):
    def __init__(
        self,
        message: str,
        *,
        status_code: int | None = 429,
        retry_after_seconds: float | None = None,
        unverified_sandbox_id: str | None = None,
    ) -> None:
        super().__init__(
            message,
            status_code=status_code,
            retry_after=retry_after_seconds,
            unverified_sandbox_id=unverified_sandbox_id,
        )
        self.retry_after_seconds = retry_after_seconds


class SandboxNotFoundError(SandboxProviderError):
    pass


class SandboxFileNotFoundError(SandboxProviderError):
    """A file the sandbox does not hold. Not a SandboxNotFoundError: the sandbox is still there."""


class SandboxConflictError(SandboxProviderError):
    pass


SANDBOX_ISOLATION_UNAVAILABLE = "sandbox_isolation_unavailable"


class SandboxIsolationUnavailable(RuntimeError):
    """Raised when a command requires OS process isolation that the sandbox cannot provide."""


class SandboxCommandNotSentError(SandboxProviderError):
    """A session command failed before it was sent to the provider, so it never started.
    Unlike a lost reply, this leaves no command that could still be running."""


class SandboxProviderConfigurationError(SandboxProviderError):
    def __init__(self, message: str) -> None:
        super().__init__(message, status_code=422)


class SandboxProviderUnavailableError(SandboxProviderConfigurationError):
    """The selected provider's SDK is not installed in this backend image.

    The SDKs are the optional ``sandbox`` extra (pyproject.toml), which the
    default image does not ship. Unlike a configuration error this cannot be
    fixed by retrying or by setting environment variables: the image has to be
    rebuilt with ``--build-arg EXTRAS=sandbox``.
    """

    def __init__(self, provider: str, module: str) -> None:
        super().__init__(
            f"the {provider} SDK (`{module}`) is not installed in this backend "
            "image; rebuild it with --build-arg EXTRAS=sandbox (futureagi/"
            "Dockerfile.oss) or install the `sandbox` extra"
        )
        self.provider = provider
        self.module = module


class SandboxRuntimeProvider(ABC):
    name: str
    runtime_name: str
    runtime_digest: str
    max_egress_domains: int | None = None
    create_timeout_seconds = 300
    supports_adjustments = False
    supports_public_ingress = False
    # False when renew_ttl cannot extend a sandbox that already exists.
    supports_lease_renewal = True
    supports_memory_pause = False

    @property
    def supports_coding_agent_template(self) -> bool:
        return False

    def renew_ttl(self, sandbox: Any, ttl_seconds: int) -> None:
        """Re-arm the sandbox lease after provisioning, when supported.

        Providers without a mutable lease must provision enough lifetime for the
        whole job in ``create``. The guest capability is activated only after this
        hook succeeds.
        """

        return None

    def release_slot(self, sandbox_id: str) -> None:
        """Release any platform-wide admission slot held for ``sandbox_id``."""
        del sandbox_id
        return None

    def list_sandboxes(
        self,
        *,
        metadata: Mapping[str, str] | None = None,
        limit: int | None = None,
        timeout: int = 30,
    ) -> list[SandboxSummary]:
        """List provider sandboxes visible to this credential, when supported."""
        del metadata, limit, timeout
        return []

    @abstractmethod
    def create(self, spec: SandboxLaunchSpec, *, timeout: int) -> Any:
        raise NotImplementedError

    @abstractmethod
    def get(
        self,
        sandbox_id: str,
        *,
        request_timeout: int | None = None,
        fail_fast_429: bool = False,
    ) -> Any:
        raise NotImplementedError

    @abstractmethod
    def delete(self, sandbox: Any, *, timeout: int, wait: bool) -> bool:
        raise NotImplementedError

    @abstractmethod
    def create_preview_url(
        self, sandbox: Any, port: int, *, expires_in_seconds: int
    ) -> SandboxPreview:
        raise NotImplementedError

    def pause(
        self,
        sandbox: Any,
        *,
        keep_memory: bool = False,
        retention_seconds: int | None = None,
    ) -> bool:
        del sandbox, keep_memory, retention_seconds
        raise SandboxProviderConfigurationError(
            f"{self.name} does not support pausing sandboxes"
        )

    def resume(
        self,
        sandbox_id: str,
        *,
        timeout: int = 60,
        request_timeout: int | None = None,
    ) -> Any:
        del sandbox_id, timeout, request_timeout
        raise SandboxProviderConfigurationError(
            f"{self.name} does not support resuming paused sandboxes"
        )

    def set_paused_retention(self, sandbox: Any, retention_seconds: int) -> None:
        del sandbox, retention_seconds
        raise SandboxProviderConfigurationError(
            f"{self.name} does not support paused retention configuration"
        )

    def create_snapshot(
        self,
        sandbox: Any,
        *,
        name: str | None = None,
        mode: str = "filesystem",
    ) -> SandboxSnapshotInfo:
        del sandbox, name, mode
        raise SandboxProviderConfigurationError(
            f"{self.name} does not support creating runtime snapshots"
        )

    def list_snapshots(
        self,
        *,
        sandbox: Any = None,
        sandbox_id: str | None = None,
        name: str | None = None,
        limit: int | None = None,
    ) -> list[SandboxSnapshotInfo]:
        del sandbox, sandbox_id, name, limit
        raise SandboxProviderConfigurationError(
            f"{self.name} does not support listing runtime snapshots"
        )

    def delete_snapshot(
        self, snapshot_id: str, *, sandbox_id: str | None = None
    ) -> bool:
        del snapshot_id, sandbox_id
        raise SandboxProviderConfigurationError(
            f"{self.name} does not support deleting runtime snapshots"
        )
