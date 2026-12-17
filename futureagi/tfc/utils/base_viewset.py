from typing import Any, TypeVar

from django.core.exceptions import FieldDoesNotExist
from django.db import models
from django.db.models import Model, QuerySet

from tfc.middleware.workspace_context import no_workspace_access_bound

M = TypeVar("M", bound=Model)
_UNSET = object()
_MISSING = object()

#: Request attribute that authentication sets on every request it binds a scope
#: to. True means the request resolved no organization, or the caller is below
#: organization Admin and has no seat in a workspace of the organization:
#: ``request.workspace`` stays None and the request reads no workspace-owned
#: rows. False for every other request.
NO_WORKSPACE_ACCESS = "no_workspace_access"


def _has_organization_id(model):
    return any(
        getattr(field, "attname", None) == "organization_id"
        for field in model._meta.get_fields()
    )


def _organization_lookup(model, workspace_lookup):
    """The lookup that names a row's organization, or None when there is none.

    The row's own organization wins: a row with no project (or no workspace)
    still belongs to its organization. Otherwise follow the relation the
    workspace lookup goes through (for example ``project``).
    """
    if _has_organization_id(model):
        return "organization_id"
    path = workspace_lookup.split("__")[:-1]
    probe = model
    for part in path:
        try:
            probe = probe._meta.get_field(part).related_model
        except FieldDoesNotExist:
            return None
        if probe is None:
            return None
    if path and _has_organization_id(probe):
        return "__".join(path) + "__organization_id"
    return None


def _default_workspace_q(workspace, workspace_lookup, model):
    """Default-workspace filter. Null-workspace rows are included only when
    they can be tied to this workspace's organization; a workspace-only
    model does not see every null-workspace row.
    """
    q = models.Q(**{workspace_lookup: workspace}) | models.Q(
        **{
            f"{workspace_lookup}__is_default": True,
            f"{workspace_lookup}__organization": workspace.organization,
        }
    )
    org_lookup = _organization_lookup(model, workspace_lookup)
    if org_lookup:
        q |= models.Q(
            **{
                f"{workspace_lookup}__isnull": True,
                org_lookup: workspace.organization_id,
            }
        )
    return q


def _workspace_lookup_for(model):
    """The lookup that ties a row of ``model`` to a workspace, or None.

    Same detection the viewset mixins use for their workspace filter: the
    model's own ``workspace``, else the workspace of its ``project``.
    """
    if hasattr(model, "workspace"):
        return "workspace"
    try:
        fields = model._meta.get_fields()
    except Exception:
        return None
    for field in fields:
        if getattr(field, "is_relation", False) and field.name == "project":
            return "project__workspace"
    return None


def _reads_every_workspace(request: Any) -> bool:
    """True when the requesting user may read every workspace of the organization.

    Uses the existing rule for global workspace access: an organization Admin
    or Owner. The organization is the request's, or the user's active
    membership when the request carries none. With no authenticated user or
    no organization the answer is False.
    """
    if request is None:
        return False
    user = getattr(request, "user", None)
    if user is None or not getattr(user, "is_authenticated", False):
        return False
    # Checked before the organization lookup: a user object without the rule
    # reads no workspace, with no query.
    has_global_workspace_access = getattr(user, "has_global_workspace_access", None)
    if has_global_workspace_access is None:
        return False
    organization = getattr(request, "organization", None)
    if not organization:
        from accounts.utils import get_user_organization

        organization = get_user_organization(user)
    if not organization:
        return False
    return bool(has_global_workspace_access(organization))


def workspace_q(workspace, workspace_lookup, model):
    """Rows of ``workspace`` through ``workspace_lookup``, by the viewsets' rule.

    A default workspace also sees its organization's null-workspace rows.
    """
    if getattr(workspace, "is_default", False):
        return _default_workspace_q(workspace, workspace_lookup, model)
    return models.Q(**{workspace_lookup: workspace})


def reads_every_workspace(request: Any) -> bool:
    """Whether a request that resolved no workspace may read workspace-owned rows.

    Only an organization Admin or Owner reads every workspace of the
    organization; anyone else reads none of them.
    """
    return _reads_every_workspace(request)


