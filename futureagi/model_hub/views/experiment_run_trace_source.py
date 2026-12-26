"""POST /model-hub/datasets/<dataset_id>/trace-runs/: score traces already sent."""

from typing import Any
from uuid import UUID

from rest_framework import status
from rest_framework.permissions import IsAuthenticated
from rest_framework.request import Request
from rest_framework.views import APIView

from model_hub.models.dataset_versions import DatasetVersion
from model_hub.models.evals_metric import UserEvalMetric
from model_hub.models.experiments import ExperimentsTable
from model_hub.serializers.contracts import MODEL_HUB_ERROR_RESPONSES
from model_hub.serializers.experiment_run_api import (
    TraceRunCreateRequestSerializer,
    TraceRunResponseSerializer,
    TraceRunResultSerializer,
)
from model_hub.services import trace_run_source
from model_hub.services.experiment_run_writes import RunWriteError
from model_hub.utils.json_parser import BoundedJSONParser
from model_hub.utils.workspace_scope import scoped_dataset_queryset
from model_hub.views.experiment_run_api import _conflict, _header, _write_access
from tfc.routers import primary_required
from tfc.utils.api_contracts import validated_request
from tfc.utils.general_methods import GeneralMethods

_gm = GeneralMethods()


def _iso(value):
    return value.isoformat() if value is not None else None


class TraceRunCreateView(APIView):
    permission_classes = [IsAuthenticated]
    parser_classes = [BoundedJSONParser]
    # As for creating and scoring an uploaded run: it makes paid evaluator calls.
    dataset_permissions = {"post": "run"}

    @validated_request(
        request_serializer=TraceRunCreateRequestSerializer,
        responses={
            200: TraceRunResponseSerializer,
            **MODEL_HUB_ERROR_RESPONSES,
        },
        reject_unknown_fields=True,
        operation_id="dataset_trace_run_create",
        operation_description=(
            "Score traces already sent to an Observe project as an experiment run on "
            "this dataset, without running anything again. Reads the ROOT spans of the "
            "project (same workspace; another workspace's project is 404), optionally "
            "inside a time window and attribute-equality filters, and matches each span "
            "to a row of the dataset version by match_key (a span attribute whose value "
            "is a row's example id or its stored external id; default example_id). "
            "Matched spans are recorded as the row's output (latency, token usage, trace "
            "and root span ids kept) in a new external-kind run; each evaluator scores "
            "them in a run of its own, named in scoring with its run_id. An evaluator "
            "input named output, or mapped to an output or generated column, reads the "
            "trace's output; every other input reads the row. An evaluator that can't "
            "score stored outputs is listed in scoring with its error, also by a preview, "
            "and is never charged. Unmatched spans are "
            "counted and the first 50 ids listed, never guessed; two spans for one row "
            "become trials 1..n ordered by start time. More than 5000 matching root "
            "spans is a 400. preview=true reads and matches only and creates nothing."
        ),
    )
    @primary_required
    def post(self, request: Request, dataset_id: UUID) -> Any:
        from tracer.services.clickhouse.v2.trace_detail_reads import (
            TraceDetailReadUnavailable,
        )
        from tracer.views.trace import _project_queryset_for_request

        denied = _write_access(request)
        if denied is not None:
            return denied
        data = request.validated_data
        project = (
            _project_queryset_for_request(request).filter(id=data["project_id"]).first()
        )
        if project is None:
            return _gm.not_found("Project not found")
        version = DatasetVersion.no_workspace_objects.filter(
            id=data["dataset_version_id"],
            dataset_id=dataset_id,
            deleted=False,
            dataset__in=scoped_dataset_queryset(request),
        ).first()
        if version is None:
            return _gm.not_found("Dataset version not found")
        experiment = None
        if data["experiment_id"] is not None:
            experiment = ExperimentsTable.no_workspace_objects.filter(
                id=data["experiment_id"], dataset_id=version.dataset_id, deleted=False
            ).first()
            if experiment is None:
                return _gm.not_found("Experiment not found")
        metrics = list(
            UserEvalMetric.no_workspace_objects.select_related("template").filter(
                id__in=data["evaluator_metric_ids"],
                dataset_id=version.dataset_id,
                deleted=False,
            )
        )
        if len(metrics) != len(data["evaluator_metric_ids"]):
            return _gm.not_found("Evaluator binding not found")

        window = data["window"] or {}
        start, end = window.get("start"), window.get("end")
        filters = [
            trace_run_source.SpanFilter(f["column"], f["op"], f["value"])
            for f in data["filters"]
        ]
        try:
            match = trace_run_source.read_and_match(
                version=version,
                project_id=str(project.id),
                match_key=data["match_key"],
                start=start,
                end=end,
                filters=filters,
            )
        except trace_run_source.TooManySpans as exc:
            return _gm.bad_request(str(exc))
        except TraceDetailReadUnavailable as exc:
            # A read over its time or memory limit meets the same limit again
            # unless it reads less, so a bare "retry" would not help.
            message = (
                "These traces could not be read within the time and memory limits. "
                "Choose a shorter time window or add a filter, then try again."
                if exc.code == "read_budget_exceeded"
                else "Traces are temporarily unavailable. Please retry."
            )
            return _gm.custom_error_response(
                status.HTTP_503_SERVICE_UNAVAILABLE,
                message,
                code="service_unavailable",
            )
        payload = match.counts()
        if data["preview"]:
            if match.matched:
                payload["scoring"] = trace_run_source.scoring_plan(
                    metrics, version, match
                ).refusals()
            return _gm.success_response(TraceRunResultSerializer(payload).data)
        if not match.matched:
            return _gm.bad_request(
                "No span matched a dataset row, so there is nothing to score. "
                f"{match.spans_read} root spans were read."
            )
        try:
            run, scoring = trace_run_source.create_trace_run(
                version=version,
                actor=request.user,
                project_id=str(project.id),
                match=match,
                match_key=data["match_key"],
                window={"start": _iso(start), "end": _iso(end)} if window else None,
                filters=filters,
                metrics=metrics,
                experiment=experiment,
                run_id=data["run_id"],
            )
        except RunWriteError as exc:
            return _conflict(exc)
        payload["run"] = _header(run)
        payload["scoring"] = scoring
        return _gm.success_response(TraceRunResultSerializer(payload).data)
