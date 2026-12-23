"""Unified Environment Catalogue service.

Single source of truth combining registered environment releases (via `list_releases`) and
organization/workspace-scoped external links (`HarnessCatalogueExternalEntry`), enriched with
org-scoped DB-aggregated usage and interest counts. Pure typed, HTTP-free business logic.
"""

from __future__ import annotations

import ipaddress
import re
from collections.abc import Collection, Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import Any
from urllib.parse import urlsplit

import structlog
from django.db import IntegrityError, transaction
from django.db.models import Count, Q

from simulate.models import (
    HarnessAgentBinding,
    HarnessCatalogueExternalEntry,
    HarnessCatalogueInterest,
    HarnessEnvironmentRelease,
)
from simulate.services.harness_releases import (
    base_suite_of as _base_suite_of,
)
from simulate.services.harness_releases import (
    list_releases,
)
from simulate.services.hosted_harness import HostedHarnessError

logger = structlog.get_logger(__name__)

SOURCE_LABELS: dict[str, str] = {
    "futureagi": "Future AGI",
    "public_benchmark": "Public benchmark",
    "open_environments": "Open environments",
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


@dataclass(frozen=True)
class _ReadyEnvironmentMetadata:
    agent_type: str
    task_type: str
    category: str


KNOWN_READY_METADATA: dict[str, _ReadyEnvironmentMetadata] = {
    "banking": _ReadyEnvironmentMetadata(
        agent_type="chat", task_type="transactions_billing", category="banking"
    ),
    "clinic_scheduling": _ReadyEnvironmentMetadata(
        agent_type="voice", task_type="scheduling", category="healthcare"
    ),
    "hr": _ReadyEnvironmentMetadata(
        agent_type="chat", task_type="hr_it_ops", category="hr"
    ),
    "internal_it": _ReadyEnvironmentMetadata(
        agent_type="chat", task_type="hr_it_ops", category="it_ops"
    ),
    "internal_knowledge": _ReadyEnvironmentMetadata(
        agent_type="chat", task_type="knowledge_search", category="knowledge"
    ),
    "retail": _ReadyEnvironmentMetadata(
        agent_type="chat", task_type="customer_support", category="retail"
    ),
    "saas_subscriptions": _ReadyEnvironmentMetadata(
        agent_type="chat", task_type="transactions_billing", category="saas"
    ),
    "sales_intake": _ReadyEnvironmentMetadata(
        agent_type="chat", task_type="sales_crm", category="sales"
    ),
    "service_scheduling": _ReadyEnvironmentMetadata(
        agent_type="voice", task_type="scheduling", category="general"
    ),
}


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
    evaluation_only: bool = False,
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

    rl_access = (
        "rl_ready"
        if parsed_trainer_splits.get("train", 0) > 0 and not evaluation_only
        else "eval_only"
    )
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


def _serialize_release_entry(
    release: dict[str, Any],
    *,
    created_at: datetime | None,
    manifest: dict[str, Any],
    usage_by_digest: dict[str, int],
    interest_by_key: dict[str, tuple[int, bool]],
    catalog_by_name: dict[str, dict[str, Any]] | None = None,
    catalog_by_suite_digest: dict[str, dict[str, Any]] | None = None,
    trainable_splits_by_suite_id: Mapping[str, dict[str, int]] | None = None,
) -> dict[str, Any]:
    raw_name = str(release["name"])
    normalized = _normalize_name(raw_name)
    known = KNOWN_READY_METADATA.get(normalized)
    catalogue = release.get("catalogue") or {}
    metadata = manifest.get("metadata") or {}
    is_system = bool(release.get("system"))

    benchmark_release = release.get("benchmark_release") or {}
    benchmark_name = str(
        benchmark_release.get("benchmark_name") or manifest.get("benchmark_name") or ""
    ).strip()

    source_kind = _release_source_kind(release, manifest)
    raw_source_host = catalogue.get("source_host") or metadata.get("source_host")
    if raw_source_host:
        source_host = str(raw_source_host)
    elif source_kind == "public_benchmark":
        source_host = (
            str(benchmark_release.get("upstream") or "").strip()
            or SOURCE_LABELS[source_kind]
        )
    elif not is_system:
        source_host = "Workspace"
    elif source_kind == "futureagi":
        source_host = "Future AGI"
    else:
        source_host = SOURCE_LABELS[source_kind]

    raw_source_url = catalogue.get("source_url") or metadata.get("source_url")
    source_url = _safe_https_url(raw_source_url)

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
        catalogue.get("agent_type")
        or metadata.get("agent_type")
        or catalogue.get("channel")
    )
    if raw_agent_type in AGENT_TYPE_LABELS:
        agent_type: str | None = str(raw_agent_type)
    elif known is not None:
        agent_type = known.agent_type
    else:
        agent_type = "chat"

    raw_task_type = catalogue.get("task_type") or metadata.get("task_type")
    if raw_task_type in TASK_TYPE_LABELS:
        task_type: str | None = str(raw_task_type)
    elif known is not None:
        task_type = known.task_type
    else:
        task_type = None

    raw_category = catalogue.get("category") or metadata.get("category")
    if raw_category in CATEGORY_LABELS:
        category: str | None = str(raw_category)
    elif known is not None:
        category = known.category
    else:
        category = "general"

    version = metadata.get("version") or manifest.get("version")
    release_version = (
        str(version) if version else str(release["digest"]).removeprefix("sha256:")[:12]
    )

    entry_key = _release_entry_key(release, manifest)
    interest_count, user_requested = interest_by_key.get(entry_key, (0, False))

    derived_from = release.get("derived_from") or None
    if derived_from:
        source_title = str(
            derived_from.get("title")
            or _humanize_name(str(derived_from.get("name") or ""))
        )
        title = f"{source_title} · copy"
    else:
        title = str(
            catalogue.get("title") or benchmark_name or _humanize_name(raw_name)
        )
    summary = str(catalogue.get("summary") or "")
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

    evaluation_only = bool(
        (base_suite or {}).get("evaluation_only")
        or (catalog_meta or {}).get("evaluation_only")
        or benchmark_release.get("test_only")
    )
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
        evaluation_only=evaluation_only,
        trainer_splits=trainer_splits,
    )

    return {
        "id": str(release["id"]),
        "entry_key": entry_key,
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
        "license_spdx": catalog_meta["license_spdx"] if catalog_meta else None,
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
    }


