from django.core.exceptions import FieldDoesNotExist
from django.db import models

from tfc.utils.workspace_scope import workspace_reads_closed


def _workspace_lookup(model):
    """The lookup that names a row's workspace, or None when there is none."""
    if hasattr(model, "workspace"):
        return "workspace"
    try:
        related_field_names = [
            f.name for f in model._meta.get_fields() if getattr(f, "is_relation", False)
        ]
        if "project" in related_field_names:
            return "project__workspace"
    except Exception:
        pass
    return None


def _apply_workspace_scope(queryset, model, request, no_workspace_read_allowed=None):
    """Limit ``queryset`` to the request's workspace.

    With no workspace, a request whose organization level is below Admin
    sees no rows of a model that has a workspace lookup. A caller that
    passes ``no_workspace_read_allowed`` (a function of the request) lets it
    decide that case instead: the rows stay only when it returns True.
    """
    workspace = getattr(request, "workspace", None)
    workspace_lookup = _workspace_lookup(model)
    if not workspace_lookup:
        return queryset
    if workspace:
        if getattr(workspace, "is_default", False):
            return queryset.filter(
                _default_workspace_q(workspace, workspace_lookup, model)
            )
        return queryset.filter(**{workspace_lookup: workspace})
    if no_workspace_read_allowed is not None:
        if no_workspace_read_allowed(request):
            return queryset
        return queryset.none()
    if workspace_reads_closed(request):
        return queryset.none()
    return queryset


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


def _reads_every_workspace(request):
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
    organization = getattr(request, "organization", None)
    if not organization:
        from accounts.utils import get_user_organization

        organization = get_user_organization(user)
    if not organization:
        return False
    has_global_workspace_access = getattr(user, "has_global_workspace_access", None)
    if has_global_workspace_access is None:
        return False
    return bool(has_global_workspace_access(organization))


class BaseModelViewSetMixin:
    """
    Mixin for ViewSets that automatically applies workspace and organization
    filtering using the per-request ``request.workspace`` / ``request.organization``
    attributes set by authentication.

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

        # Apply workspace filtering from the per-request attribute
        queryset = _apply_workspace_scope(
            queryset, model, getattr(self, "request", None)
        )

        # Apply organization filtering (request.organization first, membership fallback)
        if hasattr(model, "organization"):
            organization = getattr(getattr(self, "request", None), "organization", None)
            if (
                not organization
                and hasattr(self, "request")
                and hasattr(self.request, "user")
            ):
                from accounts.utils import get_user_organization

                organization = get_user_organization(self.request.user)
            if organization:
                queryset = queryset.filter(organization=organization)

        # Apply soft delete filter
        return queryset.filter(deleted=False)


class BaseModelViewSetMixinWithUserOrg(BaseModelViewSetMixin):
    """
    Enhanced mixin that also automatically filters by the current user's organization
    when the model has an organization field.

    For a model tied to a workspace (its own ``workspace`` or its project's),
    a request that resolved no workspace reads nothing, unless the user is an
    organization Admin or Owner, who reads every workspace of the organization.
    Both the level authentication recorded on the request and the user's
    membership must say Admin or Owner. A viewset whose rows are
    organization-level settings sets ``allow_org_wide_without_workspace = True``:
    an Admin or Owner then needs only the recorded level, not the membership
    check. A member below Admin with no workspace still reads no rows, even
    on such a viewset.
    """

    #: For organization-level resources only, never workspace content: an
    #: Admin or Owner with no workspace reads them on the recorded level
    #: alone. A member below Admin with no workspace still reads none.
    allow_org_wide_without_workspace = False

    def _no_workspace_read_allowed(self, request):
        """True when ``request``, which has no workspace, may read every workspace.

        A request whose recorded level is below Admin never may. Otherwise
        ``allow_org_wide_without_workspace`` allows it, and without that flag
        the user's membership must also grant access to every workspace.
        """
        if workspace_reads_closed(request):
            return False
        if self.allow_org_wide_without_workspace:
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

        # Apply workspace filtering from the per-request attribute. The
        # no-workspace check is looked up only when the request has no
        # workspace.
        queryset = _apply_workspace_scope(
            queryset,
            model,
            getattr(self, "request", None),
            lambda request: self._no_workspace_read_allowed(request),
        )

        # Apply soft delete filter
        queryset = queryset.filter(deleted=False)

        # Apply organization filtering (request.organization first, membership fallback)
        if hasattr(model, "organization"):
            organization = getattr(getattr(self, "request", None), "organization", None)
            if (
                not organization
                and hasattr(self, "request")
                and hasattr(self.request, "user")
            ):
                from accounts.utils import get_user_organization

                organization = get_user_organization(self.request.user)
            if organization:
                queryset = queryset.filter(organization=organization)

        return queryset
