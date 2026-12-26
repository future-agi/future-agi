from __future__ import annotations

import ipaddress
import os
import threading
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit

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


# One provider instance per worker process and configuration. Building a
# provider re-reads settings and, for Daytona and boxd, creates a new SDK
# client, so a fresh instance on every poll or command wastes work. E2B and
# Daytona instances hold configuration/client state set in __init__; boxd
# keeps its SDK client thread-local (boxd's transport, credentials, and router
# mutate caches without locks), so sharing cached providers across threads is
# safe.
_PROVIDER_CACHE_LOCK = threading.Lock()
_PROVIDER_CACHE: dict[tuple[Any, ...], SandboxRuntimeProvider] = {}


def clear_sandbox_provider_cache() -> None:
    """Drop cached provider instances (tests, or after a settings reload)."""
    with _PROVIDER_CACHE_LOCK:
        _PROVIDER_CACHE.clear()


def _provider_cache_key(name: str) -> tuple[Any, ...]:
    # The key mirrors every setting the provider constructor reads, plus the
    # class itself, so a changed setting or a patched class builds a new one.
    if name == "e2b":
        return (
            name,
            E2BSandboxRuntimeProvider,
            str(getattr(settings, "E2B_API_KEY", "") or ""),
            str(getattr(settings, "ALK_E2B_TEMPLATE_REFERENCE", "") or ""),
            str(getattr(settings, "ALK_E2B_TEMPLATE_BUILD_ID", "") or ""),
            str(getattr(settings, "ALK_E2B_DESKTOP_TEMPLATE_REFERENCE", "") or ""),
            str(getattr(settings, "ALK_E2B_CODING_AGENT_TEMPLATE_REFERENCE", "") or ""),
            # Same reads as E2BSandboxRuntimeProvider.configured_resources(),
            # inlined so a patched provider class needs no such method.
            int(getattr(settings, "ALK_E2B_TEMPLATE_CPU_UNITS", 4)),
            int(getattr(settings, "ALK_E2B_TEMPLATE_MEMORY_MB", 8192)),
            int(getattr(settings, "ALK_E2B_TEMPLATE_DISK_GB", 10)),
        )
    if name == "boxd":
        return (
            name,
            BoxdSandboxRuntimeProvider,
            str(getattr(settings, "BOXD_API_KEY", "") or ""),
            str(getattr(settings, "ALK_BOXD_SNAPSHOT", "") or ""),
            str(getattr(settings, "ALK_BOXD_SNAPSHOT_DIGEST", "") or ""),
            str(getattr(settings, "BOXD_MACHINE_NAME_PREFIX", "futureagi-") or ""),
            str(getattr(settings, "BOXD_ORG", "") or ""),
            str(getattr(settings, "BOXD_REGION", "") or ""),
        )
    return (
        name,
        DaytonaSandboxRuntimeProvider,
        str(getattr(settings, "DAYTONA_API_KEY", "") or ""),
        str(getattr(settings, "ALK_DAYTONA_SNAPSHOT", "") or ""),
        str(getattr(settings, "ALK_DAYTONA_DOCKERFILE", "") or ""),
        str(getattr(settings, "ALK_DAYTONA_SNAPSHOT_DIGEST", "") or ""),
        getattr(settings, "DAYTONA_API_URL", None),
        getattr(settings, "DAYTONA_TARGET", None),
        getattr(settings, "DAYTONA_ORGANIZATION_ID", None),
    )


def get_sandbox_provider() -> SandboxRuntimeProvider:
    name = sandbox_provider_name()
    key = _provider_cache_key(name)
    with _PROVIDER_CACHE_LOCK:
        cached = _PROVIDER_CACHE.get(key)
    if cached is not None:
        return cached
    # Built outside the lock: construction can import the SDK. A failed build
    # (missing SDK or settings) raises and is never cached.
    provider: SandboxRuntimeProvider
    if name == "e2b":
        provider = E2BSandboxRuntimeProvider()
    elif name == "boxd":
        provider = BoxdSandboxRuntimeProvider()
    else:
        provider = DaytonaSandboxRuntimeProvider()
    with _PROVIDER_CACHE_LOCK:
        return _PROVIDER_CACHE.setdefault(key, provider)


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


_HOSTED_RUN_PROVIDERS = frozenset({"e2b", "daytona"})
_NON_PUBLIC_HOST_SUFFIXES = (".localhost", ".localdomain", ".local", ".internal")
_EXECUTION_MARGIN_SECONDS = 180


def _setting_or_env(name: str) -> str:
    return str(os.environ.get(name) or getattr(settings, name, "") or "").strip()


def _parse_int(value: Any) -> int | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str):
        stripped = value.strip()
        if not stripped:
            return None
        try:
            return int(stripped)
        except ValueError:
            return None
    return None


def _http_url_valid(raw_url: str) -> bool:
    if any(character.isspace() for character in raw_url):
        return False
    try:
        parsed_url = urlsplit(raw_url)
        _ = parsed_url.port
    except ValueError:
        return False
    return parsed_url.scheme.lower() in {"http", "https"} and bool(parsed_url.hostname)


