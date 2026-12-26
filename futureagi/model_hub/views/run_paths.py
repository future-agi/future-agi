"""Read the execution paths of visible persisted experiment runs."""

from time import monotonic

from rest_framework.exceptions import ValidationError
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from model_hub.serializers.contracts import MODEL_HUB_ERROR_RESPONSES
from model_hub.serializers.run_paths import (
    RunPathsQuerySerializer,
    RunPathsResponseSerializer,
    RunPathsResultSerializer,
)
from model_hub.services.experiment_run_read import get_run
from model_hub.services.results_catalog import ResultsReadError
from model_hub.services.results_grid import bound_response
from model_hub.services.run_paths import READ_SECONDS, run_paths
from model_hub.utils.workspace_scope import scoped_dataset_queryset
from model_hub.views.experiment_run_traces import _project_ids
from tfc.routers import primary_required
from tfc.utils.api_contracts import validated_request
from tfc.utils.api_errors import build_error_envelope
from tfc.utils.general_methods import GeneralMethods
from tracer.services.clickhouse.v2.trace_detail_reads import TraceDetailReadUnavailable


class RunPathsView(APIView):
    permission_classes = [IsAuthenticated]

    @validated_request(
        query_serializer=RunPathsQuerySerializer,
        responses={200: RunPathsResponseSerializer, **MODEL_HUB_ERROR_RESPONSES},
        reject_unknown_fields=True,
        operation_id="run_paths_read",
        operation_description=(
            "Aggregate persisted run paths, repeated steps, failure shares, examples "
            "and graph metrics. Reads only traces joined to the run in authorized "
            "projects. Optional compare returns a second visible run on the same "
            "dataset. Unknown/unscored tries are excluded; incomplete trace reads "
            "return 503, never partial path distributions. No writes."
        ),
    )
    @primary_required
    def get(self, request, run_id):
        if len(request.query_params.getlist("compare")) > 1:
            raise ValidationError({"compare": "Supply one comparison run."})
        gm = GeneralMethods()
        datasets = scoped_dataset_queryset(request)

        def visible(ident):
            if getattr(request, "organization", None) is None:
                return None
            run = get_run(run_id=ident, datasets=datasets)
            if run and (
                run.dataset_version.organization_id
                != run.dataset_version.dataset.organization_id
                or run.dataset_version.workspace_id
                != run.dataset_version.dataset.workspace_id
            ):
                return None
            if (
                run
                and run.experiment_id
                and (
                    run.experiment.deleted  # type: ignore[union-attr]
                    or run.experiment.dataset_id != run.dataset_version.dataset_id  # type: ignore[union-attr]
                )
            ):
                return None
            return run

        run = visible(run_id)
        compare_id = request.validated_query_data.get("compare")
        other = visible(compare_id) if compare_id else None
        if run is None or (
            compare_id
            and (
                other is None
                or other.dataset_version.dataset_id != run.dataset_version.dataset_id
            )
        ):
            return gm.not_found("Run not found")
        try:
            scope = _project_ids(request)
            deadline = monotonic() + READ_SECONDS
            data = run_paths(run, project_ids=scope, deadline=deadline)
            if other:
                data["compare"] = run_paths(other, project_ids=scope, deadline=deadline)
            serialized = RunPathsResultSerializer(data).data
            return gm.success_response(bound_response(serialized))
        except TraceDetailReadUnavailable:
            return gm.custom_error_response(
                503,
                "Paths are temporarily unavailable. Please retry.",
                code="service_unavailable",
            )
        except ResultsReadError as exc:
            return Response(
                build_error_envelope(str(exc), status_code=exc.status),
                status=exc.status,
            )