def without_workspace(queryset: QuerySet[M], request: Any) -> QuerySet[M]:
    """``queryset`` for a request that resolved no workspace (see above)."""
    if _reads_every_workspace(request):
        return queryset
    return queryset.none()


def limit_without_workspace(queryset: QuerySet[M], request: Any) -> QuerySet[M]:
    """``queryset`` as is when the request resolved a workspace, whose rows the
    model manager already scopes; otherwise :func:`without_workspace`."""
    if getattr(request, "workspace", None) is not None:
        return queryset
    return without_workspace(queryset, request)


def has_no_workspace_access(request: Any) -> bool:
    """Whether authentication marked ``request`` (see ``NO_WORKSPACE_ACCESS``)."""
    return getattr(request, NO_WORKSPACE_ACCESS, False) is True


def withholds_workspace_rows(request: Any = None) -> bool:
    """Whether a read that resolved no workspace answers no workspace rows.

    True when authentication marked ``request``, or while it has bound a marked
    request's context (``no_workspace_access_bound``), so a read that has no
    request object at hand answers the same. Only marked HTTP requests set
    either; tasks, jobs and management commands, Admins and Owners without a
    workspace, and every other request get False.
    """
    return has_no_workspace_access(request) or no_workspace_access_bound()


def no_rows_q() -> models.Q:
    """A filter that matches no row."""
    return models.Q(pk__isnull=True)


def reads_no_workspace_rows(request: Any) -> bool:
    """Whether ``request`` reads no workspace-owned rows at all.

    True when authentication marked the request, or when it resolved no
    workspace and the user is not an organization Admin or Owner. An Admin or
    Owner without a workspace reads every workspace of the organization, and a
    request with a workspace reads that workspace, as before. ``None`` (no
    request, as in tasks) is False.
    """
    if request is None:
        return False
    if has_no_workspace_access(request):
        return True
    if getattr(request, "workspace", None) is not None:
        return False
    return not _reads_every_workspace(request)


def _same_request_organization(request: Any, organization: Any) -> bool:
    """Require an explicit target and request org with matching non-null primary keys."""
    if request is None or organization is None:
        return False
    request_org = getattr(request, "organization", None)
    if request_org is None:
        return False
    req_org_id = getattr(request_org, "pk", None)
    target_org_id = getattr(organization, "pk", None)
    return (
        req_org_id is not None
        and target_org_id is not None
        and req_org_id == target_org_id
    )


def reads_every_workspace_of(request: Any, organization: Any) -> bool:
    """Role predicate for global workspace access on an explicitly matched request org.

    Requires ``request.organization`` and ``organization`` to share a non-null primary
    key, an authenticated ``request.user``, and callable ``has_global_workspace_access``.
    Does not select rows and does not override a selected workspace.
    """
    if not _same_request_organization(request, organization):
        return False
    user = getattr(request, "user", None)
    if user is None or getattr(user, "is_authenticated", False) is not True:
        return False
    has_global_workspace_access = getattr(user, "has_global_workspace_access", None)
    if not callable(has_global_workspace_access):
        return False
    return bool(has_global_workspace_access(request.organization))


def workspace_read_allowed(request: Any, organization: Any) -> bool:
    """Gates eligibility to enter a tenant read; not an ownership filter and not an
    authorization check — the resolved-workspace grant is enforced by request
    authentication.

    Requires an authenticated caller, matching explicit request and target
    organizations, and a resolved ``request.workspace`` attribute. When
    ``request.workspace`` is explicitly ``None``, delegates once to
    :func:`reads_every_workspace_of`. When a workspace is resolved, requires a
    non-null workspace primary key and matching ``workspace.organization_id`` without
    consulting user-side workspace attributes or global-role checks.
    """
    if not _same_request_organization(request, organization):
        return False
    user = getattr(request, "user", None)
    if user is None or getattr(user, "is_authenticated", False) is not True:
        return False
    workspace = getattr(request, "workspace", _MISSING)
    if workspace is _MISSING:
        return False
    if workspace is None:
        return reads_every_workspace_of(request, organization)
    ws_id = getattr(workspace, "pk", None)
    ws_org_id = getattr(workspace, "organization_id", None)
    req_org_id = getattr(request.organization, "pk", None)
    return (
        ws_id is not None
        and ws_org_id is not None
        and req_org_id is not None
        and ws_org_id == req_org_id
    )


