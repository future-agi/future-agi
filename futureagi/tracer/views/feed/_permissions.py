"""
Shared helpers for the error-feed views: accessible-project resolution and
the Enterprise license gate.
"""

from collections.abc import Sequence

from django.db.models import Q

from accounts.permissions import RefusesSupportSession

from tfc.utils.base_viewset import workspace_read_allowed
from tracer.models.project import Project

__all__ = [
    "ErrorFeedLicenseRequired",
    "RefusesSupportSession",
    "get_accessible_project_ids",
    "resolve_requested_project_ids",
    "is_authorized_empty_feed_scope",
]



class ErrorFeedLicenseRequired:
    """Mixin denying error-feed APIs without the error_feed entitlement.

    Error feed is an Enterprise feature: the code is public but
    use requires a valid EE license (or a cloud plan). Raises
    FeatureUnavailable (HTTP 402) via check_ee_feature otherwise.
    """

    def initial(self, request, *args, **kwargs):
        super().initial(request, *args, **kwargs)
        from tfc.ee_gating import EEFeature, check_ee_feature

        org = getattr(request, "organization", None)
        check_ee_feature(EEFeature.ERROR_FEED, org_id=str(org.id) if org else None)


def get_accessible_project_ids(request) -> list[str]:
    """
    Return list of project IDs the request's user has access to.

    Scoped by explicit request organization (+ workspace if present on the request).
    Returns empty list if the request cannot read projects in that organization.
    """
    org = getattr(request, "organization", None)
    if org is None or not workspace_read_allowed(request, org):
        return []

    qs = Project.objects.filter(organization_id=org.id)
    workspace = getattr(request, "workspace", None)
    if workspace is not None:
        if getattr(workspace, "is_default", False):
            qs = qs.filter(Q(workspace_id=workspace.id) | Q(workspace__isnull=True))
        else:
            qs = qs.filter(workspace_id=workspace.id)
    return [str(pid) for pid in qs.values_list("id", flat=True)]


def resolve_requested_project_ids(
    request, requested_project_id: str | Sequence[str] | None
) -> list[str] | None:
    """
    Given an optional `project_id` filter (single ID or sequence of IDs),
    return the effective list of project IDs to query, or None if the user is
    forbidden from any requested project.

    - If requested_project_id is None or empty → return all accessible project IDs.
    - If all requested IDs are accessible → return those IDs (deduplicated).
    - If any requested ID is NOT accessible → return None (403).
    """
    accessible = get_accessible_project_ids(request)
    if requested_project_id is None:
        return accessible
    if isinstance(requested_project_id, str):
        requested = [requested_project_id] if requested_project_id else []
    else:
        requested = [str(pid) for pid in requested_project_id if pid]
    if not requested:
        return accessible
    accessible_set = set(accessible)
    if not all(pid in accessible_set for pid in requested):
        return None
    return list(dict.fromkeys(requested))


def is_authorized_empty_feed_scope(request) -> bool:
    """True when an empty project list means "this scope has no projects yet".

    `get_accessible_project_ids` returns ``[]`` both for a request with no
    organization and for a valid organization/workspace that simply has no
    projects. The list and stats endpoints use this to tell the two apart
    (TH-8209); the resolver itself and its other callers are unchanged.

    Only the organization the authentication class resolved onto the request
    counts. The resolver's ``user.organization`` fallback does not: a request
    whose scope could not be established keeps the existing denial. When a
    workspace was resolved it must belong to that organization. Workspace
    membership itself was already enforced during authentication.
    """
    org = getattr(request, "organization", None)
    if org is None:
        return False
    workspace = getattr(request, "workspace", None)
    if workspace is not None and str(workspace.organization_id) != str(org.id):
        return False
    return True
