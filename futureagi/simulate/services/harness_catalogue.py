"""Unified Environment Catalogue service.

Single source of truth combining registered environment releases (via `list_releases`) and
organization/workspace-scoped external links (`HarnessCatalogueExternalEntry`), enriched with
org-scoped DB-aggregated usage and interest counts. Pure typed, HTTP-free business logic.
"""

from __future__ import annotations

import ipaddress
import math
import re
import shlex
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import StrEnum
from typing import Any
from urllib.parse import urlsplit

import structlog
from django.conf import settings
from django.db import IntegrityError, transaction
from django.utils import timezone
from django.db.models import (
    Case,
    Count,
    Exists,
    F,
    IntegerField,
    OuterRef,
    Q,
    Value,
    When,
)
from django.db.models.functions import Coalesce, Lower, NullIf, Replace

from omega_hub.permissions import is_maintainer
from simulate.models import (
    EnvHubUpstreamPin,
    EnvHubVersion,
    HarnessAgentBinding,
    HarnessCatalogueExternalEntry,
    HarnessCatalogueInterest,
    HarnessEnvironmentRelease,
    HostedHarnessJob,
)
from simulate.models.env_hub import EnvHubCertification
from simulate.models.env_hub_upstream import UpstreamPinState
from simulate.models.harness_benchmark import (
    BenchmarkImportStatus,
    HarnessBenchmarkImport,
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

ECOSYSTEM_LABELS: dict[str, str] = {
    "harbor": "Harbor",
    "mimo": "MiMo",
    "nemo_gym": "NeMo Gym",
    "verifiers": "Verifiers",
    "skyrl_verl": "SkyRL / verl",
}

SORT_OPTIONS: tuple[str, ...] = ("most_used", "name", "tasks", "recent")

PRIMARY_ACTIONS: tuple[str, ...] = (
    "use",
    "import_benchmark",
    "prepare",
    "add",
    "byo_cli",
    "request",
)

ACQUISITION_KINDS: tuple[str, ...] = (
    "upstream_prepare",
    "benchmark_import",
)

MAX_EXTERNAL_ENTRIES_PER_WORKSPACE = 200
DEFAULT_UNPAGINATED_COMMUNITY_LIMIT = 200
MAX_COMMUNITY_CATALOGUE_ENTRIES = DEFAULT_UNPAGINATED_COMMUNITY_LIMIT
DEFAULT_CATALOGUE_PAGE_SIZE = 60
MAX_CATALOGUE_PAGE_SIZE = 200

_EXTERNAL_SOURCE_HOST_HUGGINGFACE = "huggingface"
_HUGGINGFACE_HOSTS = frozenset({"huggingface.co", "www.huggingface.co"})
_HUGGINGFACE_KINDS = frozenset({"datasets", "spaces"})

_ALLOWED_EXTERNAL_HOSTS = frozenset(
    {
        "openreward.ai",
        "www.openreward.ai",
        "github.com",
        "www.github.com",
        "huggingface.co",
        "www.huggingface.co",
    }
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
        private_registry_enabled and getattr(settings, "ENV_HUB_PUBLIC_PUBLISH", False)
    )


def _catalogue_features(*, private_registry_enabled: bool) -> dict[str, bool]:
    return {
        "private_registry": bool(private_registry_enabled),
        "community_hub": _community_hub_enabled(
            private_registry_enabled=private_registry_enabled
        ),
        "benchmark_import": True,
    }


def _is_public_addable_hub_version(hub_version: EnvHubVersion) -> bool:
    return bool(
        is_public_version(hub_version)
        and is_certified_hub_version(hub_version)
        and not is_official_hub_version(hub_version)
    )


def _can_fork_hub_version(
    hub_version: EnvHubVersion | None,
    organization: Any,
    *,
    private_registry_enabled: bool,
) -> bool:
    if hub_version is None:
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
        # Already owned by this org: primary action is `use`, never redundant fork/`add`.
        return False
    if not private_registry_enabled and not _is_public_addable_hub_version(hub_version):
        return False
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


_PREPARABLE_UPSTREAM_STATES = frozenset(
    {"discovered", "pointer", "materializing", "certifying", "failed"}
)
_ACQUIRING_UPSTREAM_STATES = frozenset({"materializing", "certifying", "failed"})
_RUNNING_UPSTREAM_STATES = frozenset({"materializing", "certifying"})
_RUNNING_BENCHMARK_IMPORT_STATES = frozenset(
    {
        BenchmarkImportStatus.CHECKING_PARITY.value,
        BenchmarkImportStatus.LOCKING.value,
    }
)
_DEFAULT_ACQUISITION_POLL_SECONDS = 5


def _upstream_pins_by_version_id(
    versions: Collection[EnvHubVersion],
) -> dict[Any, EnvHubUpstreamPin]:
    """Fetch matching upstream pins for all visible hub versions in one batched query."""
    version_ids = list(
        {
            version.id
            for version in versions
            if version is not None and version.id is not None
        }
    )
    if not version_ids:
        return {}
    pins = EnvHubUpstreamPin.no_workspace_objects.filter(
        Q(sealed_version_id__in=version_ids)
        | Q(pointer_version_id__in=version_ids)
        | Q(certifying_version_id__in=version_ids),
        deleted=False,
    ).order_by("-updated_at", "-created_at", "id")
    by_version_id: dict[Any, EnvHubUpstreamPin] = {}
    for pin in pins:
        for version_id in (
            pin.sealed_version_id,
            pin.certifying_version_id,
            pin.pointer_version_id,
        ):
            if version_id is not None:
                by_version_id.setdefault(version_id, pin)
    return by_version_id


def _upstream_pin_ref_and_url(pin: EnvHubUpstreamPin) -> tuple[str, str]:
    """Build canonical CLI ref and upstream URL for an upstream pin."""
    from simulate.services.env_hub.importers.materialize import (
        canonical_cli_ref,
        pin_to_upstream_ref,
    )

    try:
        ref = pin_to_upstream_ref(pin)
        return canonical_cli_ref(ref), ref.upstream_url
    except Exception:
        source_kind = str(pin.source_kind or "")
        repo = str(pin.repo or "")
        revision = str(pin.revision or "")
        subpath = str(pin.subpath or "").strip("/")
        if source_kind == "hf_dataset":
            cli_prefix = f"hf://datasets/{repo}@{revision}"
            url_base = f"https://huggingface.co/datasets/{repo}/tree/{revision}"
        elif source_kind == "hf_space":
            cli_prefix = f"hf://spaces/{repo}@{revision}"
            url_base = f"https://huggingface.co/spaces/{repo}/tree/{revision}"
        else:
            cli_prefix = f"gh://{repo}@{revision}"
            url_base = f"https://github.com/{repo}/tree/{revision}"
        cli_ref = f"{cli_prefix}#{subpath}" if subpath else cli_prefix
        url = f"{url_base}/{subpath}" if subpath else url_base
        return cli_ref, url


def _upstream_drawer_fields(
    hub_version: EnvHubVersion | None,
    upstream_pin: EnvHubUpstreamPin | None = None,
) -> dict[str, Any]:
    if upstream_pin is None:
        return {
            "upstream_ecosystem": None,
            "upstream_tier": None,
            "upstream_state": None,
            "byo_only": bool(hub_version.byo_only) if hub_version is not None else False,
            "can_prepare": False,
            "upstream_byo_cli_command": None,
            "upstream_url": None,
            "acquisition": None,
        }

    from simulate.services.env_hub.importers.state import is_prepare_stale

    tier = int(upstream_pin.tier)
    state = str(upstream_pin.state)
    version_byo_only = bool(hub_version.byo_only) if hub_version is not None else False
    byo_only = bool(version_byo_only or tier == 3)
    can_prepare = bool(
        tier != 3
        and not version_byo_only
        and state in _PREPARABLE_UPSTREAM_STATES
        and upstream_pin.tombstoned_at is None
    )
    cli_ref, raw_upstream_url = _upstream_pin_ref_and_url(upstream_pin)
    upstream_url = _safe_https_url(raw_upstream_url)

    cli_command: str | None = None
    if byo_only:
        spdx = (upstream_pin.upstream_license_spdx or "").strip() or (
            (hub_version.license_spdx or "").strip() if hub_version is not None else ""
        )
        quoted_ref = shlex.quote(cli_ref)
        cli_command = (
            f"alk env import {quoted_ref} --accept-license {shlex.quote(spdx)}"
            if spdx
            else f"alk env import {quoted_ref}"
        )

    acquisition: dict[str, Any] | None = None
    if state in _ACQUIRING_UPSTREAM_STATES and upstream_pin.tombstoned_at is None:
        stale = is_prepare_stale(upstream_pin)
        is_running = state in _RUNNING_UPSTREAM_STATES and not stale
        started_dt = upstream_pin.prepare_started_at or upstream_pin.updated_at
        acquisition = {
            "kind": "upstream_prepare",
            "id": str(upstream_pin.id),
            "state": state,
            "started_at": started_dt.isoformat() if started_dt is not None else None,
            "error_code": (upstream_pin.last_error_code or None),
            "error_message": (upstream_pin.last_error_message or None),
            "stale": stale,
            "poll_after_seconds": (
                _DEFAULT_ACQUISITION_POLL_SECONDS if is_running else None
            ),
        }

    return {
        "upstream_ecosystem": str(upstream_pin.ecosystem) or None,
        "upstream_tier": tier,
        "upstream_state": state or None,
        "byo_only": byo_only,
        "can_prepare": can_prepare,
        "upstream_byo_cli_command": cli_command,
        "upstream_url": upstream_url,
        "acquisition": acquisition,
    }


def _hub_drawer_fields(
    hub_version: EnvHubVersion | None,
    organization: Any,
    *,
    private_registry_enabled: bool,
    community_hub_enabled: bool = False,
    user_is_maintainer: bool = False,
    upstream_pin: EnvHubUpstreamPin | None = None,
) -> dict[str, Any]:
    upstream_fields = _upstream_drawer_fields(hub_version, upstream_pin)
    if hub_version is None:
        return {
            "hub_ref": None,
            "hub_handle": None,
            "hub_name": None,
            "hub_version": None,
            "can_fork": False,
            "can_moderate": False,
            "can_report": False,
            **upstream_fields,
        }
    can_fork = _can_fork_hub_version(
        hub_version,
        organization,
        private_registry_enabled=private_registry_enabled,
    )
    if not private_registry_enabled and not can_fork:
        return {
            "hub_ref": None,
            "hub_handle": None,
            "hub_name": None,
            "hub_version": None,
            "can_fork": False,
            "can_moderate": False,
            "can_report": False,
            **upstream_fields,
        }
    entry = hub_version.entry
    publisher = entry.publisher
    is_public = is_public_version(hub_version)
    return {
        "hub_ref": f"@{publisher.handle}/{entry.name}",
        "hub_handle": publisher.handle,
        "hub_name": entry.name,
        "hub_version": hub_version.version,
        "can_fork": can_fork,
        "can_moderate": bool(
            community_hub_enabled and user_is_maintainer and is_public
        ),
        "can_report": bool(community_hub_enabled and is_public),
        **upstream_fields,
    }


def _primary_action(entry: Mapping[str, Any]) -> str:
    """Choose the single canonical primary card/drawer action for any catalogue entry."""
    if entry.get("can_run"):
        return "use"
    if str(entry.get("entry_key") or "").startswith("public_benchmark:"):
        return "import_benchmark"
    if entry.get("can_prepare"):
        return "prepare"
    if entry.get("byo_only"):
        return "byo_cli"
    if entry.get("can_fork") and entry.get("release") is None:
        return "add"
    return "request"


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
    normalized = {item.strip().lower() for item in modalities if isinstance(item, str)}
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
    release_digests = [str(item["digest"]) for item in releases if item.get("digest")]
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


def _resolve_unpaginated_community_limit() -> int:
    configured = getattr(
        settings,
        "HARNESS_CATALOGUE_MAX_COMMUNITY_ENTRIES",
        MAX_COMMUNITY_CATALOGUE_ENTRIES,
    )
    try:
        return max(1, int(configured))
    except (TypeError, ValueError):
        return MAX_COMMUNITY_CATALOGUE_ENTRIES


def _community_base_queryset(
    *,
    exclude_env_digests: Collection[str] = (),
    exclude_suite_digests: Collection[str] = (),
    defer_list_fields: bool = True,
):
    qs = public_versions().filter(
        COMMUNITY_PUBLISHER_Q,
        entry__latest_version_id=F("id"),
        yanked_at__isnull=True,
    )
    if defer_list_fields:
        qs = qs.defer(*DEFERRED_LIST_FIELDS)
    non_empty_env = [digest for digest in exclude_env_digests if digest]
    if non_empty_env:
        qs = qs.exclude(environment_digest__in=non_empty_env)
    non_empty_suite = [digest for digest in exclude_suite_digests if digest]
    if non_empty_suite:
        qs = qs.exclude(suite_digest__in=non_empty_suite)
    return qs


def _q_matches_agent_or_task_label(needle: str) -> bool:
    if not needle:
        return False
    return any(needle in label.lower() for label in AGENT_TYPE_LABELS.values()) or any(
        needle in label.lower() for label in TASK_TYPE_LABELS.values()
    )


def _apply_community_sql_filters(
    qs,
    *,
    ecosystem: str = "",
    q: str = "",
    category: str = "",
    release: str = "",
    acquiring: bool = False,
):
    if acquiring:
        acquiring_pin_match = EnvHubUpstreamPin.no_workspace_objects.filter(
            Q(sealed_version_id=OuterRef("pk"))
            | Q(pointer_version_id=OuterRef("pk"))
            | Q(certifying_version_id=OuterRef("pk")),
            state__in=(
                UpstreamPinState.MATERIALIZING,
                UpstreamPinState.CERTIFYING,
                UpstreamPinState.FAILED,
            ),
            tombstoned_at__isnull=True,
            deleted=False,
        )
        qs = qs.filter(Exists(acquiring_pin_match))

    if ecosystem:
        pin_match = EnvHubUpstreamPin.no_workspace_objects.filter(
            Q(sealed_version_id=OuterRef("pk"))
            | Q(pointer_version_id=OuterRef("pk"))
            | Q(certifying_version_id=OuterRef("pk")),
            ecosystem=ecosystem,
            deleted=False,
        )
        qs = qs.filter(Exists(pin_match))

    if category:
        normalized_category = category.strip().lower()
        if normalized_category == _HubDomain.GENERAL.value:
            other_q = Q()
            for other in CATEGORY_LABELS:
                if other != _HubDomain.GENERAL.value:
                    other_q |= Q(domain__iexact=other)
            if other_q:
                qs = qs.exclude(other_q)
        else:
            qs = qs.filter(domain__iexact=normalized_category)

    if release == "locked":
        qs = qs.filter(certification_status=EnvHubCertification.CERTIFIED.value)
    elif release == "preview":
        qs = qs.exclude(certification_status=EnvHubCertification.CERTIFIED.value)
    elif release:
        return qs.none()

    needle = q.strip().lower()
    if (
        needle
        and needle not in SOURCE_LABELS[CatalogueSourceKind.COMMUNITY.value].lower()
        and not _q_matches_agent_or_task_label(needle)
    ):
        handle_needle = needle.lstrip("@")
        q_filter = (
            Q(entry__name__icontains=needle)
            | Q(entry__title__icontains=needle)
            | Q(entry__summary__icontains=needle)
            | Q(entry__publisher__handle__icontains=handle_needle)
            | Q(entry__publisher__display_name__icontains=needle)
            | Q(domain__icontains=needle)
        )
        if " " in needle:
            q_filter |= Q(entry__name__icontains=needle.replace(" ", "-")) | Q(
                entry__name__icontains=needle.replace(" ", "_")
            )
        if "/" in handle_needle:
            handle_part, _, name_part = handle_needle.partition("/")
            if handle_part and name_part:
                q_filter |= Q(
                    entry__publisher__handle__icontains=handle_part,
                    entry__name__icontains=name_part,
                )
        matching_ecosystems = [
            key
            for key, label in ECOSYSTEM_LABELS.items()
            if needle in key.lower() or needle in label.lower()
        ]
        if matching_ecosystems:
            eco_pin_match = EnvHubUpstreamPin.no_workspace_objects.filter(
                Q(sealed_version_id=OuterRef("pk"))
                | Q(pointer_version_id=OuterRef("pk"))
                | Q(certifying_version_id=OuterRef("pk")),
                ecosystem__in=matching_ecosystems,
                deleted=False,
            )
            q_filter |= Exists(eco_pin_match)
        matching_categories = [
            key for key, label in CATEGORY_LABELS.items() if needle in label.lower()
        ]
        for cat in matching_categories:
            if cat == _HubDomain.GENERAL.value:
                other_q = Q()
                for other in CATEGORY_LABELS:
                    if other != _HubDomain.GENERAL.value:
                        other_q |= Q(domain__iexact=other)
                q_filter |= ~other_q
            else:
                q_filter |= Q(domain__iexact=cat)
        qs = qs.filter(q_filter)

    return qs


def _community_hub_versions(
    *,
    limit: int | None = None,
    ecosystem: str = "",
    q: str = "",
    category: str = "",
    release: str = "",
    acquiring: bool = False,
    exclude_env_digests: Collection[str] = (),
    exclude_suite_digests: Collection[str] = (),
) -> tuple[EnvHubVersion, ...]:
    resolved_limit = (
        _resolve_unpaginated_community_limit()
        if limit is None
        else max(1, int(limit))
    )
    qs = _community_base_queryset(
        exclude_env_digests=exclude_env_digests,
        exclude_suite_digests=exclude_suite_digests,
    )
    qs = _apply_community_sql_filters(
        qs,
        ecosystem=ecosystem,
        q=q,
        category=category,
        release=release,
        acquiring=acquiring,
    )
    return tuple(qs.order_by("-published_at", "-semver_key", "-id")[:resolved_limit])


def _community_display_name_lower_expr():
    humanized_name = Replace(
        Replace(F("entry__name"), Value("_"), Value(" ")),
        Value("-"),
        Value(" "),
    )
    return Lower(Coalesce(NullIf(F("entry__title"), Value("")), humanized_name))


def _order_community_queryset(
    qs,
    *,
    sort: str,
    usage_by_digest: Mapping[str, int],
    interest_by_key: Mapping[str, tuple[int, bool]],
):
    name_expr = _community_display_name_lower_expr()
    if sort == "name":
        return qs.annotate(_sort_name=name_expr).order_by(
            "_sort_name", "entry__publisher__handle", "entry__name", "id"
        )
    if sort == "tasks":
        return qs.annotate(_sort_name=name_expr).order_by(
            F("task_count").desc(nulls_last=True),
            "_sort_name",
            "entry__publisher__handle",
            "entry__name",
            "id",
        )
    if sort == "recent":
        return qs.annotate(
            _sort_name=name_expr,
            _sort_created=Coalesce("published_at", "created_at"),
        ).order_by(
            F("_sort_created").desc(nulls_last=True),
            "_sort_name",
            "entry__publisher__handle",
            "entry__name",
            "id",
        )

    # Default: most_used
    usage_whens = [
        When(environment_digest=digest, then=Value(int(count)))
        for digest, count in usage_by_digest.items()
        if digest and count
    ]
    interest_whens: list[When] = []
    for entry_key, (interest_count, _requested) in interest_by_key.items():
        if interest_count and entry_key.startswith("hub:"):
            handle, sep, name = entry_key.removeprefix("hub:").partition("/")
            if sep and handle and name:
                interest_whens.append(
                    When(
                        entry__publisher__handle=handle,
                        entry__name=name,
                        then=Value(int(interest_count)),
                    )
                )

    annotations: dict[str, Any] = {"_sort_name": name_expr}
    order_fields: list[Any] = []
    if usage_whens:
        annotations["_sort_usage"] = Case(
            *usage_whens, default=Value(0), output_field=IntegerField()
        )
        order_fields.append("-_sort_usage")
    if interest_whens:
        annotations["_sort_interest"] = Case(
            *interest_whens, default=Value(0), output_field=IntegerField()
        )
        order_fields.append("-_sort_interest")
    order_fields.extend(["_sort_name", "entry__publisher__handle", "entry__name", "id"])
    return qs.annotate(**annotations).order_by(*order_fields)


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
            "Enter an OpenReward, GitHub, or Hugging Face https:// link.",
        )

    cleaned = raw_url.strip()
    if not cleaned:
        raise _url_error(
            "invalid_open_environment_url",
            "Enter an OpenReward, GitHub, or Hugging Face https:// link.",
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
            "Only https:// links to OpenReward, GitHub, or Hugging Face are supported.",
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
            "Only OpenReward (openreward.ai), GitHub (github.com), and Hugging Face (huggingface.co) environment links are supported.",
        )

    host = hostname.lower().rstrip(".")
    try:
        ipaddress.ip_address(host)
    except ValueError:
        pass
    else:
        raise _url_error(
            "unsupported_open_environment_url",
            "Only OpenReward (openreward.ai), GitHub (github.com), and Hugging Face (huggingface.co) environment links are supported.",
        )

    if host not in _ALLOWED_EXTERNAL_HOSTS:
        raise _url_error(
            "unsupported_open_environment_url",
            "Only OpenReward (openreward.ai), GitHub (github.com), and Hugging Face (huggingface.co) environment links are supported.",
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
    elif host in _HUGGINGFACE_HOSTS:
        if len(segments) < 3 or segments[0].lower() not in _HUGGINGFACE_KINDS:
            raise _url_error(
                "invalid_open_environment_url",
                "Link must point to a specific Hugging Face dataset (huggingface.co/datasets/owner/repo) or Space (huggingface.co/spaces/owner/repo).",
            )
        kind = segments[0].lower()
        owner = segments[1]
        repo = segments[2].removesuffix(".git")
        if (
            not _GITHUB_SEGMENT_RE.fullmatch(owner)
            or not _GITHUB_SEGMENT_RE.fullmatch(repo)
            or owner in {".", ".."}
            or repo in {".", ".."}
        ):
            raise _url_error(
                "invalid_open_environment_url",
                "Link must point to a specific Hugging Face dataset (huggingface.co/datasets/owner/repo) or Space (huggingface.co/spaces/owner/repo).",
            )
        owner_lower = owner.lower()
        repo_lower = repo.lower()
        canonical_url = f"https://huggingface.co/{kind}/{owner_lower}/{repo_lower}"
        name = f"{owner}/{repo}"
        entry_key = f"ext:huggingface/{kind}/{owner_lower}/{repo_lower}"
        source_host = _EXTERNAL_SOURCE_HOST_HUGGINGFACE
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
    upstream_pin: EnvHubUpstreamPin | None = None,
    source_kind_override: str | None = None,
    entry_key: str | None = None,
    private_registry_enabled: bool = False,
    community_hub_enabled: bool = False,
    user_is_maintainer: bool = False,
    user_id: Any = None,
    creator_id: Any = None,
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
    elif (
        source_kind
        in (
            CatalogueSourceKind.ORGANIZATION.value,
            CatalogueSourceKind.COMMUNITY.value,
        )
        and hub_version is not None
    ):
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
    interest_count, user_requested = interest_by_key.get(resolved_entry_key, (0, False))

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
    if is_private_org_entry and hub_version is not None and hub_version.entry.summary:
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

    resolved_creator_id = creator_id
    if (
        resolved_creator_id is None
        and not is_system
        and hub_version is not None
        and hub_version.submitted_by_id is not None
    ):
        resolved_creator_id = hub_version.submitted_by_id
    if is_system:
        created_by_me = False
    elif resolved_creator_id is not None:
        created_by_me = bool(
            user_id is not None and str(resolved_creator_id) == str(user_id)
        )
    else:
        created_by_me = bool(user_id is not None)

    release_payload = {
        **release,
        "created_by": (
            str(resolved_creator_id) if resolved_creator_id is not None else None
        ),
        "created_by_me": created_by_me,
    }
    benchmark_id = (
        str(benchmark_release.get("benchmark_id") or manifest.get("benchmark_id") or "")
        or None
    )

    drawer_fields = _hub_drawer_fields(
        hub_version,
        organization,
        private_registry_enabled=private_registry_enabled,
        community_hub_enabled=community_hub_enabled,
        user_is_maintainer=user_is_maintainer,
        upstream_pin=upstream_pin,
    )
    entry_payload: dict[str, Any] = {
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
        "release": release_payload,
        "license_spdx": (
            catalog_meta["license_spdx"] if catalog_meta else hub_metadata.license_spdx
        ),
        "license_label": catalog_meta["license_label"] if catalog_meta else None,
        "commercial_use": (
            catalog_meta["commercial_use"] if catalog_meta else None
        ),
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
        "benchmark_id": benchmark_id,
        "created_by_me": created_by_me,
        **drawer_fields,
    }
    entry_payload["primary_action"] = _primary_action(entry_payload)
    return entry_payload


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
    upstream_pin: EnvHubUpstreamPin | None = None,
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
    drawer_fields = _hub_drawer_fields(
        hub_version,
        organization,
        private_registry_enabled=private_registry_enabled,
        community_hub_enabled=community_hub_enabled,
        user_is_maintainer=user_is_maintainer,
        upstream_pin=upstream_pin,
    )

    entry_payload: dict[str, Any] = {
        "id": str(hub_version.environment_release_id or hub_version.id),
        "entry_key": entry_key,
        "name": entry.title or _humanize_name(entry.name),
        "tagline": entry.summary or "",
        "description": entry.summary or "",
        "source_kind": source_kind,
        "source_label": SOURCE_LABELS[source_kind],
        "source_host": publisher.display_name or f"@{publisher.handle}",
        "source_url": _safe_https_url(publisher.website)
        or drawer_fields["upstream_url"],
        "agent_type": agent_type,
        "agent_type_label": AGENT_TYPE_LABELS[agent_type],
        "task_type": task_type,
        "task_type_label": TASK_TYPE_LABELS[task_type] if task_type else None,
        "category": category,
        "category_label": CATEGORY_LABELS[category],
        "license_spdx": hub_metadata.license_spdx,
        "license_notice": hub_metadata.license_notice,
        "commercial_use": None,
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
        "benchmark_id": None,
        "created_by_me": False,
        **drawer_fields,
    }
    entry_payload["primary_action"] = _primary_action(entry_payload)
    return entry_payload


def _serialize_external_entry(
    row: HarnessCatalogueExternalEntry,
    *,
    interest_by_key: dict[str, tuple[int, bool]],
) -> dict[str, Any]:
    interest_count, user_requested = interest_by_key.get(row.entry_key, (0, False))
    if row.source_host == HarnessCatalogueExternalEntry.SourceHost.OPENREWARD:
        host_label = "OpenReward"
    elif row.source_host == _EXTERNAL_SOURCE_HOST_HUGGINGFACE:
        host_label = "Hugging Face"
    else:
        host_label = "GitHub"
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
        "upstream_ecosystem": None,
        "upstream_tier": None,
        "upstream_state": None,
        "byo_only": False,
        "can_prepare": False,
        "upstream_byo_cli_command": None,
        "upstream_url": None,
        "acquisition": None,
        "benchmark_id": None,
        "created_by_me": False,
        "primary_action": "request",
    }


