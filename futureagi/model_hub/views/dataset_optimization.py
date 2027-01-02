"""
ViewSet for Dataset Optimization

Following the same patterns as simulate.views.agent_prompt_optimiser.
"""

import structlog
from django.db import DatabaseError, close_old_connections, transaction
from django.db.models import Avg, Count, Q
from django.http import Http404
from django.utils import timezone
from drf_yasg.utils import swagger_auto_schema
from rest_framework import serializers, status
from rest_framework.decorators import action
from rest_framework.exceptions import NotFound, PermissionDenied
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.viewsets import ModelViewSet

from model_hub.models.choices import SourceChoices
from model_hub.models.dataset_optimization_step import DatasetOptimizationStep
from model_hub.models.dataset_optimization_trial import DatasetOptimizationTrial
from model_hub.models.dataset_optimization_trial_item import (
    DatasetOptimizationItemEvaluation,
    DatasetOptimizationTrialItem,
)
from model_hub.models.develop_dataset import Column
from model_hub.models.optimize_dataset import OptimizeDataset
from model_hub.serializers.catalog_queries import OptimizationListQuerySerializer
from model_hub.serializers.dataset_optimization import (
    DatasetOptimizationCreateSerializer,
    DatasetOptimizationDetailApiResponseSerializer,
    DatasetOptimizationDetailSerializer,
    DatasetOptimizationListSerializer,
    DatasetOptimizationSerializer,
    DatasetOptimizationStopApiResponseSerializer,
    DatasetOptimizationTrialSerializer,
)
from model_hub.utils.dataset_optimization import (
    OPTIMIZATION_RUN_TABLE_CONFIG,
    TRIAL_TABLE_BASE_COLUMNS,
    calculate_percentage_point_change,
    create_dataset_optimization_steps,
    get_dataset_optimization_steps,
    get_optimization_graph_data,
)
from model_hub.utils.llm_providers import is_model_in_catalog
from model_hub.utils.not_measured import not_measured_listing
from model_hub.utils.workspace_scope import request_organization
from tfc.temporal.dataset_optimization.client import (
    cancel_dataset_optimization,
)
from tfc.utils.api_contracts import ExplicitQueryAutoSchema, validated_request
from tfc.utils.api_serializers import EmptyRequestSerializer
from tfc.utils.base_viewset import BaseModelViewSetMixin, no_workspace_q
from tfc.utils.error_codes import get_error_message
from tfc.utils.errors import format_validation_error
from tfc.utils.general_methods import GeneralMethods
from tfc.utils.pagination import ExtendedPageNumberPagination

logger = structlog.get_logger(__name__)


class DatasetOptimizationPagination(ExtendedPageNumberPagination):
    """Caps the `limit` query param; the shared default has no maximum."""

    max_page_size = 100


def _request_workspace_filter(request, field_name="column__dataset__workspace"):
    workspace = getattr(request, "workspace", None)
    if workspace is None:
        # Every workspace for an organization Admin or Owner, else none.
        return no_workspace_q(request)
    if getattr(workspace, "is_default", False):
        organization = getattr(workspace, "organization", None)
        query = Q(**{field_name: workspace})
        if organization is not None:
            query |= Q(
                **{
                    f"{field_name}__is_default": True,
                    f"{field_name}__organization": organization,
                }
            )
        query |= Q(**{f"{field_name}__isnull": True})
        return query
    return Q(**{field_name: workspace})


def _mark_pending_dispatch_failed(run_id, error_message: str) -> bool:
    """Conditionally transition a still-PENDING run and its PENDING steps to FAILED.

    Using a conditional ``status=PENDING`` update ensures a lost ack after
    Temporal accepted the workflow never clobbers a worker that already moved
    the run to RUNNING or COMPLETED.
    """
    now = timezone.now()
    with transaction.atomic():
        updated = OptimizeDataset.no_workspace_objects.filter(
            id=run_id,
            status=OptimizeDataset.StatusType.PENDING,
            deleted=False,
        ).update(
            status=OptimizeDataset.StatusType.FAILED,
            error_message=error_message,
            updated_at=now,
        )
        if updated:
            DatasetOptimizationStep.no_workspace_objects.filter(
                optimization_run_id=run_id,
                status=DatasetOptimizationStep.Status.PENDING,
                deleted=False,
            ).update(
                status=DatasetOptimizationStep.Status.FAILED,
                updated_at=now,
            )
    return bool(updated)


