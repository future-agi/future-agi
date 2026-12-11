from django.db.models import Q

from model_hub.models.ai_model import AIModel
from model_hub.models.column_config import ColumnConfig
from model_hub.models.develop_dataset import Column, Dataset
from model_hub.models.develop_optimisation import OptimizationDataset
from model_hub.models.evals_metric import UserEvalMetric
from model_hub.models.optimize_dataset import OptimizeDataset
from tfc.middleware.workspace_context import (
    get_current_organization,
    get_current_workspace,
)
from tfc.utils.base_viewset import no_workspace_q, withholds_workspace_rows

_UNSET = object()


def _authenticated_request_organization(request):
    """Return the organization bound on ``request``, or ``_UNSET``."""
    organization = getattr(request, "organization", _UNSET)
    if organization is not _UNSET:
        return organization
    for target in (request, getattr(request, "_request", None)):
        scope = getattr(target, "_authenticated_request_scope", _UNSET)
        if isinstance(scope, tuple) and scope:
            return scope[0]
    return _UNSET


def request_organization(request=None):
    """Return the authenticated organization for ``request``.

    When ``request`` is supplied, trust only the organization bound on the
    request (including an explicit ``None`` when authentication denied or
    resolved no organization); never fall back to the legacy
    ``user.organization`` FK or ambient context. When ``request`` is ``None``
    (background tasks / non-request code), return the current context's
    organization.
    """
    if request is None:
        return get_current_organization()
    organization = _authenticated_request_organization(request)
    return None if organization is _UNSET else organization


def _authenticated_request_workspace(request):
    """Return the workspace bound on ``request``, or ``_UNSET``."""
    workspace = getattr(request, "workspace", _UNSET)
    if workspace is not _UNSET:
        return workspace
    for target in (request, getattr(request, "_request", None)):
        scope = getattr(target, "_authenticated_request_scope", _UNSET)
        if isinstance(scope, tuple) and len(scope) > 1:
            return scope[1]
    return _UNSET


def request_workspace(request=None):
    """Return the workspace for ``request``.

    When ``request`` carries a bound ``workspace`` attribute or
    ``_authenticated_request_scope`` (including explicit ``None``), return it
    without consulting the ambient context. Unbound requests and non-request
    callers (``request=None``) continue reading ``get_current_workspace()``.
    """
    if request is not None:
        workspace = _authenticated_request_workspace(request)
        if workspace is not _UNSET:
            return workspace
    return get_current_workspace()


def request_workspace_filter(request=None, field_name="workspace"):
    """``workspace_filter`` for the request's workspace.

    With no workspace, a request reads every workspace only for an
    organization Admin or Owner and none otherwise (``no_workspace_q``).
    Without a request (tasks) the current context's workspace is used as is;
    inside a request that reads no workspace rows, no rows.
    """
    workspace = request_workspace(request)
    if workspace is None and (request is not None or withholds_workspace_rows()):
        return no_workspace_q(request)
    return workspace_filter(workspace, field_name=field_name)


def workspace_filter(workspace, field_name="workspace"):
    """Return the visibility filter for rows owned through ``field_name``.

    A default workspace also sees rows from the organization's other default
    workspaces and rows with no workspace. ``None`` returns an empty filter.
    """
    if workspace is None:
        return Q()

    if getattr(workspace, "is_default", False):
        scope = Q(**{field_name: workspace})
        organization_id = getattr(workspace, "organization_id", None)
        if organization_id is not None:
            scope |= Q(
                **{
                    f"{field_name}__is_default": True,
                    f"{field_name}__organization_id": organization_id,
                }
            )
        scope |= Q(**{f"{field_name}__isnull": True})
        return scope

    return Q(**{field_name: workspace})


def scoped_dataset_queryset(request=None):
    organization = request_organization(request)
    if request is not None and organization is None:
        return Dataset.no_workspace_objects.none()
    queryset = Dataset.no_workspace_objects.filter(
        request_workspace_filter(request),
        deleted=False,
    )
    if organization is not None:
        queryset = queryset.filter(organization=organization)
    return queryset


def scoped_column_queryset(request=None):
    organization = request_organization(request)
    if request is not None and organization is None:
        return Column.no_workspace_objects.none()
    queryset = Column.no_workspace_objects.filter(
        request_workspace_filter(request, field_name="dataset__workspace"),
        dataset__deleted=False,
        deleted=False,
    )
    if organization is not None:
        queryset = queryset.filter(dataset__organization=organization)
    return queryset


