"""Selectors for public Environment Hub reads.

`public_versions()` is the single definition of a publicly visible version.
Every public list and detail read routes through it.
"""

from __future__ import annotations

from django.db.models import F, Q, QuerySet

from simulate.models.env_hub import (
    EnvHubEntry,
    EnvHubEntryStatus,
    EnvHubEvalCard,
    EnvHubReplay,
    EnvHubVersion,
    EnvHubVisibility,
)

DEFERRED_LIST_FIELDS: tuple[str, ...] = (
    "preview",
    "certification_report",
    "parent_version__preview",
    "parent_version__certification_report",
)

PUBLIC_NOTICE_STATUSES: tuple[EnvHubEntryStatus, ...] = (
    EnvHubEntryStatus.QUARANTINED,
    EnvHubEntryStatus.REMOVED,
)

PUBLIC_VERSION_FILTER_Q = Q(
    deleted=False,
    published_at__isnull=False,
    entry__deleted=False,
    entry__visibility=EnvHubVisibility.PUBLIC,
    entry__status=EnvHubEntryStatus.LISTED,
    entry__publisher__deleted=False,
    entry__publisher__suspended_at__isnull=True,
    entry__publisher__erased_at__isnull=True,
)


def is_public_version(version: EnvHubVersion | None) -> bool:
    """Return whether an in-memory EnvHubVersion satisfies `public_versions()`."""
    if version is None or version.deleted or version.published_at is None:
        return False
    entry = version.entry if version.entry_id is not None else None
    if (
        entry is None
        or entry.deleted
        or entry.visibility != EnvHubVisibility.PUBLIC
        or entry.status != EnvHubEntryStatus.LISTED
    ):
        return False
    publisher = entry.publisher if entry.publisher_id is not None else None
    return (
        publisher is not None
        and not publisher.deleted
        and publisher.suspended_at is None
        and publisher.erased_at is None
    )


def public_versions() -> QuerySet[EnvHubVersion]:
    """Return every publicly readable EnvHubVersion.

    This is the only definition of public visibility:
    - entry visibility is PUBLIC and status is LISTED
    - publisher is neither suspended nor erased (nor soft-deleted)
    - version has published_at set (and neither version nor entry is soft-deleted)
    """
    return EnvHubVersion.no_workspace_objects.select_related(
        "entry",
        "entry__publisher",
        "environment_release",
        "suite_release",
        "suite_release__environment",
        "parent_version",
        "parent_version__entry",
        "parent_version__entry__publisher",
    ).filter(PUBLIC_VERSION_FILTER_Q)


def public_latest_versions(*, include_preview: bool = False) -> QuerySet[EnvHubVersion]:
    """Return the latest public version for each listed public entry, ordered deterministically."""
    queryset = public_versions().filter(entry__latest_version_id=F("id"))
    if not include_preview:
        queryset = queryset.defer(*DEFERRED_LIST_FIELDS)
    return queryset.order_by(
        "entry__publisher__handle",
        "entry__name",
        "-semver_key",
        "id",
    )


def public_version_for_ref(
    handle: str,
    name: str,
    *,
    version: str | None = None,
    include_preview: bool = True,
) -> EnvHubVersion | None:
    """Resolve one public version by publisher handle, entry name, and optional semver."""
    queryset = public_versions().filter(
        entry__publisher__handle=handle,
        entry__name=name,
    )
    if not include_preview:
        queryset = queryset.defer(*DEFERRED_LIST_FIELDS)
    if version is not None:
        return queryset.filter(version=version).first()
    return (
        queryset.filter(
            Q(entry__latest_version_id=F("id"))
            | Q(entry__latest_version__isnull=True, yanked_at__isnull=True)
        )
        .order_by("-semver_key", "-published_at", "-id")
        .first()
    )


def public_versions_for_ref(
    handle: str,
    name: str,
    *,
    include_preview: bool = False,
) -> QuerySet[EnvHubVersion]:
    """Return all publicly visible versions of a listed public entry, newest semver first."""
    queryset = public_versions().filter(
        entry__publisher__handle=handle,
        entry__name=name,
    )
    if not include_preview:
        queryset = queryset.defer(*DEFERRED_LIST_FIELDS)
    return queryset.order_by("-semver_key", "-published_at", "-id")


def public_notice_entry(handle: str, name: str) -> EnvHubEntry | None:
    """Return a public quarantined or removed entry for 410 notice responses, else None."""
    return (
        EnvHubEntry.no_workspace_objects.select_related("publisher", "latest_version")
        .defer("latest_version__preview", "latest_version__certification_report")
        .filter(
            publisher__handle=handle,
            name=name,
            visibility=EnvHubVisibility.PUBLIC,
            status__in=PUBLIC_NOTICE_STATUSES,
            publisher__deleted=False,
            publisher__suspended_at__isnull=True,
            publisher__erased_at__isnull=True,
        )
        .first()
    )


def public_eval_cards_for_version(
    version: EnvHubVersion,
) -> QuerySet[EnvHubEvalCard]:
    """Return published, non-withdrawn eval cards for a version."""
    return EnvHubEvalCard.no_workspace_objects.filter(
        version=version,
        published_at__isnull=False,
        withdrawn_at__isnull=True,
    ).order_by("-published_at", "id")


def public_replays_for_version(
    version: EnvHubVersion,
) -> QuerySet[EnvHubReplay]:
    """Return published, non-withdrawn replays for a version."""
    return EnvHubReplay.no_workspace_objects.filter(
        version=version,
        published_at__isnull=False,
        withdrawn_at__isnull=True,
    ).order_by("-published_at", "id")


__all__ = [
    "DEFERRED_LIST_FIELDS",
    "PUBLIC_NOTICE_STATUSES",
    "PUBLIC_VERSION_FILTER_Q",
    "is_public_version",
    "public_eval_cards_for_version",
    "public_latest_versions",
    "public_notice_entry",
    "public_replays_for_version",
    "public_version_for_ref",
    "public_versions",
    "public_versions_for_ref",
]
