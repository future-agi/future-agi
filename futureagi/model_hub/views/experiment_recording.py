"""Visibility mutations deliberately have no execution/submission dependency."""

from django.db import transaction
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from model_hub.models.experiments import ExperimentRun, ExperimentsTable
from model_hub.serializers.contracts import MODEL_HUB_ERROR_RESPONSES
from model_hub.serializers.experiment_recording import (
    RecordRunRequestSerializer,
    RecordRunResponseSerializer,
)
from model_hub.serializers.experiments import ExperimentDetailV2Serializer
from model_hub.services.experiment_recording import (
    QUICK_TEST_REFUSED,
    recording_metadata,
    recording_preferences,
    recording_settings,
    source_available,
)
from model_hub.services.results_catalog import (
    detail_results_projection,
    live_runs,
    project_run,
)
from model_hub.services.run_metadata_public import RUN_WRITE_METADATA_KEY
from model_hub.utils.workspace_scope import request_workspace, scoped_dataset_queryset
from tfc.routers import primary_required
from tfc.utils.api_contracts import validated_request


class RecordingError(Exception):
    def __init__(self, message, status):
        self.message = message
        self.status = status

    def response(self):
        return Response(
            {"status": False, "result": self.message},
            status=self.status,
        )


def _locked_experiment(request, experiment_id, missing):
    datasets = scoped_dataset_queryset(request)
    experiments = ExperimentsTable.no_workspace_objects.filter(
        deleted=False,
        dataset__in=datasets,
    )
    dataset_id = (
        experiments.filter(pk=experiment_id)
        .values_list(
            "dataset_id",
            flat=True,
        )
        .first()
    )
    if dataset_id is None:
        raise RecordingError(missing, 404)
    workspace = request_workspace(request)
    if workspace is None or not request.user.can_write_to_workspace(workspace):
        raise RecordingError("Workspace write access required", 403)
    # Preserve the dataset -> experiment -> run order used by native writers.
    dataset = datasets.select_for_update(of=("self",)).filter(pk=dataset_id).first()
    experiment = (
        experiments.select_for_update(of=("self",))
        .filter(
            pk=experiment_id,
            dataset=dataset,
        )
        .first()
        if dataset is not None
        else None
    )
    if experiment is None:
        raise RecordingError(missing, 404)
    experiment.dataset = dataset
    return experiment


class ExperimentRunRecordView(APIView):
    permission_classes = [IsAuthenticated]

    @validated_request(
        request_serializer=RecordRunRequestSerializer,
        responses={200: RecordRunResponseSerializer, **MODEL_HUB_ERROR_RESPONSES},
        reject_unknown_fields=True,
    )
    @primary_required
    @transaction.atomic
    def post(self, request, experiment_id, run_id):
        try:
            experiment = _locked_experiment(request, experiment_id, "Run not found")
            run = (
                live_runs(experiment.dataset)
                .select_for_update(of=("self",))
                .filter(
                    pk=run_id,
                    experiment=experiment,
                )
                .first()
            )
            if run is None:
                raise RecordingError("Run not found", 404)
            projected = project_run(run)
            if not isinstance(run.metadata, dict):
                raise RecordingError("Run recording state is unavailable", 409)
            source = projected.get("source")
            if (
                run.metadata.get("kind") == "quick_test"
                or projected["kind"] == "quick_test"
                or (isinstance(source, dict) and source.get("kind") == "quick_test")
            ):
                raise RecordingError(QUICK_TEST_REFUSED, 400)
            metadata = dict(run.metadata)
            envelope = metadata.get(RUN_WRITE_METADATA_KEY, {})
            if not isinstance(envelope, dict):
                raise RecordingError("Run recording state is unavailable", 409)
            envelope = dict(envelope)
            state = envelope.get("recording", {})
            if not isinstance(state, dict):
                raise RecordingError("Run recording state is unavailable", 409)
            if state.get("recorded") is not True:
                envelope["recording"] = {**state, "recorded": True}
                metadata[RUN_WRITE_METADATA_KEY] = envelope
                ExperimentRun.no_workspace_objects.filter(pk=run.id).update(
                    metadata=metadata,
                )
            return Response(
                RecordRunResponseSerializer(
                    {
                        "status": True,
                        "result": {
                            "run_id": run.id,
                            "label": projected["label"],
                            "recorded": True,
                            "listed": True,
                        },
                    }
                ).data
            )
        except RecordingError as error:
            return error.response()


@primary_required
@transaction.atomic
def update_recording_settings(request, experiment_id):
    try:
        experiment = _locked_experiment(request, experiment_id, "Experiment not found")
        changes = recording_settings(request.validated_data)
        if not source_available(
            request,
            experiment.dataset,
            changes.get("start_from_experiment_id"),
            experiment_id=experiment.id,
        ):
            raise RecordingError("Source experiment not found", 404)
        metadata = recording_metadata(
            experiment.run_metadata,
            {**recording_preferences(experiment), **changes},
        )
        if metadata != experiment.run_metadata:
            ExperimentsTable.no_workspace_objects.filter(pk=experiment.id).update(
                run_metadata=metadata,
            )
            experiment.run_metadata = metadata
        projection = detail_results_projection(request, experiment)
        return Response(
            {
                "status": True,
                "result": ExperimentDetailV2Serializer(
                    experiment,
                    context={
                        "request": request,
                        "results_projection": projection,
                    },
                ).data,
            }
        )
    except RecordingError as error:
        return error.response()
