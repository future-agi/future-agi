"""One ACL decision at dataset HTTP boundaries, including indirect/bulk ids."""

import json
from collections.abc import Callable
from functools import wraps
from typing import Any
from uuid import UUID

from django.apps import apps
from django.db.models import Q

from model_hub.services import dataset_share as sharing
from model_hub.utils.workspace_scope import (
    request_organization,
    request_workspace,
    scoped_dataset_queryset,
)
from tfc.constants.levels import Level
from tfc.permissions.utils import get_effective_workspace_level


def _is_persisted_user(user) -> bool:
    """Return True only for a persisted ``accounts.User`` instance with a PK."""
    from accounts.models.user import User

    return isinstance(user, User) and user.pk is not None


def visible_datasets(request, queryset):
    user = getattr(request, "user", None)
    if user is None or not getattr(user, "is_authenticated", False):
        return queryset.none()
    workspace = request_workspace(request)
    if workspace is None:
        from tfc.utils.base_viewset import no_workspace_q

        if not no_workspace_q(request).children:
            return default_access_datasets(queryset)
        return queryset.none()
    if not _is_persisted_user(user):
        # Synthetic/internal principals (e.g. SimpleNamespace in dashboard scope
        # helpers) cannot be queried against OrganizationMembership or user grants;
        # fail closed to workspace-default datasets instead of raising ORM errors.
        return default_access_datasets(queryset)
    level = get_effective_workspace_level(user, workspace.pk) or 0
    if level >= Level.ADMIN:
        return queryset
    from model_hub.models.dataset_share import DatasetAccessRecord
    from model_hub.utils.workspace_scope import legacy_dataset_filter

    uid = str(user.pk)
    # Resolve authority on primary even when a dataset list reads a replica.
    own_grant = Q(grants__contains=[{"user_id": uid}])
    denied = Q(grants__contains=[{"user_id": uid, "level": "none"}])
    denied |= Q(workspace_level="none") & ~own_grant
    if level >= Level.MEMBER:
        denied &= ~Q(dataset__user_id=user.pk)
    records = DatasetAccessRecord.objects.using("default").filter(
        legacy_dataset_filter(workspace, "dataset__workspace"),
        denied,
        dataset__organization=workspace.organization,
    )
    return queryset.exclude(pk__in=list(records.values_list("dataset_id", flat=True)))


def default_access_datasets(queryset):
    """Datasets whose access is still the workspace default.

    A read with no user (a worker replay) cannot run visible_datasets, so it
    fails closed on every dataset with a saved grant or a changed workspace
    level. A missing record and the model defaults both mean default access.
    """
    from model_hub.models.dataset_share import DatasetAccessRecord

    # Resolve authority on primary even when a dataset list reads a replica.
    records = (
        DatasetAccessRecord.objects.using("default")
        .filter(dataset_id__in=list(queryset.values_list("pk", flat=True)))
        .exclude(workspace_level="edit_run", grants=[])
    )
    return queryset.exclude(pk__in=list(records.values_list("dataset_id", flat=True)))


# Never trust a row/cell/version/experiment id as a dataset id. Resolve its parent.
PARENTS = {
    "queue": ("AnnotationQueue", "dataset_id"),
    "item": ("QueueItem", "dataset_row__dataset_id"),
    "row": ("Row", "dataset_id"),
    "column": ("Column", "dataset_id"),
    "cell": ("Cell", "row__dataset_id"),
    "eval": ("UserEvalMetric", "dataset_id"),
    "evaluation": ("UserEvalMetric", "dataset_id"),
    "user_eval_metric": ("UserEvalMetric", "dataset_id"),
    "experiment": ("ExperimentsTable", "dataset_id"),
    "experiment_dataset": ("ExperimentDatasetTable", "experiment__dataset_id"),
    "exp_dataset": ("ExperimentDatasetTable", "experiment__dataset_id"),
    "run": ("ExperimentRun", "dataset_version__dataset_id"),
    "version": ("DatasetVersion", "dataset_id"),
    "dataset_version": ("DatasetVersion", "dataset_id"),
    "view": ("DatasetSavedView", "dataset_id"),
    "split": ("DatasetSplit", "dataset_id"),
    "optimization": ("OptimizationDataset", "dataset_id"),
    "optimize_dataset": ("OptimizeDataset", "column__dataset_id"),
    "comparison": ("ExperimentComparison", "experiment__dataset_id"),
    "score": ("Score", "dataset_row__dataset_id"),
}