def _public_https_url_problem(raw_url: str) -> str | None:
    if not raw_url:
        return "HARNESS_PUBLIC_BASE_URL is not set (must be a public https:// URL)"
    if any(character.isspace() for character in raw_url):
        return "HARNESS_PUBLIC_BASE_URL must be a valid public https:// URL"
    try:
        parsed_url = urlsplit(raw_url)
        _ = parsed_url.port
    except ValueError:
        return "HARNESS_PUBLIC_BASE_URL must be a valid public https:// URL"
    if parsed_url.scheme.lower() != "https":
        return "HARNESS_PUBLIC_BASE_URL must use https://"
    hostname = (parsed_url.hostname or "").lower().rstrip(".")
    if not hostname:
        return "HARNESS_PUBLIC_BASE_URL must include a public hostname"
    if hostname == "localhost" or hostname.endswith(_NON_PUBLIC_HOST_SUFFIXES):
        return (
            "HARNESS_PUBLIC_BASE_URL must be a public https:// URL, "
            "not localhost or an internal host"
        )
    try:
        address = ipaddress.ip_address(hostname)
    except ValueError:
        if "." not in hostname:
            return (
                "HARNESS_PUBLIC_BASE_URL must be a public https:// URL "
                "with a routable domain name"
            )
        return None
    if (
        address.is_loopback
        or address.is_private
        or address.is_link_local
        or address.is_unspecified
        or address.is_multicast
        or address.is_reserved
    ):
        return (
            "HARNESS_PUBLIC_BASE_URL must be a public https:// URL, "
            "not a localhost or private IP address"
        )
    return None


def _e2b_hosted_run_problems(problems: list[str]) -> None:
    if not str(getattr(settings, "E2B_API_KEY", "") or "").strip():
        problems.append("E2B_API_KEY is not set")

    template_reference = str(
        getattr(settings, "ALK_E2B_TEMPLATE_REFERENCE", "") or ""
    ).strip()
    reference_build_id = ""
    if not template_reference:
        problems.append(
            "ALK_E2B_TEMPLATE_REFERENCE is not set (expected 'alias:build-id')"
        )
    else:
        template_alias, separator, parsed_build_id = template_reference.partition(":")
        if (
            not separator
            or not template_alias
            or not parsed_build_id
            or ":" in parsed_build_id
            or any(character.isspace() for character in template_reference)
        ):
            problems.append(
                "ALK_E2B_TEMPLATE_REFERENCE must use 'alias:build-id' format"
            )
        else:
            reference_build_id = parsed_build_id

    template_build_id = str(
        getattr(settings, "ALK_E2B_TEMPLATE_BUILD_ID", "") or ""
    ).strip()
    if not template_build_id:
        problems.append("ALK_E2B_TEMPLATE_BUILD_ID is not set")
    elif reference_build_id and template_build_id != reference_build_id:
        problems.append(
            f"ALK_E2B_TEMPLATE_BUILD_ID ({template_build_id!r}) must equal the "
            f"build id in ALK_E2B_TEMPLATE_REFERENCE ({reference_build_id!r})"
        )

    template_disk_gb = _parse_int(getattr(settings, "ALK_E2B_TEMPLATE_DISK_GB", None))
    if template_disk_gb is None or template_disk_gb <= 0:
        problems.append(
            "ALK_E2B_TEMPLATE_DISK_GB must be a positive integer matching "
            "the E2B template's disk in GiB"
        )
    else:
        profiles = getattr(settings, "HARNESS_RESOURCE_PROFILES", ()) or ()
        if isinstance(profiles, (list, tuple)):
            for profile in profiles:
                if not isinstance(profile, Mapping):
                    continue
                profile_name = str(profile.get("snapshot_name") or "").strip()
                profile_digest = str(profile.get("snapshot_digest") or "").strip()
                matches_template = (
                    (not profile_name and not profile_digest)
                    or (bool(profile_name) and profile_name == template_reference)
                    or (bool(profile_digest) and profile_digest == template_build_id)
                )
                if not matches_template:
                    continue
                profile_disk_gb = _parse_int(profile.get("disk_gb"))
                if profile_disk_gb is not None and profile_disk_gb != template_disk_gb:
                    problems.append(
                        f"ALK_E2B_TEMPLATE_DISK_GB ({template_disk_gb}) must equal "
                        f"the template's disk ({profile_disk_gb} GiB in "
                        "HARNESS_RESOURCE_PROFILES)"
                    )
                    break

    max_ttl_seconds = _parse_int(getattr(settings, "ALK_E2B_MAX_TTL_SECONDS", 0))
    has_valid_max_ttl = max_ttl_seconds is not None and max_ttl_seconds > 0
    if not has_valid_max_ttl:
        problems.append("ALK_E2B_MAX_TTL_SECONDS must be a positive integer above 0")

    authoring_timeout_seconds = _parse_int(
        getattr(settings, "ALK_HOSTED_AUTHORING_TIMEOUT", 3900)
    )
    if authoring_timeout_seconds is None or authoring_timeout_seconds < 0:
        problems.append("ALK_HOSTED_AUTHORING_TIMEOUT must be a non-negative integer")
    elif (
        max_ttl_seconds is not None
        and max_ttl_seconds > 0
        and max_ttl_seconds < authoring_timeout_seconds
    ):
        problems.append(
            f"ALK_E2B_MAX_TTL_SECONDS ({max_ttl_seconds}) must be at least "
            f"ALK_HOSTED_AUTHORING_TIMEOUT ({authoring_timeout_seconds})"
        )

    sandbox_ttl_seconds = _parse_int(
        getattr(settings, "ALK_HOSTED_SANDBOX_TTL_SECONDS", 7200)
    )
    if sandbox_ttl_seconds is None or sandbox_ttl_seconds < 0:
        problems.append("ALK_HOSTED_SANDBOX_TTL_SECONDS must be a non-negative integer")
    elif (
        max_ttl_seconds is not None
        and max_ttl_seconds > 0
        and max_ttl_seconds < sandbox_ttl_seconds
    ):
        problems.append(
            f"ALK_E2B_MAX_TTL_SECONDS ({max_ttl_seconds}) must be at least "
            f"ALK_HOSTED_SANDBOX_TTL_SECONDS ({sandbox_ttl_seconds})"
        )

    authoring_duration_seconds = _parse_int(
        getattr(settings, "ALK_HOSTED_AUTHORING_MAX_DURATION_SECONDS", 3600)
    )
    if authoring_duration_seconds is None or authoring_duration_seconds < 0:
        problems.append(
            "ALK_HOSTED_AUTHORING_MAX_DURATION_SECONDS must be a non-negative integer"
        )
    elif max_ttl_seconds is not None and max_ttl_seconds > 0:
        if max_ttl_seconds < authoring_duration_seconds:
            problems.append(
                f"ALK_E2B_MAX_TTL_SECONDS ({max_ttl_seconds}) must be at least "
                f"ALK_HOSTED_AUTHORING_MAX_DURATION_SECONDS ({authoring_duration_seconds})"
            )
        elif max_ttl_seconds - authoring_duration_seconds < _EXECUTION_MARGIN_SECONDS:
            problems.append(
                f"ALK_E2B_MAX_TTL_SECONDS ({max_ttl_seconds}) minus "
                f"ALK_HOSTED_AUTHORING_MAX_DURATION_SECONDS ({authoring_duration_seconds}) "
                f"leaves less than {_EXECUTION_MARGIN_SECONDS} seconds for execution"
            )


