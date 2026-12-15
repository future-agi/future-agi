from types import SimpleNamespace

from django.db.models import Q

from model_hub.models.ai_model import AIModel
from model_hub.models.column_config import ColumnConfig
from model_hub.models.develop_dataset import Column, Dataset
from model_hub.models.develop_optimisation import OptimizationDataset
from model_hub.models.evals_metric import UserEvalMetric
from model_hub.models.optimize_dataset import OptimizeDataset
from tfc.middleware.workspace_context import (
    get_current_organization,
    get_current_user,
    get_current_workspace,
)
from tfc.utils.base_viewset import workspace_read_allowed

_MISSING = object()


def _org_lookup_for(field_name: str) -> str:
    if field_name == "workspace":
        return "organization"
    if field_name.endswith("__workspace"):
        return f"{field_name[: -len('workspace')]}organization"
    return "organization"


def _context_caller_authorized(user, organization, workspace) -> bool:
    if user is None or organization is None:
        return False
    if getattr(user, "is_authenticated", False) is not True:
        return False
    can_access_org = getattr(user, "can_access_organization", None)
    if not callable(can_access_org) or not can_access_org(organization):
        return False
    if workspace is not None:
        can_access_ws = getattr(user, "can_access_workspace", None)
        if not callable(can_access_ws) or not can_access_ws(workspace):
            return False
    return True


def _resolve_scope(request=None):
    """Resolve one caller identity and eligibility decision without mixing sources.

    When ``request`` is supplied, only its explicit ``user``, ``organization``,
    and ``workspace`` attributes are inspected (never ambient context or
    ``user.organization``). Ambient context is assembled only when ``request``
    is ``None``, and context-assembled callers re-verify active organization
    membership and workspace access before checking ``workspace_read_allowed``.
    """
    if request is not None:
        organization = getattr(request, "organization", None)
        workspace = getattr(request, "workspace", _MISSING)
        if workspace is _MISSING:
            return request, organization, None, False
        allowed = workspace_read_allowed(request, organization)
        return request, organization, workspace, allowed

    user = get_current_user()
    organization = get_current_organization()
    workspace = get_current_workspace()
    caller = SimpleNamespace(user=user, organization=organization, workspace=workspace)
    if not _context_caller_authorized(user, organization, workspace):
        return caller, organization, workspace, False
    allowed = workspace_read_allowed(caller, organization)
    return caller, organization, workspace, allowed


def request_organization(request=None):
    if request is not None:
        organization = getattr(request, "organization", None)
        if organization is not None:
            return organization
        user = getattr(request, "user", None)
        organization = getattr(user, "organization", None)
        if organization is not None:
            return organization
        return None
    return get_current_organization()


def request_workspace(request=None):
    if request is not None:
        workspace = getattr(request, "workspace", None)
        if workspace is not None:
            return workspace
    return get_current_workspace()


def request_workspace_filter(request=None, field_name="workspace"):
    """Strict explicit-identity workspace filter for ``request`` or ambient context.

    Resolves one caller identity once. With an explicit ``request``, never
    falls back to ambient context or user-side organization/workspace fields.
    """
    _caller, organization, workspace, allowed = _resolve_scope(request)
    if not allowed:
        return Q(pk__in=[])
    if workspace is None:
        return Q(**{_org_lookup_for(field_name): organization})
    return workspace_filter(workspace, field_name=field_name)


def request_workspace_or_org_filter(request=None, field_name="workspace"):
    """Visibility filter for workspace rows plus organization-level rows."""
    _caller, organization, workspace, allowed = _resolve_scope(request)
    if not allowed:
        return Q(pk__in=[])
    if workspace is None:
        return Q(**{_org_lookup_for(field_name): organization})
    return workspace_filter(workspace, field_name=field_name) | Q(
        **{f"{field_name}__isnull": True}
    )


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
    _caller, organization, workspace, allowed = _resolve_scope(request)
    if not allowed or organization is None:
        return Dataset.no_workspace_objects.none()
    return Dataset.no_workspace_objects.filter(
        workspace_filter(workspace),
        organization=organization,
        deleted=False,
    )