# A saved score can retain dataset provenance after its direct source is cleared.
SCORE_DATASET_FIELDS = (
    "dataset_row__dataset_id",
    "prototype_run__dataset_id",
    "queue_item__dataset_row__dataset_id",
    "queue_item__prototype_run__dataset_id",
    "queue_item__queue__dataset_id",
)


# Dataset references sit near the top of a request body. The scan refuses
# anything nested deeper rather than skip a reference it could not reach.
MAX_REFERENCE_SCAN_DEPTH = 256


def _references(value, found, depth=0):
    if depth > MAX_REFERENCE_SCAN_DEPTH:
        sharing.fail(400, "The request is nested too deeply to check.")
    if isinstance(value, dict):
        for key, item in value.items():
            if isinstance(item, str) and item.startswith(("[", "{")):
                try:
                    item = json.loads(item)
                except (ValueError, RecursionError):
                    # Text nested past what json can decode carries no
                    # reference the route could read either; the route's own
                    # checks refuse it.
                    pass
            kind = key.removesuffix("_ids").removesuffix("_id")
            if kind in PARENTS or kind in {
                "dataset",
                "datasetId",
                "target_dataset",
                "source_dataset",
            }:
                items = item if isinstance(item, (list, tuple)) else [item]
                for candidate in items:
                    try:
                        found.setdefault(kind, set()).add(UUID(str(candidate)))
                    except (ValueError, TypeError, AttributeError):
                        pass  # The route's serializer owns malformed identifiers.
            _references(item, found, depth + 1)
        if value.get("source_type") == "dataset_row":
            _references({"row_id": value.get("source_id")}, found, depth + 1)
    elif isinstance(value, (list, tuple)):
        for item in value:
            _references(item, found, depth + 1)


# Exact resolved handler/action declarations, not URL substring guesses.
READ_ACTIONS = {
    "GetRowDataView",
    "GetCellDataView",
    "GetRowDiffView",
    "GetRowDiffV2View",
    "ExperimentDatasetComparisonView",
    "ExperimentDatasetComparisonV2View",
}
DOWNLOAD_ACTIONS = {
    "DownloadDatasetView",
    "DownloadExperimentsView",
    "CloneDatasetView",
    "DownloadComparisonDatasetView",
    "DatasetSplitExportView",
}
RUN_ACTIONS = {
    "ExperimentRerunView",
    "ExperimentRerunV2View",
    "ExperimentRerunCellsV2View",
    "ExperimentStopV2View",
    "ExperimentResumeV2View",
    "ExperimentRunControlView",
    "RunAdditionalEvaluationsView",
    "StartEvalsProcess",
    "EditAndRunUserEvalView",
    "PreviewRunEvalView",
    "StopUserEvalView",
    "SingleRowEvaluationView",
    "RunPromptForRowsView",
    "RerunOperationView",
    "ExternalRunCreateView",
    "ExternalRunResultsView",
    "ExternalRunEvaluationView",
    "ComparePreviewRunEvalView",
    "CompareDatasetsStartEvalsProcess",
}
MANAGE_ACTIONS = {
    "DeleteDatasetView",
    "DatasetTransferView",
    "ExperimentDeleteView",
    "ExperimentDeleteV2View",
}


# These exact actions already refuse workspace viewers before any mutation.
# Keep their established workspace error; dataset view denials still run first.
WORKSPACE_WRITE_ACTIONS = {
    ("DatasetVersionListView", "POST"),
    ("DatasetVersionDetailView", "PATCH"),
    ("DeleteRowView", "DELETE"),
    ("ExternalRunCreateView", "POST"),
    ("ExternalRunResultsView", "POST"),
    ("PairwisePreferenceView", "POST"),
    ("ResultColumnsView", "PUT"),
}