_BENCHMARK_CODING_RUNNER_KINDS = frozenset({"container_shell", "repo_patch_swe"})
_BENCHMARK_DOMAIN_CATEGORY: Mapping[str, str] = {
    "retail": "retail",
    "airline": "travel",
    "telecom": "saas",
    "banking_knowledge": "banking",
    "security_ctf": "safety",
    "software_engineering": "software",
    "code_generation": "software",
    "cli_systems": "software",
    "terminal": "software",
    "terminal_ops": "software",
    "competition_math": "education",
    "grade_school_math": "education",
    "symbolic_reasoning": "education",
}


def _map_benchmark_facets(
    spec: Mapping[str, Any],
) -> tuple[str, str | None, str]:
    """Map a public benchmark catalog spec to canonical catalogue facets."""
    runner_kind = str(spec.get("runner_kind") or "").strip().lower()
    raw_agent_type = str(spec.get("agent_type") or "").strip().lower()
    raw_category = str(spec.get("category") or "").strip().lower()
    raw_domain = str(spec.get("domain") or "").strip().lower()

    if runner_kind in _BENCHMARK_CODING_RUNNER_KINDS or raw_agent_type == "coding_agent":
        agent_type = _HubAgentType.CODING.value
    elif raw_agent_type in AGENT_TYPE_LABELS:
        agent_type = raw_agent_type
    else:
        agent_type = _HubAgentType.CHAT.value

    if (
        runner_kind in _BENCHMARK_CODING_RUNNER_KINDS
        or raw_category in ("coding_swe", "terminal_cli")
        or agent_type == _HubAgentType.CODING.value
    ):
        task_type: str | None = _HubTaskType.CODING_TERMINAL.value
    elif raw_category == "customer_service":
        task_type = _HubTaskType.CUSTOMER_SUPPORT.value
    elif raw_domain == "banking_knowledge":
        task_type = _HubTaskType.KNOWLEDGE_SEARCH.value
    elif raw_domain in _DOMAIN_TASK_TYPE:
        task_type = _DOMAIN_TASK_TYPE[raw_domain].value
    else:
        task_type = None

    if raw_domain in _BENCHMARK_DOMAIN_CATEGORY:
        category = _BENCHMARK_DOMAIN_CATEGORY[raw_domain]
    elif raw_domain in CATEGORY_LABELS:
        category = raw_domain
    elif raw_category in CATEGORY_LABELS:
        category = raw_category
    else:
        category = _HubDomain.GENERAL.value

    return agent_type, task_type, category


