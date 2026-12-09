from django.db.models import Q

from tfc.utils.tenant_scope import caller_organization
from tracer.models.project import Project


def get_request_organization(request):
    """The caller's organization (``tfc.utils.tenant_scope.caller_organization``)."""
    return caller_organization(request)


# Matches no row: Django compiles an empty ``pk__in`` to an always-false
# condition, inside an AND or an OR.
_NO_ROWS = Q(pk__in=[])


def project_workspace_scope_q(request, project_prefix="project__"):
    organization = get_request_organization(request)
    if organization is None:
        # No organization: no project is the caller's. Said explicitly rather
        # than left to a ``project__organization=None`` lookup that matches
        # nothing only because the column is not nullable.
        return _NO_ROWS
    scope = Q(**{f"{project_prefix}organization": organization})

    workspace = getattr(request, "workspace", None) or getattr(
        getattr(request, "user", None), "workspace", None
    )
    if workspace:
        if getattr(workspace, "is_default", False):
            scope &= (
                Q(**{f"{project_prefix}workspace": workspace})
                | Q(
                    **{
                        f"{project_prefix}workspace__is_default": True,
                        f"{project_prefix}workspace__organization": organization,
                    }
                )
                | Q(**{f"{project_prefix}workspace__isnull": True})
            )
        else:
            scope &= Q(**{f"{project_prefix}workspace": workspace})

    return scope


def project_queryset_for_request(request):
    manager = getattr(Project, "no_workspace_objects", Project.objects)
    return manager.filter(
        project_workspace_scope_q(request, project_prefix=""),
        deleted=False,
    )


def project_for_member(user, organization_id, project_id):
    """Return the project ``user`` may read in ``organization_id``, or None.

    For callers without a request (such as sockets). Starts from the same
    base as ``project_queryset_for_request`` (the organization's projects,
    not deleted) and then applies
    ``User.can_access_workspace`` to the project's workspace. A project
    without a workspace belongs to the organization's default workspace, as
    in the request scope; when the organization has no default workspace,
    organization membership decides (the membership level request
    authentication requires), as the request scope does when no workspace is
    selected. Synchronous; call it from a database thread.
    """

    from accounts.models.workspace import Workspace

    if user is None or organization_id is None or project_id is None:
        return None
    manager = getattr(Project, "no_workspace_objects", Project.objects)
    project = (
        manager.filter(id=project_id, organization_id=organization_id, deleted=False)
        .select_related("organization", "workspace__organization")
        .first()
    )
    if project is None:
        return None

    workspace = project.workspace
    if workspace is None:
        workspace = (
            Workspace.no_workspace_objects.filter(
                organization_id=project.organization_id, is_default=True
            )
            .select_related("organization")
            .first()
        )
        if workspace is None:
            if user.get_membership_level(project.organization) is not None:
                return project
            return None

    if (
        workspace.deleted
        or not workspace.is_active
        or workspace.organization_id != project.organization_id
    ):
        return None
    return project if user.can_access_workspace(workspace) else None
