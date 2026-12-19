import logging
from collections import defaultdict

from django.db import transaction
from django.db.models import Q
from django.utils import timezone
from rest_framework import serializers
from rest_framework.permissions import IsAuthenticated
from rest_framework.views import APIView

from model_hub.models.choices import SourceChoices, StatusType
from model_hub.models.develop_dataset import Cell, Column
from model_hub.models.evals_metric import UserEvalMetric
from model_hub.models.experiments import ExperimentsTable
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


class BulkDeleteUserEvalsRequestSerializer(serializers.Serializer):
    eval_ids = serializers.ListField(
        child=serializers.UUIDField(),
        min_length=1,
        max_length=200,
        allow_empty=False,
    )
    delete_column = serializers.BooleanField(required=False, default=False)
    experiment_id = serializers.UUIDField(required=False, allow_null=True)


class BulkDeleteUserEvalsFailedItemSerializer(serializers.Serializer):
    id = serializers.CharField()
    error = serializers.CharField()


class BulkDeleteUserEvalsResultSerializer(serializers.Serializer):
    deleted_ids = serializers.ListField(child=serializers.CharField())
    failed = BulkDeleteUserEvalsFailedItemSerializer(many=True)


class BulkDeleteUserEvalsResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField()
    result = BulkDeleteUserEvalsResultSerializer()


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

            eval_queryset = _request_scoped_user_eval_metric_queryset(
                request, dataset_id, experiment_id
            )
            found_by_id = {
                str(metric.id): metric
                for metric in eval_queryset.filter(id__in=unique_ids)
            }
            found_evals = [found_by_id[eid] for eid in unique_ids if eid in found_by_id]
            failed = [
                {"id": eid, "error": "Eval not found"}
                for eid in unique_ids
                if eid not in found_by_id
            ]

            if not found_evals:
                return self._gm.success_response({"deleted_ids": [], "failed": failed})

            if experiment_id:
                experiment = ExperimentsTable.objects.filter(id=experiment_id).first()
                if experiment:
                    active_count = experiment.user_eval_template_ids.filter(
                        deleted=False
                    ).count()
                    if active_count - len(found_evals) < 1:
                        return self._gm.bad_request(
                            "Cannot delete the last evaluation. "
                            "An experiment must have at least one evaluation."
                        )

            now = timezone.now()
            found_ids = [metric.id for metric in found_evals]

            if delete_column:
                for eval_metric in found_evals:
                    if eval_metric.status in (
                        StatusType.RUNNING.value,
                        StatusType.NOT_STARTED.value,
                        StatusType.EXPERIMENT_EVALUATION.value,
                    ):
                        try:
                            from tfc.utils.distributed_state import evaluation_tracker

                            evaluation_tracker.request_cancel(
                                eval_metric.id, reason="eval_deleted"
                            )
                        except Exception:
                            pass
                        from model_hub.utils.eval_cell_status import (
                            mark_eval_cells_stopped,
                        )

                        mark_eval_cells_stopped(
                            eval_metric, reason="Evaluation deleted by user"
                        )

            with transaction.atomic():
                if delete_column:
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

                        per_edt_cols = list(
                            Column.objects.select_related("dataset").filter(
                                col_q, deleted=False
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
            logger.exception(f"Error in bulk deleting evaluations: {str(e)}")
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