def _benchmark_import_acquisition(
    latest_import: HarnessBenchmarkImport | None,
    *,
    now: datetime | None = None,
) -> dict[str, Any] | None:
    """Build the unified ``acquisition`` payload from an org's latest non-locked benchmark import."""
    if latest_import is None or latest_import.status == BenchmarkImportStatus.LOCKED:
        return None

    from simulate.services.env_hub.importers.state import (
        upstream_prepare_stale_seconds,
    )

    state = str(latest_import.status)
    is_running = state in _RUNNING_BENCHMARK_IMPORT_STATES
    live_job: HostedHarnessJob | None = None
    if state == BenchmarkImportStatus.LOCKING:
        live_job = latest_import.lock_job if latest_import.lock_job_id else None
    elif state == BenchmarkImportStatus.CHECKING_PARITY:
        live_job = latest_import.parity_job if latest_import.parity_job_id else None

    started_dt = (
        (live_job.created_at if live_job is not None else None)
        or latest_import.updated_at
        or latest_import.created_at
    )
    current_time = now if now is not None else timezone.now()
    threshold = timedelta(seconds=upstream_prepare_stale_seconds())

    stale = False
    if is_running:
        if live_job is not None:
            if live_job.state in (
                HostedHarnessJob.State.FAILED,
                HostedHarnessJob.State.CANCELED,
            ):
                stale = True
            elif live_job.state != HostedHarnessJob.State.COMPLETED:
                ref_dt = live_job.updated_at or live_job.created_at
                if ref_dt is not None and (current_time - ref_dt) > threshold:
                    stale = True
        else:
            ref_dt = latest_import.updated_at or latest_import.created_at
            if ref_dt is not None and (current_time - ref_dt) > threshold:
                stale = True

    error_code: str | None = None
    error_message: str | None = None
    raw_failure = latest_import.job_failure
    if not isinstance(raw_failure, Mapping) and live_job is not None:
        if live_job.state in (
            HostedHarnessJob.State.FAILED,
            HostedHarnessJob.State.CANCELED,
        ) and isinstance(live_job.failure, Mapping):
            raw_failure = live_job.failure
    if isinstance(raw_failure, Mapping):
        error_code = str(raw_failure.get("code") or "") or None
        error_message = str(raw_failure.get("message") or "") or None
    elif state == BenchmarkImportStatus.PARITY_FAILED:
        parity = (
            latest_import.parity_report
            if isinstance(latest_import.parity_report, Mapping)
            else {}
        )
        mismatch = parity.get("mismatch") if isinstance(parity, Mapping) else None
        error_code = "parity_failed"
        if isinstance(mismatch, Mapping) and mismatch.get("why"):
            error_message = str(mismatch["why"])[:500]
        else:
            error_message = "Reference parity check did not match upstream."

    return {
        "kind": "benchmark_import",
        "id": str(latest_import.id),
        "state": state,
        "started_at": started_dt.isoformat() if started_dt is not None else None,
        "error_code": error_code,
        "error_message": error_message,
        "stale": stale,
        "poll_after_seconds": (
            _DEFAULT_ACQUISITION_POLL_SECONDS if is_running and not stale else None
        ),
    }


