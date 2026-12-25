"""Object lookups shared by the views: they follow moves, and turn removals into 410 tombstones."""

from __future__ import annotations

from omega_hub.api.base import viewer
from omega_hub.api.serializers.cards import tombstone
from omega_hub.errors import HubError
from omega_hub.models import Entry, Submission, Version
from omega_hub.permissions import is_maintainer, scoped_org_id
from omega_hub.services import blocklist, refs


def live_entry(handle: str, name: str, request=None) -> Entry:
    """With the request of the entry's page, a maintainer also reads what a restore leaves off."""
    entry = refs.entry_or_moved(handle, name)
    if entry.status != Entry.Status.LISTED:
        extra = tombstone(entry)
        if request is not None and is_maintainer(
            viewer(request), bound_org_id=scoped_org_id(request)
        ):
            off = blocklist.blocked_versions([entry])
            extra["tombstone"]["blockedVersions"] = [v.version for v in off]
            extra["tombstone"]["allBlocked"] = len(off) == entry.versions.count()
        raise HubError("OMEGA_HUB_GONE", 410, extra=extra)
    return entry


def any_entry(handle: str, name: str) -> Entry:
    return refs.entry_or_moved(handle, name)


def public_version(handle: str, name: str, version: str) -> Version:
    """An approved or yanked version of a listed entry, by exact version string."""
    entry = live_entry(handle, name)
    found = (
        entry.versions.select_related("entry__publisher")
        .filter(version=version)
        .first()
    )
    if found is None:
        raise HubError("OMEGA_HUB_NOT_FOUND", 404)
    if found.status == Version.Status.REMOVED:
        # A restore left it off, because its files are blocked.
        gone = tombstone(entry, blocklist.reason_against(found) or "breaks Hub rules")
        raise HubError("OMEGA_HUB_GONE", 410, extra=gone)
    return found


def submission(submission_id) -> Submission:
    try:
        found = (
            Submission.objects.select_related("publisher", "submitted_by")
            .filter(pk=submission_id)
            .first()
        )
    except (ValueError, TypeError):  # a malformed UUID
        found = None
    if found is None:
        raise HubError("OMEGA_HUB_NOT_FOUND", 404)
    return found
