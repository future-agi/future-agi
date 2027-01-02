"""Selectors for public and private Environment Hub reads.

`public_versions()` is the single definition of a publicly visible version.
Every public list and detail read routes through it. Private reads filter on
`owner_org` and `owner_workspace` in the database query.
"""

from __future__ import annotations

from collections.abc import Mapping
from enum import StrEnum
from typing import Any

from django.db.models import Exists, F, OuterRef, Q, QuerySet

from omega_hub.models import AuditEvent, Publisher
from omega_hub.permissions import is_maintainer
from omega_hub.services import blocklist
from simulate.models.env_hub import (
    EnvHubCertification,
    EnvHubEntry,
    EnvHubEntryStatus,
    EnvHubEvalCard,
    EnvHubReplay,
    EnvHubVersion,
    EnvHubVisibility,
)
from tfc.utils.base_viewset import withholds_workspace_rows

OFFICIAL_PUBLISHER_HANDLE = "futureagi"


class EnvHubAuditAction(StrEnum):
    VERSION_PULLED = "env_hub.version.pulled"
    VERSION_FORKED = "env_hub.version.forked"
    VERSION_YANKED = "env_hub.version.yanked"
    ENTRY_UNLISTED = "env_hub.entry.unlisted"
    SUBMISSION_APPROVED = "env_hub.submission.approved"
    SUBMISSION_REJECTED = "env_hub.submission.rejected"
    ENTRY_QUARANTINED = "env_hub.entry.quarantined"
    ENTRY_REMOVED = "env_hub.entry.removed"
    ENTRY_RESTORED = "env_hub.entry.restored"
    ENTRY_REPORTED = "env_hub.entry.reported"


class EnvHubAuditTarget(StrEnum):
    VERSION = "env_hub_version"
    ENTRY = "env_hub_entry"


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