def _serialize_benchmark_spec_entry(
    spec: Mapping[str, Any],
    latest_import: HarnessBenchmarkImport | None,
    *,
    interest_by_key: dict[str, tuple[int, bool]],
) -> dict[str, Any]:
    """Serialize one importable public/private benchmark spec into the unified catalogue shape."""
    benchmark_id = str(spec["id"])
    entry_key = f"public_benchmark:{benchmark_id}"
    interest_count, user_requested = interest_by_key.get(entry_key, (0, False))
    agent_type, task_type, category = _map_benchmark_facets(spec)
    split_counts = _parse_split_counts(spec.get("default_splits"))
    splits = list(split_counts.keys())
    raw_tasks = spec.get("upstream_total_tasks")
    tasks_count = (
        int(raw_tasks)
        if not isinstance(raw_tasks, bool) and isinstance(raw_tasks, int)
        else None
    )
    upstream_url = _safe_https_url(spec.get("upstream_url"))
    summary = str(spec.get("summary") or "")
    description = str(spec.get("description") or summary)
    acquisition = _benchmark_import_acquisition(latest_import)

    entry_payload: dict[str, Any] = {
        "id": entry_key,
        "entry_key": entry_key,
        "name": str(spec.get("name") or _humanize_name(benchmark_id)),
        "tagline": summary,
        "description": description,
        "source_kind": CatalogueSourceKind.PUBLIC_BENCHMARK.value,
        "source_label": SOURCE_LABELS[CatalogueSourceKind.PUBLIC_BENCHMARK.value],
        "source_host": (
            str(spec.get("upstream") or "").strip()
            or SOURCE_LABELS[CatalogueSourceKind.PUBLIC_BENCHMARK.value]
        ),
        "source_url": upstream_url,
        "agent_type": agent_type,
        "agent_type_label": AGENT_TYPE_LABELS[agent_type],
        "task_type": task_type,
        "task_type_label": TASK_TYPE_LABELS[task_type] if task_type else None,
        "category": category,
        "category_label": CATEGORY_LABELS[category],
        "license_spdx": spec.get("license_spdx") or (str(spec.get("license") or "").strip() or None),
        "license_label": spec.get("license_label"),
        "license_notice": "",
        "commercial_use": spec.get("commercial_use"),
        "backed_task_count": spec.get("backed_task_count"),
        "upstream_total_tasks": tasks_count,
        "evaluation_only": spec.get("evaluation_only"),
        "domain": str(spec.get("domain") or "") or None,
        "module": spec.get("module"),
        "attribution": spec.get("attribution"),
        "support_status": "checks_pending",
        "support_label": SUPPORT_LABELS["checks_pending"],
        "support_note": str(spec.get("access_note") or ""),
        "can_run": False,
        "tasks_count": tasks_count,
        "splits": splits,
        "split_counts": split_counts,
        "rl_access": "not_runnable",
        "rl_access_label": RL_ACCESS_LABELS["not_runnable"],
        "release_version": str(spec.get("default_revision") or "") or None,
        "release_status": "unreleased",
        "release_status_label": RELEASE_STATUS_LABELS["unreleased"],
        "usage_count": 0,
        "interest_count": interest_count,
        "user_requested": user_requested,
        "is_user_added": False,
        "system": str(spec.get("family") or "") != "private",
        "created_at": None,
        "release": None,
        "hub_ref": None,
        "hub_handle": None,
        "hub_name": None,
        "hub_version": None,
        "can_fork": False,
        "can_moderate": False,
        "can_report": False,
        "upstream_ecosystem": None,
        "upstream_tier": None,
        "upstream_state": None,
        "byo_only": False,
        "can_prepare": False,
        "upstream_byo_cli_command": None,
        "upstream_url": upstream_url,
        "acquisition": acquisition,
        "benchmark_id": benchmark_id,
        "created_by_me": False,
    }
    entry_payload["primary_action"] = _primary_action(entry_payload)
    return entry_payload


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


@dataclass(slots=True)
class _NonCommunityContext:
    organization: Any
    user_id: Any
    include_private_hub: bool
    community_hub_enabled: bool
    user_is_maintainer: bool
    usage_by_digest: dict[str, int]
    interest_by_key: dict[str, tuple[int, bool]]
    catalog_by_name: dict[str, dict[str, Any]]
    catalog_by_suite_digest: dict[str, dict[str, Any]]
    trainable_splits_by_suite_id: dict[str, dict[str, int]]
    creator_by_release_id: dict[str, Any]
    release_records: list[dict[str, Any]]
    private_records: list[dict[str, Any]]
    benchmark_specs: list[dict[str, Any]]
    latest_imports_by_benchmark_id: dict[str, HarnessBenchmarkImport]
    external_rows: list[HarnessCatalogueExternalEntry]
    hub_versions: list[EnvHubVersion]
    seen_env_digests: set[str]
    seen_suite_digests: set[str]


