from django.db.models import Q

from model_hub.models.ai_model import AIModel
from model_hub.models.choices import OwnerChoices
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


def request_organization(request=None):
    if request is not None:
        organization = getattr(request, "organization", None)
        if organization is not None:
            return organization
        user = getattr(request, "user", None)
        organization = getattr(user, "organization", None)
        if organization is not None:
            return organization
    return get_current_organization()


def request_workspace(request=None):
    if request is not None:
        workspace = getattr(request, "workspace", None)
        if workspace is not None:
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


def _default_or_null_ws_q(organization, field_name="workspace"):
    default_ws_filters = {
        f"{field_name}__is_default": True,
        f"{field_name}__organization": organization,
    }
    return Q(**{f"{field_name}__isnull": True}) | Q(**default_ws_filters)


def accessible_eval_template_q(
    organization,
    *,
    template_workspace=None,
    request=None,
    workspace=None,
    prefix="",
):
    """Return the visibility filter for ``EvalTemplate`` rows on a prompt.

    Active system evaluators stay visible. User evaluators must be active,
    belong to ``organization``, and satisfy both the caller's workspace scope
    and ``template_workspace``. When neither side names a workspace, user
    evaluators stay restricted to null-workspace rows and the organization's
    default workspace rather than opening org-wide.
    """
    active_filter = Q(**{f"{prefix}deleted": False})
    owner_field = f"{prefix}owner"
    org_field = f"{prefix}organization"
    ws_field = f"{prefix}workspace"

    system_scope = Q(**{owner_field: OwnerChoices.SYSTEM.value})
    if organization is None:
        return active_filter & system_scope

    if request is not None:
        caller_workspace = request_workspace(request)
        caller_scope = request_workspace_filter(request, field_name=ws_field)
    elif workspace is not None:
        caller_workspace = workspace
        caller_scope = workspace_filter(workspace, field_name=ws_field)
    else:
        caller_workspace = None
        caller_scope = no_workspace_q(None) if withholds_workspace_rows() else Q()

    if template_workspace is not None:
        target_scope = workspace_filter(template_workspace, field_name=ws_field)
    elif caller_workspace is None:
        target_scope = _default_or_null_ws_q(organization, field_name=ws_field)
    else:
        target_scope = Q()

    user_filters = {
        owner_field: OwnerChoices.USER.value,
        org_field: organization,
    }
    user_scope = Q(**user_filters) & caller_scope & target_scope
    return active_filter & (system_scope | user_scope)


def scoped_dataset_queryset(request=None):
    queryset = Dataset.no_workspace_objects.filter(
        request_workspace_filter(request),
        deleted=False,
    )
    organization = request_organization(request)
    if organization is not None:
        queryset = queryset.filter(organization=organization)
    return queryset


def scoped_column_queryset(request=None):
    queryset = Column.no_workspace_objects.filter(
        request_workspace_filter(request, field_name="dataset__workspace"),
        dataset__deleted=False,
        deleted=False,
    )
    organization = request_organization(request)
    if organization is not None:
        queryset = queryset.filter(dataset__organization=organization)
    return queryset


def scoped_user_eval_metric_queryset(request=None):
    queryset = UserEvalMetric.no_workspace_objects.filter(
        request_workspace_filter(request, field_name="workspace"),
        request_workspace_filter(request, field_name="dataset__workspace"),
        dataset__deleted=False,
        deleted=False,
    )
    organization = request_organization(request)
    if organization is not None:
        queryset = queryset.filter(organization=organization)
    return queryset


def scoped_optimization_queryset(request=None):
    queryset = OptimizationDataset.no_workspace_objects.select_related(
        "dataset",
        "column",
    ).filter(
        request_workspace_filter(request, field_name="dataset__workspace"),
        dataset__deleted=False,
        deleted=False,
    )
    organization = request_organization(request)
    if organization is not None:
        queryset = queryset.filter(dataset__organization=organization)
    return queryset


def scoped_ai_model_queryset(request=None):
    queryset = AIModel.objects.filter(request_workspace_filter(request))
    organization = request_organization(request)
    if organization is not None:
        queryset = queryset.filter(organization=organization)
    return queryset


def scoped_optimize_dataset_queryset(request=None):
    queryset = OptimizeDataset.no_workspace_objects.select_related(
        "model",
        "optimizer_model",
        "column__dataset",
        "develop",
        "knowledge_base",
    ).prefetch_related("metrics")

    organization = request_organization(request)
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
    queryset = ColumnConfig.objects.filter(
        table_name=table_name,
        identifier=identifier,
    ).filter(request_workspace_filter(request))
    organization = request_organization(request)
    if organization is not None:
        queryset = queryset.filter(organization=organization)
    return queryset.order_by("-updated_at").first()
