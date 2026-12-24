"""Unified Environment Catalogue service.

Single source of truth combining registered environment releases (via `list_releases`) and
organization/workspace-scoped external links (`HarnessCatalogueExternalEntry`), enriched with
org-scoped DB-aggregated usage and interest counts. Pure typed, HTTP-free business logic.
"""

from __future__ import annotations

import ipaddress
import re
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from typing import Any
from urllib.parse import urlsplit

import structlog
from django.conf import settings
from django.db import IntegrityError, transaction
from django.db.models import Count, F, Q

from omega_hub.permissions import is_maintainer
from simulate.models import (
    EnvHubVersion,
    HarnessAgentBinding,
    HarnessCatalogueExternalEntry,
    HarnessCatalogueInterest,
    HarnessEnvironmentRelease,
)
from simulate.selectors.env_hub import (
    COMMUNITY_PUBLISHER_Q,
    DEFERRED_LIST_FIELDS,
    is_certified_hub_version,
    is_official_hub_version,
    is_public_version,
    private_latest_versions,
    public_versions,
)
from simulate.services.env_hub.publishing import (
    OFFICIAL_PUBLISHER_HANDLE,
    EnvHubPublishError,
    official_hub_name,
)
from simulate.services.harness_releases import (
    base_suite_of as _base_suite_of,
)
from simulate.services.harness_releases import (
    list_releases,
)
from simulate.services.hosted_harness import HostedHarnessError

logger = structlog.get_logger(__name__)

class CatalogueSourceKind(StrEnum):
    FUTUREAGI = "futureagi"
    PUBLIC_BENCHMARK = "public_benchmark"
    OPEN_ENVIRONMENTS = "open_environments"
    ORGANIZATION = "organization"
    COMMUNITY = "community"


SOURCE_LABELS: dict[str, str] = {
    CatalogueSourceKind.FUTUREAGI.value: "Future AGI",
    CatalogueSourceKind.PUBLIC_BENCHMARK.value: "Public benchmark",
    CatalogueSourceKind.OPEN_ENVIRONMENTS.value: "Open environments",
    CatalogueSourceKind.ORGANIZATION.value: "Organization",
    CatalogueSourceKind.COMMUNITY.value: "Community",
}

SUPPORT_LABELS: dict[str, str] = {
    "ready_to_run": "Ready to run",
    "checks_pending": "Checks pending",
    "discovered_unsupported": "Discovered · Unsupported",
}

RL_ACCESS_LABELS: dict[str, str] = {
    "rl_ready": "RL ready",
    "eval_only": "Eval only",
    "not_runnable": "Not runnable",
}

RELEASE_STATUS_LABELS: dict[str, str] = {
    "locked": "Locked release",
    "preview": "Preview",
    "unreleased": "Unreleased",
}

AGENT_TYPE_LABELS: dict[str, str] = {
    "voice": "Voice",
    "chat": "Chat",
    "coding": "Coding",
    "browser": "Browser",
    "mcp": "MCP",
}

TASK_TYPE_LABELS: dict[str, str] = {
    "customer_support": "Customer support",
    "scheduling": "Scheduling",
    "transactions_billing": "Transactions & billing",
    "knowledge_search": "Knowledge search",
    "claims_intake": "Claims & intake",
    "operations_logistics": "Operations & logistics",
    "coding_terminal": "Coding & terminal",
    "hr_it_ops": "HR & IT operations",
    "sales_crm": "Sales & CRM",
}

CATEGORY_LABELS: dict[str, str] = {
    "banking": "Banking",
    "healthcare": "Healthcare",
    "retail": "Retail",
    "travel": "Travel",
    "insurance": "Insurance",
    "logistics": "Logistics",
    "hr": "HR",
    "it_ops": "IT operations",
    "sales": "Sales",
    "software": "Software",
    "saas": "SaaS",
    "knowledge": "Knowledge",
    "legal": "Legal",
    "energy": "Energy",
    "safety": "Safety",
    "education": "Education",
    "general": "General",
}

SPLIT_LABELS: dict[str, str] = {
    "train": "Train",
    "validation": "Validation",
    "test": "Test",
}

SORT_OPTIONS: tuple[str, ...] = ("most_used", "name", "tasks", "recent")

MAX_EXTERNAL_ENTRIES_PER_WORKSPACE = 200
MAX_COMMUNITY_CATALOGUE_ENTRIES = 200

_ALLOWED_EXTERNAL_HOSTS = frozenset(
    {"openreward.ai", "www.openreward.ai", "github.com", "www.github.com"}
)
_RESERVED_OPENREWARD_PAGES = frozenset(
    {"login", "signup", "pricing", "about", "settings", "docs"}
)
_RESERVED_GITHUB_OWNERS = frozenset(
    {
        "about",
        "contact",
        "enterprise",
        "explore",
        "features",
        "issues",
        "join",
        "login",
        "marketplace",
        "notifications",
        "orgs",
        "pricing",
        "pulls",
        "search",
        "security",
        "settings",
        "signup",
        "site",
        "sponsors",
        "topics",
        "trending",
    }
)
_GITHUB_SEGMENT_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9._-]{0,99})$")
_OPENREWARD_SEGMENT_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9._-]{0,127})$")
_NORMALIZE_NAME_RE = re.compile(r"[^a-z0-9]+")

_EXTERNAL_LINK_SUPPORT_NOTE = "Added by link. We haven't read or tested an adapter for it yet, so it can't run here."


class _HubCatalogueKey(StrEnum):
    AGENT_TYPE = "agent_type"
    TASK_TYPE = "task_type"
    CATEGORY = "category"


class _HubAgentType(StrEnum):
    VOICE = "voice"
    CHAT = "chat"
    CODING = "coding"
    BROWSER = "browser"
    MCP = "mcp"


class _HubModality(StrEnum):
    AUDIO = "audio"
    VOICE = "voice"
    CODING = "coding"
    BROWSER = "browser"
    DESKTOP = "desktop"
    MCP = "mcp"
    TEXT = "text"
    CHAT = "chat"


class _HubTaskType(StrEnum):
    CUSTOMER_SUPPORT = "customer_support"
    SCHEDULING = "scheduling"
    TRANSACTIONS_BILLING = "transactions_billing"
    KNOWLEDGE_SEARCH = "knowledge_search"
    CLAIMS_INTAKE = "claims_intake"
    OPERATIONS_LOGISTICS = "operations_logistics"
    CODING_TERMINAL = "coding_terminal"
    HR_IT_OPS = "hr_it_ops"
    SALES_CRM = "sales_crm"


class _HubDomain(StrEnum):
    BANKING = "banking"
    HEALTHCARE = "healthcare"
    RETAIL = "retail"
    INSURANCE = "insurance"
    LOGISTICS = "logistics"
    HR = "hr"
    IT_OPS = "it_ops"
    SALES = "sales"
    SOFTWARE = "software"
    SAAS = "saas"
    KNOWLEDGE = "knowledge"
    GENERAL = "general"


class _SchedulingSignal(StrEnum):
    SCHEDULING = "scheduling"
    APPOINTMENT = "appointment"


_MODALITY_AGENT_TYPE_PRIORITY: tuple[tuple[frozenset[str], _HubAgentType], ...] = (
    (
        frozenset({_HubModality.AUDIO.value, _HubModality.VOICE.value}),
        _HubAgentType.VOICE,
    ),
    (frozenset({_HubModality.CODING.value}), _HubAgentType.CODING),
    (
        frozenset({_HubModality.BROWSER.value, _HubModality.DESKTOP.value}),
        _HubAgentType.BROWSER,
    ),
    (frozenset({_HubModality.MCP.value}), _HubAgentType.MCP),
    (
        frozenset({_HubModality.TEXT.value, _HubModality.CHAT.value}),
        _HubAgentType.CHAT,
    ),
)

_SCHEDULING_DOMAINS: frozenset[str] = frozenset(
    {_HubDomain.HEALTHCARE.value, _HubDomain.GENERAL.value}
)

_SCHEDULING_SIGNALS: tuple[_SchedulingSignal, ...] = (
    _SchedulingSignal.SCHEDULING,
    _SchedulingSignal.APPOINTMENT,
)

