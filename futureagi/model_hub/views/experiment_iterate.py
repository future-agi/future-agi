"""Tenant-scoped iteration admission and run-local draft persistence."""

import structlog
from django.core.exceptions import ValidationError as DjangoValidationError
from django.db import transaction
from django.shortcuts import get_object_or_404
from rest_framework.exceptions import ValidationError
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from agentcc.permissions import RefusesSupportWritesMixin
from model_hub.models.experiments import ExperimentRun, ExperimentsTable
from model_hub.serializers.contracts import (
    MODEL_HUB_ERROR_RESPONSES,
    ModelHubEmptyRequestSerializer,
)
from model_hub.serializers.experiment_iterate import (
    IterateDraftSerializer,
    IterateRequestSerializer,
    IterateResponseSerializer,
    IterateSessionRequestSerializer,
    IterateSessionResponseSerializer,
)
from model_hub.services.experiment_iterate import stage_iteration
from model_hub.services.experiment_submit import ExecutionKeyConflict, admit_submission
from model_hub.utils.workspace_scope import scoped_dataset_queryset
from model_hub.views.experiment_summary import _experiment, _run, _write_access
from tfc.routers import primary_required
from tfc.utils.api_contracts import validated_request
from tfc.utils.api_errors import build_error_envelope
from tfc.utils.tenant_scope import caller_workspace

logger = structlog.get_logger(__name__)


def session_response(experiment, run):
    return Response(
        {
            "status": True,
            "result": {
                "experiment_id": str(experiment.pk),
                "run_id": str(run.pk),
                "draft": (run.metadata or {}).get("iterate_session", {}),
            },
        }
    )


class IterateSessionView(RefusesSupportWritesMixin, APIView):
    permission_classes = [IsAuthenticated]

    @validated_request(
        query_serializer=ModelHubEmptyRequestSerializer,
        reject_unknown_fields=True,
        responses={200: IterateSessionResponseSerializer, **MODEL_HUB_ERROR_RESPONSES},
        operation_id="experiment_iterate_session_read",
    )
    @primary_required
    def get(self, request, experiment_id, run_id):
        experiment = _experiment(request, experiment_id)
        return session_response(experiment, _run(experiment, run_id))

    @validated_request(
        request_serializer=IterateSessionRequestSerializer,
        reject_unknown_fields=True,
        responses={200: IterateSessionResponseSerializer, **MODEL_HUB_ERROR_RESPONSES},
        operation_id="experiment_iterate_session_save",
    )
    @primary_required
    def post(self, request, experiment_id, run_id):
        with transaction.atomic():
            experiment = _experiment(request, experiment_id)
            run = _run(experiment, run_id)
            _write_access(request)
            run = ExperimentRun.no_workspace_objects.select_for_update().get(pk=run.pk)
            draft = IterateDraftSerializer(request.validated_data["draft"]).data
            row_ids = draft.get("rows", [])
            if row_ids and set(row_ids) - {
                str(value)
                for value in run.dataset_version.items.filter(
                    example_id__in=row_ids,
                    deleted=False,
                ).values_list("example_id", flat=True)
            }:
                from django.http import Http404

                raise Http404("Rows not found")
            run.metadata = {**(run.metadata or {}), "iterate_session": dict(draft)}
            run.save(update_fields=["metadata", "updated_at"])
        return session_response(experiment, run)


class IterateRunsView(RefusesSupportWritesMixin, APIView):
    permission_classes = [IsAuthenticated]

    @validated_request(
        request_serializer=IterateRequestSerializer,
        reject_unknown_fields=True,
        responses={200: IterateResponseSerializer, **MODEL_HUB_ERROR_RESPONSES},
        operation_id="experiment_iterate_run_create",
    )
    @primary_required
    def post(self, request, experiment_id):
        if transaction.get_connection().settings_dict.get("ATOMIC_REQUESTS"):
            return Response(
                build_error_envelope(
                    "Iteration requires autocommit.",
                    status_code=503,
                ),
                status=503,
            )
        # This surface currently creates a fresh variant on each POST. Do not
        # claim idempotent retries when that variant has not yet been allocated.
        if request.headers.get("Idempotency-Key"):
            raise ValidationError("Iteration does not support Idempotency-Key yet.")
        try:
            with transaction.atomic():
                experiment = _experiment(request, experiment_id)
                _run(experiment, request.validated_data["parent_run_id"])
                _write_access(request)
                # Match native submission's dataset -> experiment -> snapshot order.
                get_object_or_404(
                    scoped_dataset_queryset(request).select_for_update(of=("self",)),
                    pk=experiment.dataset_id,
                )
                experiment = get_object_or_404(
                    ExperimentsTable.no_workspace_objects.select_for_update(),
                    pk=experiment.pk,
                    deleted=False,
                )
                parent = _run(experiment, request.validated_data["parent_run_id"])
                state, child = stage_iteration(
                    experiment,
                    parent,
                    request.validated_data,
                    caller_workspace(request),
                    actor=request.user,
                )
        except ExecutionKeyConflict as error:
            return Response(
                build_error_envelope(str(error), status_code=409),
                status=409,
            )
        except (ValueError, DjangoValidationError) as error:
            raise ValidationError(str(error)) from error
        try:
            admit_submission(str(experiment.pk), state["admission_id"])
        except ExecutionKeyConflict as error:
            return Response(
                build_error_envelope(str(error), status_code=409),
                status=409,
            )
        except Exception:
            logger.exception(
                "experiment_iteration_admission_unconfirmed",
                run_id=str(child.pk),
            )
            return Response(
                build_error_envelope(
                    "Iteration admission is unconfirmed. Check the run before submitting again.",
                    status_code=503,
                    code="experiment_admission_unconfirmed",
                    extra={"run_id": str(child.pk)},
                ),
                status=503,
            )
        return Response(
            {
                "status": True,
                "result": {
                    "experiment_id": str(experiment.pk),
                    "run_id": str(child.pk),
                },
            }
        )