def _load_non_community_context(
    organization,
    workspace,
    user,
    *,
    include_private_hub: bool = False,
) -> _NonCommunityContext:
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

    seen_env_digests: set[str] = set()
    seen_suite_digests: set[str] = set()
    seen_hub_entry_ids: set[Any] = set()
    org_releases_by_id: dict[str, dict[str, Any]] = {}
    org_releases_by_digest: dict[str, dict[str, Any]] = {}
    release_records: list[dict[str, Any]] = []
    private_records: list[dict[str, Any]] = []
    hub_versions: list[EnvHubVersion] = []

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

        if matched_hub is not None:
            hub_versions.append(matched_hub)

        release_records.append(
            {
                "release": release,
                "created_at": created_at,
                "manifest": manifest,
                "hub_version": matched_hub,
                "source_kind_override": source_kind_override,
            }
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
            hub_versions.append(private_version)
            if matched_release is not None:
                release_created_at, manifest = release_meta.get(
                    str(matched_release["id"]), (None, {})
                )
                private_records.append(
                    {
                        "kind": "release",
                        "release": matched_release,
                        "created_at": (
                            private_version.published_at
                            or private_version.created_at
                            or release_created_at
                        ),
                        "manifest": manifest,
                        "hub_version": private_version,
                    }
                )
            else:
                private_records.append(
                    {
                        "kind": "hub",
                        "hub_version": private_version,
                    }
                )
            seen_hub_entry_ids.add(private_version.entry_id)
            _record_seen_digests(
                env_digests=(env_digest,),
                suite_digests=(suite_digest,),
                seen_env_digests=seen_env_digests,
                seen_suite_digests=seen_suite_digests,
            )

    external_rows = list(_external_entries_queryset(organization, workspace))

    creator_by_release_id: dict[str, Any] = {}
    non_system_release_ids = [
        str(rec["release"]["id"])
        for rec in release_records
        if not bool(rec["release"].get("system")) and rec["release"].get("id")
    ]
    if non_system_release_ids:
        for row in HarnessBenchmarkImport.no_workspace_objects.filter(
            organization=organization,
            locked_environment_release_id__in=non_system_release_ids,
            deleted=False,
        ).values("locked_environment_release_id", "created_by_id"):
            if row["created_by_id"] is not None:
                creator_by_release_id[str(row["locked_environment_release_id"])] = row[
                    "created_by_id"
                ]

    locked_benchmark_ids: set[str] = set()
    for rec in release_records:
        bench_rel = rec["release"].get("benchmark_release") or {}
        bench_id = str(
            bench_rel.get("benchmark_id")
            or (rec["manifest"] or {}).get("benchmark_id")
            or ""
        ).strip()
        if bench_id:
            locked_benchmark_ids.add(bench_id)

    from simulate.services.harness_releases import in_scope as _in_scope
    from simulate.services.public_benchmarks import list_importable_benchmarks

    raw_benchmark_specs = list_importable_benchmarks(organization)
    benchmark_specs = [
        spec
        for spec in raw_benchmark_specs
        if str(spec.get("id") or "") not in locked_benchmark_ids
    ]
    remaining_benchmark_ids = [
        str(spec["id"]) for spec in benchmark_specs if spec.get("id")
    ]
    latest_imports_by_benchmark_id: dict[str, HarnessBenchmarkImport] = {}
    if remaining_benchmark_ids:
        latest_rows = (
            HarnessBenchmarkImport.no_workspace_objects.filter(
                _in_scope(workspace),
                organization=organization,
                benchmark_id__in=remaining_benchmark_ids,
                deleted=False,
            )
            .exclude(status=BenchmarkImportStatus.LOCKED)
            .select_related("parity_job", "lock_job")
            .order_by("benchmark_id", "-created_at", "-id")
            .distinct("benchmark_id")
        )
        latest_imports_by_benchmark_id = {
            row.benchmark_id: row for row in latest_rows
        }

    return _NonCommunityContext(
        organization=organization,
        user_id=getattr(user, "id", None),
        include_private_hub=include_private_hub,
        community_hub_enabled=community_hub_enabled,
        user_is_maintainer=user_is_maintainer,
        usage_by_digest=usage_by_digest,
        interest_by_key=interest_by_key,
        catalog_by_name=catalog_by_name,
        catalog_by_suite_digest=catalog_by_suite_digest,
        trainable_splits_by_suite_id=trainable_splits_by_suite_id,
        creator_by_release_id=creator_by_release_id,
        release_records=release_records,
        private_records=private_records,
        benchmark_specs=benchmark_specs,
        latest_imports_by_benchmark_id=latest_imports_by_benchmark_id,
        external_rows=external_rows,
        hub_versions=hub_versions,
        seen_env_digests=seen_env_digests,
        seen_suite_digests=seen_suite_digests,
    )


def _serialize_non_community_entries(
    ctx: _NonCommunityContext,
    upstream_pins_by_version_id: Mapping[Any, EnvHubUpstreamPin],
) -> list[dict[str, Any]]:
    entries: list[dict[str, Any]] = []
    for rec in ctx.release_records:
        matched_hub = rec["hub_version"]
        entries.append(
            _serialize_release_entry(
                rec["release"],
                organization=ctx.organization,
                created_at=rec["created_at"],
                manifest=rec["manifest"],
                usage_by_digest=ctx.usage_by_digest,
                interest_by_key=ctx.interest_by_key,
                hub_version=matched_hub,
                upstream_pin=(
                    upstream_pins_by_version_id.get(matched_hub.id)
                    if matched_hub is not None
                    else None
                ),
                source_kind_override=rec["source_kind_override"],
                private_registry_enabled=ctx.include_private_hub,
                community_hub_enabled=ctx.community_hub_enabled,
                user_is_maintainer=ctx.user_is_maintainer,
                user_id=ctx.user_id,
                creator_id=ctx.creator_by_release_id.get(str(rec["release"]["id"])),
                catalog_by_name=ctx.catalog_by_name,
                catalog_by_suite_digest=ctx.catalog_by_suite_digest,
                trainable_splits_by_suite_id=ctx.trainable_splits_by_suite_id,
            )
        )

    for rec in ctx.private_records:
        private_version = rec["hub_version"]
        if rec["kind"] == "release":
            entries.append(
                _serialize_release_entry(
                    rec["release"],
                    organization=ctx.organization,
                    created_at=rec["created_at"],
                    manifest=rec["manifest"],
                    usage_by_digest=ctx.usage_by_digest,
                    interest_by_key=ctx.interest_by_key,
                    hub_version=private_version,
                    upstream_pin=upstream_pins_by_version_id.get(private_version.id),
                    source_kind_override=CatalogueSourceKind.ORGANIZATION.value,
                    entry_key=_hub_entry_key(private_version),
                    private_registry_enabled=ctx.include_private_hub,
                    community_hub_enabled=ctx.community_hub_enabled,
                    user_is_maintainer=ctx.user_is_maintainer,
                    user_id=ctx.user_id,
                    creator_id=ctx.creator_by_release_id.get(
                        str(rec["release"]["id"])
                    ),
                )
            )
        else:
            entries.append(
                _serialize_hub_entry(
                    private_version,
                    organization=ctx.organization,
                    source_kind=CatalogueSourceKind.ORGANIZATION.value,
                    usage_by_digest=ctx.usage_by_digest,
                    interest_by_key=ctx.interest_by_key,
                    private_registry_enabled=ctx.include_private_hub,
                    community_hub_enabled=ctx.community_hub_enabled,
                    user_is_maintainer=ctx.user_is_maintainer,
                    upstream_pin=upstream_pins_by_version_id.get(private_version.id),
                )
            )

    for spec in ctx.benchmark_specs:
        bench_id = str(spec["id"])
        entries.append(
            _serialize_benchmark_spec_entry(
                spec,
                ctx.latest_imports_by_benchmark_id.get(bench_id),
                interest_by_key=ctx.interest_by_key,
            )
        )

    for external in ctx.external_rows:
        entries.append(
            _serialize_external_entry(external, interest_by_key=ctx.interest_by_key)
        )
    return entries


def _serialize_community_versions(
    versions: Sequence[EnvHubVersion],
    ctx: _NonCommunityContext,
    upstream_pins_by_version_id: Mapping[Any, EnvHubUpstreamPin],
    *,
    deduplicate: bool = True,
) -> list[dict[str, Any]]:
    entries: list[dict[str, Any]] = []
    seen_env = set(ctx.seen_env_digests) if deduplicate else set()
    seen_suite = set(ctx.seen_suite_digests) if deduplicate else set()
    for community_version in versions:
        env_digest = community_version.environment_digest or ""
        suite_digest = community_version.suite_digest or ""
        if deduplicate and _digest_already_seen(
            env_digest=env_digest,
            suite_digest=suite_digest,
            seen_env_digests=seen_env,
            seen_suite_digests=seen_suite,
        ):
            continue
        entries.append(
            _serialize_hub_entry(
                community_version,
                organization=ctx.organization,
                source_kind=CatalogueSourceKind.COMMUNITY.value,
                usage_by_digest=ctx.usage_by_digest,
                interest_by_key=ctx.interest_by_key,
                private_registry_enabled=ctx.include_private_hub,
                community_hub_enabled=ctx.community_hub_enabled,
                user_is_maintainer=ctx.user_is_maintainer,
                upstream_pin=upstream_pins_by_version_id.get(community_version.id),
            )
        )
        if deduplicate:
            _record_seen_digests(
                env_digests=(env_digest,),
                suite_digests=(suite_digest,),
                seen_env_digests=seen_env,
                seen_suite_digests=seen_suite,
            )
    return entries


def _visible_entries(
    organization,
    workspace,
    user,
    *,
    include_private_hub: bool = False,
) -> list[dict[str, Any]]:
    ctx = _load_non_community_context(
        organization,
        workspace,
        user,
        include_private_hub=include_private_hub,
    )
    community_versions = (
        _community_hub_versions(
            exclude_env_digests=ctx.seen_env_digests,
            exclude_suite_digests=ctx.seen_suite_digests,
        )
        if ctx.community_hub_enabled
        else ()
    )
    upstream_pins_by_version_id = _upstream_pins_by_version_id(
        [*ctx.hub_versions, *community_versions]
    )
    entries = _serialize_non_community_entries(ctx, upstream_pins_by_version_id)
    if ctx.community_hub_enabled:
        entries.extend(
            _serialize_community_versions(
                community_versions,
                ctx,
                upstream_pins_by_version_id,
            )
        )
    return entries


def _entry_exists_for_org(organization, workspace, entry_key: str) -> bool:
    """Check whether `entry_key` belongs to a visible catalogue entry without aggregating counts."""
    if not entry_key:
        return False
    if entry_key.startswith("public_benchmark:"):
        from simulate.services.public_benchmarks import list_importable_benchmarks

        target_id = entry_key.removeprefix("public_benchmark:")
        if any(
            str(spec.get("id") or "") == target_id
            for spec in list_importable_benchmarks(organization)
        ):
            return True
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
        entry.get("upstream_ecosystem") or "",
        ECOSYSTEM_LABELS.get(entry.get("upstream_ecosystem") or "", ""),
    )
    return any(needle in value.lower() for value in haystacks if value)


