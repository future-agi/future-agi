"""POST datasets/{dataset_id}/quick-tests/: try a prompt, agent or HTTP on one row."""

import structlog
from django.core.exceptions import ValidationError as DjangoValidationError
from django.db import transaction
from django.http import Http404
from django.shortcuts import get_object_or_404
from rest_framework.exceptions import ValidationError
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from model_hub.models.choices import DatasetSourceChoices
from model_hub.serializers.contracts import (
    MODEL_HUB_ERROR_RESPONSES,
    ModelHubErrorResponseSerializer,
)
from model_hub.serializers.dataset_quick_tests import (
    QuickTestRequestSerializer,
    QuickTestResponseSerializer,
)
from model_hub.services import experiment_target_admission as target_admission
from model_hub.services.dataset_quick_tests import (
    live_row,
    retire_old_quick_tests,
    stage_quick_test,
)
from model_hub.services.experiment_submit import ExecutionKeyConflict, admit_submission
from model_hub.throttles import PlatformFeatureLimited, QuickTestThrottle
from model_hub.utils.workspace_scope import scoped_dataset_queryset
from model_hub.views.experiment_summary import _write_access
from tfc.routers import primary_required
from tfc.utils.api_contracts import validated_request
from tfc.utils.api_errors import build_error_envelope
from tfc.utils.tenant_scope import caller_workspace

logger = structlog.get_logger(__name__)


def _resolve_target(request, dataset, config):
    """Resolve the config's target in the caller's scope before any write.

    A target outside the caller's organization/workspace is a 404, like the
    dataset and row. Agent versions then pass the full create's admission
    (create_entries_admitted, 403 for draft/mismatched/not executable) and its
    native node validation. HTTP has no stored target; its mapping columns are
    checked against this dataset when the source is persisted.
    """
    from model_hub.views.experiments import (
        _request_graph_versions,
        _request_prompt_versions,
    )

    kind = config["kind"]
    if kind == "prompt":
        version = get_object_or_404(
            _request_prompt_versions(request), pk=config["prompt_version_id"]
        )
        if version.is_draft:
            raise ValidationError(
                "A draft prompt version cannot be tried; save it first."
            )
        return {"kind": kind, "version": version, "model": config["model"]}
    if kind == "agent":
        from model_hub.services import experiment_native_graph as native_graph

        graph_versions = _request_graph_versions(request)
        version = get_object_or_404(
            graph_versions.filter(deleted=False, graph__deleted=False),
            pk=config["agent_version"],
        )
        entry = {
            "agent_id": str(config["agent_id"]),
            "agent_version": str(config["agent_version"]),
        }
        target_admission.create_entries_admitted(
            [entry], graph_versions=graph_versions, dataset=dataset, user=request.user
        )
        native_graph.validate_nodes(request, [version])
        return {"kind": kind, "graph_version": version}
    entry = {
        "target_type": "http",
        "http": config["http"],
        "variable_mapping": config["variable_mapping"],
    }
    return {"kind": kind, "entry": entry}


class DatasetQuickTestsView(PlatformFeatureLimited, APIView):
    permission_classes = [IsAuthenticated]
    platform_throttle = QuickTestThrottle

    @validated_request(
        request_serializer=QuickTestRequestSerializer,
        reject_unknown_fields=True,
        responses={
            202: QuickTestResponseSerializer,
            **MODEL_HUB_ERROR_RESPONSES,
            429: ModelHubErrorResponseSerializer,
        },
        operation_id="dataset_quick_test_create",
    )
    @primary_required
    def post(self, request, dataset_id):
        if transaction.get_connection().settings_dict.get("ATOMIC_REQUESTS"):
            return Response(
                build_error_envelope(
                    "Quick tests require autocommit.",
                    status_code=503,
                ),
                status=503,
            )
        # Every try creates a fresh host experiment and run.
        if request.headers.get("Idempotency-Key"):
            raise ValidationError("Quick tests do not support Idempotency-Key.")
        data = request.validated_data
        config = data["config"]
        try:
            with transaction.atomic():
                dataset = get_object_or_404(
                    scoped_dataset_queryset(request)
                    .exclude(source=DatasetSourceChoices.EXPERIMENT_SNAPSHOT.value)
                    .select_for_update(of=("self",)),
                    pk=dataset_id,
                )
                _write_access(request)
                row = live_row(dataset, data["row_id"])
                if row is None:
                    raise Http404("Row not found")
                target = _resolve_target(request, dataset, config)
                experiment, state, run_id = stage_quick_test(
                    dataset, row, target, request.user, caller_workspace(request)
                )
        except target_admission.AgentTargetNotQualified as error:
            return target_admission.refusal_response(error)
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
            logger.exception("quick_test_admission_unconfirmed", run_id=run_id)
            return Response(
                build_error_envelope(
                    "Quick test admission is unconfirmed. Check the run before trying again.",
                    status_code=503,
                    code="experiment_admission_unconfirmed",
                    extra={"run_id": run_id},
                ),
                status=503,
            )
        try:
            retire_old_quick_tests(dataset)
        except Exception:
            logger.exception("quick_test_retire_failed")
        return Response(
            {
                "status": True,
                "result": {"run_id": run_id, "experiment_id": str(experiment.pk)},
            },
            status=202,
        )