def _mark_pending_dispatch_failed_with_retry(
    run_id,
    run_id_str: str,
    error_message: str,
    *,
    max_attempts: int = 3,
) -> tuple[bool, bool]:
    """Retry conditional PENDING -> FAILED cleanup on transient DB errors.

    Returns ``(marked_failed, cleanup_ok)``. Never raises so ``on_commit``
    callbacks cannot drop unhandled exceptions.
    """
    for attempt in range(1, max_attempts + 1):
        try:
            return _mark_pending_dispatch_failed(run_id, error_message), True
        except Exception:
            if attempt < max_attempts:
                logger.warning(
                    "dataset_optimization_mark_failed_retry",
                    optimization_id=run_id_str,
                    attempt=attempt,
                    max_attempts=max_attempts,
                )
                try:
                    close_old_connections()
                except (DatabaseError, OSError):
                    logger.warning(
                        "dataset_optimization_close_old_connections_failed",
                        optimization_id=run_id_str,
                    )
            else:
                logger.exception(
                    "dataset_optimization_mark_failed_error",
                    optimization_id=run_id_str,
                    attempts=max_attempts,
                )
    return False, False


def _pointless_run_reason(validated_data) -> str | None:
    """Why a run would spend money on model calls and find nothing, or None.

    Without an evaluation every trial that answers scores 0.5, so no prompt can win.
    Only a run-prompt column has a prompt: for any other the workflow would take the
    text of the first cell as the prompt. The web form checks both before it sends,
    so only an MCP call, which has no form, is asked here.
    """
    if not validated_data.get("user_eval_template_ids"):
        return (
            "user_eval_template_ids needs at least one evaluation of this dataset: "
            "without one every trial gets the same score and no prompt can win."
        )
    column = Column.objects.get(id=validated_data["column_id"])
    if column.source == SourceChoices.RUN_PROMPT.value or column.dataset_id is None:
        return None
    prompt_columns = Column.objects.filter(
        dataset_id=column.dataset_id,
        source=SourceChoices.RUN_PROMPT.value,
        deleted=False,
    ).values_list("name", "id")[:10]
    known = ", ".join(f"{name} ({column_id})" for name, column_id in prompt_columns)
    return f"Column '{column.name}' has no prompt to optimize. " + (
        f"Run-prompt columns of this dataset: {known}."
        if known
        else "This dataset has no run-prompt column yet: run a prompt on it first."
    )


# What an MCP answer keeps of a losing trial's prompt, and how many trials: with
# these the answer stays under the MCP size limit, which would cut the winner too.
_LOSING_PROMPT_CHARS = 500
_MAX_TRIALS_FOR_AGENT = 50


def _run_detail_for_agent(run, data):
    """The run detail with the two prompts a model is asked about, complete.

    The winner comes first and whole, the others keep their start, and
    ``baseline_prompt`` is what the run started from, which the table leaves out.
    """
    baseline = run.trials.filter(is_baseline=True).first()
    rows = sorted(data["table"], key=lambda row: not row["is_best"])
    trial_count = len(rows)
    rows = rows[:_MAX_TRIALS_FOR_AGENT]
    for row in rows:
        prompt = row["prompt"] or ""
        if not row["is_best"] and len(prompt) > _LOSING_PROMPT_CHARS:
            row["prompt"] = prompt[:_LOSING_PROMPT_CHARS] + "… [shortened]"
    return {
        **data,
        "table": rows,
        "trial_count": trial_count,
        "baseline_prompt": baseline.prompt if baseline else None,
    }