def operation_permission(request, view):
    name = type(view).__name__
    action = getattr(view, "action", request.method.lower())
    declared = getattr(view, "dataset_permissions", {}).get(action)
    if declared:
        return declared
    if name == "ExpressionColumnView" and request.method == "POST":
        preview_check: Callable[[Any], bool] | None = None
        try:
            from model_hub.views.expression_columns import is_expression_preview

            preview_check = is_expression_preview
        except ImportError:
            pass

        # Share the handler's strict validation, not raw dry_run truthiness.
        if preview_check is not None and preview_check(request):
            return "view"
    if name in DOWNLOAD_ACTIONS:
        return "download"
    if name in MANAGE_ACTIONS:
        return "manage"
    if request.method in ("GET", "HEAD", "OPTIONS") or name in READ_ACTIONS:
        return "view"
    if (
        name in RUN_ACTIONS
        or (
            name in {"ExperimentsTableV2View", "ExperimentsTableV2CreateView"}
            and request.method == "POST"
        )
        or (name == "DatasetOptimizationViewSet" and action in {"create", "stop"})
    ):
        return "run"
    return "edit"


_SCORE_SOURCE_PROJECT_FIELDS = (
    "tracer_project_id",
    "queue_item__project_id",
    "queue_item__queue__project_id",
)


def _scores_in_their_own_organization(queryset):
    """Exclude scores whose source project belongs to another organization."""
    from django.db.models import Exists, OuterRef

    from tracer.models.project import Project

    return queryset.filter(
        *(
            ~Exists(
                Project._base_manager.filter(pk=OuterRef(field)).exclude(
                    organization_id=OuterRef("organization_id")
                )
            )
            for field in _SCORE_SOURCE_PROJECT_FIELDS
        )
    )


def parent_ids(kind, values, request):
    valid_values = []
    for v in values:
        if isinstance(v, UUID):
            valid_values.append(v)
        elif isinstance(v, str):
            try:
                valid_values.append(UUID(v))
            except ValueError:
                continue
    if not valid_values:
        return set()
    values = valid_values
    name, field = PARENTS[kind]
    model = apps.get_model("model_hub", name)
    if kind == "score":
        from model_hub.utils import annotation_queue_helpers

        scores_in_their_own_organization = getattr(
            annotation_queue_helpers,
            "scores_in_their_own_organization",
            _scores_in_their_own_organization,
        )

        # Resolve only tenant-visible scores, before applying dataset access.
        # Otherwise an out-of-tenant score id could reveal an ACL denial.
        org = getattr(request, "organization", None)
        org_id = getattr(org, "id", org)
        scores = scores_in_their_own_organization(
            model.objects.filter(
                pk__in=values,
                organization_id=org_id,
                deleted=False,
            )
        )
        ids = {pk for row in scores.values_list(*SCORE_DATASET_FIELDS) for pk in row}
        items = apps.get_model("model_hub", "QueueItem")._base_manager.filter(
            queue_id__in=scores.values("queue_item__queue_id"),
            deleted=False,
        )
        ids.update(
            pk
            for row in items.values_list(
                "dataset_row__dataset_id",
                "prototype_run__dataset_id",
            )
            for pk in row
        )
        return ids - {None}
    queryset = model._base_manager.filter(pk__in=values)
    # DatasetSplit and other plain models do not have BaseModel's deleted field.
    if any(field.name == "deleted" for field in model._meta.concrete_fields):
        queryset = queryset.filter(deleted=False)
    return queryset.values_list(field, flat=True)


