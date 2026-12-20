import logging
from collections import defaultdict
from functools import partial

from django.db import transaction
from django.db.models import Q
from django.utils import timezone
from rest_framework.permissions import IsAuthenticated
from rest_framework.views import APIView

from model_hub.models.choices import SourceChoices, StatusType
from model_hub.models.develop_dataset import Cell, Column
from model_hub.models.evals_metric import UserEvalMetric
from model_hub.models.experiments import ExperimentsTable
from model_hub.serializers.bulk_delete_evals import (
    BulkDeleteUserEvalsRequestSerializer,
    BulkDeleteUserEvalsResponseSerializer,
)
from model_hub.serializers.contracts import MODEL_HUB_ERROR_RESPONSES
from model_hub.views.develop_dataset import (
    _request_dataset_queryset,
    _request_organization,
    _request_scoped_user_eval_metric_queryset,
)
from tfc.utils.api_contracts import validated_request
from tfc.utils.error_codes import get_error_message
from tfc.utils.general_methods import GeneralMethods

logger = logging.getLogger(__name__)

_CANCELLABLE_EVAL_STATUSES = (
    StatusType.RUNNING.value,
    StatusType.NOT_STARTED.value,
    StatusType.EXPERIMENT_EVALUATION.value,
)


def _cancel_eval_runners(metric_ids):
    """Best-effort runner cancellation triggered after soft-delete commits."""
    for metric_id in metric_ids:
        try:
            from tfc.utils.distributed_state import evaluation_tracker

            evaluation_tracker.request_cancel(metric_id, reason="eval_deleted")
        except Exception:  # noqa: BLE001
            logger.warning(
                "Failed to cancel eval runner for %s",
                metric_id,
                exc_info=True,
            )