_DOMAIN_TASK_TYPE: Mapping[str, _HubTaskType] = {
    _HubDomain.RETAIL.value: _HubTaskType.CUSTOMER_SUPPORT,
    _HubDomain.BANKING.value: _HubTaskType.TRANSACTIONS_BILLING,
    _HubDomain.SAAS.value: _HubTaskType.TRANSACTIONS_BILLING,
    _HubDomain.HR.value: _HubTaskType.HR_IT_OPS,
    _HubDomain.IT_OPS.value: _HubTaskType.HR_IT_OPS,
    _HubDomain.KNOWLEDGE.value: _HubTaskType.KNOWLEDGE_SEARCH,
    _HubDomain.SALES.value: _HubTaskType.SALES_CRM,
    _HubDomain.INSURANCE.value: _HubTaskType.CLAIMS_INTAKE,
    _HubDomain.LOGISTICS.value: _HubTaskType.OPERATIONS_LOGISTICS,
    _HubDomain.SOFTWARE.value: _HubTaskType.CODING_TERMINAL,
}


@dataclass(frozen=True, slots=True)
class _HubReleaseMetadata:
    agent_type: str | None = None
    task_type: str | None = None
    category: str | None = None
    license_spdx: str | None = None
    license_notice: str = ""


@dataclass(frozen=True, slots=True)
class _HubVersionLookup:
    by_release_id: Mapping[str, EnvHubVersion]
    by_official_digest: Mapping[str, EnvHubVersion]
    by_digest: Mapping[str, EnvHubVersion]
    by_official_name: Mapping[str, EnvHubVersion]


@dataclass(frozen=True, slots=True)
class _PrivateHubLookup:
    by_release_id: Mapping[str, EnvHubVersion]
    by_digest: Mapping[str, EnvHubVersion]
    versions: tuple[EnvHubVersion, ...]


def _community_hub_enabled(*, private_registry_enabled: bool) -> bool:
    return bool(
        private_registry_enabled
        and getattr(settings, "ENV_HUB_PUBLIC_PUBLISH", False)
    )


def _catalogue_features(*, private_registry_enabled: bool) -> dict[str, bool]:
    return {
        "private_registry": bool(private_registry_enabled),
        "community_hub": _community_hub_enabled(
            private_registry_enabled=private_registry_enabled
        ),
    }


def _can_fork_hub_version(
    hub_version: EnvHubVersion | None,
    organization: Any,
    *,
    private_registry_enabled: bool,
) -> bool:
    if not private_registry_enabled or hub_version is None:
        return False
    if hub_version.byo_only or hub_version.environment_release_id is None:
        return False
    entry = hub_version.entry
    publisher = entry.publisher
    same_org = organization is not None and (
        entry.owner_org_id == organization.id
        or publisher.owner_org_id == organization.id
    )
    if same_org:
        return bool(
            hub_version.suite_release_id is not None
            or hub_version.public_suite_release_id is not None
        )
    if hub_version.public_suite_release_id is None:
        return False
    splits = hub_version.split_counts
    if isinstance(splits, Mapping) and "train" in splits:
        raw_train = splits.get("train")
        if (
            not isinstance(raw_train, bool)
            and isinstance(raw_train, int)
            and raw_train == 0
        ):
            return False
    return True


def _hub_drawer_fields(
    hub_version: EnvHubVersion | None,
    organization: Any,
    *,
    private_registry_enabled: bool,
    community_hub_enabled: bool = False,
    user_is_maintainer: bool = False,
) -> dict[str, Any]:
    if not private_registry_enabled or hub_version is None:
        return {
            "hub_ref": None,
            "hub_handle": None,
            "hub_name": None,
            "hub_version": None,
            "can_fork": False,
            "can_moderate": False,
            "can_report": False,
        }
    entry = hub_version.entry
    publisher = entry.publisher
    is_public = is_public_version(hub_version)
    return {
        "hub_ref": f"@{publisher.handle}/{entry.name}",
        "hub_handle": publisher.handle,
        "hub_name": entry.name,
        "hub_version": hub_version.version,
        "can_fork": _can_fork_hub_version(
            hub_version,
            organization,
            private_registry_enabled=private_registry_enabled,
        ),
        "can_moderate": bool(
            community_hub_enabled and user_is_maintainer and is_public
        ),
        "can_report": bool(community_hub_enabled and is_public),
    }


def _official_hub_name_or_none(raw_name: str) -> str | None:
    normalized = _normalize_name(raw_name)
    if not normalized:
        return None
    try:
        return official_hub_name(normalized)
    except EnvHubPublishError:
        return None


def _agent_type_from_modalities(modalities: object) -> str | None:
    if not isinstance(modalities, (list, tuple)):
        return None
    normalized = {
        item.strip().lower() for item in modalities if isinstance(item, str)
    }
    for modality_set, agent_type in _MODALITY_AGENT_TYPE_PRIORITY:
        if normalized & modality_set:
            return agent_type.value
    return None


def _task_type_from_hub_row(
    hub_version: EnvHubVersion,
    *,
    agent_type: str | None,
    domain: str,
) -> str | None:
    entry_text = (
        f"{hub_version.entry.title or ''} {hub_version.entry.summary or ''}"
    ).lower()
    if any(signal.value in entry_text for signal in _SCHEDULING_SIGNALS) or (
        agent_type == _HubAgentType.VOICE.value and domain in _SCHEDULING_DOMAINS
    ):
        return _HubTaskType.SCHEDULING.value

    mapped_task_type = _DOMAIN_TASK_TYPE.get(domain)
    if mapped_task_type is not None:
        return mapped_task_type.value

    if agent_type == _HubAgentType.CODING.value:
        return _HubTaskType.CODING_TERMINAL.value

    return None


def _hub_metadata_for_version(
    hub_version: EnvHubVersion | None,
) -> _HubReleaseMetadata:
    if hub_version is None:
        return _HubReleaseMetadata()

    raw_agent_type = _agent_type_from_modalities(hub_version.modalities)
    agent_type = raw_agent_type if raw_agent_type in AGENT_TYPE_LABELS else None

    normalized_domain = (hub_version.domain or "").strip().lower()
    category = normalized_domain if normalized_domain in CATEGORY_LABELS else None

    raw_task_type = _task_type_from_hub_row(
        hub_version,
        agent_type=agent_type,
        domain=normalized_domain,
    )
    task_type = raw_task_type if raw_task_type in TASK_TYPE_LABELS else None

    license_spdx = (hub_version.license_spdx or "").strip() or None
    license_notice = (hub_version.license_notice or "").strip()

    return _HubReleaseMetadata(
        agent_type=agent_type,
        task_type=task_type,
        category=category,
        license_spdx=license_spdx,
        license_notice=license_notice,
    )


def _hub_versions_for_releases(
    releases: Sequence[Mapping[str, Any]],
) -> _HubVersionLookup:
    if not releases:
        return _HubVersionLookup({}, {}, {}, {})

    release_ids = [item["id"] for item in releases if item.get("id")]
    release_digests = [
        str(item["digest"]) for item in releases if item.get("digest")
    ]
    official_names = [
        hub_name
        for item in releases
        if item.get("system")
        and (hub_name := _official_hub_name_or_none(str(item.get("name") or "")))
        is not None
    ]

    lookup_filter = Q()
    if release_ids:
        lookup_filter |= Q(environment_release_id__in=release_ids)
    if release_digests:
        lookup_filter |= Q(environment_digest__in=release_digests)
    if official_names:
        lookup_filter |= Q(
            entry__publisher__handle=OFFICIAL_PUBLISHER_HANDLE,
            entry__name__in=official_names,
            entry__latest_version_id=F("id"),
        )
    if not lookup_filter:
        return _HubVersionLookup({}, {}, {}, {})

    versions = (
        public_versions()
        .defer(*DEFERRED_LIST_FIELDS)
        .filter(lookup_filter, yanked_at__isnull=True)
        .order_by("-semver_key", "-published_at", "-id")
    )

    by_release_id: dict[str, EnvHubVersion] = {}
    by_official_digest: dict[str, EnvHubVersion] = {}
    by_digest: dict[str, EnvHubVersion] = {}
    by_official_name: dict[str, EnvHubVersion] = {}
    for hub_version in versions:
        is_official = is_official_hub_version(hub_version)
        if hub_version.environment_release_id is not None:
            by_release_id.setdefault(
                str(hub_version.environment_release_id), hub_version
            )
        if hub_version.environment_digest:
            if is_official:
                by_official_digest.setdefault(
                    hub_version.environment_digest, hub_version
                )
            by_digest.setdefault(hub_version.environment_digest, hub_version)
        if is_official and hub_version.entry.latest_version_id == hub_version.id:
            by_official_name.setdefault(hub_version.entry.name, hub_version)

    return _HubVersionLookup(
        by_release_id=by_release_id,
        by_official_digest=by_official_digest,
        by_digest=by_digest,
        by_official_name=by_official_name,
    )


