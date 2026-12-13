"""Current request scope for trace data, read from the caller's live access.

Every read takes its projects from the workspace the request selected, read
again from the database together with the caller's current access to it. A
request that selected no workspace reads only the caller's own workspaces
(``reads_without_workspace``): an organization Admin or Owner reads every
workspace of the request's organization, anyone else none of them, and such
a request writes nothing.
"""

from django.db import connections
from django.db.models import Q
from rest_framework.exceptions import PermissionDenied
from rest_framework.permissions import SAFE_METHODS

from accounts.models.user import (
    User,
    scoped_membership_read_memo,
    uncached_membership_reads,
)
from accounts.models.workspace import Workspace
from tfc.routers import primary_required
from tfc.utils.base_viewset import reads_every_workspace
from tracer.models.project import Project

# Admission stores the workspace (or no-workspace read decision) it resolved
# here, keyed by the request identity it was resolved for, so the request's
# later scope reads reuse it.
_ADMITTED_WORKSPACE_ATTR = "_trace_admitted_workspace"
_ADMITTED_NO_WORKSPACE_READ_ATTR = "_trace_admitted_no_workspace_read"

# The caller's active membership rows, locked FOR SHARE until the writing
# transaction ends. Removing a member locks the organization row FOR UPDATE.
_ORGANIZATION_MEMBERSHIP_FOR_SHARE = """
    SELECT id FROM accounts_organization_membership
    WHERE user_id = %s AND organization_id = %s
      AND is_active AND deleted = false
    FOR SHARE
"""
_WORKSPACE_MEMBERSHIP_FOR_SHARE = """
    SELECT id FROM accounts_workspacemembership
    WHERE user_id = %s AND workspace_id = %s
      AND is_active AND deleted = false
    FOR SHARE
"""


def _request_identity(request):
    return (
        getattr(getattr(request, "user", None), "pk", None),
        getattr(getattr(request, "organization", None), "pk", None),
        getattr(getattr(request, "workspace", None), "pk", None),
    )


def _remember_admitted_workspace(request, workspace):
    setattr(request, _ADMITTED_WORKSPACE_ATTR, (_request_identity(request), workspace))


def _remember_admitted_no_workspace_read(request):
    setattr(request, _ADMITTED_NO_WORKSPACE_READ_ATTR, _request_identity(request))


def _scope_workspace(request):
    """The workspace admission resolved for this request, else a fresh lookup."""
    admitted = getattr(request, "__dict__", {}).get(_ADMITTED_WORKSPACE_ATTR)
    if admitted is not None and admitted[0] == _request_identity(request):
        return admitted[1]
    return current_request_workspace(request)


def _scope_reads_without_workspace(request) -> bool:
    """Whether admission already approved this no-workspace read, else a fresh lookup."""
    admitted = getattr(request, "__dict__", {}).get(_ADMITTED_NO_WORKSPACE_READ_ATTR)
    if admitted is not None and admitted == _request_identity(request):
        return True
    return bool(reads_without_workspace(request))


@primary_required
def current_request_workspace(request):
    """The request's selected workspace, read again with the caller's access.

    ``None`` when the request names no organization or workspace, when the
    workspace is inactive or belongs to another organization, when the
    account is inactive, or when the caller cannot access the workspace now.
    """
    actor = getattr(request, "user", None)
    org_id = getattr(getattr(request, "organization", None), "pk", None)
    workspace_id = getattr(getattr(request, "workspace", None), "pk", None)
    if not org_id or not workspace_id or not getattr(actor, "is_active", False):
        return None

    workspace = (
        Workspace.no_workspace_objects.select_related("organization")
        .filter(pk=workspace_id, organization_id=org_id, is_active=True)
        .first()
    )
    if workspace is None:
        return None
    actor_id = getattr(actor, "pk", None)
    if actor is None or actor_id is None:
        return None
    if not User.objects.filter(pk=actor_id, is_active=True).exists():
        return None
    return workspace if actor.can_access_workspace(workspace) else None


@primary_required
def reads_without_workspace(request) -> bool:
    """Whether a request that selected no workspace may read trace data.

    True only for an active account that is an organization Admin or Owner of
    the request's own organization (``reads_every_workspace``), read again
    from the database. A request that names no organization reads nothing.
    """
    org_id = getattr(getattr(request, "organization", None), "pk", None)
    actor = getattr(request, "user", None)
    if not org_id or not getattr(actor, "is_active", False):
        return False
    actor_id = getattr(actor, "pk", None)
    if actor_id is None:
        return False
    if not User.objects.filter(pk=actor_id, is_active=True).exists():
        return False
    return reads_every_workspace(request)