class BulkDeleteEvalsView(APIView):
    """Bulk soft-delete user evaluations in a single transaction."""

    _gm = GeneralMethods()
    permission_classes = [IsAuthenticated]

    def _handle_bulk_delete(self, request, dataset_id):
        try:
            raw_eval_ids = request.validated_data["eval_ids"]
            delete_column = request.validated_data.get("delete_column", False)
            experiment_id = request.validated_data.get("experiment_id")

            # Deduplicate while preserving caller order.
            unique_ids = list(dict.fromkeys(str(eid) for eid in raw_eval_ids))

            organization = _request_organization(request)
            dataset = _request_dataset_queryset(request).filter(id=dataset_id).first()
            if not dataset:
                return self._gm.not_found("Dataset not found")

            now = timezone.now()

            with transaction.atomic():
                experiment = None
                if experiment_id:
                    experiment = (
                        ExperimentsTable.objects.filter(
                            Q(dataset_id=dataset.id)
                            | Q(snapshot_dataset_id=dataset.id),
                            id=experiment_id,
                        )
                        .select_for_update(of=("self",))
                        .first()
                    )

                eval_queryset = _request_scoped_user_eval_metric_queryset(
                    request, dataset_id, experiment_id
                )
                found_by_id = {
                    str(metric.id): metric
                    for metric in eval_queryset.filter(id__in=unique_ids)
                }
                found_evals = [
                    found_by_id[eid] for eid in unique_ids if eid in found_by_id
                ]
                failed = [
                    {"id": eid, "error": "Eval not found"}
                    for eid in unique_ids
                    if eid not in found_by_id
                ]

                if not found_evals:
                    return self._gm.success_response(
                        {"deleted_ids": [], "failed": failed}
                    )

                found_ids = [metric.id for metric in found_evals]

                if experiment:
                    active_count = experiment.user_eval_template_ids.filter(
                        deleted=False
                    ).count()
                    matched_experiment_count = experiment.user_eval_template_ids.filter(
                        deleted=False, id__in=found_ids
                    ).count()
                    if active_count - matched_experiment_count < 1:
                        return self._gm.bad_request(
                            "Cannot delete the last evaluation. "
                            "An experiment must have at least one evaluation."
                        )

                if delete_column:
                    cancellable_evals = [
                        eval_metric
                        for eval_metric in found_evals
                        if eval_metric.status in _CANCELLABLE_EVAL_STATUSES
                    ]
                    if cancellable_evals:
                        from model_hub.utils.eval_cell_status import (
                            mark_eval_cells_stopped,
                        )

                        for eval_metric in cancellable_evals:
                            with transaction.atomic():
                                mark_eval_cells_stopped(
                                    eval_metric, reason="Evaluation deleted by user"
                                )

                    if experiment_id:
                        from model_hub.services.column_service import (
                            prune_dataset_columns,
                        )

                        col_q = Q()
                        for eval_metric in found_evals:
                            suffix = f"-sourceid-{eval_metric.id}"
                            col_q |= Q(
                                source__in=[
                                    SourceChoices.EXPERIMENT_EVALUATION.value,
                                    SourceChoices.EXPERIMENT_EVALUATION_TAGS.value,
                                ],
                                source_id__endswith=suffix,
                            ) | Q(
                                source=SourceChoices.EVALUATION_REASON.value,
                                source_id__endswith=suffix,
                            )

                        col_scope = {"dataset__organization": organization}
                        if getattr(dataset, "workspace_id", None) is not None:
                            col_scope["dataset__workspace_id"] = dataset.workspace_id
                        per_edt_cols = list(
                            Column.objects.select_related("dataset").filter(
                                col_q, deleted=False, **col_scope
                            )
                        )
                        if per_edt_cols:
                            col_ids = [c.id for c in per_edt_cols]
                            Cell.objects.filter(
                                column_id__in=col_ids, deleted=False
                            ).update(deleted=True, deleted_at=now)
                            Column.objects.filter(id__in=col_ids).update(
                                deleted=True, deleted_at=now
                            )
                            cols_by_dataset = defaultdict(list)
                            datasets_by_id = {}
                            for col in per_edt_cols:
                                cols_by_dataset[col.dataset_id].append(col.id)
                                datasets_by_id[col.dataset_id] = col.dataset
                            for ds_id, ds_col_ids in cols_by_dataset.items():
                                prune_dataset_columns(datasets_by_id[ds_id], ds_col_ids)

                        UserEvalMetric.objects.filter(id__in=found_ids).update(
                            deleted=True, deleted_at=now
                        )
                    else:
                        from model_hub.services.column_service import (
                            delete_eval_column_and_dependents,
                        )

                        columns = list(
                            Column.objects.filter(
                                source_id__in=[str(fid) for fid in found_ids],
                                dataset=dataset,
                                deleted=False,
                            )
                        )
                        for column in columns:
                            delete_eval_column_and_dependents(column, organization.id)

                        UserEvalMetric.objects.filter(id__in=found_ids).update(
                            deleted=True, deleted_at=now
                        )

                    if cancellable_evals:
                        cancel_metric_ids = [
                            eval_metric.id for eval_metric in cancellable_evals
                        ]
                        transaction.on_commit(
                            partial(_cancel_eval_runners, cancel_metric_ids)
                        )
                else:
                    UserEvalMetric.objects.filter(id__in=found_ids).update(
                        show_in_sidebar=False
                    )

            return self._gm.success_response(
                {
                    "deleted_ids": [str(metric.id) for metric in found_evals],
                    "failed": failed,
                }
            )
        except Exception as e:
            logger.exception("Error in bulk deleting evaluations: %s", e)
            return self._gm.internal_server_error_response(
                get_error_message("FAILED_TO_DELETE_EVALUATION")
            )

    @validated_request(
        request_serializer=BulkDeleteUserEvalsRequestSerializer,
        responses={
            200: BulkDeleteUserEvalsResponseSerializer,
            **MODEL_HUB_ERROR_RESPONSES,
        },
    )
    def post(self, request, dataset_id, *args, **kwargs):
        return self._handle_bulk_delete(request, dataset_id)

    @validated_request(
        request_serializer=BulkDeleteUserEvalsRequestSerializer,
        responses={
            200: BulkDeleteUserEvalsResponseSerializer,
            **MODEL_HUB_ERROR_RESPONSES,
        },
    )
    def delete(self, request, dataset_id, *args, **kwargs):
        return self._handle_bulk_delete(request, dataset_id)