def scoped_user_eval_metric_queryset(request=None):
    organization = request_organization(request)
    if request is not None and organization is None:
        return UserEvalMetric.no_workspace_objects.none()
    queryset = UserEvalMetric.no_workspace_objects.filter(
        request_workspace_filter(request, field_name="workspace"),
        request_workspace_filter(request, field_name="dataset__workspace"),
        dataset__deleted=False,
        deleted=False,
    )
    if organization is not None:
        queryset = queryset.filter(organization=organization)
    return queryset


def scoped_optimization_queryset(request=None):
    organization = request_organization(request)
    if request is not None and organization is None:
        return OptimizationDataset.no_workspace_objects.none()
    queryset = OptimizationDataset.no_workspace_objects.select_related(
        "dataset",
        "column",
    ).filter(
        request_workspace_filter(request, field_name="dataset__workspace"),
        dataset__deleted=False,
        deleted=False,
    )
    if organization is not None:
        queryset = queryset.filter(dataset__organization=organization)
    return queryset


def scoped_ai_model_queryset(request=None):
    organization = request_organization(request)
    if request is not None and organization is None:
        return AIModel.objects.none()
    queryset = AIModel.objects.filter(request_workspace_filter(request))
    if organization is not None:
        queryset = queryset.filter(organization=organization)
    return queryset


def scoped_optimize_dataset_queryset(request=None):
    organization = request_organization(request)
    if request is not None and organization is None:
        return OptimizeDataset.no_workspace_objects.none()
    queryset = OptimizeDataset.no_workspace_objects.select_related(
        "model",
        "optimizer_model",
        "column__dataset",
        "develop",
        "knowledge_base",
    ).prefetch_related("metrics")

    workspace = request_workspace(request)
    scope = Q()

    if organization is not None:
        # With no workspace this is Q() for tasks and Admins and Owners, and
        # no rows for anyone else (see request_workspace_filter).
        direct_scope = Q(organization=organization) & request_workspace_filter(request)
        scope |= direct_scope

        model_scope = Q(model__organization=organization, model__deleted=False)
        model_scope &= request_workspace_filter(request, field_name="model__workspace")
        scope |= model_scope

        optimizer_model_scope = Q(
            optimizer_model__organization=organization,
            optimizer_model__deleted=False,
        )
        optimizer_model_scope &= request_workspace_filter(
            request, field_name="optimizer_model__workspace"
        )
        scope |= optimizer_model_scope

        column_scope = Q(
            column__dataset__organization=organization,
            column__dataset__deleted=False,
            column__deleted=False,
        )
        column_scope &= request_workspace_filter(
            request, field_name="column__dataset__workspace"
        )
        scope |= column_scope

        develop_scope = Q(develop__organization=organization, develop__deleted=False)
        develop_scope &= request_workspace_filter(
            request, field_name="develop__workspace"
        )
        scope |= develop_scope

        knowledge_base_scope = Q(
            knowledge_base__organization=organization,
            knowledge_base__deleted=False,
        )
        knowledge_base_scope &= request_workspace_filter(
            request, field_name="knowledge_base__workspace"
        )
        scope |= knowledge_base_scope
    elif workspace is not None:
        scope |= request_workspace_filter(request)
        scope |= request_workspace_filter(request, field_name="model__workspace")
        scope |= request_workspace_filter(
            request, field_name="optimizer_model__workspace"
        )
        scope |= request_workspace_filter(
            request, field_name="column__dataset__workspace"
        )
        scope |= request_workspace_filter(request, field_name="develop__workspace")
        scope |= request_workspace_filter(
            request, field_name="knowledge_base__workspace"
        )

    if scope:
        queryset = queryset.filter(scope).distinct()

    return queryset


def scoped_column_config_for_identifier(request, table_name, identifier):
    organization = request_organization(request)
    if request is not None and organization is None:
        return None
    queryset = ColumnConfig.objects.filter(
        table_name=table_name,
        identifier=identifier,
    ).filter(request_workspace_filter(request))
    if organization is not None:
        queryset = queryset.filter(organization=organization)
    return queryset.order_by("-updated_at").first()