def scoped_column_queryset(request=None):
    _caller, organization, workspace, allowed = _resolve_scope(request)
    if not allowed or organization is None:
        return Column.no_workspace_objects.none()
    return Column.no_workspace_objects.filter(
        workspace_filter(workspace, field_name="dataset__workspace"),
        dataset__organization=organization,
        dataset__deleted=False,
        deleted=False,
    )


def scoped_user_eval_metric_queryset(request=None):
    _caller, organization, workspace, allowed = _resolve_scope(request)
    if not allowed or organization is None:
        return UserEvalMetric.no_workspace_objects.none()
    return UserEvalMetric.no_workspace_objects.filter(
        workspace_filter(workspace, field_name="workspace"),
        workspace_filter(workspace, field_name="dataset__workspace"),
        organization=organization,
        dataset__deleted=False,
        deleted=False,
    )


def scoped_optimization_queryset(request=None):
    _caller, organization, workspace, allowed = _resolve_scope(request)
    if not allowed or organization is None:
        return OptimizationDataset.no_workspace_objects.none()
    return OptimizationDataset.no_workspace_objects.select_related(
        "dataset",
        "column",
    ).filter(
        workspace_filter(workspace, field_name="dataset__workspace"),
        dataset__organization=organization,
        dataset__deleted=False,
        deleted=False,
    )


def scoped_ai_model_queryset(request=None):
    _caller, organization, workspace, allowed = _resolve_scope(request)
    if not allowed or organization is None:
        return AIModel.objects.none()
    return AIModel.objects.filter(
        workspace_filter(workspace),
        organization=organization,
    )


def scoped_optimize_dataset_queryset(request=None):
    _caller, organization, workspace, allowed = _resolve_scope(request)
    if not allowed or organization is None:
        return OptimizeDataset.no_workspace_objects.none()
    queryset = OptimizeDataset.no_workspace_objects.select_related(
        "model",
        "optimizer_model",
        "column__dataset",
        "develop",
        "knowledge_base",
    ).prefetch_related("metrics")

    # Permission for no-workspace access was decided once in _resolve_scope.
    # Reuse the resolved workspace with the identity-free workspace_filter across
    # all six ownership arms so no additional role lookups occur.
    scope = Q(organization=organization) & workspace_filter(workspace)

    model_scope = Q(model__organization=organization, model__deleted=False)
    model_scope &= workspace_filter(workspace, field_name="model__workspace")
    scope |= model_scope

    optimizer_model_scope = Q(
        optimizer_model__organization=organization,
        optimizer_model__deleted=False,
    )
    optimizer_model_scope &= workspace_filter(
        workspace, field_name="optimizer_model__workspace"
    )
    scope |= optimizer_model_scope

    column_scope = Q(
        column__dataset__organization=organization,
        column__dataset__deleted=False,
        column__deleted=False,
    )
    column_scope &= workspace_filter(workspace, field_name="column__dataset__workspace")
    scope |= column_scope

    develop_scope = Q(develop__organization=organization, develop__deleted=False)
    develop_scope &= workspace_filter(workspace, field_name="develop__workspace")
    scope |= develop_scope

    knowledge_base_scope = Q(
        knowledge_base__organization=organization,
        knowledge_base__deleted=False,
    )
    knowledge_base_scope &= workspace_filter(
        workspace, field_name="knowledge_base__workspace"
    )
    scope |= knowledge_base_scope

    return queryset.filter(scope).distinct()


def scoped_column_config_for_identifier(request, table_name, identifier):
    _caller, organization, workspace, allowed = _resolve_scope(request)
    if not allowed or organization is None:
        return None
    queryset = ColumnConfig.objects.filter(
        table_name=table_name,
        identifier=identifier,
        organization=organization,
    ).filter(workspace_filter(workspace))
    return queryset.order_by("-updated_at").first()