def _community_hub_versions(
    *, limit: int | None = None
) -> tuple[EnvHubVersion, ...]:
    resolved_limit = MAX_COMMUNITY_CATALOGUE_ENTRIES if limit is None else limit
    return tuple(
        public_versions()
        .defer(*DEFERRED_LIST_FIELDS)
        .filter(
            COMMUNITY_PUBLISHER_Q,
            entry__latest_version_id=F("id"),
            yanked_at__isnull=True,
        )
        .order_by("-published_at", "-semver_key", "-id")[:resolved_limit]
    )


def _private_hub_versions_for_scope(
    organization: Any,
    workspace: Any,
) -> _PrivateHubLookup:
    versions = tuple(
        private_latest_versions(organization, workspace, include_preview=False)
    )
    by_release_id: dict[str, EnvHubVersion] = {}
    by_digest: dict[str, EnvHubVersion] = {}
    for hub_version in versions:
        if hub_version.environment_release_id is not None:
            by_release_id.setdefault(
                str(hub_version.environment_release_id), hub_version
            )
        if hub_version.environment_digest:
            by_digest.setdefault(hub_version.environment_digest, hub_version)
    return _PrivateHubLookup(
        by_release_id=by_release_id,
        by_digest=by_digest,
        versions=versions,
    )


def _resolve_private_hub_version(
    release: Mapping[str, Any],
    private_lookup: _PrivateHubLookup,
) -> EnvHubVersion | None:
    if bool(release.get("system")):
        return None
    release_id = str(release.get("id") or "")
    if release_id and release_id in private_lookup.by_release_id:
        return private_lookup.by_release_id[release_id]
    digest = str(release.get("digest") or "")
    if digest and digest in private_lookup.by_digest:
        return private_lookup.by_digest[digest]
    return None


def _resolve_release_for_private_hub_version(
    private_version: EnvHubVersion,
    *,
    org_releases_by_id: Mapping[str, dict[str, Any]],
    org_releases_by_digest: Mapping[str, dict[str, Any]],
) -> dict[str, Any] | None:
    if private_version.environment_release_id is not None:
        release = org_releases_by_id.get(str(private_version.environment_release_id))
        if release is not None:
            return release
    digest = private_version.environment_digest or ""
    if digest:
        return org_releases_by_digest.get(digest)
    return None


def _resolve_hub_version(
    release: Mapping[str, Any],
    hub_lookup: _HubVersionLookup,
) -> EnvHubVersion | None:
    release_id = str(release.get("id") or "")
    if release_id and release_id in hub_lookup.by_release_id:
        return hub_lookup.by_release_id[release_id]
    digest = str(release.get("digest") or "")
    if bool(release.get("system")):
        if digest and digest in hub_lookup.by_official_digest:
            return hub_lookup.by_official_digest[digest]
        hub_name = _official_hub_name_or_none(str(release.get("name") or ""))
        if hub_name is not None and hub_name in hub_lookup.by_official_name:
            return hub_lookup.by_official_name[hub_name]
    if digest and digest in hub_lookup.by_digest:
        return hub_lookup.by_digest[digest]
    return None


@dataclass(frozen=True)
class ParsedOpenEnvironmentLink:
    source_host: str
    source_url: str
    canonical_url: str
    entry_key: str
    name: str


def _normalize_name(value: str) -> str:
    return _NORMALIZE_NAME_RE.sub("_", value.strip().lower()).strip("_")


def _humanize_name(value: str) -> str:
    return value.replace("_", " ").replace("-", " ").strip().title() or value


def _url_error(code: str, message: str) -> HostedHarnessError:
    return HostedHarnessError(code, message, status_code=400)


def validate_open_environment_url(raw_url: str) -> ParsedOpenEnvironmentLink:
    """Validate and canonicalize an OpenReward or GitHub environment link purely via URL parsing.

    Never performs DNS resolution or outbound HTTP calls.
    """
    if not isinstance(raw_url, str):
        raise _url_error(
            "invalid_open_environment_url",
            "Enter an OpenReward or GitHub https:// link.",
        )

    cleaned = raw_url.strip()
    if not cleaned:
        raise _url_error(
            "invalid_open_environment_url",
            "Enter an OpenReward or GitHub https:// link.",
        )
    if len(cleaned) > 1024:
        raise _url_error(
            "invalid_open_environment_url",
            "Link must be 1024 characters or fewer.",
        )
    if "\\" in cleaned or any(ord(ch) <= 0x20 or ord(ch) == 0x7F for ch in cleaned):
        raise _url_error(
            "invalid_open_environment_url",
            "Link must be a valid https:// URL without spaces or control characters.",
        )

    parsed = urlsplit(cleaned)
    if parsed.scheme.lower() != "https":
        raise _url_error(
            "unsupported_open_environment_url",
            "Only https:// links to OpenReward or GitHub are supported.",
        )
    if parsed.username is not None or parsed.password is not None:
        raise _url_error(
            "invalid_open_environment_url",
            "Link must not contain embedded credentials.",
        )
    try:
        port = parsed.port
    except ValueError as exc:
        raise _url_error(
            "invalid_open_environment_url",
            "Link must use the standard HTTPS port.",
        ) from exc
    if port is not None and port != 443:
        raise _url_error(
            "invalid_open_environment_url",
            "Link must use the standard HTTPS port.",
        )

    hostname = parsed.hostname
    if not hostname:
        raise _url_error(
            "unsupported_open_environment_url",
            "Only OpenReward (openreward.ai) and GitHub (github.com) environment links are supported.",
        )

    host = hostname.lower().rstrip(".")
    try:
        ipaddress.ip_address(host)
    except ValueError:
        pass
    else:
        raise _url_error(
            "unsupported_open_environment_url",
            "Only OpenReward (openreward.ai) and GitHub (github.com) environment links are supported.",
        )

    if host not in _ALLOWED_EXTERNAL_HOSTS:
        raise _url_error(
            "unsupported_open_environment_url",
            "Only OpenReward (openreward.ai) and GitHub (github.com) environment links are supported.",
        )

    raw_parts = parsed.path.split("/")
    if any(part in {".", ".."} for part in raw_parts):
        raise _url_error(
            "invalid_open_environment_url",
            "Link path must not contain relative traversal segments.",
        )
    segments = [part for part in raw_parts if part]

    if host in {"github.com", "www.github.com"}:
        if len(segments) < 2:
            raise _url_error(
                "invalid_open_environment_url",
                "Link must point to a specific GitHub repository (github.com/owner/repo) or OpenReward environment.",
            )
        owner = segments[0]
        repo = segments[1].removesuffix(".git")
        if (
            not _GITHUB_SEGMENT_RE.fullmatch(owner)
            or not _GITHUB_SEGMENT_RE.fullmatch(repo)
            or owner in {".", ".."}
            or repo in {".", ".."}
            or owner.lower() in _RESERVED_GITHUB_OWNERS
        ):
            raise _url_error(
                "invalid_open_environment_url",
                "Link must point to a specific GitHub repository (github.com/owner/repo) or OpenReward environment.",
            )
        owner_lower = owner.lower()
        repo_lower = repo.lower()
        canonical_url = f"https://github.com/{owner_lower}/{repo_lower}"
        name = f"{owner}/{repo}"
        entry_key = f"ext:github/{owner_lower}/{repo_lower}"
        source_host = HarnessCatalogueExternalEntry.SourceHost.GITHUB
    else:
        if len(segments) < 1:
            raise _url_error(
                "invalid_open_environment_url",
                "Link must point to a specific GitHub repository (github.com/owner/repo) or OpenReward environment.",
            )
        if segments[0].lower() in _RESERVED_OPENREWARD_PAGES:
            raise _url_error(
                "invalid_open_environment_url",
                "Link must point to a specific GitHub repository (github.com/owner/repo) or OpenReward environment.",
            )
        if any(
            not _OPENREWARD_SEGMENT_RE.fullmatch(segment) or segment in {".", ".."}
            for segment in segments
        ):
            raise _url_error(
                "invalid_open_environment_url",
                "Link must point to a specific GitHub repository (github.com/owner/repo) or OpenReward environment.",
            )
        lowered_path = "/".join(seg.lower() for seg in segments)
        canonical_url = f"https://openreward.ai/{lowered_path}"
        name = segments[-1]
        entry_key = f"ext:openreward/{lowered_path}"
        source_host = HarnessCatalogueExternalEntry.SourceHost.OPENREWARD

    if len(canonical_url) > 1024 or len(entry_key) > 255 or len(name) > 255:
        raise _url_error(
            "invalid_open_environment_url",
            "Link path is too long.",
        )

    return ParsedOpenEnvironmentLink(
        source_host=source_host,
        source_url=cleaned,
        canonical_url=canonical_url,
        entry_key=entry_key,
        name=name,
    )


