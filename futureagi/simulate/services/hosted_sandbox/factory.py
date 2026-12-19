from __future__ import annotations

from dataclasses import dataclass

from django.conf import settings

from .base import SandboxProviderConfigurationError, SandboxRuntimeProvider
from .boxd import BoxdSandboxRuntimeProvider
from .daytona import DaytonaSandboxRuntimeProvider
from .e2b import E2BSandboxRuntimeProvider


@dataclass(frozen=True)
class SandboxRuntimePolicy:
    name: str
    digest: str
    permits_unpinned_parallelism: bool = False
    fixed_resources: tuple[int, int, int] | None = None
    supports_runtime_selection: bool = False
    max_ttl_seconds: int | None = None
    supports_memory_pause: bool = False
    supports_coding_agent_template: bool = False


def sandbox_provider_name() -> str:
    name = str(
        getattr(settings, "HOSTED_SANDBOX_PROVIDER", "daytona") or "daytona"
    ).lower()
    if name not in {"daytona", "e2b", "boxd"}:
        raise SandboxProviderConfigurationError(
            f"unsupported HOSTED_SANDBOX_PROVIDER {name!r}"
        )
    return name


def get_sandbox_provider() -> SandboxRuntimeProvider:
    if sandbox_provider_name() == "e2b":
        return E2BSandboxRuntimeProvider()
    if sandbox_provider_name() == "boxd":
        return BoxdSandboxRuntimeProvider()
    return DaytonaSandboxRuntimeProvider()


def sandbox_supports_public_ingress() -> bool:
    """Whether the selected provider can take hosted callbacks into its sandboxes. Read from
    the provider class, so it is known without its SDK or credentials."""
    return {
        "daytona": DaytonaSandboxRuntimeProvider,
        "e2b": E2BSandboxRuntimeProvider,
        "boxd": BoxdSandboxRuntimeProvider,
    }[sandbox_provider_name()].supports_public_ingress


def sandbox_runtime_reference() -> tuple[str, str]:
    if sandbox_provider_name() == "e2b":
        return (
            str(getattr(settings, "ALK_E2B_TEMPLATE_REFERENCE", "") or ""),
            str(getattr(settings, "ALK_E2B_TEMPLATE_BUILD_ID", "") or ""),
        )
    if sandbox_provider_name() == "boxd":
        return (
            str(getattr(settings, "ALK_BOXD_SNAPSHOT", "") or ""),
            str(getattr(settings, "ALK_BOXD_SNAPSHOT_DIGEST", "") or ""),
        )
    dockerfile = str(getattr(settings, "ALK_DAYTONA_DOCKERFILE", "") or "")
    return (
        "direct-image-adjustments-v1"
        if dockerfile
        else str(getattr(settings, "ALK_DAYTONA_SNAPSHOT", "") or ""),
        str(getattr(settings, "ALK_DAYTONA_SNAPSHOT_DIGEST", "") or ""),
    )


def sandbox_runtime_policy() -> SandboxRuntimePolicy:
    """Provider-specific runtime facts used by provider-neutral admission."""
    name, digest = sandbox_runtime_reference()
    if sandbox_provider_name() == "e2b":
        return SandboxRuntimePolicy(
            name,
            digest,
            fixed_resources=E2BSandboxRuntimeProvider.configured_resources(),
            max_ttl_seconds=int(getattr(settings, "ALK_E2B_MAX_TTL_SECONDS", 0)),
            supports_memory_pause=True,
            supports_coding_agent_template=bool(
                getattr(settings, "ALK_E2B_CODING_AGENT_TEMPLATE_REFERENCE", "")
            ),
        )
    if sandbox_provider_name() == "boxd":
        return SandboxRuntimePolicy(
            name,
            digest,
            fixed_resources=BoxdSandboxRuntimeProvider.configured_resources(),
        )
    return SandboxRuntimePolicy(
        name,
        digest,
        permits_unpinned_parallelism=bool(
            getattr(settings, "ALK_DAYTONA_DOCKERFILE", "")
        ),
        supports_runtime_selection=True,
    )


def sandbox_egress_domain_limit() -> int | None:
    return 20 if sandbox_provider_name() == "daytona" else None


def validate_sandbox_requirements(
    cpu_units: int, memory_mb: int, disk_gb: int, ttl_seconds: int
) -> None:
    if sandbox_provider_name() == "e2b":
        E2BSandboxRuntimeProvider.validate_requested_resources(
            cpu_units, memory_mb, disk_gb, ttl_seconds
        )
    elif sandbox_provider_name() == "boxd":
        BoxdSandboxRuntimeProvider.validate_requested_resources(
            cpu_units, memory_mb, disk_gb, ttl_seconds
        )