class DatasetOptimizationViewSet(BaseModelViewSetMixin, ModelViewSet):
    """
    ViewSet for Dataset Optimization Runs.

    Endpoints:
    - GET    /dataset-optimization/                                    - List all runs
    - POST   /dataset-optimization/                                    - Create a new run
    - GET    /dataset-optimization/{id}/                               - Get run details with trials table
    - GET    /dataset-optimization/{id}/steps/                         - Get run steps
    - GET    /dataset-optimization/{id}/graph/                         - Get run graph data
    - GET    /dataset-optimization/{id}/trial/{trial_id}/prompt/       - Get trial & baseline prompts
    """

    queryset = OptimizeDataset.no_workspace_objects.none()
    permission_classes = [IsAuthenticated]
    pagination_class = DatasetOptimizationPagination
    _gm = GeneralMethods()
    serializer_class = DatasetOptimizationSerializer

    def initial(self, request, *args, **kwargs):
        """Reruns also use create. Keep history and stop available off Cloud."""
        from tfc.capabilities import service as capability_service
        from tfc.capabilities.optimization import uses_cloud_optimization_plan
        from tfc.ee_gating import EEFeature, FeatureUnavailable, check_ee_feature
        from tfc.ee_loader import has_ee
        from tfc.licensing.types import DenialReason, DeploymentFlavor

        super().initial(request, *args, **kwargs)
        org = request_organization(request)
        if org is None:
            raise PermissionDenied("Organization context is required.")
        cloud = uses_cloud_optimization_plan()
        if cloud:
            check_ee_feature(EEFeature.OPTIMIZATION, org_id=str(org.id))
        if self.action != "create":
            return
        if (
            capability_service.get_deployment_flavor() == DeploymentFlavor.OSS
            or not has_ee("ee.agenthub")
            or not has_ee("ee.agent_opt")
        ):
            raise FeatureUnavailable(
                EEFeature.OPTIMIZATION,
                detail="Dataset optimization requires Enterprise Edition (EE).",
                code=DenialReason.EE_CODE_UNAVAILABLE.value,
            )
        if not cloud:
            check_ee_feature(EEFeature.OPTIMIZATION, org_id=str(org.id))

    def get_queryset(self):
        user_organization = request_organization(self.request)
        if user_organization is None:
            return OptimizeDataset.no_workspace_objects.none()
        # Filter by organization via column -> dataset relationship
        # Note: We don't call super().get_queryset() because BaseModelViewSetMixin
        # adds a deleted=False filter, but OptimizeDataset doesn't have that field
        queryset = (
            OptimizeDataset.no_workspace_objects.select_related(
                "column__dataset__organization",
                "optimizer_model",
            )
            .filter(
                column__dataset__organization=user_organization,
                column__dataset__deleted=False,
                column__deleted=False,
            )
            .filter(_request_workspace_filter(self.request))
            .order_by("-created_at")
        )

        # Optional dataset filter
        dataset_id = self.request.query_params.get("dataset_id")
        if dataset_id:
            queryset = queryset.filter(column__dataset_id=dataset_id)

        # Optional column filter
        column_id = self.request.query_params.get("column_id")
        if column_id:
            queryset = queryset.filter(column_id=column_id)

        # Optional develop filter
        develop_id = self.request.query_params.get("develop_id")
        if develop_id:
            queryset = queryset.filter(develop_id=develop_id)

        # Filter for new optimization flow only (with optimizer_algorithm set)
        queryset = queryset.filter(optimizer_algorithm__isnull=False)

        if self.action == "list":
            queryset = queryset.annotate(
                trial_count=Count("trials", filter=Q(trials__deleted=False))
            )

        return queryset

    def perform_destroy(self, instance):
        deleted_at = timezone.now()
        DatasetOptimizationItemEvaluation.objects.filter(
            trial_item__trial__optimization_run=instance,
            deleted=False,
        ).update(deleted=True, deleted_at=deleted_at)
        DatasetOptimizationTrialItem.objects.filter(
            trial__optimization_run=instance,
            deleted=False,
        ).update(deleted=True, deleted_at=deleted_at)
        DatasetOptimizationTrial.objects.filter(
            optimization_run=instance,
            deleted=False,
        ).update(deleted=True, deleted_at=deleted_at)
        DatasetOptimizationStep.objects.filter(
            optimization_run=instance,
            deleted=False,
        ).update(deleted=True, deleted_at=deleted_at)
        instance.deleted = True
        instance.deleted_at = deleted_at
        instance.save(update_fields=["deleted", "deleted_at"])

    def get_serializer_class(self):
        if self.action == "create":
            return DatasetOptimizationCreateSerializer
        if self.action == "list":
            return DatasetOptimizationListSerializer
        if self.action == "retrieve":
            return DatasetOptimizationDetailSerializer
        return DatasetOptimizationSerializer

    @validated_request(
        query_serializer=OptimizationListQuerySerializer,
        auto_schema=ExplicitQueryAutoSchema,
    )
    def list(self, request, *args, **kwargs):
        """
        List all dataset optimization runs with table config for dynamic columns.
        """
        try:
            queryset = self.get_queryset()
            total_rows = queryset.count()

            # Apply pagination if configured
            try:
                page = self.paginate_queryset(queryset)
            except NotFound:
                return self._gm.bad_request(
                    f"There is no such page: the list has {total_rows} runs."
                )
            if page is not None:
                serializer = self.get_serializer(page, many=True)
            else:
                serializer = self.get_serializer(queryset, many=True)

            return self._gm.success_response(
                {
                    "metadata": {"total_rows": total_rows},
                    "table": serializer.data,
                    "column_config": OPTIMIZATION_RUN_TABLE_CONFIG,
                }
            )
        except Exception as e:
            logger.exception(f"Error listing DatasetOptimizationRuns: {str(e)}")
            return self._gm.bad_request(get_error_message("FAILED_TO_FETCH_DATA"))

    def create(self, request, *args, **kwargs):
        try:
            # The API receives the model as top-level `optimizer_model_id`;
            # fall back to optimizer_config.model_name for direct API callers.
            model_name = request.data.get("optimizer_model_id") or (
                request.data.get("optimizer_config") or {}
            ).get("model_name")
            org = request_organization(request)
            if org is None:
                return self._gm.forbidden_response("Organization context is required.")
            org_id = org.id
            if model_name and not is_model_in_catalog(
                model_name, organization_id=org_id
            ):
                return self._gm.bad_request(
                    f"Model '{model_name}' is no longer available. "
                    "Please select a supported model to run optimization."
                )

            serializer = self.get_serializer(data=request.data)
            if not serializer.is_valid():
                return self._gm.bad_request(format_validation_error(serializer.errors))

            if getattr(request, "mcp_response", False) and (
                reason := _pointless_run_reason(serializer.validated_data)
            ):
                return self._gm.bad_request(reason)

            with transaction.atomic():
                self.perform_create(serializer)
                run_instance = serializer.instance
                if not isinstance(run_instance, OptimizeDataset):
                    raise RuntimeError("Optimization serializer did not create a run.")

                # Create optimization steps inside the same transaction so the
                # worker sees both the run and its steps once committed.
                create_dataset_optimization_steps(str(run_instance.id))

            run_id = run_instance.id
            run_id_str = str(run_id)
            error_message = get_error_message("FAILED_TO_OPTIMISE_PROMPT")

            # If an outer transaction is still open (either ATOMIC_REQUESTS or
            # an enclosing transaction.atomic() block), defer workflow dispatch
            # until commit so rollbacks never launch Temporal workflows and
            # workers never race ahead of uncommitted DB state.
            if transaction.get_connection().in_atomic_block:

                def _dispatch_after_commit(
                    opt_id_str: str = run_id_str,
                    opt_id=run_id,
                    fail_msg: str = error_message,
                ) -> None:
                    try:
                        from tfc.temporal.dataset_optimization.client import (
                            start_dataset_optimization_workflow,
                        )

                        start_dataset_optimization_workflow(opt_id_str)
                    except Exception:
                        logger.exception(
                            "dataset_optimization_workflow_start_failed",
                            optimization_id=opt_id_str,
                        )
                        _mark_pending_dispatch_failed_with_retry(
                            opt_id, opt_id_str, fail_msg
                        )

                transaction.on_commit(_dispatch_after_commit)
                return Response(
                    serializer.data,
                    status=status.HTTP_201_CREATED,
                )

            # Start the Temporal workflow outside the transaction so the worker
            # cannot race ahead of an uncommitted DB transaction.
            try:
                from tfc.temporal.dataset_optimization.client import (
                    start_dataset_optimization_workflow,
                )

                start_dataset_optimization_workflow(run_id_str)
            except Exception:
                logger.exception(
                    "dataset_optimization_workflow_start_failed",
                    optimization_id=run_id_str,
                )
                marked_failed, cleanup_ok = _mark_pending_dispatch_failed_with_retry(
                    run_id, run_id_str, error_message
                )
                if (
                    cleanup_ok
                    and not marked_failed
                    and OptimizeDataset.no_workspace_objects.filter(
                        id=run_id,
                        status__in=[
                            OptimizeDataset.StatusType.RUNNING,
                            OptimizeDataset.StatusType.COMPLETED,
                        ],
                        deleted=False,
                    ).exists()
                ):
                    return Response(
                        serializer.data,
                        status=status.HTTP_201_CREATED,
                    )
                return self._gm.custom_error_response(
                    status.HTTP_503_SERVICE_UNAVAILABLE,
                    error_message,
                    code="service_unavailable",
                )

            return Response(
                serializer.data,
                status=status.HTTP_201_CREATED,
            )

        except serializers.ValidationError as e:
            return self._gm.bad_request(format_validation_error(e))
        except Exception as e:
            logger.exception(f"Error creating DatasetOptimization: {str(e)}")
            return self._gm.bad_request(get_error_message("FAILED_TO_FETCH_DATA"))

    @swagger_auto_schema(
        responses={200: DatasetOptimizationDetailApiResponseSerializer}
    )
    def retrieve(self, request, *args, **kwargs):
        """Get run details; payload matches AgentPromptOptimiserRunViewSet.retrieve()."""
        try:
            instance = self.get_object()
            data = self.get_serializer(instance).data
            if getattr(request, "mcp_response", False):
                data = _run_detail_for_agent(instance, data)
            return self._gm.success_response(data)
        except Http404:
            return Response(
                {"detail": "Not found."},
                status=status.HTTP_404_NOT_FOUND,
            )
        except Exception as e:
            logger.exception(f"Error retrieving DatasetOptimization: {str(e)}")
            return self._gm.bad_request(get_error_message("FAILED_TO_FETCH_DATA"))

    @action(detail=True, methods=["get"])
    def steps(self, request, *args, **kwargs):
        """Get all steps for this optimization run."""
        try:
            instance = self.get_object()
            steps = get_dataset_optimization_steps(str(instance.id))
            return self._gm.success_response(steps)
        except Http404:
            return Response(
                {"detail": "Not found."},
                status=status.HTTP_404_NOT_FOUND,
            )
        except Exception as e:
            logger.exception(f"Error retrieving dataset optimization steps: {str(e)}")
            return self._gm.bad_request(get_error_message("FAILED_TO_FETCH_DATA"))

    @action(detail=True, methods=["get"])
    def graph(self, request, *args, **kwargs):
        """
        Get graph data for this optimization run.
        """
        try:
            instance = self.get_object()
            graph_data = get_optimization_graph_data(instance)
            return self._gm.success_response(graph_data)
        except Http404:
            return Response(
                {"detail": "Not found."},
                status=status.HTTP_404_NOT_FOUND,
            )
        except Exception as e:
            logger.exception(
                f"Error retrieving dataset optimization graph data: {str(e)}"
            )
            return self._gm.bad_request(get_error_message("FAILED_TO_FETCH_DATA"))

    @validated_request(
        request_serializer=EmptyRequestSerializer,
        responses={200: DatasetOptimizationStopApiResponseSerializer},
        # A body is ignored: refusing it would let the paid run go on.
        reads_body=False,
    )
    @action(detail=True, methods=["post"])
    def stop(self, request, *args, **kwargs):
        """
        Stop a running dataset optimization.

        URL: POST /dataset-optimization/{id}/stop/
        """
        try:
            # Use a short-lived transaction only for status validation to avoid
            # holding a DB connection and row lock during the external network call.
            with transaction.atomic():
                instance = self.get_object()
                instance = OptimizeDataset.objects.select_for_update(of=("self",)).get(
                    pk=instance.pk,
                    deleted=False,
                )

                cancellable_statuses = [
                    OptimizeDataset.StatusType.RUNNING,
                    OptimizeDataset.StatusType.PENDING,
                ]
                if instance.status not in cancellable_statuses:
                    return self._gm.bad_request(
                        f"Cannot stop optimization with status: {instance.status}"
                    )

            # Cancel the Temporal workflow outside the transaction so the DB lock
            # is not held during the network call.
            workflow_cancelled = cancel_dataset_optimization(str(instance.id))
            if not workflow_cancelled:
                return self._gm.bad_request(
                    "Failed to cancel optimization. Please try again."
                )

            instance.mark_as_cancelled()
            return self._gm.success_response(
                {
                    "success": True,
                    "message": "Optimization cancelled successfully",
                    "id": str(instance.id),
                }
            )

        except Http404:
            return Response(
                {"detail": "Not found."},
                status=status.HTTP_404_NOT_FOUND,
            )
        except Exception as e:
            logger.exception(f"Error stopping dataset optimization: {str(e)}")
            return self._gm.bad_request(get_error_message("FAILED_TO_FETCH_DATA"))

    def _get_trial_header_data(self, optimization_run, trial):
        """Get common header data for trial detail APIs."""
        baseline_trial = optimization_run.trials.filter(is_baseline=True).first()
        baseline_score = baseline_trial.average_score if baseline_trial else None

        score_percentage_change = calculate_percentage_point_change(
            trial.average_score, baseline_score
        )

        return {
            "trial_name": f"Trial {trial.trial_number}",
            "optimization_name": optimization_run.name,
            "created_at": optimization_run.created_at,
            "score": (
                round(trial.average_score, 4)
                if trial.average_score is not None
                else None
            ),
            "score_percentage_change": score_percentage_change,
        }

    @action(
        detail=True,
        methods=["get"],
        url_path=r"trial/(?P<trial_id>[^/.]+)/prompt",
    )
    def trial_prompt(self, request, trial_id=None, *args, **kwargs):
        """
        Get trial prompt and baseline prompt.

        URL: GET /dataset-optimization/{id}/trial/{trial_id}/prompt/
        """
        try:
            instance = self.get_object()
            trial = instance.trials.get(id=trial_id)
            baseline_trial = instance.trials.filter(is_baseline=True).first()

            header = self._get_trial_header_data(instance, trial)

            return self._gm.success_response(
                {
                    **header,
                    "trial_prompt": trial.prompt,
                    "base_prompt": baseline_trial.prompt if baseline_trial else None,
                }
            )
        except Http404:
            return Response(
                {"detail": "Not found."},
                status=status.HTTP_404_NOT_FOUND,
            )
        except DatasetOptimizationTrial.DoesNotExist:
            return self._gm.bad_request(get_error_message("PROMPT_TRIAL_NOT_FOUND"))
        except Exception as e:
            logger.exception(f"Error retrieving trial prompt: {str(e)}")
            return self._gm.bad_request(get_error_message("FAILED_TO_FETCH_DATA"))

    @action(
        detail=True,
        methods=["get"],
        url_path=r"trial/(?P<trial_id>[^/.]+)",
    )
    def trial_detail(self, request, trial_id=None, *args, **kwargs):
        """
        Get full trial details.

        URL: GET /dataset-optimization/{id}/trial/{trial_id}/
        """
        try:
            instance = self.get_object()
            trial = instance.trials.get(id=trial_id)

            header = self._get_trial_header_data(instance, trial)
            trial_serializer = DatasetOptimizationTrialSerializer(trial)

            return self._gm.success_response(
                {
                    **header,
                    "trial": trial_serializer.data,
                }
            )
        except Http404:
            return Response(
                {"detail": "Not found."},
                status=status.HTTP_404_NOT_FOUND,
            )
        except DatasetOptimizationTrial.DoesNotExist:
            return self._gm.bad_request(get_error_message("PROMPT_TRIAL_NOT_FOUND"))
        except Exception as e:
            logger.exception(f"Error retrieving trial detail: {str(e)}")
            return self._gm.bad_request(get_error_message("FAILED_TO_FETCH_DATA"))

    @action(
        detail=True,
        methods=["get"],
        url_path=r"trial/(?P<trial_id>[^/.]+)/scenarios",
    )
    def trial_scenarios(self, request, trial_id=None, *args, **kwargs):
        """
        Get scenarios (individual evaluation results) for a trial.

        URL: GET /dataset-optimization/{id}/trial/{trial_id}/scenarios/

        Returns table data with input/output and per-evaluator scores for each dataset row.
        Matches the same format as simulation's trial_scenarios endpoint.
        """
        try:
            instance = self.get_object()
            trial = instance.trials.get(id=trial_id)

            header = self._get_trial_header_data(instance, trial)

            # Get trial items with their evaluations (similar to simulation pattern)
            trial_items = (
                trial.trial_items.all()
                .prefetch_related("evaluations__eval_metric__template")
                .order_by("row_id")
            )

            # Collect eval metrics to build dynamic columns
            eval_metrics = {}
            table_data = []

            listed = []
            for item in trial_items:
                # Parse input_text if it's JSON
                import json

                try:
                    input_data = json.loads(item.input_text) if item.input_text else {}
                except (json.JSONDecodeError, TypeError):
                    input_data = item.input_text or ""

                row = {
                    "id": str(item.id),
                    "input_text": input_data,
                    "output_text": item.output_text or "",
                }

                # Add per-evaluator scores as separate columns (like simulation)
                for evaluation in item.evaluations.all():
                    eval_metric_id = str(evaluation.eval_metric.id)
                    eval_name = (
                        evaluation.eval_metric.template.name
                        if evaluation.eval_metric.template
                        else f"Eval {eval_metric_id[:8]}"
                    )
                    eval_metrics[eval_metric_id] = eval_name
                    row[eval_metric_id] = (
                        round(evaluation.score, 4)
                        if evaluation.score is not None
                        else None
                    )

                listed.append(
                    {
                        "id": str(item.id),
                        "row_id": item.row_id,
                        "metadata": item.metadata,
                    }
                )
                table_data.append(row)

            # Fallback to metadata if no trial items exist yet (backwards compatibility)
            if (
                not table_data
                and trial.metadata
                and "individual_results" in trial.metadata
            ):
                individual_results = trial.metadata["individual_results"]
                for idx, result in enumerate(individual_results):
                    row = {
                        "id": result.get("row_id", str(idx)),
                        "input_text": result.get("input", {}),
                        "output_text": result.get("output", ""),
                    }
                    # Add individual eval scores if available
                    if "individual_scores" in result:
                        for i, (score, reason) in enumerate(
                            result["individual_scores"]
                        ):
                            eval_key = f"eval_{i}"
                            eval_metrics[eval_key] = f"Eval {i + 1}"
                            row[eval_key] = score
                    table_data.append(row)

            # Build dynamic eval columns (like simulation)
            eval_columns = [
                {"id": eval_id, "name": eval_name, "is_visible": True}
                for eval_id, eval_name in eval_metrics.items()
            ]

            # Column config: base columns + dynamic eval columns
            column_config = [
                {"id": "input_text", "name": "Input", "is_visible": True},
                {"id": "output_text", "name": "Output", "is_visible": True},
            ] + eval_columns

            return self._gm.success_response(
                {
                    **header,
                    "table": table_data,
                    "column_config": column_config,
                    "total_items": len(table_data),
                    # What was run but not graded: rows with every eval
                    # refused unsent (not in the table) and refused evals.
                    "not_measured": not_measured_listing(trial.metadata, listed),
                }
            )
        except Http404:
            return Response(
                {"detail": "Not found."},
                status=status.HTTP_404_NOT_FOUND,
            )
        except DatasetOptimizationTrial.DoesNotExist:
            return self._gm.bad_request(get_error_message("PROMPT_TRIAL_NOT_FOUND"))
        except Exception as e:
            logger.exception(f"Error retrieving trial scenarios: {str(e)}")
            return self._gm.bad_request(get_error_message("FAILED_TO_FETCH_DATA"))

    @action(
        detail=True,
        methods=["get"],
        url_path=r"trial/(?P<trial_id>[^/.]+)/evaluations",
    )
    def trial_evaluations(self, request, trial_id=None, *args, **kwargs):
        """
        Get evaluations for a trial grouped by eval_metric.

        URL: GET /dataset-optimization/{id}/trial/{trial_id}/evaluations/

        Returns table with average scores per evaluation metric.
        """
        try:
            instance = self.get_object()
            trial = instance.trials.get(id=trial_id)
            baseline_trial = instance.trials.filter(is_baseline=True).first()

            header = self._get_trial_header_data(instance, trial)

            # Get baseline eval scores for comparison
            baseline_eval_scores = {}
            if baseline_trial:
                baseline_evals = (
                    DatasetOptimizationItemEvaluation.objects.filter(
                        trial_item__trial=baseline_trial
                    )
                    .values("eval_metric__id")
                    .annotate(avg_score=Avg("score"))
                )
                for eval_data in baseline_evals:
                    baseline_eval_scores[eval_data["eval_metric__id"]] = eval_data[
                        "avg_score"
                    ]

            # Get trial evaluations grouped by eval_metric
            trial_evals = (
                DatasetOptimizationItemEvaluation.objects.filter(
                    trial_item__trial=trial
                )
                .values(
                    "eval_metric__id",
                    "eval_metric__template__name",
                    "eval_metric__template__description",
                )
                .annotate(avg_score=Avg("score"))
            )

            # Build table data
            table_data = []
            for eval_data in trial_evals:
                eval_metric_id = eval_data["eval_metric__id"]
                eval_score = eval_data["avg_score"]
                baseline_eval_score = baseline_eval_scores.get(eval_metric_id)

                percentage_change = calculate_percentage_point_change(
                    eval_score, baseline_eval_score
                )

                table_data.append(
                    {
                        "id": str(eval_metric_id),
                        "eval_name": eval_data["eval_metric__template__name"],
                        "eval_description": eval_data[
                            "eval_metric__template__description"
                        ],
                        "score": (
                            round(eval_score, 4) if eval_score is not None else None
                        ),
                        "score_percentage_change": percentage_change,
                    }
                )

            # Column config for the table
            column_config = [
                {"id": "eval_name", "name": "Evaluation", "is_visible": True},
                {"id": "eval_description", "name": "Description", "is_visible": True},
                {"id": "score", "name": "Avg Score", "is_visible": True},
                {
                    "id": "score_percentage_change",
                    "name": "% Change",
                    "is_visible": True,
                },
            ]

            return self._gm.success_response(
                {
                    **header,
                    "table": table_data,
                    "column_config": column_config,
                    "total_items": len(table_data),
                }
            )
        except Http404:
            return Response(
                {"detail": "Not found."},
                status=status.HTTP_404_NOT_FOUND,
            )
        except DatasetOptimizationTrial.DoesNotExist:
            return self._gm.bad_request(get_error_message("PROMPT_TRIAL_NOT_FOUND"))
        except Exception as e:
            logger.exception(f"Error retrieving trial evaluations: {str(e)}")
            return self._gm.bad_request(get_error_message("FAILED_TO_FETCH_DATA"))