def _external_entries_queryset(organization, workspace):
    where = Q(workspace=workspace)
    if workspace is None or getattr(workspace, "is_default", False):
        where |= Q(workspace__isnull=True)
    return HarnessCatalogueExternalEntry.no_workspace_objects.filter(
        where, organization=organization, deleted=False
    ).order_by("-created_at", "id")


def _usage_counts_by_digest(organization) -> dict[str, int]:
    """Single DB aggregation counting this organization's non-deleted bindings per release."""
    rows = (
        HarnessAgentBinding.no_workspace_objects.filter(
            organization=organization,
            deleted=False,
            environment__deleted=False,
        )
        .values("environment__digest")
        .annotate(usage_count=Count("id"))
    )
    return {row["environment__digest"]: int(row["usage_count"]) for row in rows}


def _interest_summary_by_key(organization, user) -> dict[str, tuple[int, bool]]:
    """Single DB aggregation for per-entry interest count and caller requested flag."""
    queryset = HarnessCatalogueInterest.no_workspace_objects.filter(
        organization=organization, deleted=False
    )
    user_id = getattr(user, "id", None)
    if user_id is not None:
        user_rows = queryset.values("entry_key").annotate(
            interest_count=Count("id"),
            user_count=Count("id", filter=Q(user_id=user_id)),
        )
        return {
            row["entry_key"]: (int(row["interest_count"]), bool(row["user_count"]))
            for row in user_rows
        }
    anon_rows = queryset.values("entry_key").annotate(interest_count=Count("id"))
    return {row["entry_key"]: (int(row["interest_count"]), False) for row in anon_rows}


def _release_source_kind(release: dict[str, Any], manifest: dict[str, Any]) -> str:
    catalogue = release.get("catalogue") or {}
    metadata = manifest.get("metadata") or {}
    raw_source = catalogue.get("source_kind") or metadata.get("source_kind")
    if raw_source in SOURCE_LABELS:
        return str(raw_source)
    if release.get("benchmark_release") or manifest.get("source") == "public_benchmark":
        return "public_benchmark"
    return "futureagi"


def _release_entry_key(release: dict[str, Any], manifest: dict[str, Any]) -> str:
    if bool(release.get("system")):
        source_kind = _release_source_kind(release, manifest)
        normalized = _normalize_name(str(release["name"]))
        return f"{source_kind}:{normalized}"
    return f"release:{release['digest']}"


def _hub_entry_key(hub_version: EnvHubVersion) -> str:
    entry = hub_version.entry
    return f"hub:{entry.publisher.handle}/{entry.name}"


def _parse_split_counts(raw_split_counts: Any) -> dict[str, int]:
    split_counts: dict[str, int] = {}
    if isinstance(raw_split_counts, Mapping):
        for split in SPLIT_LABELS:
            raw_value = raw_split_counts.get(split)
            if isinstance(raw_value, bool) or raw_value is None:
                continue
            try:
                parsed = int(raw_value)
            except (TypeError, ValueError):
                continue
            if parsed > 0:
                split_counts[split] = parsed
    return split_counts


def _derive_splits_and_rl_access(
    manifest: dict[str, Any],
    *,
    can_run: bool,
    release_lock: Mapping[str, Any] | None = None,
    trainer_splits: Mapping[str, Any] | None = None,
) -> tuple[list[str], dict[str, int], str]:
    """Read split counts from manifest, trainer-ready splits, or release lock, and derive RL access."""
    metadata = manifest.get("metadata") or {}
    catalogue = metadata.get("catalogue") or {}
    raw_split_counts = catalogue.get("split_counts") or metadata.get("split_counts")

    parsed_trainer_splits = _parse_split_counts(trainer_splits)
    split_counts = _parse_split_counts(raw_split_counts)
    if not split_counts and parsed_trainer_splits:
        split_counts = parsed_trainer_splits
    if not split_counts and isinstance(release_lock, Mapping):
        split_counts = _parse_split_counts(release_lock)

    splits = list(split_counts.keys())
    if not can_run:
        return splits, split_counts, "not_runnable"

    rl_access = "rl_ready" if parsed_trainer_splits.get("train", 0) > 0 else "eval_only"
    return splits, split_counts, rl_access


def _safe_https_url(raw: Any) -> str | None:
    """Keep only well-formed https:// URLs from sealed release manifests."""
    if not isinstance(raw, str) or not raw:
        return None
    cleaned: str = raw.strip()
    if not cleaned or len(cleaned) > 1024:
        return None
    if "\\" in cleaned or any(ord(ch) <= 0x20 or ord(ch) == 0x7F for ch in cleaned):
        return None
    parsed = urlsplit(cleaned)
    if (
        parsed.scheme.lower() != "https"
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
    ):
        return None
    return cleaned


def _splits_from_hub_version(
    hub_version: EnvHubVersion | None, *, can_run: bool
) -> tuple[list[str], dict[str, int], str]:
    raw_split_counts = hub_version.split_counts if hub_version is not None else None
    split_counts: dict[str, int] = {}
    if isinstance(raw_split_counts, Mapping):
        for split in SPLIT_LABELS:
            raw_value = raw_split_counts.get(split)
            if isinstance(raw_value, bool) or raw_value is None:
                continue
            try:
                parsed = int(raw_value)
            except (TypeError, ValueError):
                continue
            if parsed > 0:
                split_counts[split] = parsed

    if split_counts:
        splits = list(split_counts.keys())
        if can_run:
            rl_access = "rl_ready" if "train" in split_counts else "eval_only"
        else:
            rl_access = "not_runnable"
        return splits, split_counts, rl_access

    return [], {}, ("eval_only" if can_run else "not_runnable")