def _safe_trainable_ready_splits(
    organization,
    workspace,
    *,
    suite_ids: Collection[str],
    catalog_by_name: Mapping[str, dict[str, Any]],
    catalog_by_suite_digest: Mapping[str, dict[str, Any]],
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
            catalog_by_name=catalog_by_name,
            catalog_by_suite_digest=catalog_by_suite_digest,
        )
    except Exception:
        logger.exception(
            "catalogue_ready_suites_failed",
            organization_id=str(getattr(organization, "id", "") or ""),
            suite_count=len(suite_ids),
        )
        return {}


def _visible_entries(organization, workspace, user) -> list[dict[str, Any]]:
    releases = list_releases(organization, workspace)
    release_ids = [item["id"] for item in releases]
    release_meta: dict[str, tuple[datetime | None, dict[str, Any]]] = {}
    if release_ids:
        for row in HarnessEnvironmentRelease.no_workspace_objects.filter(
            id__in=release_ids
        ).values("id", "created_at", "manifest"):
            release_meta[str(row["id"])] = (row["created_at"], row["manifest"] or {})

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
        catalog_by_name=catalog_by_name,
        catalog_by_suite_digest=catalog_by_suite_digest,
    )

    entries: list[dict[str, Any]] = []
    for release in releases:
        created_at, manifest = release_meta.get(str(release["id"]), (None, {}))
        entries.append(
            _serialize_release_entry(
                release,
                created_at=created_at,
                manifest=manifest,
                usage_by_digest=usage_by_digest,
                interest_by_key=interest_by_key,
                catalog_by_name=catalog_by_name,
                catalog_by_suite_digest=catalog_by_suite_digest,
                trainable_splits_by_suite_id=trainable_splits_by_suite_id,
            )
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


def _build_facets(entries: list[dict[str, Any]]) -> dict[str, list[dict[str, Any]]]:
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

    return {
        "agent_type": _facet_options(AGENT_TYPE_LABELS, agent_counts),
        "task_type": _facet_options(TASK_TYPE_LABELS, task_counts),
        "category": _facet_options(CATEGORY_LABELS, category_counts),
        "support": _facet_options(SUPPORT_LABELS, support_counts),
        "split": _facet_options(SPLIT_LABELS, split_counts),
        "source": _facet_options(SOURCE_LABELS, source_counts),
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
) -> dict[str, Any]:
    """Return the filtered, sorted environment catalogue and unfiltered facet counts."""
    all_entries = _visible_entries(organization, workspace, user)
    facets = _build_facets(all_entries)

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