def _entry_matches_filters(
    entry: dict[str, Any],
    *,
    q: str = "",
    agent_type: str = "",
    task_type: str = "",
    category: str = "",
    support: str = "",
    split: str = "",
    source: str = "",
    ecosystem: str = "",
    release: str = "",
    acquiring: bool = False,
) -> bool:
    return (
        _matches_query(entry, q)
        and (not agent_type or entry["agent_type"] == agent_type)
        and (not task_type or entry["task_type"] == task_type)
        and (not category or entry["category"] == category)
        and (not support or entry["support_status"] == support)
        and (not split or split in entry["splits"])
        and (not source or entry["source_kind"] == source)
        and (not ecosystem or entry.get("upstream_ecosystem") == ecosystem)
        and (not release or entry["release_status"] == release)
        and (not acquiring or entry.get("acquisition") is not None)
    )


def _created_timestamp(value: str | None) -> float | None:
    if not value:
        return None
    return datetime.fromisoformat(value).timestamp()


def _entry_sort_key(item: dict[str, Any], sort: str) -> tuple[Any, ...]:
    if sort == "name":
        return (item["name"].lower(), item["entry_key"])
    if sort == "tasks":
        return (
            item["tasks_count"] is None,
            -(item["tasks_count"] or 0),
            item["name"].lower(),
        )
    if sort == "recent":
        return (
            item["created_at"] is None,
            -(_created_timestamp(item["created_at"]) or 0.0),
            item["name"].lower(),
        )
    # Default: most_used
    return (
        -item["usage_count"],
        0 if item["support_status"] == "ready_to_run" else 1,
        -item["interest_count"],
        item["name"].lower(),
    )


def _community_version_sort_key(
    hub_version: EnvHubVersion,
    *,
    sort: str,
    usage_by_digest: Mapping[str, int],
    interest_by_key: Mapping[str, tuple[int, bool]],
) -> tuple[Any, ...]:
    entry = hub_version.entry
    name_lower = (entry.title or _humanize_name(entry.name)).lower()
    if sort == "name":
        return (name_lower, _hub_entry_key(hub_version))
    if sort == "tasks":
        tasks_count = (
            int(hub_version.task_count) if hub_version.task_count is not None else None
        )
        return (tasks_count is None, -(tasks_count or 0), name_lower)
    if sort == "recent":
        created_at = hub_version.published_at or hub_version.created_at
        return (
            created_at is None,
            -(created_at.timestamp() if created_at is not None else 0.0),
            name_lower,
        )
    usage_count = usage_by_digest.get(hub_version.environment_digest or "", 0)
    interest_count, _ = interest_by_key.get(_hub_entry_key(hub_version), (0, False))
    return (-usage_count, 1, -interest_count, name_lower)


def _sort_entries(entries: list[dict[str, Any]], sort: str) -> list[dict[str, Any]]:
    return sorted(entries, key=lambda item: _entry_sort_key(item, sort))


def _facet_options(
    labels: dict[str, str], counts: dict[str, int]
) -> list[dict[str, Any]]:
    return [
        {"value": key, "label": label, "count": counts[key]}
        for key, label in labels.items()
        if counts.get(key, 0) > 0
    ]


def _empty_facet_counts() -> dict[str, dict[str, int]]:
    return {
        "agent_type": {},
        "task_type": {},
        "category": {},
        "support": {},
        "split": {},
        "source": {},
        "ecosystem": {},
        "release": {},
    }


def _facet_counts_from_entries(
    entries: Sequence[dict[str, Any]],
) -> dict[str, dict[str, int]]:
    counts = _empty_facet_counts()
    agent_counts = counts["agent_type"]
    task_counts = counts["task_type"]
    category_counts = counts["category"]
    support_counts = counts["support"]
    split_counts = counts["split"]
    source_counts = counts["source"]
    ecosystem_counts = counts["ecosystem"]
    release_counts = counts["release"]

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
        ecosystem = entry.get("upstream_ecosystem")
        if ecosystem:
            ecosystem_counts[ecosystem] = ecosystem_counts.get(ecosystem, 0) + 1
        release_counts[entry["release_status"]] = (
            release_counts.get(entry["release_status"], 0) + 1
        )
    return counts


def _merge_facet_counts(
    base_counts: Mapping[str, Mapping[str, int]],
    extra_counts: Mapping[str, Mapping[str, int]],
) -> dict[str, dict[str, int]]:
    merged = _empty_facet_counts()
    for bucket, target in merged.items():
        for key, value in base_counts.get(bucket, {}).items():
            target[key] = target.get(key, 0) + value
        for key, value in extra_counts.get(bucket, {}).items():
            target[key] = target.get(key, 0) + value
    return merged


def _facets_from_counts(
    counts: Mapping[str, Mapping[str, int]],
    *,
    include_community_source: bool = True,
) -> dict[str, list[dict[str, Any]]]:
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
        "agent_type": _facet_options(AGENT_TYPE_LABELS, dict(counts["agent_type"])),
        "task_type": _facet_options(TASK_TYPE_LABELS, dict(counts["task_type"])),
        "category": _facet_options(CATEGORY_LABELS, dict(counts["category"])),
        "support": _facet_options(SUPPORT_LABELS, dict(counts["support"])),
        "split": _facet_options(SPLIT_LABELS, dict(counts["split"])),
        "source": _facet_options(source_labels, dict(counts["source"])),
        "ecosystem": _facet_options(ECOSYSTEM_LABELS, dict(counts["ecosystem"])),
        "release": _facet_options(RELEASE_STATUS_LABELS, dict(counts["release"])),
    }


def _build_facets(
    entries: list[dict[str, Any]],
    *,
    include_community_source: bool = True,
) -> dict[str, list[dict[str, Any]]]:
    return _facets_from_counts(
        _facet_counts_from_entries(entries),
        include_community_source=include_community_source,
    )


def _community_facet_counts(
    base_community_qs,
    *,
    limit: int | None = None,
) -> tuple[dict[str, dict[str, int]], int]:
    """Aggregate unfiltered community facet counts in SQL without instantiating ORM rows."""
    if limit is not None:
        limited_ids = base_community_qs.order_by(
            "-published_at", "-semver_key", "-id"
        ).values("id")[:limit]
        facet_qs = public_versions().select_related(None).filter(id__in=limited_ids)
    else:
        facet_qs = base_community_qs.select_related(None).order_by()

    scheduling_q = (
        Q(entry__title__icontains="scheduling")
        | Q(entry__title__icontains="appointment")
        | Q(entry__summary__icontains="scheduling")
        | Q(entry__summary__icontains="appointment")
    )
    agg_rows = facet_qs.values("domain", "certification_status", "modalities").annotate(
        total_cnt=Count("id"),
        sched_cnt=Count("id", filter=scheduling_q),
        train_cnt=Count("id", filter=Q(split_counts__train__gt=0)),
        val_cnt=Count("id", filter=Q(split_counts__validation__gt=0)),
        test_cnt=Count("id", filter=Q(split_counts__test__gt=0)),
    )

    counts = _empty_facet_counts()
    community_total = 0
    for row in agg_rows:
        group_total = int(row["total_cnt"] or 0)
        if group_total <= 0:
            continue
        community_total += group_total
        counts["source"][CatalogueSourceKind.COMMUNITY.value] = (
            counts["source"].get(CatalogueSourceKind.COMMUNITY.value, 0) + group_total
        )
        counts["support"]["checks_pending"] = (
            counts["support"].get("checks_pending", 0) + group_total
        )
        release_status = (
            "locked"
            if row["certification_status"] == EnvHubCertification.CERTIFIED.value
            else "preview"
        )
        counts["release"][release_status] = (
            counts["release"].get(release_status, 0) + group_total
        )

        normalized_domain = (row["domain"] or "").strip().lower()
        category = (
            normalized_domain
            if normalized_domain in CATEGORY_LABELS
            else _HubDomain.GENERAL.value
        )
        counts["category"][category] = counts["category"].get(category, 0) + group_total

        raw_agent_type = _agent_type_from_modalities(row["modalities"])
        agent_type = (
            raw_agent_type
            if raw_agent_type in AGENT_TYPE_LABELS
            else _HubAgentType.CHAT.value
        )
        counts["agent_type"][agent_type] = (
            counts["agent_type"].get(agent_type, 0) + group_total
        )

        sched_cnt = int(row["sched_cnt"] or 0)
        if (
            agent_type == _HubAgentType.VOICE.value
            and normalized_domain in _SCHEDULING_DOMAINS
        ):
            counts["task_type"][_HubTaskType.SCHEDULING.value] = (
                counts["task_type"].get(_HubTaskType.SCHEDULING.value, 0) + group_total
            )
        else:
            if sched_cnt > 0:
                counts["task_type"][_HubTaskType.SCHEDULING.value] = (
                    counts["task_type"].get(_HubTaskType.SCHEDULING.value, 0)
                    + sched_cnt
                )
            non_sched = group_total - sched_cnt
            if non_sched > 0:
                mapped_task = _DOMAIN_TASK_TYPE.get(normalized_domain)
                if mapped_task is not None:
                    counts["task_type"][mapped_task.value] = (
                        counts["task_type"].get(mapped_task.value, 0) + non_sched
                    )
                elif agent_type == _HubAgentType.CODING.value:
                    counts["task_type"][_HubTaskType.CODING_TERMINAL.value] = (
                        counts["task_type"].get(_HubTaskType.CODING_TERMINAL.value, 0)
                        + non_sched
                    )

        train_cnt = int(row["train_cnt"] or 0)
        val_cnt = int(row["val_cnt"] or 0)
        test_cnt = int(row["test_cnt"] or 0)
        if train_cnt > 0:
            counts["split"]["train"] = counts["split"].get("train", 0) + train_cnt
        if val_cnt > 0:
            counts["split"]["validation"] = (
                counts["split"].get("validation", 0) + val_cnt
            )
        if test_cnt > 0:
            counts["split"]["test"] = counts["split"].get("test", 0) + test_cnt

    if community_total > 0:
        id_subquery = facet_qs.values("id")
        eco_rows = (
            EnvHubUpstreamPin.no_workspace_objects.filter(
                Q(sealed_version_id__in=id_subquery)
                | Q(pointer_version_id__in=id_subquery)
                | Q(certifying_version_id__in=id_subquery),
                deleted=False,
            )
            .values("ecosystem")
            .annotate(cnt=Count("id", distinct=True))
        )
        for eco_row in eco_rows:
            eco = eco_row.get("ecosystem")
            cnt = int(eco_row.get("cnt") or 0)
            if eco and cnt > 0:
                counts["ecosystem"][eco] = counts["ecosystem"].get(eco, 0) + cnt

    return counts, community_total


