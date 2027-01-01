"""REST views for dataset-sourced Eval Tasks (E729-5, zero migrations)."""

from __future__ import annotations

from datetime import UTC, datetime

import structlog
from rest_framework import serializers
from rest_framework.permissions import IsAuthenticated
from rest_framework.views import APIView

try:
    from tfc.utils.tenant_scope import caller_organization
except ImportError:
    from tracer._compat.tenant_scope import caller_organization

from tfc.routers import primary_required
from tfc.utils.api_contracts import validated_request
from tfc.utils.general_methods import GeneralMethods
from tracer.models.custom_eval_config import CustomEvalConfig
from tracer.models.eval_task import EvalTask, EvalTaskStatus, RowType, RunType
from tracer.selectors.eval_tasks.scope import eval_tasks_in_scope
from tracer.services.eval_tasks.dataset_source import (
    SOURCE_TYPE_DATASET,
    DatasetAccessDeniedError,
    DatasetSourceError,
    attach_dataset_source_to_filters,
    dataset_task_progress,
    ensure_dataset_task,
    is_dataset_sourced_task,
    resolve_tenant_scoped_dataset,
    score_dataset_for_task,
    validate_dataset_source_config,
)
from tracer.utils.workspace_scope import (
    request_project_queryset,
    request_project_scope_q,
)

logger = structlog.get_logger(__name__)


class DatasetSourceTaskRequestSerializer(serializers.Serializer):
    task_id = serializers.UUIDField(required=False, allow_null=True)
    name = serializers.CharField(required=False, max_length=255)
    project = serializers.UUIDField(required=False, allow_null=True)
    evals = serializers.ListField(
        child=serializers.UUIDField(), required=False, allow_empty=True
    )
    dataset_id = serializers.UUIDField(required=True)
    dataset_name = serializers.CharField(
        required=False, allow_null=True, allow_blank=True, max_length=255
    )
    dataset_version_id = serializers.UUIDField(required=False, allow_null=True)
    row_ids = serializers.ListField(
        child=serializers.CharField(), required=False, allow_null=True
    )
    column_mapping = serializers.DictField(
        child=serializers.CharField(), required=False, allow_null=True
    )
    run_immediately = serializers.BooleanField(required=False, default=True)


class DatasetRunRequestSerializer(serializers.Serializer):
    row_ids = serializers.ListField(
        child=serializers.CharField(), required=False, allow_null=True
    )
    force_rescore = serializers.BooleanField(required=False, default=False)


def _caller_scope(request):
    organization = caller_organization(request)
    workspace = getattr(request, "workspace", None)
    return (
        organization,
        getattr(organization, "id", None),
        workspace,
        getattr(workspace, "id", None),
        bool(getattr(workspace, "is_default", False)),
    )


def _resolve_task_in_scope(request, task_id):
    from tfc.utils.base_viewset import reads_every_workspace_of

    organization, _, workspace, _, _ = _caller_scope(request)
    if organization is None:
        return None
    reads_all = (
        reads_every_workspace_of(request, organization) if workspace is None else False
    )
    return (
        eval_tasks_in_scope(
            EvalTask.no_workspace_objects.all(),
            organization=organization,
            workspace=workspace,
            reads_every_workspace=reads_all,
        )
        .select_related("project")
        .filter(id=task_id)
        .first()
    )