COMMUNITY_PUBLISHER_Q = ~Q(entry__publisher__tier=Publisher.Tier.OFFICIAL) & ~Q(
    entry__publisher__handle=OFFICIAL_PUBLISHER_HANDLE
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


def is_official_hub_version(version: EnvHubVersion | None) -> bool:
    """Return whether a version belongs to the official `@futureagi` publisher."""
    if version is None or version.entry_id is None:
        return False
    publisher = version.entry.publisher
    return (
        publisher.tier == Publisher.Tier.OFFICIAL
        or publisher.handle == OFFICIAL_PUBLISHER_HANDLE
    )


def is_certified_hub_version(version: EnvHubVersion | None) -> bool:
    """Return whether a version has certified status."""
    return (
        version is not None
        and version.certification_status == EnvHubCertification.CERTIFIED.value
    )


def private_workspace_scope_q(
    organization: Any,
    workspace: Any,
    *,
    prefix: str = "",
) -> Q:
    """Return the database-level `owner_org` and `owner_workspace` filter matching `workspace_scope_q`."""
    if organization is None:
        return Q(pk__in=[])
    if (
        workspace is not None
        and getattr(workspace, "organization_id", None) != organization.id
    ):
        return Q(pk__in=[])

    org_q = Q(**{f"{prefix}owner_org_id": organization.id})
    if workspace is None:
        if withholds_workspace_rows():
            return Q(pk__in=[])
        ws_q = Q(**{f"{prefix}owner_workspace__isnull": True})
    elif getattr(workspace, "is_default", False):
        ws_q = (
            Q(**{f"{prefix}owner_workspace_id": workspace.pk})
            | Q(**{f"{prefix}owner_workspace__isnull": True})
            | Q(
                **{
                    f"{prefix}owner_workspace__is_default": True,
                    f"{prefix}owner_workspace__organization_id": organization.id,
                }
            )
        )
    else:
        ws_q = Q(**{f"{prefix}owner_workspace_id": workspace.pk})
    return org_q & ws_q


def private_entries(
    organization: Any,
    workspace: Any,
    *,
    include_unlisted: bool = False,
    include_notices: bool = False,
) -> QuerySet[EnvHubEntry]:
    """Return private entries scoped to `organization` and `workspace` in the query."""
    queryset = EnvHubEntry.no_workspace_objects.select_related(
        "publisher",
        "latest_version",
        "owner_org",
        "owner_workspace",
    ).filter(
        private_workspace_scope_q(organization, workspace),
        deleted=False,
        visibility=EnvHubVisibility.PRIVATE,
        publisher__deleted=False,
        publisher__suspended_at__isnull=True,
        publisher__erased_at__isnull=True,
    )
    if include_notices:
        return queryset
    if include_unlisted:
        return queryset.filter(
            status__in=(EnvHubEntryStatus.LISTED, EnvHubEntryStatus.UNLISTED)
        )
    return queryset.filter(status=EnvHubEntryStatus.LISTED)


def private_versions(
    organization: Any,
    workspace: Any,
    *,
    include_unlisted: bool = False,
    include_unpublished: bool = False,
    include_yanked: bool = True,
) -> QuerySet[EnvHubVersion]:
    """Return private versions scoped to `organization` and `workspace` in the query."""
    allowed_statuses = (
        (EnvHubEntryStatus.LISTED, EnvHubEntryStatus.UNLISTED)
        if include_unlisted
        else (EnvHubEntryStatus.LISTED,)
    )
    queryset = EnvHubVersion.no_workspace_objects.select_related(
        "entry",
        "entry__publisher",
        "entry__owner_org",
        "entry__owner_workspace",
        "environment_release",
        "suite_release",
        "public_suite_release",
        "suite_release__environment",
        "parent_version",
        "parent_version__entry",
        "parent_version__entry__publisher",
    ).filter(
        private_workspace_scope_q(organization, workspace, prefix="entry__"),
        deleted=False,
        entry__deleted=False,
        entry__visibility=EnvHubVisibility.PRIVATE,
        entry__status__in=allowed_statuses,
        entry__publisher__deleted=False,
        entry__publisher__suspended_at__isnull=True,
        entry__publisher__erased_at__isnull=True,
    )
    if not include_unpublished:
        queryset = queryset.filter(published_at__isnull=False)
    if not include_yanked:
        queryset = queryset.filter(yanked_at__isnull=True)
    return queryset


def private_latest_versions(
    organization: Any,
    workspace: Any,
    *,
    include_preview: bool = False,
) -> QuerySet[EnvHubVersion]:
    """Return the latest listed private version per entry for `organization` and `workspace`."""
    queryset = private_versions(
        organization,
        workspace,
        include_unlisted=False,
        include_unpublished=False,
        include_yanked=False,
    ).filter(entry__latest_version_id=F("id"))
    if not include_preview:
        queryset = queryset.defer(*DEFERRED_LIST_FIELDS)
    return queryset.order_by(
        "entry__publisher__handle",
        "entry__name",
        "-semver_key",
        "id",
    )


def private_version_for_ref(
    organization: Any,
    workspace: Any,
    handle: str,
    name: str,
    *,
    version: str | None = None,
    include_unlisted: bool = True,
    include_preview: bool = False,
) -> EnvHubVersion | None:
    """Resolve one private version for `organization` and `workspace` by handle, name, and semver."""
    queryset = private_versions(
        organization,
        workspace,
        include_unlisted=include_unlisted,
        include_unpublished=False,
        include_yanked=version is not None,
    ).filter(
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


def private_notice_entry(
    organization: Any,
    workspace: Any,
    handle: str,
    name: str,
) -> EnvHubEntry | None:
    """Return a caller-scoped quarantined or removed private entry for 410 responses, else None."""
    return (
        private_entries(organization, workspace, include_notices=True)
        .defer("latest_version__preview", "latest_version__certification_report")
        .filter(
            publisher__handle=handle,
            name=name,
            status__in=PUBLIC_NOTICE_STATUSES,
        )
        .first()
    )


def submission_for_organization(
    submission_id: Any,
    organization: Any,
    workspace: Any,
) -> EnvHubVersion | None:
    """Resolve a submission visible to `organization` and `workspace`, else None."""
    if organization is None:
        return None
    scope = (
        Q(entry__visibility=EnvHubVisibility.PRIVATE)
        & private_workspace_scope_q(organization, workspace, prefix="entry__")
    ) | Q(
        entry__visibility=EnvHubVisibility.PUBLIC,
        entry__publisher__owner_org_id=organization.id,
    )
    return (
        EnvHubVersion.no_workspace_objects.select_related(
            "entry",
            "entry__publisher",
            "entry__owner_org",
            "entry__owner_workspace",
            "certification_job",
            "environment_release",
            "suite_release",
            "public_suite_release",
        )
        .filter(
            scope,
            id=submission_id,
            deleted=False,
            entry__deleted=False,
        )
        .first()
    )


def entry_for_moderation(
    organization: Any,
    workspace: Any,
    handle: str,
    name: str,
) -> EnvHubEntry | None:
    """Resolve a publisher-owned entry scoped to `organization` and `workspace` for moderation."""
    if organization is None:
        return None
    scope = (
        Q(visibility=EnvHubVisibility.PRIVATE)
        & private_workspace_scope_q(organization, workspace)
    ) | Q(
        visibility=EnvHubVisibility.PUBLIC,
        publisher__owner_org_id=organization.id,
    )
    return (
        EnvHubEntry.no_workspace_objects.select_related(
            "publisher",
            "latest_version",
            "owner_org",
            "owner_workspace",
        )
        .filter(
            scope,
            deleted=False,
            publisher__deleted=False,
            publisher__suspended_at__isnull=True,
            publisher__erased_at__isnull=True,
            publisher__handle=handle,
            name=name,
        )
        .first()
    )


def submission_for_maintainer(
    submission_id: Any,
    user: Any,
    *,
    bound_org_id: Any = None,
) -> EnvHubVersion | None:
    """Resolve a public submission for an active Hub maintainer, else None."""
    if not is_maintainer(user, bound_org_id=bound_org_id):
        return None
    return (
        EnvHubVersion.no_workspace_objects.select_related(
            "entry",
            "entry__publisher",
            "entry__owner_org",
            "entry__owner_workspace",
            "certification_job",
            "environment_release",
            "suite_release",
            "public_suite_release",
            "reviewed_by",
        )
        .filter(
            id=submission_id,
            deleted=False,
            entry__deleted=False,
            entry__visibility=EnvHubVisibility.PUBLIC,
        )
        .first()
    )


def entry_for_maintainer_moderation(
    handle: str,
    name: str,
    user: Any,
    *,
    bound_org_id: Any = None,
) -> EnvHubEntry | None:
    """Resolve a public entry for an active Hub maintainer's moderation action, else None."""
    if not is_maintainer(user, bound_org_id=bound_org_id):
        return None
    return (
        EnvHubEntry.no_workspace_objects.select_related(
            "publisher",
            "latest_version",
            "owner_org",
            "owner_workspace",
        )
        .filter(
            deleted=False,
            visibility=EnvHubVisibility.PUBLIC,
            publisher__deleted=False,
            publisher__handle=handle,
            name=name,
        )
        .first()
    )


def public_entry_for_report(handle: str, name: str) -> EnvHubEntry | None:
    """Resolve a publicly listed, published entry for reporting; private entries return None."""
    return (
        EnvHubEntry.no_workspace_objects.select_related("publisher", "latest_version")
        .defer("latest_version__preview", "latest_version__certification_report")
        .filter(
            Exists(public_versions().filter(entry_id=OuterRef("pk"))),
            deleted=False,
            visibility=EnvHubVisibility.PUBLIC,
            status=EnvHubEntryStatus.LISTED,
            publisher__deleted=False,
            publisher__suspended_at__isnull=True,
            publisher__erased_at__isnull=True,
            publisher__handle=handle,
            name=name,
        )
        .first()
    )


def public_moderation_category(entry: EnvHubEntry) -> str:
    """Return the public moderation category for a quarantined/removed entry, never a private note."""
    if entry.status == EnvHubEntryStatus.QUARANTINED:
        action = EnvHubAuditAction.ENTRY_QUARANTINED.value
    elif entry.status == EnvHubEntryStatus.REMOVED:
        action = EnvHubAuditAction.ENTRY_REMOVED.value
    else:
        return ""

    event = (
        AuditEvent.objects.filter(
            target_type=EnvHubAuditTarget.ENTRY.value,
            target_id=str(entry.id),
            action=action,
        )
        .order_by("-at", "-id")
        .only("data")
        .first()
    )
    raw_category = (
        event.data.get("category")
        if event is not None and isinstance(event.data, Mapping)
        else None
    )
    if isinstance(raw_category, str) and raw_category in blocklist.CATEGORIES:
        return raw_category
    return str(entry.status)


__all__ = [
    "COMMUNITY_PUBLISHER_Q",
    "DEFERRED_LIST_FIELDS",
    "OFFICIAL_PUBLISHER_HANDLE",
    "PUBLIC_NOTICE_STATUSES",
    "PUBLIC_VERSION_FILTER_Q",
    "EnvHubAuditAction",
    "EnvHubAuditTarget",
    "entry_for_maintainer_moderation",
    "entry_for_moderation",
    "is_certified_hub_version",
    "is_official_hub_version",
    "is_public_version",
    "private_entries",
    "private_latest_versions",
    "private_notice_entry",
    "private_version_for_ref",
    "private_versions",
    "private_workspace_scope_q",
    "public_entry_for_report",
    "public_eval_cards_for_version",
    "public_latest_versions",
    "public_moderation_category",
    "public_notice_entry",
    "public_replays_for_version",
    "public_version_for_ref",
    "public_versions",
    "public_versions_for_ref",
    "submission_for_maintainer",
    "submission_for_organization",
]