def hosted_run_problems() -> list[str]:
    """Return every configuration problem that would block hosted runs, named by variable."""
    problems: list[str] = []
    provider = (
        str(getattr(settings, "HOSTED_SANDBOX_PROVIDER", "") or "").strip().lower()
    )
    if provider not in _HOSTED_RUN_PROVIDERS:
        if not provider:
            problems.append(
                "HOSTED_SANDBOX_PROVIDER is not set (must be 'e2b' or 'daytona')"
            )
        else:
            problems.append(
                f"HOSTED_SANDBOX_PROVIDER must be 'e2b' or 'daytona' (got {provider!r})"
            )
    elif provider == "e2b":
        _e2b_hosted_run_problems(problems)
    else:
        if not str(getattr(settings, "DAYTONA_API_KEY", "") or "").strip():
            problems.append("DAYTONA_API_KEY is not set")
        if not (
            str(getattr(settings, "ALK_DAYTONA_SNAPSHOT", "") or "").strip()
            or str(getattr(settings, "ALK_DAYTONA_DOCKERFILE", "") or "").strip()
        ):
            problems.append(
                "ALK_DAYTONA_SNAPSHOT or ALK_DAYTONA_DOCKERFILE must be set"
            )

    if not _setting_or_env("AGENTCC_HARNESS_API_KEY"):
        problems.append("AGENTCC_HARNESS_API_KEY is not set")

    agentcc_base_url = _setting_or_env(
        "ALK_HOSTED_AGENTCC_BASE_URL"
    ) or _setting_or_env("AGENTCC_BASE_URL")
    if not agentcc_base_url:
        problems.append("AGENTCC_BASE_URL is not set")
    elif not _http_url_valid(agentcc_base_url):
        problems.append("AGENTCC_BASE_URL must be a valid http:// or https:// URL")

    public_base_url_problem = _public_https_url_problem(
        str(getattr(settings, "HARNESS_PUBLIC_BASE_URL", "") or "").strip()
    )
    if public_base_url_problem:
        problems.append(public_base_url_problem)

    if str(getattr(settings, "ALK_HOSTED_SOURCE_OVERLAY", "") or "").strip():
        problems.append("ALK_HOSTED_SOURCE_OVERLAY must be empty for hosted runs")

    return problems