def _paginate_community_with_python_filters(
    filtered_community_qs,
    *,
    filtered_non_community: list[dict[str, Any]],
    ctx: _NonCommunityContext,
    q: str,
    agent_type: str,
    task_type: str,
    split: str,
    sort: str,
    offset: int,
    page_size: int,
) -> tuple[list[dict[str, Any]], int]:
    """Scan lightweight scalar tuples for Python-only community filters and hydrate only the winning page."""
    needle = q.strip().lower()
    matched_community: list[tuple[tuple[Any, ...], Any]] = []
    scalar_qs = filtered_community_qs.select_related(None).values_list(
        "id",
        "domain",
        "modalities",
        "split_counts",
        "entry__title",
        "entry__summary",
        "entry__name",
        "entry__publisher__handle",
        "entry__publisher__display_name",
        "task_count",
        "published_at",
        "created_at",
        "environment_digest",
    )
    for (
        version_id,
        domain,
        modalities,
        raw_split_counts,
        title,
        summary,
        entry_name,
        publisher_handle,
        publisher_display_name,
        task_count,
        published_at,
        created_at,
        environment_digest,
    ) in scalar_qs.iterator(chunk_size=1000):
        raw_agent_type = _agent_type_from_modalities(modalities)
        resolved_agent = (
            raw_agent_type
            if raw_agent_type in AGENT_TYPE_LABELS
            else _HubAgentType.CHAT.value
        )
        if agent_type and resolved_agent != agent_type:
            continue

        normalized_domain = (domain or "").strip().lower()
        resolved_category = (
            normalized_domain
            if normalized_domain in CATEGORY_LABELS
            else _HubDomain.GENERAL.value
        )
        entry_text = f"{title or ''} {summary or ''}".lower()
        if any(signal.value in entry_text for signal in _SCHEDULING_SIGNALS) or (
            resolved_agent == _HubAgentType.VOICE.value
            and normalized_domain in _SCHEDULING_DOMAINS
        ):
            resolved_task: str | None = _HubTaskType.SCHEDULING.value
        else:
            mapped_task = _DOMAIN_TASK_TYPE.get(normalized_domain)
            if mapped_task is not None:
                resolved_task = mapped_task.value
            elif resolved_agent == _HubAgentType.CODING.value:
                resolved_task = _HubTaskType.CODING_TERMINAL.value
            else:
                resolved_task = None
        if task_type and resolved_task != task_type:
            continue

        parsed_splits = _parse_split_counts(raw_split_counts)
        if split and split not in parsed_splits:
            continue

        display_name = title or _humanize_name(entry_name)
        entry_key = f"hub:{publisher_handle}/{entry_name}"
        if needle:
            haystacks = (
                display_name,
                summary or "",
                publisher_display_name or f"@{publisher_handle}",
                SOURCE_LABELS[CatalogueSourceKind.COMMUNITY.value],
                CATEGORY_LABELS.get(resolved_category, ""),
                TASK_TYPE_LABELS.get(resolved_task, "") if resolved_task else "",
                AGENT_TYPE_LABELS.get(resolved_agent, ""),
                f"@{publisher_handle}/{entry_name}",
            )
            if not any(needle in value.lower() for value in haystacks if value):
                continue

        name_lower = display_name.lower()
        if sort == "name":
            sort_key: tuple[Any, ...] = (name_lower, entry_key)
        elif sort == "tasks":
            t_count = int(task_count) if task_count is not None else None
            sort_key = (t_count is None, -(t_count or 0), name_lower)
        elif sort == "recent":
            ts_dt = published_at or created_at
            sort_key = (
                ts_dt is None,
                -(ts_dt.timestamp() if ts_dt is not None else 0.0),
                name_lower,
            )
        else:
            usage_count = ctx.usage_by_digest.get(environment_digest or "", 0)
            interest_count, _ = ctx.interest_by_key.get(entry_key, (0, False))
            sort_key = (-usage_count, 1, -interest_count, name_lower)

        matched_community.append((sort_key, version_id))

    filtered_total = len(filtered_non_community) + len(matched_community)
    if offset >= filtered_total:
        return [], filtered_total

    combined: list[tuple[tuple[Any, ...], str, Any]] = [
        (_entry_sort_key(entry, sort), "nc", entry) for entry in filtered_non_community
    ]
    combined.extend((s_key, "c", ver_id) for s_key, ver_id in matched_community)
    combined.sort(key=lambda item: item[0])
    page_slice = combined[offset : offset + page_size]

    page_version_ids = [payload for _, kind, payload in page_slice if kind == "c"]
    versions_by_id: dict[Any, EnvHubVersion] = {}
    page_pins: dict[Any, EnvHubUpstreamPin] = {}
    if page_version_ids:
        hydrated_versions = list(
            public_versions()
            .defer(*DEFERRED_LIST_FIELDS)
            .filter(id__in=page_version_ids)
        )
        versions_by_id = {ver.id: ver for ver in hydrated_versions}
        page_pins = _upstream_pins_by_version_id(hydrated_versions)

    paged_results: list[dict[str, Any]] = []
    for _, kind, payload in page_slice:
        if kind == "nc":
            paged_results.append(payload)
        else:
            ver = versions_by_id.get(payload)
            if ver is not None:
                paged_results.append(
                    _serialize_hub_entry(
                        ver,
                        organization=ctx.organization,
                        source_kind=CatalogueSourceKind.COMMUNITY.value,
                        usage_by_digest=ctx.usage_by_digest,
                        interest_by_key=ctx.interest_by_key,
                        private_registry_enabled=ctx.include_private_hub,
                        community_hub_enabled=ctx.community_hub_enabled,
                        user_is_maintainer=ctx.user_is_maintainer,
                        upstream_pin=page_pins.get(ver.id),
                    )
                )
    return paged_results, filtered_total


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
    ecosystem: str = "",
    release: str = "",
    acquiring: bool = False,
    sort: str = "most_used",
    page: int | None = None,
    page_size: int | None = None,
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
    resolved_sort = sort or "most_used"
    is_paginated = page is not None or page_size is not None

    ctx = _load_non_community_context(
        organization,
        workspace,
        user,
        include_private_hub=private_registry_enabled,
    )
    skip_community = (
        not community_hub_enabled
        or (bool(source) and source != CatalogueSourceKind.COMMUNITY.value)
        or (bool(support) and support != "checks_pending")
        or release == "unreleased"
    )

    if not is_paginated:
        unpaginated_limit = _resolve_unpaginated_community_limit()
        has_community_narrowing_filters = bool(
            skip_community
            or q
            or agent_type
            or task_type
            or category
            or support
            or split
            or ecosystem
            or release
            or acquiring
        )

        if not community_hub_enabled:
            pins = _upstream_pins_by_version_id(ctx.hub_versions)
            all_entries = _serialize_non_community_entries(ctx, pins)
            facets = _build_facets(all_entries, include_community_source=False)
            filtered = [
                entry
                for entry in all_entries
                if _entry_matches_filters(
                    entry,
                    q=q,
                    agent_type=agent_type,
                    task_type=task_type,
                    category=category,
                    support=support,
                    split=split,
                    source=source,
                    ecosystem=ecosystem,
                    release=release,
                    acquiring=acquiring,
                )
            ]
            ordered = _sort_entries(filtered, resolved_sort)
            total = len(all_entries)
        elif not has_community_narrowing_filters:
            # Unfiltered or source=community only: single bounded SQL query + single pin batch.
            community_versions = _community_hub_versions(
                limit=unpaginated_limit,
                exclude_env_digests=ctx.seen_env_digests,
                exclude_suite_digests=ctx.seen_suite_digests,
            )
            pins = _upstream_pins_by_version_id(
                [*ctx.hub_versions, *community_versions]
            )
            all_entries = _serialize_non_community_entries(ctx, pins)
            all_entries.extend(
                _serialize_community_versions(community_versions, ctx, pins)
            )
            facets = _build_facets(all_entries, include_community_source=True)
            filtered = [
                entry
                for entry in all_entries
                if _entry_matches_filters(
                    entry,
                    q=q,
                    agent_type=agent_type,
                    task_type=task_type,
                    category=category,
                    support=support,
                    split=split,
                    source=source,
                    ecosystem=ecosystem,
                    release=release,
                    acquiring=acquiring,
                )
            ]
            ordered = _sort_entries(filtered, resolved_sort)
            total = len(all_entries)
        else:
            community_versions = (
                ()
                if skip_community
                else _community_hub_versions(
                    limit=unpaginated_limit,
                    ecosystem=ecosystem,
                    q=q,
                    category=category,
                    release=release,
                    acquiring=acquiring,
                    exclude_env_digests=ctx.seen_env_digests,
                    exclude_suite_digests=ctx.seen_suite_digests,
                )
            )
            pins = _upstream_pins_by_version_id(
                [*ctx.hub_versions, *community_versions]
            )
            non_community_entries = _serialize_non_community_entries(ctx, pins)
            community_entries = (
                _serialize_community_versions(community_versions, ctx, pins)
                if community_versions
                else []
            )
            candidate_entries = [*non_community_entries, *community_entries]
            filtered = [
                entry
                for entry in candidate_entries
                if _entry_matches_filters(
                    entry,
                    q=q,
                    agent_type=agent_type,
                    task_type=task_type,
                    category=category,
                    support=support,
                    split=split,
                    source=source,
                    ecosystem=ecosystem,
                    release=release,
                    acquiring=acquiring,
                )
            ]
            ordered = _sort_entries(filtered, resolved_sort)

            base_community_qs = _community_base_queryset(
                exclude_env_digests=ctx.seen_env_digests,
                exclude_suite_digests=ctx.seen_suite_digests,
                defer_list_fields=False,
            )
            community_facet_counts, community_total = _community_facet_counts(
                base_community_qs,
                limit=unpaginated_limit,
            )
            merged_counts = _merge_facet_counts(
                _facet_counts_from_entries(non_community_entries),
                community_facet_counts,
            )
            facets = _facets_from_counts(merged_counts, include_community_source=True)
            total = len(non_community_entries) + community_total

        filtered_total = len(ordered)
        return {
            "results": ordered,
            "total": total,
            "filtered_total": filtered_total,
            "page": 1,
            "page_size": filtered_total or DEFAULT_CATALOGUE_PAGE_SIZE,
            "total_pages": 1,
            "facets": facets,
            "features": _catalogue_features(
                private_registry_enabled=private_registry_enabled
            ),
        }

    # Paginated request: SQL pushdown + SQL COUNT(*) + tight OFFSET/LIMIT + page-only pin batch.
    resolved_page = max(1, int(page)) if page is not None else 1
    resolved_page_size = (
        min(MAX_CATALOGUE_PAGE_SIZE, max(1, int(page_size)))
        if page_size is not None
        else DEFAULT_CATALOGUE_PAGE_SIZE
    )
    offset = (resolved_page - 1) * resolved_page_size

    non_community_pins = _upstream_pins_by_version_id(ctx.hub_versions)
    non_community_entries = _serialize_non_community_entries(ctx, non_community_pins)
    filtered_non_community = _sort_entries(
        [
            entry
            for entry in non_community_entries
            if _entry_matches_filters(
                entry,
                q=q,
                agent_type=agent_type,
                task_type=task_type,
                category=category,
                support=support,
                split=split,
                source=source,
                ecosystem=ecosystem,
                release=release,
                acquiring=acquiring,
            )
        ],
        resolved_sort,
    )

    if community_hub_enabled:
        base_community_qs = _community_base_queryset(
            exclude_env_digests=ctx.seen_env_digests,
            exclude_suite_digests=ctx.seen_suite_digests,
        )
        community_facet_counts, community_total = _community_facet_counts(
            base_community_qs,
            limit=None,
        )
        merged_counts = _merge_facet_counts(
            _facet_counts_from_entries(non_community_entries),
            community_facet_counts,
        )
        facets = _facets_from_counts(merged_counts, include_community_source=True)
        total = len(non_community_entries) + community_total
    else:
        base_community_qs = None
        facets = _build_facets(non_community_entries, include_community_source=False)
        total = len(non_community_entries)

    if skip_community or base_community_qs is None:
        filtered_total = len(filtered_non_community)
        total_pages = max(1, math.ceil(filtered_total / resolved_page_size))
        paged_results = filtered_non_community[offset : offset + resolved_page_size]
    else:
        filtered_community_qs = _apply_community_sql_filters(
            base_community_qs,
            ecosystem=ecosystem,
            q=q,
            category=category,
            release=release,
            acquiring=acquiring,
        )
        needle = q.strip().lower()
        needs_python_community_filter = bool(
            agent_type
            or task_type
            or split
            or (needle and _q_matches_agent_or_task_label(needle))
        )
        if needs_python_community_filter:
            paged_results, filtered_total = _paginate_community_with_python_filters(
                filtered_community_qs,
                filtered_non_community=filtered_non_community,
                ctx=ctx,
                q=q,
                agent_type=agent_type,
                task_type=task_type,
                split=split,
                sort=resolved_sort,
                offset=offset,
                page_size=resolved_page_size,
            )
            total_pages = max(1, math.ceil(filtered_total / resolved_page_size))
        else:
            community_filtered_total = filtered_community_qs.count()
            n_nc = len(filtered_non_community)
            filtered_total = n_nc + community_filtered_total
            total_pages = max(1, math.ceil(filtered_total / resolved_page_size))

            if offset >= filtered_total:
                paged_results = []
            elif community_filtered_total == 0:
                paged_results = filtered_non_community[
                    offset : offset + resolved_page_size
                ]
            else:
                ordered_community_qs = _order_community_queryset(
                    filtered_community_qs,
                    sort=resolved_sort,
                    usage_by_digest=ctx.usage_by_digest,
                    interest_by_key=ctx.interest_by_key,
                )
                b_start = max(0, offset - n_nc)
                b_end = offset + resolved_page_size
                window_versions = tuple(ordered_community_qs[b_start:b_end])

                if n_nc == 0:
                    page_items: list[tuple[str, Any]] = [
                        ("c", ver) for ver in window_versions
                    ]
                elif b_start == 0:
                    merged_items: list[tuple[tuple[Any, ...], str, Any]] = [
                        (_entry_sort_key(entry, resolved_sort), "nc", entry)
                        for entry in filtered_non_community
                    ]
                    merged_items.extend(
                        (
                            _community_version_sort_key(
                                ver,
                                sort=resolved_sort,
                                usage_by_digest=ctx.usage_by_digest,
                                interest_by_key=ctx.interest_by_key,
                            ),
                            "c",
                            ver,
                        )
                        for ver in window_versions
                    )
                    merged_items.sort(key=lambda item: item[0])
                    page_items = [
                        (kind, payload)
                        for _, kind, payload in merged_items[
                            offset : offset + resolved_page_size
                        ]
                    ]
                elif window_versions:
                    pivot_key = _community_version_sort_key(
                        window_versions[0],
                        sort=resolved_sort,
                        usage_by_digest=ctx.usage_by_digest,
                        interest_by_key=ctx.interest_by_key,
                    )
                    nc_before_count = 0
                    nc_at_or_after: list[tuple[tuple[Any, ...], str, Any]] = []
                    for entry in filtered_non_community:
                        e_key = _entry_sort_key(entry, resolved_sort)
                        if e_key < pivot_key:
                            nc_before_count += 1
                        else:
                            nc_at_or_after.append((e_key, "nc", entry))
                    prefix_count = b_start + nc_before_count
                    merged_items = list(nc_at_or_after)
                    merged_items.extend(
                        (
                            _community_version_sort_key(
                                ver,
                                sort=resolved_sort,
                                usage_by_digest=ctx.usage_by_digest,
                                interest_by_key=ctx.interest_by_key,
                            ),
                            "c",
                            ver,
                        )
                        for ver in window_versions
                    )
                    merged_items.sort(key=lambda item: item[0])
                    local_offset = max(0, offset - prefix_count)
                    page_items = [
                        (kind, payload)
                        for _, kind, payload in merged_items[
                            local_offset : local_offset + resolved_page_size
                        ]
                    ]
                else:
                    page_items = []

                page_community_versions = [
                    payload for kind, payload in page_items if kind == "c"
                ]
                page_pins = _upstream_pins_by_version_id(page_community_versions)
                paged_results = [
                    payload
                    if kind == "nc"
                    else _serialize_hub_entry(
                        payload,
                        organization=ctx.organization,
                        source_kind=CatalogueSourceKind.COMMUNITY.value,
                        usage_by_digest=ctx.usage_by_digest,
                        interest_by_key=ctx.interest_by_key,
                        private_registry_enabled=ctx.include_private_hub,
                        community_hub_enabled=ctx.community_hub_enabled,
                        user_is_maintainer=ctx.user_is_maintainer,
                        upstream_pin=page_pins.get(payload.id),
                    )
                    for kind, payload in page_items
                ]

    return {
        "results": paged_results,
        "total": total,
        "filtered_total": filtered_total,
        "page": resolved_page,
        "page_size": resolved_page_size,
        "total_pages": total_pages,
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