def _serialize_release_entry(
    release: dict[str, Any],
    *,
    organization: Any,
    created_at: datetime | None,
    manifest: dict[str, Any],
    usage_by_digest: dict[str, int],
    interest_by_key: dict[str, tuple[int, bool]],
    hub_version: EnvHubVersion | None = None,
    source_kind_override: str | None = None,
    entry_key: str | None = None,
    private_registry_enabled: bool = False,
    community_hub_enabled: bool = False,
    user_is_maintainer: bool = False,
    catalog_by_name: dict[str, dict[str, Any]] | None = None,
    catalog_by_suite_digest: dict[str, dict[str, Any]] | None = None,
    trainable_splits_by_suite_id: Mapping[str, dict[str, int]] | None = None,
) -> dict[str, Any]:
    raw_name = str(release["name"])
    hub_metadata = _hub_metadata_for_version(hub_version)
    catalogue = release.get("catalogue") or {}
    metadata = manifest.get("metadata") or {}
    is_system = bool(release.get("system"))

    benchmark_release = release.get("benchmark_release") or {}
    benchmark_name = str(
        benchmark_release.get("benchmark_name") or manifest.get("benchmark_name") or ""
    ).strip()

    source_kind = source_kind_override or _release_source_kind(release, manifest)
    raw_source_host = catalogue.get("source_host") or metadata.get("source_host")
    if raw_source_host:
        source_host = str(raw_source_host)
    elif source_kind in (
        CatalogueSourceKind.ORGANIZATION.value,
        CatalogueSourceKind.COMMUNITY.value,
    ) and hub_version is not None:
        publisher = hub_version.entry.publisher
        source_host = publisher.display_name or f"@{publisher.handle}"
    elif source_kind == CatalogueSourceKind.PUBLIC_BENCHMARK.value:
        source_host = (
            str(benchmark_release.get("upstream") or "").strip()
            or SOURCE_LABELS[source_kind]
        )
    elif not is_system:
        source_host = "Workspace"
    elif source_kind == CatalogueSourceKind.FUTUREAGI.value:
        source_host = "Future AGI"
    else:
        source_host = SOURCE_LABELS[source_kind]

    raw_source_url = catalogue.get("source_url") or metadata.get("source_url")
    source_url = _safe_https_url(raw_source_url)
    if (
        private_registry_enabled
        and source_url is None
        and hub_version is not None
        and not is_system
    ):
        source_url = _safe_https_url(hub_version.entry.publisher.website)

    suites = release.get("suites") or []
    base_suite = _base_suite_of(suites)
    tasks_count = (
        int(base_suite.get("scenario_count") or 0) if base_suite is not None else None
    )

    raw_support = catalogue.get("support_status") or metadata.get("support_status")
    if raw_support in SUPPORT_LABELS:
        support_status = str(raw_support)
    else:
        support_status = "ready_to_run" if base_suite is not None else "checks_pending"

    # Never report "ready_to_run" when there is no proved base suite backing the release.
    if base_suite is None and support_status == "ready_to_run":
        support_status = "checks_pending"

    support_note = str(
        catalogue.get("support_note") or metadata.get("support_note") or ""
    )
    can_run = bool(base_suite is not None and support_status == "ready_to_run")

    raw_release_status = catalogue.get("release_status") or metadata.get(
        "release_status"
    )
    if raw_release_status in RELEASE_STATUS_LABELS:
        release_status = str(raw_release_status)
    else:
        release_status = "locked" if can_run else "preview"

    raw_agent_type = (
        catalogue.get(_HubCatalogueKey.AGENT_TYPE.value)
        or metadata.get(_HubCatalogueKey.AGENT_TYPE.value)
        or catalogue.get("channel")
    )
    if hub_metadata.agent_type is not None:
        agent_type: str | None = hub_metadata.agent_type
    elif raw_agent_type in AGENT_TYPE_LABELS:
        agent_type = str(raw_agent_type)
    else:
        agent_type = _HubAgentType.CHAT.value

    raw_task_type = catalogue.get(_HubCatalogueKey.TASK_TYPE.value) or metadata.get(
        _HubCatalogueKey.TASK_TYPE.value
    )
    if hub_metadata.task_type is not None:
        task_type: str | None = hub_metadata.task_type
    elif raw_task_type in TASK_TYPE_LABELS:
        task_type = str(raw_task_type)
    else:
        task_type = None

    raw_category = catalogue.get(_HubCatalogueKey.CATEGORY.value) or metadata.get(
        _HubCatalogueKey.CATEGORY.value
    )
    if hub_metadata.category is not None:
        category: str | None = hub_metadata.category
    elif raw_category in CATEGORY_LABELS:
        category = str(raw_category)
    else:
        category = "general"

    version = metadata.get("version") or manifest.get("version")
    if version:
        release_version = str(version)
    elif private_registry_enabled and hub_version is not None and not is_system:
        release_version = hub_version.version
    else:
        release_version = str(release["digest"]).removeprefix("sha256:")[:12]

    resolved_entry_key = entry_key or _release_entry_key(release, manifest)
    interest_count, user_requested = interest_by_key.get(
        resolved_entry_key, (0, False)
    )

    is_private_org_entry = (
        private_registry_enabled
        and source_kind == CatalogueSourceKind.ORGANIZATION.value
        and not is_system
    )
    derived_from = release.get("derived_from") or None
    if is_private_org_entry and hub_version is not None and hub_version.entry.title:
        title = hub_version.entry.title
    elif derived_from:
        source_title = str(
            derived_from.get("title")
            or _humanize_name(str(derived_from.get("name") or ""))
        )
        title = f"{source_title} · copy"
    elif catalogue.get("title"):
        title = str(catalogue["title"])
    elif (
        private_registry_enabled
        and hub_version is not None
        and not is_system
        and hub_version.entry.title
    ):
        title = hub_version.entry.title
    else:
        title = str(benchmark_name or _humanize_name(raw_name))
    if (
        is_private_org_entry
        and hub_version is not None
        and hub_version.entry.summary
    ):
        summary = hub_version.entry.summary
    else:
        summary = str(catalogue.get("summary") or "")
        if (
            private_registry_enabled
            and not summary
            and hub_version is not None
            and not is_system
            and hub_version.entry.summary
        ):
            summary = hub_version.entry.summary
    if not summary and benchmark_release:
        grader_label = str(benchmark_release.get("grader_label") or "").strip()
        if grader_label:
            summary = f"Locked public benchmark · scored by {grader_label}"
    description = str(catalogue.get("description") or summary)

    from simulate.services import rl_catalog_seed

    base_suite_digest = (
        str(base_suite.get("digest") or "") if base_suite is not None else ""
    )
    catalog_meta = rl_catalog_seed.lookup_catalog_metadata(
        name=raw_name,
        suite_digest=base_suite_digest or None,
        is_system=is_system,
        by_name=catalog_by_name,
        by_suite_digest=catalog_by_suite_digest,
    )
    if catalog_meta is None and benchmark_release:
        bench_spdx = str(benchmark_release.get("license") or "").strip()
        if bench_spdx:
            # Never infer commercial_use=True from a bare SPDX string without the catalog legal gate.
            catalog_meta = {
                "license_spdx": bench_spdx,
                "license_label": None,
                "commercial_use": None,
                "backed_task_count": tasks_count,
                "upstream_total_tasks": benchmark_release.get("upstream_total_tasks"),
                "evaluation_only": bool(benchmark_release.get("test_only", False)),
                "domain": benchmark_release.get("domain") or None,
                "module": None,
                "attribution": None,
            }

    release_lock = base_suite.get("lock") if base_suite is not None else None
    base_suite_id = str(base_suite.get("id") or "") if base_suite is not None else ""
    trainer_splits = (
        trainable_splits_by_suite_id.get(base_suite_id)
        if base_suite_id and trainable_splits_by_suite_id is not None
        else None
    )
    splits, split_counts, rl_access = _derive_splits_and_rl_access(
        manifest,
        can_run=can_run,
        release_lock=release_lock,
        trainer_splits=trainer_splits,
    )
    if (
        private_registry_enabled
        and not splits
        and hub_version is not None
        and hub_version.split_counts
    ):
        splits, split_counts, rl_access = _splits_from_hub_version(
            hub_version, can_run=can_run
        )

    return {
        "id": str(release["id"]),
        "entry_key": resolved_entry_key,
        "name": title,
        "tagline": summary,
        "description": description,
        "source_kind": source_kind,
        "source_label": SOURCE_LABELS[source_kind],
        "source_host": source_host,
        "source_url": source_url,
        "agent_type": agent_type,
        "agent_type_label": AGENT_TYPE_LABELS[agent_type] if agent_type else None,
        "task_type": task_type,
        "task_type_label": TASK_TYPE_LABELS[task_type] if task_type else None,
        "category": category,
        "category_label": CATEGORY_LABELS[category] if category else None,
        "license_notice": hub_metadata.license_notice,
        "support_status": support_status,
        "support_label": SUPPORT_LABELS[support_status],
        "support_note": support_note,
        "can_run": can_run,
        "tasks_count": tasks_count,
        "splits": splits,
        "split_counts": split_counts,
        "rl_access": rl_access,
        "rl_access_label": RL_ACCESS_LABELS[rl_access],
        "release_version": release_version,
        "release_status": release_status,
        "release_status_label": RELEASE_STATUS_LABELS[release_status],
        "usage_count": usage_by_digest.get(str(release["digest"]), 0),
        "interest_count": interest_count,
        "user_requested": user_requested,
        "is_user_added": False,
        "system": is_system,
        "created_at": created_at.isoformat() if created_at is not None else None,
        "release": release,
        "license_spdx": (
            catalog_meta["license_spdx"] if catalog_meta else hub_metadata.license_spdx
        ),
        "license_label": catalog_meta["license_label"] if catalog_meta else None,
        "commercial_use": catalog_meta["commercial_use"] if catalog_meta else None,
        "backed_task_count": (
            catalog_meta["backed_task_count"] if catalog_meta else None
        ),
        "upstream_total_tasks": (
            catalog_meta["upstream_total_tasks"] if catalog_meta else None
        ),
        "evaluation_only": catalog_meta["evaluation_only"] if catalog_meta else None,
        "domain": catalog_meta["domain"] if catalog_meta else None,
        "module": catalog_meta["module"] if catalog_meta else None,
        "attribution": catalog_meta["attribution"] if catalog_meta else None,
        **_hub_drawer_fields(
            hub_version,
            organization,
            private_registry_enabled=private_registry_enabled,
            community_hub_enabled=community_hub_enabled,
            user_is_maintainer=user_is_maintainer,
        ),
    }