class EvalTaskDatasetSourceCreateView(APIView):
    """Create a dataset-sourced EvalTask or attach a dataset to an existing task."""

    permission_classes = [IsAuthenticated]
    _gm = GeneralMethods()

    # The request serializer documents the body and validates it before the
    # view runs; invalid input is a 400 with the serializer's errors.
    @validated_request(request_serializer=DatasetSourceTaskRequestSerializer)
    @primary_required
    def post(self, request, *args, **kwargs):
        data = request.validated_data

        organization, org_id, workspace, ws_id, ws_is_default = _caller_scope(request)
        if organization is None:
            return self._gm.forbidden_response("Organization scope is required.")

        try:
            dataset = resolve_tenant_scoped_dataset(
                str(data["dataset_id"]),
                organization_id=org_id,
                workspace_id=ws_id,
                workspace_is_default=ws_is_default,
            )
            config = validate_dataset_source_config(
                {
                    "source_type": SOURCE_TYPE_DATASET,
                    "dataset_id": str(dataset.id),
                    "dataset_name": data.get("dataset_name") or dataset.name,
                    "dataset_version_id": (
                        str(data["dataset_version_id"])
                        if data.get("dataset_version_id")
                        else None
                    ),
                    "row_ids": data.get("row_ids"),
                    "column_mapping": data.get("column_mapping") or {},
                }
            )
        except DatasetAccessDeniedError as exc:
            return self._gm.not_found(str(exc))
        except DatasetSourceError as exc:
            return self._gm.bad_request(str(exc))

        task_id = data.get("task_id")
        if task_id:
            task = _resolve_task_in_scope(request, task_id)
            if task is None:
                return self._gm.not_found("Eval task not found")
            # Attaching rewrites filters and status, which would leave a live
            # Observe task scoring while it reads as completed.
            try:
                ensure_dataset_task(task)
            except DatasetSourceError:
                return self._gm.bad_request(
                    "Only a dataset eval task can be attached to a dataset. "
                    "This task was not changed."
                )
            task.filters = attach_dataset_source_to_filters(task.filters, config)
            task.save(update_fields=["filters"])
        else:
            missing_project_msg = (
                "A project in your workspace is required to create an eval task."
            )
            project_qs = request_project_queryset(request, organization=organization)
            eval_ids = [str(eid) for eid in (data.get("evals") or [])]
            unique_eval_ids = set(eval_ids)
            eval_scope_q = request_project_scope_q(
                request, project_prefix="project__", organization=organization
            )
            explicit_project_id = data.get("project")

            if explicit_project_id:
                project = project_qs.filter(id=explicit_project_id).first()
                if project is None:
                    return self._gm.bad_request(missing_project_msg)
                eval_configs = (
                    list(
                        CustomEvalConfig.no_workspace_objects.filter(
                            eval_scope_q,
                            id__in=unique_eval_ids,
                            deleted=False,
                            project_id=project.id,
                            project__deleted=False,
                        )
                    )
                    if unique_eval_ids
                    else []
                )
                if unique_eval_ids and len(eval_configs) != len(unique_eval_ids):
                    return self._gm.bad_request(
                        "One or more eval configs were not found for project."
                    )
            elif unique_eval_ids:
                eval_configs = list(
                    CustomEvalConfig.no_workspace_objects.select_related(
                        "project"
                    ).filter(
                        eval_scope_q,
                        id__in=unique_eval_ids,
                        deleted=False,
                        project__deleted=False,
                    )
                )
                if len(eval_configs) != len(unique_eval_ids):
                    return self._gm.bad_request(
                        "One or more eval configs were not found in your workspace."
                    )
                eval_project_ids = {ec.project_id for ec in eval_configs}
                if len(eval_project_ids) != 1:
                    return self._gm.bad_request(
                        "All eval configs must belong to the same project."
                    )
                project = eval_configs[0].project
            else:
                project = project_qs.order_by("created_at").first()
                if project is None:
                    return self._gm.bad_request(missing_project_msg)
                eval_configs = []

            task_name = (data.get("name") or f"Dataset eval: {dataset.name}")[:255]
            task = EvalTask.objects.create(
                project=project,
                name=task_name,
                filters=attach_dataset_source_to_filters(
                    {"project_id": str(project.id)}, config
                ),
                run_type=RunType.HISTORICAL,
                row_type=RowType.SPANS,
                status=EvalTaskStatus.PENDING,
                last_run=datetime.now(UTC),
            )
            if eval_configs:
                task.evals.set(eval_configs)

        if data.get("run_immediately", True):
            progress = score_dataset_for_task(
                task,
                organization_id=org_id,
                workspace_id=ws_id,
                workspace_is_default=ws_is_default,
            )
        else:
            progress = dataset_task_progress(
                task,
                organization_id=org_id,
                workspace_id=ws_id,
                workspace_is_default=ws_is_default,
            )

        return self._gm.success_response(
            {
                "id": str(task.id),
                "name": task.name,
                "source_type": SOURCE_TYPE_DATASET,
                "dataset_source": config.to_dict(),
                "progress": progress,
            }
        )


class EvalTaskDatasetProgressView(APIView):
    """Return live dataset scoring progress for a tenant-scoped EvalTask."""

    permission_classes = [IsAuthenticated]
    _gm = GeneralMethods()

    def get(self, request, task_id, *args, **kwargs):
        task = _resolve_task_in_scope(request, task_id)
        if task is None:
            return self._gm.not_found("Eval task not found")
        if not is_dataset_sourced_task(task):
            return self._gm.bad_request(
                "Evaluation task does not have a dataset source."
            )

        _, org_id, _, ws_id, ws_is_default = _caller_scope(request)
        try:
            progress = dataset_task_progress(
                task,
                organization_id=org_id,
                workspace_id=ws_id,
                workspace_is_default=ws_is_default,
            )
        except DatasetAccessDeniedError as exc:
            return self._gm.not_found(str(exc))
        except DatasetSourceError as exc:
            return self._gm.bad_request(str(exc))

        return self._gm.success_response(progress)


class EvalTaskDatasetRunView(APIView):
    """Trigger idempotent row scoring for a dataset-sourced EvalTask."""

    permission_classes = [IsAuthenticated]
    _gm = GeneralMethods()

    @validated_request(request_serializer=DatasetRunRequestSerializer)
    @primary_required
    def post(self, request, task_id, *args, **kwargs):
        data = request.validated_data

        task = _resolve_task_in_scope(request, task_id)
        if task is None:
            return self._gm.not_found("Eval task not found")
        if not is_dataset_sourced_task(task):
            return self._gm.bad_request(
                "Evaluation task does not have a dataset source."
            )

        _, org_id, _, ws_id, ws_is_default = _caller_scope(request)
        try:
            result = score_dataset_for_task(
                task,
                organization_id=org_id,
                workspace_id=ws_id,
                workspace_is_default=ws_is_default,
                row_ids=data.get("row_ids"),
                force_rescore=bool(data.get("force_rescore", False)),
            )
        except DatasetAccessDeniedError as exc:
            return self._gm.not_found(str(exc))
        except DatasetSourceError as exc:
            return self._gm.bad_request(str(exc))

        return self._gm.success_response(result)