def _without_workspace_scope_q(request, project_prefix):
    """Projects for a request that selected no workspace.

    An organization Admin or Owner reads every workspace of the request's
    organization; anyone else reads none (``reads_without_workspace``).
    """
    org_id = getattr(getattr(request, "organization", None), "pk", None)
    if not org_id or not _scope_reads_without_workspace(request):
        return Q(pk__in=[])
    return Q(
        **{
            f"{project_prefix}organization_id": org_id,
            f"{project_prefix}deleted": False,
        }
    )


def project_workspace_scope_q(request, project_prefix="project__"):
    """The projects the request may read, as a filter through ``project_prefix``.

    With a selected workspace: the live projects of that workspace, and those
    with no workspace when it is the organization's default now, while the
    caller can access it. With none selected: ``_without_workspace_scope_q``.
    """
    if getattr(request, "workspace", None) is None:
        return _without_workspace_scope_q(request, project_prefix)
    workspace = _scope_workspace(request)
    if workspace is None:
        return Q(pk__in=[])
    selected = Q(**{f"{project_prefix}workspace_id": workspace.pk})
    if workspace.is_default:
        selected |= Q(**{f"{project_prefix}workspace__isnull": True})
    return selected & Q(
        **{
            f"{project_prefix}organization_id": workspace.organization_id,
            f"{project_prefix}deleted": False,
        }
    )


def project_queryset_for_request(request):
    return Project.no_workspace_objects.filter(project_workspace_scope_q(request, ""))


@primary_required
def write_access_under_lock(request) -> bool:
    """Whether the caller may still write to the request's workspace.

    Call inside the transaction that writes. The caller's active membership
    rows in the request's organization and workspace are locked FOR SHARE
    until that transaction ends. Removing a member locks the organization
    membership row FOR UPDATE, so either the removal waits for this write to
    commit, or this check waits for the removal and then reads the member as
    removed. Access is then read again from the database.
    """
    user_id = getattr(getattr(request, "user", None), "pk", None)
    org_id = getattr(getattr(request, "organization", None), "pk", None)
    workspace_id = getattr(getattr(request, "workspace", None), "pk", None)
    if not user_id or not org_id or not workspace_id:
        return False
    with connections["default"].cursor() as cursor:
        cursor.execute(_ORGANIZATION_MEMBERSHIP_FOR_SHARE, [str(user_id), str(org_id)])
        if cursor.fetchone() is None:
            return False
        cursor.execute(
            _WORKSPACE_MEMBERSHIP_FOR_SHARE, [str(user_id), str(workspace_id)]
        )
        cursor.fetchall()
    with uncached_membership_reads():
        workspace = current_request_workspace(request)
        return workspace is not None and request.user.can_write_to_workspace(workspace)


def read_data_post(handler):
    """Mark one POST action as a read without changing its wire contract."""
    handler._read_query_post = True
    return handler


class CurrentTraceAuthorityMixin:
    """Admit each action against the caller's current access to the workspace.

    Reads need read access and writes need write access to the request's
    selected workspace, both read again from the database; a POST action
    marked with ``read_data_post`` is a read. A request that selected no
    workspace may read only when ``reads_without_workspace`` admits it, and
    never writes. A safe request to an action in
    ``workspace_independent_actions`` reads no workspace data and needs no
    workspace.
    """

    workspace_independent_actions: frozenset[str] = frozenset()

    @primary_required
    def check_permissions(self, request):
        super().check_permissions(request)  # type: ignore[misc]
        action = getattr(self, "action", None)
        if (
            action in self.workspace_independent_actions
            and request.method in SAFE_METHODS
        ):
            return
        handler = getattr(self, action or "", None)
        is_read = request.method in SAFE_METHODS or (
            request.method == "POST"
            and getattr(handler, "_read_query_post", False) is True
        )
        with scoped_membership_read_memo():
            if getattr(request, "workspace", None) is None:
                # The scope of such a read is ``_without_workspace_scope_q``.
                if is_read and reads_without_workspace(request):
                    _remember_admitted_no_workspace_read(request)
                    return
                raise PermissionDenied("An authorized active workspace is required")
            workspace = current_request_workspace(request)
            if workspace is None:
                raise PermissionDenied("An authorized active workspace is required")
            allowed = (
                request.user.can_read_from_workspace(workspace)
                if is_read
                else request.user.can_write_to_workspace(workspace)
            )
            if not allowed:
                raise PermissionDenied("Workspace access is not permitted")
            _remember_admitted_workspace(request, workspace)