def _serialize_hub_entry(
    hub_version: EnvHubVersion,
    *,
    organization: Any,
    source_kind: str,
    usage_by_digest: dict[str, int],
    interest_by_key: dict[str, tuple[int, bool]],
    private_registry_enabled: bool,
    community_hub_enabled: bool = False,
    user_is_maintainer: bool = False,
) -> dict[str, Any]:
    entry = hub_version.entry
    publisher = entry.publisher
    hub_metadata = _hub_metadata_for_version(hub_version)
    agent_type = hub_metadata.agent_type or _HubAgentType.CHAT.value
    task_type = hub_metadata.task_type
    category = hub_metadata.category or _HubDomain.GENERAL.value
    entry_key = _hub_entry_key(hub_version)
    interest_count, user_requested = interest_by_key.get(entry_key, (0, False))
    splits, split_counts, rl_access = _splits_from_hub_version(
        hub_version, can_run=False
    )
    release_status = "locked" if is_certified_hub_version(hub_version) else "preview"
    created_at = hub_version.published_at or hub_version.created_at

    return {
        "id": str(hub_version.environment_release_id or hub_version.id),
        "entry_key": entry_key,
        "name": entry.title or _humanize_name(entry.name),
        "tagline": entry.summary or "",
        "description": entry.summary or "",
        "source_kind": source_kind,
        "source_label": SOURCE_LABELS[source_kind],
        "source_host": publisher.display_name or f"@{publisher.handle}",
        "source_url": _safe_https_url(publisher.website),
        "agent_type": agent_type,
        "agent_type_label": AGENT_TYPE_LABELS[agent_type],
        "task_type": task_type,
        "task_type_label": TASK_TYPE_LABELS[task_type] if task_type else None,
        "category": category,
        "category_label": CATEGORY_LABELS[category],
        "license_spdx": hub_metadata.license_spdx,
        "license_notice": hub_metadata.license_notice,
        "support_status": "checks_pending",
        "support_label": SUPPORT_LABELS["checks_pending"],
        "support_note": "",
        "can_run": False,
        "tasks_count": (
            int(hub_version.task_count) if hub_version.task_count is not None else None
        ),
        "splits": splits,
        "split_counts": split_counts,
        "rl_access": rl_access,
        "rl_access_label": RL_ACCESS_LABELS[rl_access],
        "release_version": hub_version.version,
        "release_status": release_status,
        "release_status_label": RELEASE_STATUS_LABELS[release_status],
        "usage_count": usage_by_digest.get(hub_version.environment_digest or "", 0),
        "interest_count": interest_count,
        "user_requested": user_requested,
        "is_user_added": False,
        "system": False,
        "created_at": created_at.isoformat() if created_at is not None else None,
        "release": None,
        **_hub_drawer_fields(
            hub_version,
            organization,
            private_registry_enabled=private_registry_enabled,
            community_hub_enabled=community_hub_enabled,
            user_is_maintainer=user_is_maintainer,
        ),
    }


def _serialize_external_entry(
    row: HarnessCatalogueExternalEntry,
    *,
    interest_by_key: dict[str, tuple[int, bool]],
) -> dict[str, Any]:
    interest_count, user_requested = interest_by_key.get(row.entry_key, (0, False))
    host_label = (
        "OpenReward"
        if row.source_host == HarnessCatalogueExternalEntry.SourceHost.OPENREWARD
        else "GitHub"
    )
    support_status = (
        row.support_status
        if row.support_status in SUPPORT_LABELS
        else "discovered_unsupported"
    )
    return {
        "id": str(row.id),
        "entry_key": row.entry_key,
        "name": row.name,
        "tagline": "",
        "description": "",
        "source_kind": "open_environments",
        "source_label": SOURCE_LABELS["open_environments"],
        "source_host": host_label,
        "source_url": row.canonical_url,
        "agent_type": None,
        "agent_type_label": None,
        "task_type": None,
        "task_type_label": None,
        "category": None,
        "category_label": None,
        "license_spdx": None,
        "license_notice": "",
        "support_status": support_status,
        "support_label": SUPPORT_LABELS[support_status],
        "support_note": _EXTERNAL_LINK_SUPPORT_NOTE,
        "can_run": False,
        "tasks_count": None,
        "splits": [],
        "split_counts": {},
        "rl_access": "not_runnable",
        "rl_access_label": RL_ACCESS_LABELS["not_runnable"],
        "release_version": None,
        "release_status": "unreleased",
        "release_status_label": RELEASE_STATUS_LABELS["unreleased"],
        "usage_count": 0,
        "interest_count": interest_count,
        "user_requested": user_requested,
        "is_user_added": True,
        "system": False,
        "created_at": row.created_at.isoformat() if row.created_at else None,
        "release": None,
        "hub_ref": None,
        "hub_handle": None,
        "hub_name": None,
        "hub_version": None,
        "can_fork": False,
        "can_moderate": False,
        "can_report": False,
    }


def _digest_already_seen(
    *,
    env_digest: str,
    suite_digest: str,
    seen_env_digests: set[str],
    seen_suite_digests: set[str],
) -> bool:
    return bool(
        (env_digest and env_digest in seen_env_digests)
        or (suite_digest and suite_digest in seen_suite_digests)
    )


def _record_seen_digests(
    *,
    env_digests: Sequence[str],
    suite_digests: Sequence[str],
    seen_env_digests: set[str],
    seen_suite_digests: set[str],
) -> None:
    for digest in env_digests:
        if digest:
            seen_env_digests.add(digest)
    for digest in suite_digests:
        if digest:
            seen_suite_digests.add(digest)


def _safe_trainable_ready_splits(
    organization,
    workspace,
    *,
    suite_ids: Collection[str],
) -> dict[str, dict[str, int]]:
    """Resolve trainer-ready split counts fail-soft so RL errors never 500 the catalogue."""
    if not suite_ids:
        return {}
    from simulate.selectors import rl_ready

    try:
        return rl_ready.trainable_ready_splits(
            organization,
            workspace,
            suite_ids=suite_ids,
        )
    except Exception:
        logger.exception(
            "catalogue_ready_suites_failed",
            organization_id=str(getattr(organization, "id", "") or ""),
            suite_count=len(suite_ids),
        )
        return {}


