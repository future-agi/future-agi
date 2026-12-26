"""Tenant-scoped classification configuration and nonpersisting previews."""

from django.db import DatabaseError, transaction
from django.db.models import Q
from rest_framework.permissions import IsAuthenticated
from rest_framework.views import APIView

from model_hub.models.dataset_classification import DatasetClassification
from model_hub.models.develop_dataset import Column
from model_hub.models.experiments import ExperimentRun
from model_hub.serializers.contracts import MODEL_HUB_ERROR_RESPONSES
from model_hub.serializers.dataset_classification import (
    ClassificationQuerySerializer,
    ClassificationResponseSerializer,
    ClassificationResultSerializer,
    ClassificationSavedResponseSerializer,
    ClassificationSavedResultSerializer,
    ClassificationSetupSerializer,
)
from model_hub.services.dataset_classification import build_classification
from model_hub.services.experiment_run_writes import RunWriteError
from model_hub.services.results_analysis import AnalysisUnavailable
from model_hub.utils.json_parser import BoundedJSONParser
from model_hub.utils.workspace_scope import scoped_dataset_queryset
from model_hub.views.dataset_runs import _dataset, _write_denied
from model_hub.views.results_analysis import _error
from tfc.routers import primary_required
from tfc.utils.api_contracts import validated_request
from tfc.utils.general_methods import GeneralMethods

_gm = GeneralMethods()


def _has_truth_column(dataset, setup):
    return Column.no_workspace_objects.filter(
        dataset=dataset,
        id=setup["truth_column"],
        deleted=False,
    ).exists()


def _validation_error(errors):
    for field in ("truth_column", "predicted"):
        if set(errors) == {field}:
            return _gm.bad_request(errors[field][0])
    return _gm.bad_request(errors)


class ClassificationJSONParser(BoundedJSONParser):
    max_body_bytes = 65536


class DatasetClassificationView(APIView):
    permission_classes = [IsAuthenticated]
    parser_classes = [ClassificationJSONParser]

    @validated_request(
        query_serializer=ClassificationQuerySerializer,
        responses={
            200: ClassificationResponseSerializer,
            **MODEL_HUB_ERROR_RESPONSES,
            503: MODEL_HUB_ERROR_RESPONSES[500],
        },
        reject_unknown_fields=True,
        validation_error_response=_validation_error,
        operation_id="dataset_classification_read",
        operation_description=(
            "Read setup and columns; with runs, classify captured truth against "
            "recorded example/trial outputs. Preview fields never persist. "
            "Runs must be visible "
            "on the dataset. Incomplete evidence is 409; work-bound excess is 503."
        ),
    )
    @primary_required
    def get(self, request, dataset_id):
        dataset = _dataset(request, dataset_id)
        if dataset is None:
            return _gm.not_found("Dataset not found")
        query = request.validated_query_data
        ids = query.get("runs", [])
        visible = (
            ExperimentRun.no_workspace_objects.filter(
                id__in=ids,
                deleted=False,
                dataset_version__deleted=False,
                dataset_version__dataset=dataset,
            )
            .filter(
                Q(experiment__isnull=True)
                | Q(experiment__dataset=dataset, experiment__deleted=False)
            )
            .select_related("dataset_version")
        )
        by_id = {str(run.id): run for run in visible}
        if set(by_id) != set(ids):
            return _gm.not_found("Experiment run not found")
        setup = (
            DatasetClassification.objects.filter(dataset=dataset)
            .values_list(
                "setup",
                flat=True,
            )
            .first()
        )
        columns = list(
            Column.no_workspace_objects.filter(
                dataset=dataset,
                deleted=False,
            )
            .order_by("created_at", "id")
            .values("id", "name", "data_type")
        )
        try:
            if ids and "truth_column" in query:
                draft = ClassificationSetupSerializer(
                    data={key: value for key, value in query.items() if key != "runs"}
                )
                draft.is_valid(raise_exception=True)
                setup = dict(draft.data)
            payload = {"setup": setup, "columns": columns}
            if ids:
                if setup is not None and not _has_truth_column(dataset, setup):
                    return _gm.bad_request("Pick the truth column.")
                payload.update(build_classification([by_id[key] for key in ids], setup))
            return _gm.success_response(ClassificationResultSerializer(payload).data)
        except RunWriteError:
            return _error(
                "Immutable run evidence is incomplete or incompatible "
                "with classification.",
                409,
            )
        except AnalysisUnavailable as exc:
            return _error(str(exc), 503)
        except DatabaseError:
            return _error(
                "Classification evidence is temporarily unavailable. Retry later.",
                503,
            )

    @validated_request(
        request_serializer=ClassificationSetupSerializer,
        responses={
            200: ClassificationSavedResponseSerializer,
            **MODEL_HUB_ERROR_RESPONSES,
        },
        reject_unknown_fields=True,
        validation_error_response=_validation_error,
        operation_id="dataset_classification_replace",
        operation_description=(
            "Replace the dataset classification setup. Requires workspace write access "
            "and a live truth column on this dataset; does not rewrite data or "
            "run outputs."
        ),
    )
    @primary_required
    def put(self, request, dataset_id):
        dataset = _dataset(request, dataset_id)
        if dataset is None:
            return _gm.not_found("Dataset not found")
        denied = _write_denied(request)
        if denied is not None:
            return denied
        setup = dict(ClassificationSetupSerializer(request.validated_data).data)
        with transaction.atomic():
            dataset = (
                scoped_dataset_queryset(request)
                .select_for_update(
                    of=("self",),
                )
                .filter(id=dataset_id)
                .first()
            )
            if dataset is None:
                return _gm.not_found("Dataset not found")
            if not _has_truth_column(dataset, setup):
                return _gm.bad_request("Pick the truth column.")
            DatasetClassification.objects.update_or_create(
                dataset=dataset,
                defaults={"setup": setup},
            )
        return _gm.success_response(
            ClassificationSavedResultSerializer({"setup": setup}).data,
        )
