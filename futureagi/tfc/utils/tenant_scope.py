"""Querysets scoped to the caller's organization and workspace.

A queryset written in a class body (a view's ``queryset`` attribute, or a
related field's ``queryset=`` argument) is built once, when its module is
imported. That happens before any caller is known, so such a queryset carries
no tenant filter. Build the queryset for each caller instead, from the request:

- views: in ``get_queryset``, with :func:`scope_to_caller`;
- serializers: with :class:`TenantScopedPrimaryKeyRelatedField`, or in
  ``__init__`` from ``self.context["request"]`` with
  :func:`set_related_queryset` (a ``many=True`` field validates every id
  through its ``child_relation``, so that is the queryset that has to change).

An id outside the caller's scope then fails exactly like an id that does not
exist.

The rules are the viewset mixins' (``tfc.utils.base_viewset``), not new ones:
the organization is the request's, then the user's active membership; a
workspace is matched with ``workspace_q`` (a default workspace also covers
its organization's null-workspace rows); a request that resolved no workspace
reads every workspace of the organization only for an organization Admin or
Owner (``no_workspace_q``). Nothing here widens a caller's access.

A model can also opt in to organization scoping by its managers and the
viewset mixins with a ``tenant_organization_field`` class attribute (see
``tfc.utils.base_model.bound_tenant_scope``).
"""

from rest_framework import serializers

from tfc.middleware.workspace_context import (
    get_current_organization,
    get_current_workspace,
)
from tfc.utils.base_viewset import no_workspace_q, withholds_workspace_rows, workspace_q


def caller_organization(request=None):
    """The caller's organization, or None.

    - A request with an organization (authentication sets it): that one.
    - A request without one, with a signed-in user: the user's active
      membership, as the viewset mixins resolve it.
    - Any other request: None. It never borrows the bound context.
    - No request (a task, or a serializer validated without one): the bound
      organization.
    """
    if request is None:
        return get_current_organization()
    organization = getattr(request, "organization", None)
    if organization is not None:
        return organization
    user = getattr(request, "user", None)
    if not getattr(user, "is_authenticated", False):
        return None
    from accounts.utils import get_user_organization

    return get_user_organization(user)


def caller_workspace(request=None):
    """The request's workspace; with no request, the bound one."""
    if request is None:
        return get_current_workspace()
    return getattr(request, "workspace", None)


def _same_id(left, right) -> bool:
    return left is not None and right is not None and str(left) == str(right)


def scope_to_caller(
    queryset,
    request=None,
    *,
    organization_field="organization",
    workspace_field="workspace",
):
    """Narrow ``queryset`` to the caller's organization and workspace.

    ``organization_field`` and ``workspace_field`` are lookups from the
    queryset's model (``"dataset__organization"`` for a model that belongs to
    a dataset). Pass ``workspace_field=None`` for an organization-level model
    or a model with no workspace on its path.

    - No organization: no rows.
    - A workspace: its rows (``workspace_q``); a workspace of another
      organization: no rows.
    - No workspace, with a request: ``no_workspace_q`` (every workspace of
      the organization for an Admin or Owner, none for anyone else).
    - No workspace and no request: the organization, unless the bound
      context is a marked request's (``withholds_workspace_rows``).
    """
    organization = caller_organization(request)
    if organization is None:
        return queryset.none()
    queryset = queryset.filter(**{organization_field: organization})
    if workspace_field is None:
        return queryset
    workspace = caller_workspace(request)
    if workspace is not None:
        if not _same_id(
            getattr(workspace, "organization_id", None),
            getattr(organization, "pk", organization),
        ):
            return queryset.none()
        return queryset.filter(workspace_q(workspace, workspace_field, queryset.model))
    if request is None:
        return queryset.none() if withholds_workspace_rows(None) else queryset
    return queryset.filter(no_workspace_q(request))


def set_related_queryset(field, queryset):
    """Make a related serializer field resolve ids against ``queryset``.

    For a ``many=True`` field DRF builds a ``ManyRelatedField`` whose
    ``child_relation`` resolves each id; its own ``queryset`` attribute is
    never read, so both are set.
    """
    child = getattr(field, "child_relation", None)
    if child is not None:
        child.queryset = queryset
    field.queryset = queryset


class TenantScopedPrimaryKeyRelatedField(serializers.PrimaryKeyRelatedField):
    """A primary-key field that resolves ids only inside the caller's scope.

    ``queryset=`` is the unscoped base, and may be written in the class body;
    every lookup narrows it with :func:`scope_to_caller` for the request in
    the serializer's context. An id of another organization or workspace is
    rejected as "does not exist". Works with ``many=True``.
    """

    def __init__(
        self,
        *,
        organization_field="organization",
        workspace_field="workspace",
        **kwargs,
    ):
        self.organization_field = organization_field
        self.workspace_field = workspace_field
        super().__init__(**kwargs)

    def get_queryset(self):
        queryset = super().get_queryset()
        return scope_to_caller(
            queryset,
            self.context.get("request"),
            organization_field=self.organization_field,
            workspace_field=self.workspace_field,
        )


__all__ = [
    "TenantScopedPrimaryKeyRelatedField",
    "caller_organization",
    "caller_workspace",
    "scope_to_caller",
    "set_related_queryset",
]