def no_workspace_q(
    request: Any,
    *,
    organization: Any = _UNSET,
    organization_lookup: str = "organization",
) -> models.Q:
    """Workspace filter for a request-bound read that resolved no workspace.

    When ``organization`` is supplied, enforces the strict explicit-organization
    contract: requires ``request.workspace`` to be explicitly ``None`` and
    :func:`workspace_read_allowed` to succeed, returning
    ``Q(**{organization_lookup: organization})`` on success and ``Q(pk__in=[])``
    otherwise.

    When ``organization`` is omitted (legacy callers), returns ``Q()`` (every
    workspace of the organization) for an organization Admin or Owner, or
    :func:`no_rows_q` when :func:`reads_no_workspace_rows` or
    :func:`withholds_workspace_rows` holds.
    """
    if organization is not _UNSET:
        if (
            request is None
            or getattr(request, "workspace", _MISSING) is not None
            or not workspace_read_allowed(request, organization)
        ):
            return models.Q(pk__in=[])
        return models.Q(**{organization_lookup: organization})
    if withholds_workspace_rows(request):
        return no_rows_q()
    user = getattr(request, "user", None)
    if getattr(user, "is_authenticated", False) is not True:
        return models.Q()
    if reads_no_workspace_rows(request):
        return no_rows_q()
    return models.Q()


def limit_to_readable_workspace(
    queryset: QuerySet[M],
    request: Any,
    *,
    organization: Any,
    organization_lookup: str = "organization",
) -> QuerySet[M]:
    """Gates eligibility; not an ownership filter and not an authorization check — the
    resolved-workspace grant is enforced by request authentication.

    Denies with ``queryset.none()`` when :func:`workspace_read_allowed` is false.
    Otherwise narrows ``queryset`` with ``Q(**{organization_lookup: organization})``
    without rebuilding from a default manager, evaluating the queryset, or performing
    a second role decision. For a resolved workspace, callers must already have
    constrained ``queryset`` to that workspace through the row's owner.
    """
    if not workspace_read_allowed(request, organization):
        return queryset.none()
    return queryset.filter(**{organization_lookup: organization})


def for_request_organization(
    queryset: QuerySet[M], request: Any, field: str = "organization"
) -> QuerySet[M]:
    """Use the request organization, then active membership; neither means no rows.

    ``field`` is the lookup from the queryset's model to its organization
    (``"project__organization"`` for a model that belongs to a project).
    """
    organization = getattr(request, "organization", None)
    if organization is None:
        user = getattr(request, "user", None)
        if not getattr(user, "is_authenticated", False):
            return queryset.none()
        from accounts.utils import get_user_organization

        organization = get_user_organization(user)
    if organization is None:
        return queryset.none()
    return queryset.filter(**{field: organization})


def _for_request_tenant(queryset: QuerySet[M], model, request: Any) -> QuerySet[M]:
    """The mixins' organization filter: the model's own ``organization``, or
    the lookup it opts in to with ``tenant_organization_field``."""
    if hasattr(model, "organization"):
        return for_request_organization(queryset, request)
    field = getattr(model, "tenant_organization_field", None)
    if isinstance(field, str) and field:
        return for_request_organization(queryset, request, field=field)
    return queryset