def _visible_entries(
    organization,
    workspace,
    user,
    *,
    include_private_hub: bool = False,
) -> list[dict[str, Any]]:
    releases = list_releases(organization, workspace)
    release_ids = [item["id"] for item in releases]
    release_meta: dict[str, tuple[datetime | None, dict[str, Any]]] = {}
    if release_ids:
        for row in HarnessEnvironmentRelease.no_workspace_objects.filter(
            id__in=release_ids
        ).values("id", "created_at", "manifest"):
            release_meta[str(row["id"])] = (row["created_at"], row["manifest"] or {})

    hub_lookup = _hub_versions_for_releases(releases)
    private_lookup = (
        _private_hub_versions_for_scope(organization, workspace)
        if include_private_hub
        else _PrivateHubLookup({}, {}, ())
    )
    community_hub_enabled = _community_hub_enabled(
        private_registry_enabled=include_private_hub
    )
    community_versions = _community_hub_versions() if community_hub_enabled else ()
    user_is_maintainer = is_maintainer(user) if community_hub_enabled else False
    usage_by_digest = _usage_counts_by_digest(organization)
    interest_by_key = _interest_summary_by_key(organization, user)
    from simulate.services import rl_catalog_seed

    catalog_by_name, catalog_by_suite_digest = rl_catalog_seed.catalog_metadata_index()
    base_suite_ids = [
        str(base["id"])
        for release in releases
        if (base := _base_suite_of(release.get("suites") or [])) is not None
        and base.get("id")
    ]
    trainable_splits_by_suite_id = _safe_trainable_ready_splits(
        organization,
        workspace,
        suite_ids=base_suite_ids,
    )

    entries: list[dict[str, Any]] = []
    seen_env_digests: set[str] = set()
    seen_suite_digests: set[str] = set()
    seen_hub_entry_ids: set[Any] = set()
    org_releases_by_id: dict[str, dict[str, Any]] = {}
    org_releases_by_digest: dict[str, dict[str, Any]] = {}

    for release in releases:
        env_digest = str(release.get("digest") or "")
        if not bool(release.get("system")):
            release_id = str(release.get("id") or "")
            if release_id:
                org_releases_by_id[release_id] = release
            if env_digest:
                org_releases_by_digest.setdefault(env_digest, release)

        base_suite = _base_suite_of(release.get("suites") or [])
        suite_digest = str(base_suite.get("digest") or "") if base_suite else ""
        if include_private_hub and _digest_already_seen(
            env_digest=env_digest,
            suite_digest=suite_digest,
            seen_env_digests=seen_env_digests,
            seen_suite_digests=seen_suite_digests,
        ):
            continue

        created_at, manifest = release_meta.get(str(release["id"]), (None, {}))
        matched_private = (
            _resolve_private_hub_version(release, private_lookup)
            if include_private_hub
            else None
        )
        source_kind_override: str | None = None
        if matched_private is not None:
            matched_hub: EnvHubVersion | None = matched_private
            source_kind_override = CatalogueSourceKind.ORGANIZATION.value
        else:
            matched_hub = _resolve_hub_version(release, hub_lookup)
            if (
                community_hub_enabled
                and matched_hub is not None
                and not bool(release.get("system"))
                and not is_official_hub_version(matched_hub)
            ):
                source_kind_override = CatalogueSourceKind.COMMUNITY.value

        entries.append(
            _serialize_release_entry(
                release,
                organization=organization,
                created_at=created_at,
                manifest=manifest,
                usage_by_digest=usage_by_digest,
                interest_by_key=interest_by_key,
                hub_version=matched_hub,
                source_kind_override=source_kind_override,
                private_registry_enabled=include_private_hub,
                community_hub_enabled=community_hub_enabled,
                user_is_maintainer=user_is_maintainer,
                catalog_by_name=catalog_by_name,
                catalog_by_suite_digest=catalog_by_suite_digest,
                trainable_splits_by_suite_id=trainable_splits_by_suite_id,
            )
        )
        if include_private_hub:
            if matched_hub is not None:
                seen_hub_entry_ids.add(matched_hub.entry_id)
            _record_seen_digests(
                env_digests=(
                    env_digest,
                    matched_hub.environment_digest if matched_hub is not None else "",
                ),
                suite_digests=(
                    suite_digest,
                    matched_hub.suite_digest if matched_hub is not None else "",
                ),
                seen_env_digests=seen_env_digests,
                seen_suite_digests=seen_suite_digests,
            )

    if include_private_hub:
        for private_version in private_lookup.versions:
            if private_version.entry_id in seen_hub_entry_ids:
                continue
            env_digest = private_version.environment_digest or ""
            suite_digest = private_version.suite_digest or ""
            matched_release = _resolve_release_for_private_hub_version(
                private_version,
                org_releases_by_id=org_releases_by_id,
                org_releases_by_digest=org_releases_by_digest,
            )
            if matched_release is not None:
                release_created_at, manifest = release_meta.get(
                    str(matched_release["id"]), (None, {})
                )
                entries.append(
                    _serialize_release_entry(
                        matched_release,
                        organization=organization,
                        created_at=(
                            private_version.published_at
                            or private_version.created_at
                            or release_created_at
                        ),
                        manifest=manifest,
                        usage_by_digest=usage_by_digest,
                        interest_by_key=interest_by_key,
                        hub_version=private_version,
                        source_kind_override=CatalogueSourceKind.ORGANIZATION.value,
                        entry_key=_hub_entry_key(private_version),
                        private_registry_enabled=include_private_hub,
                        community_hub_enabled=community_hub_enabled,
                        user_is_maintainer=user_is_maintainer,
                    )
                )
            else:
                entries.append(
                    _serialize_hub_entry(
                        private_version,
                        organization=organization,
                        source_kind=CatalogueSourceKind.ORGANIZATION.value,
                        usage_by_digest=usage_by_digest,
                        interest_by_key=interest_by_key,
                        private_registry_enabled=include_private_hub,
                        community_hub_enabled=community_hub_enabled,
                        user_is_maintainer=user_is_maintainer,
                    )
                )
            seen_hub_entry_ids.add(private_version.entry_id)
            _record_seen_digests(
                env_digests=(env_digest,),
                suite_digests=(suite_digest,),
                seen_env_digests=seen_env_digests,
                seen_suite_digests=seen_suite_digests,
            )

        for community_version in community_versions:
            env_digest = community_version.environment_digest or ""
            suite_digest = community_version.suite_digest or ""
            if _digest_already_seen(
                env_digest=env_digest,
                suite_digest=suite_digest,
                seen_env_digests=seen_env_digests,
                seen_suite_digests=seen_suite_digests,
            ):
                continue
            entries.append(
                _serialize_hub_entry(
                    community_version,
                    organization=organization,
                    source_kind=CatalogueSourceKind.COMMUNITY.value,
                    usage_by_digest=usage_by_digest,
                    interest_by_key=interest_by_key,
                    private_registry_enabled=include_private_hub,
                    community_hub_enabled=community_hub_enabled,
                    user_is_maintainer=user_is_maintainer,
                )
            )
            _record_seen_digests(
                env_digests=(env_digest,),
                suite_digests=(suite_digest,),
                seen_env_digests=seen_env_digests,
                seen_suite_digests=seen_suite_digests,
            )

    for external in _external_entries_queryset(organization, workspace):
        entries.append(
            _serialize_external_entry(external, interest_by_key=interest_by_key)
        )

    return entries


def _entry_exists_for_org(organization, workspace, entry_key: str) -> bool:
    """Check whether `entry_key` belongs to a visible catalogue entry without aggregating counts."""
    if not entry_key:
        return False
    if entry_key.startswith("ext:"):
        return bool(
            _external_entries_queryset(organization, workspace)
            .filter(entry_key=entry_key)
            .exists()
        )
    if entry_key.startswith("hub:"):
        private_registry_enabled = bool(
            getattr(settings, "ENV_HUB_PRIVATE_PUBLISH", False)
        )
        if not private_registry_enabled:
            return False
        handle, sep, name = entry_key.removeprefix("hub:").partition("/")
        if not sep or not handle or not name:
            return False
        if (
            private_latest_versions(organization, workspace, include_preview=False)
            .filter(entry__publisher__handle=handle, entry__name=name)
            .exists()
        ):
            return True
        if not _community_hub_enabled(
            private_registry_enabled=private_registry_enabled
        ):
            return False
        return (
            public_versions()
            .filter(
                COMMUNITY_PUBLISHER_Q,
                entry__latest_version_id=F("id"),
                entry__publisher__handle=handle,
                entry__name=name,
                yanked_at__isnull=True,
            )
            .exists()
        )
    releases = list_releases(organization, workspace)
    if not releases:
        return False
    manifests = {
        str(row["id"]): row["manifest"] or {}
        for row in HarnessEnvironmentRelease.no_workspace_objects.filter(
            id__in=[item["id"] for item in releases]
        ).values("id", "manifest")
    }
    return any(
        _release_entry_key(release, manifests.get(str(release["id"]), {})) == entry_key
        for release in releases
    )


