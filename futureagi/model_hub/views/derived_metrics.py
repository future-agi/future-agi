"""Dataset run-metric definitions, previews and persisted-score values."""

from django.db import DatabaseError
from rest_framework.permissions import SAFE_METHODS, IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from accounts.permissions import RefusesSupportSession
from model_hub.serializers.contracts import MODEL_HUB_ERROR_RESPONSES
from model_hub.serializers.derived_metrics import (
    DerivedMetricsQuerySerializer,
    DerivedMetricsRequestSerializer,
    DerivedMetricsResponseSerializer,
    DerivedMetricsResultSerializer,
)
from model_hub.services.derived_metrics import (
    definitions,
    derived_values,
    replace_definitions,
)
from model_hub.services.experiment_run_writes import RunWriteError
from model_hub.services.results_catalog import (
    ResultsReadError,
    checked_runs,
    scoped_dataset,
)
from model_hub.utils.json_parser import BoundedJSONParser
from tfc.routers import primary_required
from tfc.utils.api_contracts import validated_request
from tfc.utils.api_errors import build_error_envelope
from tfc.utils.general_methods import GeneralMethods

_gm = GeneralMethods()


def _failure(exc):
    if isinstance(exc, ResultsReadError):
        message, code = str(exc), exc.status
    elif isinstance(exc, DatabaseError):
        message, code = "Derived metrics are temporarily unavailable. Retry later.", 503
    elif isinstance(exc, RunWriteError):
        message, code = "Immutable run evidence is incomplete or invalid.", 409
    else:
        message, code = str(exc), 400
    return Response(build_error_envelope(message, status_code=code), status=code)


class DerivedMetricsJSONParser(BoundedJSONParser):
    max_body_bytes = 256 * 1024


class DatasetDerivedMetricsView(APIView):
    permission_classes = [IsAuthenticated]
    parser_classes = [DerivedMetricsJSONParser]

    def get_permissions(self):
        permissions = list(super().get_permissions())
        request = getattr(self, "request", None)
        # A session started by support can read and preview run metrics but
        # never replace or clear the saved list.
        if request is not None and request.method not in SAFE_METHODS:
            permissions.append(RefusesSupportSession())
        return permissions

    @validated_request(
        query_serializer=DerivedMetricsQuerySerializer,
        responses={200: DerivedMetricsResponseSerializer, **MODEL_HUB_ERROR_RESPONSES},
        reject_unknown_fields=True,
        operation_id="dataset_derived_metrics_read",
        operation_description=(
            "Read persisted run metrics or evaluate a draft on selected live runs. "
            "Values are row-level means of stored assessed tries; missing values "
            "stay null. Uses the editor's bounded expression grammar; only finite "
            "numeric results are exposed. Functions: min/max/abs/round."
        ),
    )
    @primary_required
    def get(self, request, dataset_id):
        try:
            dataset = scoped_dataset(request, dataset_id)
            query = request.validated_query_data
            if not query.get("runs") and "formula" not in query:
                data = {"metrics": definitions(dataset)}
            else:
                runs = checked_runs(dataset, query.get("runs", []))
                data = derived_values(dataset, runs, query.get("formula"))
            return _gm.success_response(DerivedMetricsResultSerializer(data).data)
        except (ResultsReadError, RunWriteError, DatabaseError, ValueError) as exc:
            return _failure(exc)

    @validated_request(
        request_serializer=DerivedMetricsRequestSerializer,
        responses={200: DerivedMetricsResponseSerializer, **MODEL_HUB_ERROR_RESPONSES},
        reject_unknown_fields=True,
        operation_id="dataset_derived_metrics_replace",
        operation_description=(
            "Atomically replace the dataset's ordered run metric definitions. "
            "Requires workspace write access. Empty metrics removes all definitions; "
            "GET never writes. At most 50 definitions and 2000 characters per formula."
        ),
    )
    @primary_required
    def put(self, request, dataset_id):
        try:
            dataset = scoped_dataset(request, dataset_id)
            workspace = getattr(request, "workspace", None)
            if workspace is None or not request.user.can_write_to_workspace(workspace):
                return Response(
                    build_error_envelope(
                        "Workspace write access required",
                        status_code=403,
                    ),
                    status=403,
                )
            metrics = replace_definitions(dataset, request.validated_data["metrics"])
            return _gm.success_response(
                DerivedMetricsResultSerializer({"metrics": metrics}).data,
            )
        except (ResultsReadError, RunWriteError, DatabaseError, ValueError) as exc:
            return _failure(exc)
