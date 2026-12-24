import uuid
from types import SimpleNamespace

from django.db.models import F, Q

from model_hub.models.ai_model import AIModel
from model_hub.models.api_key import SecretModel
from model_hub.models.column_config import ColumnConfig
from model_hub.models.dataset_versions import DatasetVersion
from model_hub.models.develop_dataset import Cell, Column, Dataset, KnowledgeBaseFile
from model_hub.models.develop_optimisation import OptimizationDataset
from model_hub.models.evals_metric import UserEvalMetric
from model_hub.models.optimize_dataset import OptimizeDataset
from tfc.middleware.workspace_context import (
    get_current_organization,
    get_current_user,
    get_current_workspace,
    no_workspace_access_bound,
    workspace_scope_is_empty,
)
from tfc.utils.base_viewset import workspace_read_allowed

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
    and ``workspace`` bindings are inspected (never ``user.organization``).
    When ``request`` carries an explicit ``organization`` but omits the
    ``workspace`` attribute entirely, an ambient workspace belonging to that
    same organization that the caller can access is adopted; an explicit
    ``request.workspace = None`` never falls back to ambient context.

    When ``request`` is ``None`` (background tasks, management commands, Celery
    tasks, Temporal activities), unmarked ambient contexts with no HTTP user
    read as before; contexts with a bound user re-verify active organization
    and workspace access.
    """
    if request is not None:
        raw_org = _authenticated_request_organization(request)
        organization = None if raw_org is _UNSET else raw_org
        workspace = _authenticated_request_workspace(request)
        if organization is None:
            return request, None, None, False
        if workspace is _UNSET:
            ambient_ws = get_current_workspace()
            user = getattr(request, "user", None)
            org_id = getattr(organization, "id", None)
            can_access_ws = (
                getattr(user, "can_access_workspace", None)
                if user is not None
                else None
            )
            if (
                ambient_ws is not None
                and org_id is not None
                and getattr(ambient_ws, "organization_id", None) == org_id
                and user is not None
                and getattr(user, "is_authenticated", False) is True
                and (not callable(can_access_ws) or can_access_ws(ambient_ws))
            ):
                workspace = ambient_ws
            else:
                workspace = None
        caller = (
            request
            if (
                getattr(request, "organization", _UNSET) is not _UNSET
                and getattr(request, "workspace", _UNSET) is not _UNSET
            )
            else SimpleNamespace(
                user=getattr(request, "user", None),
                organization=organization,
                workspace=workspace,
            )
        )
        allowed = workspace_read_allowed(caller, organization)
        return caller, organization, workspace, allowed

    if no_workspace_access_bound():
        return (
            SimpleNamespace(user=None, organization=None, workspace=None),
            None,
            None,
            False,
        )

    user = get_current_user()
    organization = get_current_organization()
    workspace = get_current_workspace()
    caller = SimpleNamespace(user=user, organization=organization, workspace=workspace)
    if user is None:
        if (
            workspace is not None
            and organization is not None
            and getattr(workspace, "organization_id", None)
            != getattr(organization, "id", None)
        ):
            return caller, organization, workspace, False
        return caller, organization, workspace, True
    if not _context_caller_authorized(user, organization, workspace):
        return caller, organization, workspace, False
    allowed = workspace_read_allowed(caller, organization)
    return caller, organization, workspace, allowed


def request_workspace_filter(request=None, field_name="workspace"):
    """Strict explicit-identity workspace filter for ``request`` or ambient context.

    Resolves one caller identity once. With an explicit ``request``, never
    falls back to ambient context or user-side organization/workspace fields.
    """
    _caller, organization, workspace, allowed = _resolve_scope(request)
    if not allowed:
        return Q(pk__in=[])
    if workspace is None:
        if organization is None:
            return Q()
        return Q(**{_org_lookup_for(field_name): organization})
    return workspace_filter(workspace, field_name=field_name)


def request_workspace_or_org_filter(request=None, field_name="workspace"):
    """Visibility filter for workspace rows plus organization-level rows."""
    _caller, organization, workspace, allowed = _resolve_scope(request)
    if not allowed:
        return Q(pk__in=[])
    if workspace is None:
        if organization is None:
            return Q()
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


def _active_workspace(selected, organization_id):
    from accounts.models.workspace import Workspace

    if selected is None or organization_id is None:
        return None
    return (
        Workspace.no_workspace_objects.select_related("organization")
        .filter(pk=selected.pk, organization_id=organization_id, is_active=True)
        .first()
    )


def require_request_workspace(request):
    """Require an active, authorized, writable workspace on ``request``."""
    from rest_framework.exceptions import PermissionDenied

    organization = request_organization(request)
    selected = request_workspace(request)
    workspace = _active_workspace(selected, getattr(organization, "pk", None))
    user = getattr(request, "user", None)
    can_write = getattr(user, "can_write_to_workspace", None)
    if (
        workspace is None
        or not getattr(user, "is_active", False)
        or not callable(can_write)
        or not can_write(workspace)
    ):
        raise PermissionDenied("An authorized writable workspace is required")
    return workspace


def stored_workspace_filter(workspace, field_name="workspace"):
    """Constrain an already-authorized stored scope after reloading its owner."""
    current = _active_workspace(workspace, getattr(workspace, "organization_id", None))
    if current is None:
        return Q(pk__in=[])
    return workspace_filter(current, field_name) & Q(
        **{_org_lookup_for(field_name): current.organization}
    )


def scoped_dataset_queryset_for_stored_workspace(workspace):
    """Return active datasets for an already-authorized stored workspace."""
    return Dataset.no_workspace_objects.filter(
        stored_workspace_filter(workspace), deleted=False
    )


def legacy_dataset_filter(workspace, field_name="workspace"):
    """Datasets visible in ``workspace``, closed when there is no workspace.

    The same rule as ``workspace_filter`` (a default workspace also sees the
    organization's datasets with no workspace), except that no workspace, or an
    authenticated empty scope, matches nothing instead of everything. The caller
    adds the organization filter.
    """
    if workspace is None or workspace_scope_is_empty():
        return Q(pk__in=[])
    return workspace_filter(workspace, field_name=field_name)


def scoped_dataset_queryset(
    request=None, *, enforce_access: bool = False, default_access_only: bool = False
):
    _caller, organization, workspace, allowed = _resolve_scope(request)
    if not allowed or organization is None:
        return Dataset.no_workspace_objects.none()
    queryset = Dataset.no_workspace_objects.filter(
        workspace_filter(workspace),
        organization=organization,
        deleted=False,
    )
    if enforce_access and request is not None:
        from model_hub.services.dataset_permissions import visible_datasets

        queryset = visible_datasets(request, queryset)
    elif default_access_only:
        from model_hub.services.dataset_permissions import default_access_datasets

        queryset = default_access_datasets(queryset)
    return queryset


def scoped_dataset_version_queryset(request=None):
    """Return dataset versions visible in the current org/workspace context."""

    if request_organization(request) is None:
        return DatasetVersion.no_workspace_objects.none()
    queryset = DatasetVersion.no_workspace_objects.filter(
        dataset__in=scoped_dataset_queryset(request),
        deleted=False,
    )
    return queryset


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


def scoped_knowledge_base_queryset(request=None):
    """Knowledge bases the caller may read: its organization and workspace only."""
    _caller, organization, workspace, allowed = _resolve_scope(request)
    if not allowed or organization is None:
        return KnowledgeBaseFile.no_workspace_objects.none()
    return KnowledgeBaseFile.no_workspace_objects.filter(
        workspace_filter(workspace),
        organization=organization,
        deleted=False,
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
    direct_scope = Q(organization=organization) & workspace_filter(workspace)

    related_scope = Q(
        model__organization=organization, model__deleted=False
    ) & workspace_filter(workspace, field_name="model__workspace")
    related_scope |= Q(
        optimizer_model__organization=organization,
        optimizer_model__deleted=False,
    ) & workspace_filter(workspace, field_name="optimizer_model__workspace")
    related_scope |= Q(
        column__dataset__organization=organization,
        column__dataset__deleted=False,
        column__deleted=False,
    ) & workspace_filter(workspace, field_name="column__dataset__workspace")
    related_scope |= Q(
        develop__organization=organization, develop__deleted=False
    ) & workspace_filter(workspace, field_name="develop__workspace")
    related_scope |= Q(
        knowledge_base__organization=organization,
        knowledge_base__deleted=False,
    ) & workspace_filter(workspace, field_name="knowledge_base__workspace")

    # Related objects only determine scope for legacy rows without an explicit
    # organization or workspace, never overriding an existing owner.
    legacy_unowned = Q(organization__isnull=True, workspace__isnull=True)
    return queryset.filter(direct_scope | (legacy_unowned & related_scope)).distinct()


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


def explicit_workspace_filter(workspace, field_name="workspace"):
    """Central workspace rule; authenticated empty scope is never a wildcard."""
    if workspace_scope_is_empty():
        return Q(pk__in=[])
    return workspace_filter(workspace, field_name=field_name)


def eval_picker_workspace_filter(request=None, field_name="workspace"):
    """User eval templates the eval picker offers in the caller's workspace.

    The picker offers the workspace's own user templates and those with no
    workspace, in every workspace. A lookup of a template picked there uses
    the same rule; the caller still adds the organization. An authenticated
    empty scope matches nothing, and an authorized no-workspace caller
    narrows nothing, as in :func:`request_workspace_filter`.
    """
    if workspace_scope_is_empty():
        return Q(pk__in=[])
    _caller, _organization, workspace, allowed = _resolve_scope(request)
    if not allowed:
        return Q(pk__in=[])
    if workspace is None:
        return Q()
    return Q(**{field_name: workspace}) | Q(**{f"{field_name}__isnull": True})


def scoped_cell_queryset(request):
    """Cells inherit tenancy from their row; nullable duplicate links grant nothing."""
    organization = request_organization(request)
    if organization is None:
        return Cell.objects.none()
    datasets = scoped_dataset_queryset(request).filter(organization=organization)
    return Cell.objects.filter(
        Q(dataset__isnull=True) | Q(dataset_id=F("row__dataset_id")),
        row__dataset_id__in=datasets.values("id"),
        column__dataset_id=F("row__dataset_id"),
        row__deleted=False,
        column__deleted=False,
        deleted=False,
    )


def knowledge_base_queryset_for(organization, workspace=None):
    """Knowledge bases of ``organization`` visible from ``workspace``, by the
    managers' workspace rule. No organization means none."""
    if organization is None:
        return KnowledgeBaseFile.no_workspace_objects.none()
    return KnowledgeBaseFile.no_workspace_objects.filter(
        explicit_workspace_filter(workspace), organization=organization, deleted=False
    )


def knowledge_base_id_for(organization, workspace, kb_id):
    """``kb_id`` as a UUID when it names one of ``organization``'s knowledge
    bases visible from ``workspace``, else ``None`` (also for a non-UUID)."""
    try:
        kb_uuid = uuid.UUID(str(kb_id))
    except (TypeError, ValueError, AttributeError):
        return None
    if knowledge_base_queryset_for(organization, workspace).filter(id=kb_uuid).exists():
        return kb_uuid
    return None


def knowledge_base_in_scope(request, kb_id):
    """Whether ``kb_id`` names a knowledge base in the caller's scope.

    An id that is not a UUID fails like an id that does not exist.
    """
    try:
        kb_uuid = uuid.UUID(str(kb_id))
    except (TypeError, ValueError, AttributeError):
        return False
    return scoped_knowledge_base_queryset(request).filter(id=kb_uuid).exists()


def organization_secret_key(secret_id, organization_id):
    """The key of ``organization_id``'s secret ``secret_id``.

    Another organization's secret fails like an unknown id
    (``SecretModel.DoesNotExist``).
    """
    return SecretModel.objects.get(
        id=secret_id, organization_id=organization_id
    ).actual_key