def _matches_query(entry: dict[str, Any], query: str) -> bool:
    needle = query.strip().lower()
    if not needle:
        return True
    haystacks = (
        entry["name"],
        entry["tagline"],
        entry["description"],
        entry["source_host"],
        entry["source_label"],
        entry["category_label"] or "",
        entry["task_type_label"] or "",
        entry["agent_type_label"] or "",
        entry.get("hub_ref") or "",
    )
    return any(needle in value.lower() for value in haystacks if value)


def _created_timestamp(value: str | None) -> float | None:
    if not value:
        return None
    return datetime.fromisoformat(value).timestamp()


def _sort_entries(entries: list[dict[str, Any]], sort: str) -> list[dict[str, Any]]:
    if sort == "name":
        return sorted(
            entries, key=lambda item: (item["name"].lower(), item["entry_key"])
        )
    if sort == "tasks":
        return sorted(
            entries,
            key=lambda item: (
                item["tasks_count"] is None,
                -(item["tasks_count"] or 0),
                item["name"].lower(),
            ),
        )
    if sort == "recent":
        return sorted(
            entries,
            key=lambda item: (
                item["created_at"] is None,
                -(_created_timestamp(item["created_at"]) or 0.0),
                item["name"].lower(),
            ),
        )
    # Default: most_used
    return sorted(
        entries,
        key=lambda item: (
            -item["usage_count"],
            0 if item["support_status"] == "ready_to_run" else 1,
            -item["interest_count"],
            item["name"].lower(),
        ),
    )


def _facet_options(
    labels: dict[str, str], counts: dict[str, int]
) -> list[dict[str, Any]]:
    return [
        {"value": key, "label": label, "count": counts[key]}
        for key, label in labels.items()
        if counts.get(key, 0) > 0
    ]


def _build_facets(
    entries: list[dict[str, Any]],
    *,
    include_community_source: bool = True,
) -> dict[str, list[dict[str, Any]]]:
    agent_counts: dict[str, int] = {}
    task_counts: dict[str, int] = {}
    category_counts: dict[str, int] = {}
    support_counts: dict[str, int] = {}
    split_counts: dict[str, int] = {}
    source_counts: dict[str, int] = {}
    release_counts: dict[str, int] = {}

    for entry in entries:
        if entry["agent_type"]:
            agent_counts[entry["agent_type"]] = (
                agent_counts.get(entry["agent_type"], 0) + 1
            )
        if entry["task_type"]:
            task_counts[entry["task_type"]] = task_counts.get(entry["task_type"], 0) + 1
        if entry["category"]:
            category_counts[entry["category"]] = (
                category_counts.get(entry["category"], 0) + 1
            )
        support_counts[entry["support_status"]] = (
            support_counts.get(entry["support_status"], 0) + 1
        )
        for split in entry["splits"]:
            split_counts[split] = split_counts.get(split, 0) + 1
        source_counts[entry["source_kind"]] = (
            source_counts.get(entry["source_kind"], 0) + 1
        )
        release_counts[entry["release_status"]] = (
            release_counts.get(entry["release_status"], 0) + 1
        )

    source_labels = (
        SOURCE_LABELS
        if include_community_source
        else {
            key: label
            for key, label in SOURCE_LABELS.items()
            if key != CatalogueSourceKind.COMMUNITY.value
        }
    )

    return {
        "agent_type": _facet_options(AGENT_TYPE_LABELS, agent_counts),
        "task_type": _facet_options(TASK_TYPE_LABELS, task_counts),
        "category": _facet_options(CATEGORY_LABELS, category_counts),
        "support": _facet_options(SUPPORT_LABELS, support_counts),
        "split": _facet_options(SPLIT_LABELS, split_counts),
        "source": _facet_options(source_labels, source_counts),
        "release": _facet_options(RELEASE_STATUS_LABELS, release_counts),
    }


def list_catalogue(
    organization,
    workspace,
    user,
    *,
    q: str = "",
    agent_type: str = "",
    task_type: str = "",
    category: str = "",
    support: str = "",
    split: str = "",
    source: str = "",
    release: str = "",
    sort: str = "most_used",
    include_private_hub: bool | None = None,
) -> dict[str, Any]:
    """Return the filtered, sorted environment catalogue, unfiltered facet counts, and flag status."""
    private_registry_enabled = (
        bool(getattr(settings, "ENV_HUB_PRIVATE_PUBLISH", False))
        if include_private_hub is None
        else bool(include_private_hub)
    )
    community_hub_enabled = _community_hub_enabled(
        private_registry_enabled=private_registry_enabled
    )
    all_entries = _visible_entries(
        organization,
        workspace,
        user,
        include_private_hub=private_registry_enabled,
    )
    facets = _build_facets(
        all_entries,
        include_community_source=community_hub_enabled,
    )

    filtered = [
        entry
        for entry in all_entries
        if _matches_query(entry, q)
        and (not agent_type or entry["agent_type"] == agent_type)
        and (not task_type or entry["task_type"] == task_type)
        and (not category or entry["category"] == category)
        and (not support or entry["support_status"] == support)
        and (not split or split in entry["splits"])
        and (not source or entry["source_kind"] == source)
        and (not release or entry["release_status"] == release)
    ]
    ordered = _sort_entries(filtered, sort or "most_used")

    return {
        "results": ordered,
        "total": len(all_entries),
        "filtered_total": len(ordered),
        "facets": facets,
        "features": _catalogue_features(
            private_registry_enabled=private_registry_enabled
        ),
    }


def add_open_environment_link(
    organization, workspace, user, url: str
) -> tuple[dict[str, Any], bool]:
    """Validate and persist an OpenReward or GitHub link in the caller's org/workspace."""
    parsed = validate_open_environment_url(url)

    with transaction.atomic():
        scoped = _external_entries_queryset(organization, workspace)
        existing = scoped.filter(canonical_url=parsed.canonical_url).first()
        if existing is not None:
            row, created = existing, False
        else:
            if scoped.count() >= MAX_EXTERNAL_ENTRIES_PER_WORKSPACE:
                raise HostedHarnessError(
                    "external_entry_limit_reached",
                    f"This workspace has reached the limit of {MAX_EXTERNAL_ENTRIES_PER_WORKSPACE} open environment links.",
                    status_code=400,
                )
            try:
                with transaction.atomic():
                    row = HarnessCatalogueExternalEntry.no_workspace_objects.create(
                        organization=organization,
                        workspace=workspace,
                        created_by=user if getattr(user, "id", None) else None,
                        entry_key=parsed.entry_key,
                        name=parsed.name,
                        source_host=parsed.source_host,
                        source_url=parsed.source_url,
                        canonical_url=parsed.canonical_url,
                        support_status=HarnessCatalogueExternalEntry.SupportStatus.DISCOVERED_UNSUPPORTED,
                    )
                    created = True
            except IntegrityError:
                row = scoped.filter(canonical_url=parsed.canonical_url).first()
                if row is None:
                    raise
                created = False

    interest_by_key = _interest_summary_by_key(organization, user)
    return _serialize_external_entry(row, interest_by_key=interest_by_key), created


def record_catalogue_interest(
    organization, workspace, user, entry_key: str
) -> dict[str, Any]:
    """Idempotently record the caller's interest in a visible catalogue environment."""
    cleaned_key = (entry_key or "").strip()
    if not _entry_exists_for_org(organization, workspace, cleaned_key):
        raise HostedHarnessError(
            "catalogue_entry_not_found",
            "Catalogue environment not found.",
            status_code=404,
        )

    with transaction.atomic():
        existing = HarnessCatalogueInterest.no_workspace_objects.filter(
            organization=organization,
            user=user,
            entry_key=cleaned_key,
            deleted=False,
        ).first()
        if existing is None:
            try:
                with transaction.atomic():
                    HarnessCatalogueInterest.no_workspace_objects.create(
                        organization=organization,
                        user=user,
                        entry_key=cleaned_key,
                    )
            except IntegrityError:
                pass

    interest_count = HarnessCatalogueInterest.no_workspace_objects.filter(
        organization=organization,
        entry_key=cleaned_key,
        deleted=False,
    ).count()
    return {
        "entry_key": cleaned_key,
        "requested": True,
        "interest_count": interest_count,
    }