class BaseModelViewSetMixin:
    """
    Mixin for ViewSets that automatically applies workspace and organization
    filtering using the per-request ``request.workspace`` / ``request.organization``
    attributes set by authentication.

    A request that resolved no workspace reads nothing unless the user is an
    organization Admin or Owner (see :func:`reads_no_workspace_rows`).

    Usage:
    class MyViewSet(BaseModelViewSetMixin, viewsets.ModelViewSet):
        def get_queryset(self):
            queryset = super().get_queryset()  # gets workspace + org filtering
            queryset = queryset.filter(some_field='value')
            return queryset
    """

    def get_queryset(self):
        """
        Get queryset with workspace and organization filtering applied.
        """
        # Get the model class
        if hasattr(self, "queryset") and self.queryset is not None:
            model = self.queryset.model
            queryset = self.queryset.all()
        elif (
            hasattr(self, "serializer_class")
            and hasattr(self.serializer_class, "Meta")
            and hasattr(self.serializer_class.Meta, "model")
        ):
            model = self.serializer_class.Meta.model
            queryset = model.objects.all()
        else:
            raise AttributeError(
                f"ViewSet {self.__class__.__name__} must have either a 'queryset' attribute "
                f"or a 'serializer_class' with a 'model' in Meta, or override 'get_queryset'"
            )

        # No workspace for a caller below organization Admin, or a request
        # authentication marked: no rows, rather than every workspace of the
        # organization. Admins and Owners without one read the organization.
        if reads_no_workspace_rows(getattr(self, "request", None)):
            return queryset.none()

        # Apply workspace filtering from the per-request attribute
        request = getattr(self, "request", None)
        workspace = getattr(request, "workspace", None)
        if workspace:
            workspace_lookup = None
            if hasattr(model, "workspace"):
                workspace_lookup = "workspace"
            else:
                try:
                    related_field_names = [
                        f.name
                        for f in model._meta.get_fields()
                        if getattr(f, "is_relation", False)
                    ]
                    if "project" in related_field_names:
                        workspace_lookup = "project__workspace"
                except Exception:
                    pass

            if workspace_lookup:
                if getattr(workspace, "is_default", False):
                    queryset = queryset.filter(
                        _default_workspace_q(workspace, workspace_lookup, model)
                    )
                else:
                    queryset = queryset.filter(**{workspace_lookup: workspace})

        queryset = _for_request_tenant(queryset, model, request)

        # Apply soft delete filter
        return queryset.filter(deleted=False)


class BaseModelViewSetMixinWithUserOrg(BaseModelViewSetMixin):
    """
    Enhanced mixin that also automatically filters by the current user's organization
    when the model has an organization field.

    For a model tied to a workspace (its own ``workspace`` or its project's),
    a request that resolved no workspace reads nothing, unless the user is an
    organization Admin or Owner, who reads every workspace of the organization.
    A viewset whose rows are organization-level settings that every member
    reads sets ``allow_org_wide_without_workspace = True``; even then, a
    missing request, a request with no organization, an unauthenticated
    caller, or a request marked with ``NO_WORKSPACE_ACCESS`` reads nothing.
    """

    #: Keep organization-wide reads for a request with no workspace. Only for
    #: organization-level resources, never for workspace content.
    allow_org_wide_without_workspace = False

    def _no_workspace_read_allowed(self, request: Any) -> bool:
        if request is None or withholds_workspace_rows(request):
            return False
        if self.allow_org_wide_without_workspace:
            if not getattr(request, "organization", None):
                return False
            user = getattr(request, "user", None)
            if user is None or not getattr(user, "is_authenticated", False):
                return False
            return True
        return _reads_every_workspace(request)

    def get_queryset(self):
        """
        Get queryset with workspace filtering and user organization filtering applied.
        """
        if hasattr(self, "queryset") and self.queryset is not None:
            queryset = self.queryset.all()
        elif (
            hasattr(self, "serializer_class")
            and hasattr(self.serializer_class, "Meta")
            and hasattr(self.serializer_class.Meta, "model")
        ):
            model = self.serializer_class.Meta.model
            queryset = model.objects.all()
        else:
            raise AttributeError(
                f"ViewSet {self.__class__.__name__} must have either a 'queryset' attribute "
                f"or a 'serializer_class' with a 'model' in Meta, or override 'get_queryset'"
            )

        # Get the model class from the queryset
        if hasattr(self, "queryset") and self.queryset is not None:
            model = self.queryset.model
        else:
            model = self.serializer_class.Meta.model

        # Apply workspace filtering from the per-request attribute
        request = getattr(self, "request", None)
        workspace = getattr(request, "workspace", None)
        workspace_lookup = _workspace_lookup_for(model)
        if workspace_lookup:
            if workspace:
                if getattr(workspace, "is_default", False):
                    queryset = queryset.filter(
                        _default_workspace_q(workspace, workspace_lookup, model)
                    )
                else:
                    queryset = queryset.filter(**{workspace_lookup: workspace})
            elif not self._no_workspace_read_allowed(request):
                # No workspace resolved for this request: without one, the
                # organization filter alone would span every workspace.
                return queryset.none()

        # Apply soft delete filter
        queryset = queryset.filter(deleted=False)

        return _for_request_tenant(queryset, model, request)
