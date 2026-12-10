from types import SimpleNamespace

from django.db.models import Q

from accounts.permissions import RefusesWorkspaceBoundKey
from tfc.utils.base_viewset import reads_every_workspace
from tracer.models.project import Project


def get_request_organization(request):
    return getattr(request, "organization", None) or getattr(
        getattr(request, "user", None), "organization", None
    )


def get_request_workspace(request):
    return getattr(request, "workspace", None) or getattr(
        getattr(request, "user", None), "workspace", None
    )


def reads_every_workspace_in(user, organization, org_api_key=None) -> bool:
    """Whether ``user`` reads every workspace of ``organization`` with none resolved.

    The condition under which ``resolved_project_scope_q`` keeps a caller with
    no workspace inside the organization.
    """
    caller = SimpleNamespace(
        user=user,
        organization=organization,
        workspace=None,
        org_api_key=org_api_key,
    )
    return bool(
        organization is not None
        and getattr(user, "is_active", False)
        and RefusesWorkspaceBoundKey().has_permission(caller, None)
        and reads_every_workspace(caller)
    )


def project_workspace_scope_q(request, project_prefix="project__"):
    caller = SimpleNamespace(
        user=getattr(request, "user", None),
        organization=get_request_organization(request),
        workspace=get_request_workspace(request),
        org_api_key=getattr(request, "org_api_key", None),
    )
    return resolved_project_scope_q(caller, project_prefix)


def resolved_project_scope_q(caller, project_prefix="project__"):
    """Project filter for an identity with an explicitly resolved tenant scope."""
    organization = caller.organization
    workspace = caller.workspace
    scope = Q(**{f"{project_prefix}organization": organization})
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
    elif (
        organization is None
        or not RefusesWorkspaceBoundKey().has_permission(caller, None)
        or not reads_every_workspace(caller)
    ):
        return Q(pk__in=[])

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
    organization membership decides socket access. Synchronous; call it from
    a database thread.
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