def enforce_dataset_operation(request, view, route_kwargs):
    """Check the ids passed to this handler, including internal handoffs.

    The datasets checked in full are left on the view as
    ``dataset_acl_checked`` (id to dataset), so the handler can use them
    instead of resolving the same ids again. It is ``None`` when nothing was
    checked.
    """
    view.dataset_acl_checked = None
    user = getattr(request, "user", None)
    if user is None or not getattr(user, "is_authenticated", False):
        return
    if type(view).__module__ == "model_hub.views.dataset_share":
        return  # These endpoints have their own self-service/admin rules.
    permission = operation_permission(request, view)
    if permission == "score":
        # Scoring needs View on the dataset, plus the handler's queue-role checks.
        permission = "view"
    if request_organization(request) is None:
        # Without an organization no dataset is visible, so there is nothing to
        # check; the handler refuses the request without reading data.
        return
    found: dict[str, set[UUID]] = {}
    _references(route_kwargs, found)
    parent = getattr(view, "dataset_acl_parent", None)
    if parent in PARENTS and "pk" in route_kwargs:
        _references({f"{parent}_id": route_kwargs["pk"]}, found)
    if type(view).__name__ == "OptimisationCreateView" and "pk" in route_kwargs:
        _references({"optimization_id": route_kwargs["pk"]}, found)
    model = getattr(getattr(view, "queryset", None), "model", None)
    if model is not None and "pk" in route_kwargs:
        for kind, (name, _) in PARENTS.items():
            if model.__name__ == name:
                _references({f"{kind}_id": route_kwargs["pk"]}, found)
    query = {key: request.query_params.getlist(key) for key in request.query_params}
    _references(
        {key: items[0] if len(items) == 1 else items for key, items in query.items()},
        found,
    )
    if request.method not in ("GET", "HEAD", "OPTIONS"):
        _references(request.data, found)
    ids = set()
    for kind, values in found.items():
        if kind not in PARENTS:
            ids.update(values)
        else:
            ids.update(parent_ids(kind, values, request))
    if "queue" in found:
        ids.update(
            apps.get_model("model_hub", "QueueItem")
            ._base_manager.filter(
                queue_id__in=found["queue"],
                deleted=False,
            )
            .values_list("dataset_row__dataset_id", flat=True)
        )
    if not ids:
        return
    # Experiment snapshots inherit their source's ACL, not the default of a new row.
    experiments = apps.get_model("model_hub", "ExperimentsTable")
    ids.update(
        experiments._base_manager.filter(
            snapshot_dataset_id__in=ids,
            deleted=False,
        ).values_list("dataset_id", flat=True)
    )
    legacy_ids = found.get("experiment_dataset", set()) | found.get(
        "exp_dataset", set()
    )
    if legacy_ids:
        ids.update(
            experiments._base_manager.filter(
                experiments_datasets__pk__in=legacy_ids,
                deleted=False,
            ).values_list("dataset_id", flat=True)
        )
    datasets = scoped_dataset_queryset(request, enforce_access=False).filter(pk__in=ids)
    checked = {}
    for dataset in datasets:
        access = sharing.access_view(request, dataset)
        sharing.require_permission(access, "view")
        if type(view).__name__ in {
            "DatasetAssignmentsView",
            "DatasetAssignmentDetailView",
        }:
            # The handler permits assignee-only status changes without Edit.
            # Its editor flag must honor saved ACLs as well as workspace access.
            view.can_edit = view.can_edit and access["me"]["perms"]["edit"]
            continue
        if (
            access["me"]["role"] == "viewer"
            and (type(view).__name__, request.method) in WORKSPACE_WRITE_ACTIONS
            and not user.can_write_to_workspace(
                sharing.effective_workspace(request, dataset),
            )
        ):
            continue
        need = (
            "download"
            if dataset.pk in found.get("source_dataset", set())
            and dataset.pk not in found.get("dataset", set())
            else permission
        )
        sharing.require_permission(access, need)
        checked[dataset.pk] = dataset
    view.dataset_acl_checked = checked


def require_score_dataset_access(request, source_type, source_obj, queue_item=None):
    """Authorize resolved POST provenance before reading or upserting saved scores."""
    ids = set()
    if source_type in {"dataset_row", "prototype_run"}:
        ids.add(getattr(source_obj, "dataset_id", None))
    if queue_item is not None:
        ids.add(queue_item.queue.dataset_id)
        # Match saved-score visibility, including mixed-source queue provenance.
        items = apps.get_model("model_hub", "QueueItem")._base_manager.filter(
            Q(pk=queue_item.pk) | Q(queue_id=queue_item.queue_id, deleted=False),
        )
        ids.update(
            pk
            for row in items.values_list(
                "dataset_row__dataset_id",
                "prototype_run__dataset_id",
            )
            for pk in row
        )
    ids.discard(None)
    if not ids:
        return
    # A snapshot inherits its original dataset's decision, also on POST upserts.
    experiments = apps.get_model("model_hub", "ExperimentsTable")
    ids.update(
        experiments._base_manager.filter(
            snapshot_dataset_id__in=ids,
            deleted=False,
        ).values_list("dataset_id", flat=True)
    )
    datasets = list(
        scoped_dataset_queryset(
            request,
            enforce_access=False,
        ).filter(pk__in=ids)
    )
    if {dataset.pk for dataset in datasets} != ids:
        sharing.fail(404, "Dataset not found")
    for dataset in datasets:
        sharing.require_permission(sharing.access_view(request, dataset), "view")


def visible_related(request, queryset):
    datasets = scoped_dataset_queryset(request, enforce_access=True)
    name = queryset.model.__name__
    if name == "Dataset":
        return queryset.filter(pk__in=datasets)
    if name == "Score":
        # Snapshot scores inherit the original dataset's ACL as detail reads do.
        hidden_sources = apps.get_model("model_hub", "ExperimentsTable")
        hidden_sources = hidden_sources._base_manager.filter(
            deleted=False,
            snapshot_dataset_id__isnull=False,
        ).exclude(dataset_id__in=datasets)
        datasets = datasets.exclude(pk__in=hidden_sources.values("snapshot_dataset_id"))
        for field in SCORE_DATASET_FIELDS:
            queryset = queryset.filter(
                Q(**{f"{field}__isnull": True}) | Q(**{f"{field}__in": datasets}),
            )
        # A queue's saved scores share the same boundary as its dataset sources.
        items = (
            apps.get_model("model_hub", "QueueItem")
            ._base_manager.filter(
                deleted=False,
            )
            .exclude(
                Q(dataset_row__isnull=True) | Q(dataset_row__dataset__in=datasets),
                Q(prototype_run__isnull=True) | Q(prototype_run__dataset__in=datasets),
            )
        )
        return queryset.exclude(queue_item__queue_id__in=items.values("queue_id"))
    if name == "OptimizeDataset":
        # Model-only optimization records have no dataset ACL parent.
        return queryset.filter(
            Q(column__isnull=True) | Q(column__dataset__in=datasets),
        )
    if name == "QueueItem":
        queues = apps.get_model("model_hub", "AnnotationQueue")._base_manager.all()
        return queryset.filter(
            Q(dataset_row__isnull=True) | Q(dataset_row__dataset__in=datasets),
            queue__in=visible_related(request, queues),
        )
    if name == "AnnotationQueue":
        items = (
            apps.get_model("model_hub", "QueueItem")
            ._base_manager.filter(
                deleted=False,
                dataset_row__isnull=False,
            )
            .exclude(dataset_row__dataset_id__in=datasets)
        )
        return queryset.filter(
            Q(dataset__isnull=True) | Q(dataset__in=datasets),
        ).exclude(pk__in=items.values("queue_id"))
    for model, field in PARENTS.values():
        if model == name:
            return queryset.filter(**{f"{field}__in": datasets})
    return queryset


def secure_dataset_routes(patterns):
    """Run after DRF authentication, before any handler can read or mutate data."""
    for pattern in patterns:
        if hasattr(pattern, "url_patterns"):
            secure_dataset_routes(pattern.url_patterns)
            continue
        cls = getattr(pattern.callback, "cls", None)
        if cls is None:
            continue

        def wrap(handler):
            @sharing.respond_to_refusal
            @wraps(handler)
            def checked(self, request, *args, **kwargs):
                # A view may refuse a malformed request that needs no data to judge,
                # before the checks below read anything. It never grants access.
                refuse = getattr(self, "refuse_before_acl", None)
                if refuse is not None:
                    response = refuse(request)
                    if response is not None:
                        return response
                # Internal handoffs do not run DRF setup or set self.kwargs.
                enforce_dataset_operation(request, self, kwargs)
                return handler(self, request, *args, **kwargs)

            checked._dataset_acl_boundary = True
            return checked

        # DRF dispatch calls these only after its normal initial/authentication.
        # Leave inherited initial untouched so instrumentation remains effective.
        actions = set(getattr(pattern.callback, "actions", {}).values())
        for name in actions | set(cls.http_method_names):
            handler = getattr(cls, name, None)
            if callable(handler) and not getattr(
                handler, "_dataset_acl_boundary", False
            ):
                setattr(cls, name, wrap(handler))
        if hasattr(cls, "get_queryset") and not cls.__dict__.get(
            "_dataset_acl_boundary", False
        ):

            def wrap_queryset(get_queryset):
                @wraps(get_queryset)
                def scoped(self):
                    queryset = get_queryset(self)
                    if getattr(self, "swagger_fake_view", False):
                        return queryset.none()
                    return visible_related(self.request, queryset)

                return scoped

            cls.get_queryset = wrap_queryset(cls.get_queryset)
        cls._dataset_acl_boundary = True
