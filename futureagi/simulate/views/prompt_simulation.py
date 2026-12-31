"""
Views for Prompt-based Simulations in Prompt Workbench.

These views provide API endpoints for creating and managing simulations
that use prompts as the agent source instead of SDK-based agent definitions.
"""

from collections.abc import Mapping

import structlog
from django.db import transaction
from django.db.models import Max
from django.http import Http404
from django.shortcuts import get_object_or_404
from drf_yasg.utils import swagger_auto_schema
from rest_framework import status
from rest_framework.permissions import IsAuthenticated
from rest_framework.views import APIView

from accounts.utils import get_request_organization
from model_hub.models.evals_metric import EvalTemplate
from model_hub.models.run_prompt import PromptTemplate, PromptVersion
from simulate.models import RunTest, Scenarios, SimulateEvalConfig
from simulate.models.scenarios import run_test_scenario_scope
from simulate.serializers.prompt_simulation import (
    ExecutePromptSimulationRequestSerializer,
    ExecutePromptSimulationResponseSerializer,
    PromptSimulationListResponseSerializer,
    PromptSimulationRunResponseSerializer,
    PromptSimulationScenariosResponseSerializer,
    PromptSimulationUpdateRequestSerializer,
)
from simulate.serializers.requests.run_test import (
    CreatePromptSimulationRequestSerializer,
    CreatePromptSimulationSerializer,
    PromptSimulationListQuerySerializer,
)
from simulate.serializers.run_test import (
    RunTestSerializer,
    harness_run_tests_context,
)
from simulate.services.eval_config_edit import (
    resolve_eval_groups,
    visible_eval_template_query,
)
from simulate.services.harness_provider import call_usage_response
from simulate.services.test_executor import TestExecutor
from simulate.utils.scenario_completeness import check_scenarios_incomplete
from simulate.views.run_test import (
    _bounded_run_test_list_read,
    _default_workspace_id,
    _run_test_read_queryset,
    _run_test_response_data,
)
from simulate.views.scoping import run_test_workspace_filter
from tfc.utils.api_contracts import validated_request
from tfc.utils.api_serializers import ApiTextErrorResponseSerializer
from tfc.utils.base_viewset import limit_to_readable_workspace
from tfc.utils.general_methods import GeneralMethods

logger = structlog.get_logger(__name__)


def _positive_int_param(params: Mapping[str, str], name: str, default: int) -> int:
    """Read a paging parameter; the ValueError text is safe to show to the caller."""
    message = f"{name} must be an integer greater than or equal to 1."
    try:
        value = int(params.get(name, default))
    except ValueError:
        raise ValueError(message) from None
    if value < 1:
        raise ValueError(message)
    return value


class PromptSimulationListCreateView(APIView):
    """
    API View to list and create prompt-based simulation runs for a prompt template.

    GET  - List paginated simulation runs
    POST - Create a new simulation run
    """

    permission_classes = [IsAuthenticated]

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.gm = GeneralMethods()

    @_bounded_run_test_list_read
    @validated_request(
        query_serializer=PromptSimulationListQuerySerializer,
        responses={
            200: PromptSimulationListResponseSerializer,
            400: ApiTextErrorResponseSerializer,
            404: ApiTextErrorResponseSerializer,
            503: ApiTextErrorResponseSerializer,
            500: ApiTextErrorResponseSerializer,
        },
    )
    def get(self, request, prompt_template_id, *args, **kwargs):
        """
        Get paginated list of simulation runs for a specific prompt template.

        Query Parameters:
        - limit: number of items per page (default: 10)
        - page: page number (default: 1)
        - version_id: filter by specific prompt version
        """
        try:
            user_organization = get_request_organization(request)

            if not user_organization:
                return self.gm.not_found("Organization not found for the user.")

            # Verify prompt template exists and belongs to organization
            prompt_template = get_object_or_404(
                limit_to_readable_workspace(
                    PromptTemplate.objects.filter(
                        organization=user_organization,
                        deleted=False,
                    ),
                    request,
                    organization=user_organization,
                ),
                id=prompt_template_id,
            )

            # Get validated query parameters
            query_data = request.validated_query_data
            version_id = query_data.get("version_id")
            limit = query_data["limit"]
            page = query_data["page"]

            # Filter run tests by prompt_template and source_type='prompt'
            run_tests = (
                _run_test_read_queryset(
                    limit_to_readable_workspace(
                        RunTest.objects.filter(
                            run_test_workspace_filter(request),
                            prompt_template=prompt_template,
                            source_type="prompt",
                            organization=user_organization,
                            deleted=False,
                        ),
                        request,
                        organization=user_organization,
                    ),
                    default_workspace_id=_default_workspace_id(
                        request, user_organization
                    ),
                )
                .annotate(last_run_at=Max("executions__created_at"))
                .order_by("-created_at")
            )

            # Filter by version if specified
            if version_id:
                run_tests = run_tests.filter(prompt_version_id=version_id)

            # Pagination
            total_count = run_tests.count()
            offset = (page - 1) * limit
            run_tests = list(run_tests[offset : offset + limit])

            # Serialize
            serializer = RunTestSerializer(
                run_tests,
                many=True,
                context=harness_run_tests_context(run_tests),
            )

            return self.gm.success_response(
                {
                    "count": total_count,
                    "page": page,
                    "limit": limit,
                    "results": serializer.data,
                    "prompt_template": {
                        "id": str(prompt_template.id),
                        "name": prompt_template.name,
                    },
                }
            )

        except Http404:
            return self.gm.not_found("Prompt template not found.")
        except ValueError as e:
            return self.gm.bad_request(str(e))
        except Exception as e:
            logger.exception("Error listing prompt simulations", error=str(e))
            return self.gm.internal_server_error_response("Failed to list simulations")

    @validated_request(
        request_serializer=CreatePromptSimulationRequestSerializer,
        responses={
            201: PromptSimulationRunResponseSerializer,
            400: ApiTextErrorResponseSerializer,
            404: ApiTextErrorResponseSerializer,
            500: ApiTextErrorResponseSerializer,
        },
        reject_unknown_fields=True,
    )
    def post(self, request, prompt_template_id, *args, **kwargs):
        """
        Create a new prompt-based simulation run.

        Request Body:
        - name: Name of the simulation run
        - description: Optional description
        - prompt_version_id: The prompt version to use
        - scenario_ids: List of scenario IDs to run
        - dataset_row_ids: Optional list of specific row IDs
        - evaluations_config: Optional evaluation configurations
        - enable_tool_evaluation: Optional boolean to enable tool evaluation
        """
        try:
            user_organization = get_request_organization(request)

            if not user_organization:
                return self.gm.not_found("Organization not found for the user.")

            # Verify prompt template exists and belongs to organization
            prompt_template = get_object_or_404(
                PromptTemplate,
                id=prompt_template_id,
                organization=user_organization,
                deleted=False,
            )

            # The template id is path-owned. Keep the public body contract
            # focused on simulation fields and inject the path id only for
            # cross-field business validation.
            data = request.validated_data.copy()
            data["prompt_template_id"] = str(prompt_template_id)

            logger.info(
                "create_prompt_simulation_request",
                request_data=dict(data),
                prompt_template_id=str(prompt_template_id),
            )

            # Validate request data
            serializer = CreatePromptSimulationSerializer(
                data=data, context={"request": request}
            )
            if not serializer.is_valid():
                logger.warning(
                    "create_prompt_simulation_validation_failed",
                    errors=serializer.errors,
                    request_data=dict(data),
                )
                return self.gm.bad_request(serializer.errors)

            validated_data = serializer.validated_data

            # Get the prompt version
            prompt_version = get_object_or_404(
                PromptVersion,
                id=validated_data["prompt_version_id"],
                original_template=prompt_template,
                deleted=False,
            )

            # Evaluation templates come only from those the caller can use:
            # the request's organization and current workspace (a prompt
            # template saved without a workspace adds none), plus the
            # built-in templates. Any other id answers 404 before anything is
            # created.
            eval_templates = {}
            visible_templates = EvalTemplate.no_workspace_objects.filter(
                visible_eval_template_query(
                    user_organization,
                    getattr(request, "workspace", None) or prompt_template.workspace,
                ),
                deleted=False,
            )
            for eval_config_data in validated_data.get("evaluations_config", []):
                template_id = eval_config_data.get("template_id")
                if not template_id:
                    continue
                eval_template = visible_templates.filter(id=template_id).first()
                if eval_template is None:
                    return self.gm.not_found("Evaluation template not found.")
                eval_templates[str(template_id)] = eval_template

            # Evaluation groups come only from the request's organization and
            # current workspace, plus the sample groups. Any other id answers
            # 404 before anything is created.
            eval_groups = resolve_eval_groups(
                validated_data.get("evaluations_config", []),
                user_organization,
                getattr(request, "workspace", None),
            )
            if eval_groups is None:
                return self.gm.not_found("Evaluation group not found.")

            from model_hub.services.knowledge_base_scope import KnowledgeBaseUnavailable
            from model_hub.utils.eval_knowledge_base import (
                validate_eval_configs_knowledge_bases,
            )

            try:
                validate_eval_configs_knowledge_bases(
                    validated_data.get("evaluations_config", []),
                    organization=user_organization,
                    workspace=(
                        getattr(request, "workspace", None) or prompt_template.workspace
                    ),
                )
            except KnowledgeBaseUnavailable as exc:
                return self.gm.bad_request(str(exc))

            # Create the simulation run
            with transaction.atomic():
                # Get workspace from prompt template if available
                workspace = prompt_template.workspace

                run_test = RunTest.objects.create(
                    name=validated_data["name"],
                    description=validated_data.get("description", ""),
                    source_type="prompt",
                    prompt_template=prompt_template,
                    prompt_version=prompt_version,
                    agent_definition=None,  # Not used for prompt-based simulations
                    agent_version=None,
                    simulator_agent=None,
                    dataset_row_ids=validated_data.get("dataset_row_ids", []),
                    organization=user_organization,
                    workspace=workspace,
                    enable_tool_evaluation=validated_data.get(
                        "enable_tool_evaluation", False
                    ),
                )

                # Add scenarios
                scenarios = Scenarios.objects.filter(
                    id__in=validated_data["scenario_ids"],
                    organization=user_organization,
                )
                run_test.scenarios.set(scenarios)

                # Handle evaluations - create SimulateEvalConfig instances
                evaluations_config = validated_data.get("evaluations_config", [])

                if evaluations_config:
                    for eval_config_data in evaluations_config:
                        template_id = eval_config_data.get("template_id")
                        group_id = eval_config_data.get("eval_group")
                        eval_group = eval_groups[str(group_id)] if group_id else None

                        if template_id:
                            try:
                                eval_template = eval_templates[str(template_id)]

                                SimulateEvalConfig.objects.create(
                                    eval_template=eval_template,
                                    name=eval_config_data.get(
                                        "name", f"Eval-{template_id}"
                                    ),
                                    config=eval_config_data.get("config", {}),
                                    mapping=eval_config_data.get("mapping", {}),
                                    run_test=run_test,
                                    filters=eval_config_data.get("filters", []),
                                    error_localizer=eval_config_data.get(
                                        "error_localizer", False
                                    ),
                                    model=eval_config_data.get("model", None),
                                    eval_group=eval_group,
                                    kb_id_id=eval_config_data.get("kb_id") or None,
                                )
                            except EvalTemplate.DoesNotExist:
                                continue

                logger.info(
                    "prompt_simulation_created",
                    run_test_id=str(run_test.id),
                    prompt_template_id=str(prompt_template_id),
                    prompt_version_id=str(prompt_version.id),
                    scenario_count=scenarios.count(),
                )

                # Serialize and return
                return self.gm.success_response(
                    _run_test_response_data(run_test), status=status.HTTP_201_CREATED
                )

        except Http404:
            return self.gm.not_found("Prompt template or related resource not found")
        except Exception as e:
            logger.exception("Error creating prompt simulation", error=str(e))
            return self.gm.internal_server_error_response("Failed to create simulation")


class PromptSimulationDetailView(APIView):
    """
    API View to retrieve, update, or delete a specific prompt simulation run.
    """

    permission_classes = [IsAuthenticated]

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.gm = GeneralMethods()

    @swagger_auto_schema(
        responses={
            200: PromptSimulationRunResponseSerializer,
            404: ApiTextErrorResponseSerializer,
            503: ApiTextErrorResponseSerializer,
            500: ApiTextErrorResponseSerializer,
        },
    )
    @_bounded_run_test_list_read
    def get(self, request, prompt_template_id, run_test_id, *args, **kwargs):
        """Retrieve a specific prompt simulation run."""
        try:
            user_organization = get_request_organization(request)

            # Verify prompt template
            prompt_template = get_object_or_404(
                limit_to_readable_workspace(
                    PromptTemplate.objects.filter(
                        organization=user_organization,
                        deleted=False,
                    ),
                    request,
                    organization=user_organization,
                ),
                id=prompt_template_id,
            )

            # Get the run test
            run_test = get_object_or_404(
                _run_test_read_queryset(
                    limit_to_readable_workspace(
                        RunTest.objects.filter(
                            run_test_workspace_filter(request),
                            prompt_template=prompt_template,
                            source_type="prompt",
                            organization=user_organization,
                            deleted=False,
                        ),
                        request,
                        organization=user_organization,
                    ),
                    default_workspace_id=_default_workspace_id(
                        request, user_organization
                    ),
                ),
                id=run_test_id,
            )

            serializer = RunTestSerializer(run_test)
            return self.gm.success_response(serializer.data)

        except Http404:
            return self.gm.not_found("Simulation not found")
        except Exception as e:
            logger.exception("Error retrieving prompt simulation", error=str(e))
            return self.gm.internal_server_error_response(
                "Failed to retrieve simulation"
            )

    @validated_request(
        request_serializer=PromptSimulationUpdateRequestSerializer,
        responses={
            200: PromptSimulationRunResponseSerializer,
            400: ApiTextErrorResponseSerializer,
            404: ApiTextErrorResponseSerializer,
            500: ApiTextErrorResponseSerializer,
        },
        reject_unknown_fields=True,
        partial_request_validation=True,
    )
    def patch(self, request, prompt_template_id, run_test_id, *args, **kwargs):
        """Update a prompt simulation run (version, scenarios, etc.)."""
        try:
            user_organization = get_request_organization(request)

            # Verify prompt template
            prompt_template = get_object_or_404(
                PromptTemplate,
                id=prompt_template_id,
                organization=user_organization,
                deleted=False,
            )

            # Get the run test
            run_test = get_object_or_404(
                RunTest,
                run_test_workspace_filter(request),
                id=run_test_id,
                prompt_template=prompt_template,
                source_type="prompt",
                organization=user_organization,
                deleted=False,
            )

            validated = request.validated_data

            # Update prompt version if provided
            prompt_version_id = validated.get("prompt_version_id")
            if prompt_version_id:
                prompt_version = get_object_or_404(
                    PromptVersion,
                    id=prompt_version_id,
                    original_template=prompt_template,
                    deleted=False,
                )
                run_test.prompt_version = prompt_version

            # Update scenarios if provided
            scenario_ids = validated.get("scenario_ids")
            if scenario_ids is not None:
                scenarios = Scenarios.objects.filter(
                    id__in=scenario_ids,
                    organization=user_organization,
                    deleted=False,
                )
                run_test.scenarios.set(scenarios)

            # Update name if provided
            name = validated.get("name")
            if name:
                run_test.name = name

            # Update description if provided
            description = validated.get("description")
            if description is not None:
                run_test.description = description

            # Update enable_tool_evaluation if provided
            enable_tool_evaluation = validated.get("enable_tool_evaluation")
            if enable_tool_evaluation is not None:
                run_test.enable_tool_evaluation = enable_tool_evaluation

            run_test.save()

            logger.info(
                "prompt_simulation_updated",
                run_test_id=str(run_test_id),
                prompt_template_id=str(prompt_template_id),
            )

            return self.gm.success_response(_run_test_response_data(run_test))

        except Http404:
            return self.gm.not_found("Simulation or related resource not found")
        except Exception as e:
            logger.exception("Error updating prompt simulation", error=str(e))
            return self.gm.internal_server_error_response("Failed to update simulation")

    @swagger_auto_schema(
        responses={
            404: ApiTextErrorResponseSerializer,
            500: ApiTextErrorResponseSerializer,
        },
    )
    def delete(self, request, prompt_template_id, run_test_id, *args, **kwargs):
        """Soft delete a prompt simulation run."""
        try:
            user_organization = get_request_organization(request)

            # Verify prompt template
            prompt_template = get_object_or_404(
                PromptTemplate,
                id=prompt_template_id,
                organization=user_organization,
                deleted=False,
            )

            # Get the run test
            run_test = get_object_or_404(
                RunTest,
                run_test_workspace_filter(request),
                id=run_test_id,
                prompt_template=prompt_template,
                source_type="prompt",
                organization=user_organization,
                deleted=False,
            )

            # Soft delete
            run_test.deleted = True
            run_test.save(update_fields=["deleted", "updated_at"])

            logger.info(
                "prompt_simulation_deleted",
                run_test_id=str(run_test_id),
                prompt_template_id=str(prompt_template_id),
            )

            return self.gm.success_response("Simulation run deleted successfully")

        except Http404:
            return self.gm.not_found("Simulation not found")
        except Exception as e:
            logger.exception("Error deleting prompt simulation", error=str(e))
            return self.gm.internal_server_error_response("Failed to delete simulation")


class ExecutePromptSimulationView(APIView):
    """
    API View to execute a prompt-based simulation run.
    """

    permission_classes = [IsAuthenticated]

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.gm = GeneralMethods()

    @validated_request(
        request_serializer=ExecutePromptSimulationRequestSerializer,
        responses={
            200: ExecutePromptSimulationResponseSerializer,
            400: ApiTextErrorResponseSerializer,
            402: ApiTextErrorResponseSerializer,
            404: ApiTextErrorResponseSerializer,
            500: ApiTextErrorResponseSerializer,
        },
        reject_unknown_fields=True,
    )
    def post(self, request, prompt_template_id, run_test_id, *args, **kwargs):
        """
        Execute a prompt-based simulation run.

        Request Body (optional):
        - scenario_ids: List of specific scenario IDs to run (default: all scenarios)
        - select_all: If true, run all scenarios except ones in scenario_ids
        """
        try:
            user_organization = get_request_organization(request)

            if not user_organization:
                return self.gm.not_found("Organization not found for the user.")

            # Verify prompt template
            prompt_template = get_object_or_404(
                PromptTemplate,
                id=prompt_template_id,
                organization=user_organization,
                deleted=False,
            )

            # Get the run test
            run_test = get_object_or_404(
                RunTest,
                run_test_workspace_filter(request),
                id=run_test_id,
                prompt_template=prompt_template,
                source_type="prompt",
                organization=user_organization,
                deleted=False,
            )

            # Validate prompt version still exists before execution
            if not run_test.prompt_version or run_test.prompt_version.deleted:
                return self.gm.bad_request(
                    "Prompt version has been deleted. Please update the simulation with a valid version."
                )

            validated = request.validated_data
            scenario_ids = [
                str(scenario_id) for scenario_id in validated.get("scenario_ids", [])
            ]
            select_all = validated.get("select_all", False)

            # Get all available scenario IDs linked to this run test, inside the
            # organization and workspace scope its runs load scenarios from
            all_scenario_ids = list(
                run_test.scenarios.filter(
                    run_test_scenario_scope(run_test), deleted=False
                ).values_list("id", flat=True)
            )

            # Determine which scenarios to execute
            if select_all:
                if scenario_ids:
                    # Exclude the provided scenario_ids from all scenarios
                    final_scenario_ids = [
                        str(scenario_id)
                        for scenario_id in all_scenario_ids
                        if str(scenario_id) not in scenario_ids
                    ]
                else:
                    # Run on all scenarios
                    final_scenario_ids = [
                        str(scenario_id) for scenario_id in all_scenario_ids
                    ]
            else:
                if scenario_ids:
                    # A run executes only scenarios attached to this run test.
                    attached_ids = {
                        str(scenario_id) for scenario_id in all_scenario_ids
                    }
                    if not set(scenario_ids) <= attached_ids:
                        return self.gm.not_found(
                            "One or more selected scenarios are not attached to this run test."
                        )
                    final_scenario_ids = scenario_ids
                else:
                    # Run on all linked scenarios
                    final_scenario_ids = [
                        str(scenario_id) for scenario_id in all_scenario_ids
                    ]

            gate_response = check_scenarios_incomplete(final_scenario_ids, run_test)
            if gate_response is not None:
                return gate_response
            refusal = call_usage_response(run_test)
            if refusal is not None:
                return refusal

            # Use the existing TestExecutor
            test_executor = TestExecutor()

            result = test_executor.execute_test(
                run_test_id=str(run_test.id),
                user_id=str(request.user.id),
                scenario_ids=final_scenario_ids,
                simulator_id=None,
            )

            if result["success"]:
                logger.info(
                    "prompt_simulation_execution_started",
                    run_test_id=str(run_test_id),
                    execution_id=result["execution_id"],
                    prompt_template_id=str(prompt_template_id),
                )

                return self.gm.success_response(
                    {
                        "message": "Simulation execution started successfully",
                        "execution_id": result["execution_id"],
                        "run_test_id": result["run_test_id"],
                        "status": result["status"],
                        "total_scenarios": result["total_scenarios"],
                        "total_calls": result["total_calls"],
                        "skipped_dataset_row_count": result.get(
                            "skipped_dataset_row_count", 0
                        ),
                        "scenario_ids": final_scenario_ids,
                    }
                )
            else:
                return self.gm.bad_request(result["error"])

        except Http404:
            return self.gm.not_found("Simulation not found")
        except Exception as e:
            logger.exception("Error executing prompt simulation", error=str(e))
            return self.gm.internal_server_error_response(
                "Failed to execute simulation"
            )


class PromptSimulationScenariosView(APIView):
    """
    API View to list available scenarios for prompt simulations.

    Returns scenarios that can be used with prompt-based simulations,
    filtered by organization.
    """

    permission_classes = [IsAuthenticated]

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.gm = GeneralMethods()

    @swagger_auto_schema(
        responses={
            200: PromptSimulationScenariosResponseSerializer,
            404: ApiTextErrorResponseSerializer,
            500: ApiTextErrorResponseSerializer,
        },
    )
    def get(self, request, *args, **kwargs):
        """
        Get list of scenarios available for prompt simulations.

        Query Parameters:
        - limit: number of items per page (default: 20)
        - page: page number (default: 1)
        - search: search string to filter scenarios by name
        """
        try:
            user_organization = get_request_organization(request)

            if not user_organization:
                return self.gm.not_found("Organization not found for the user.")

            # Get query parameters
            search_query = request.query_params.get("search", "").strip()
            try:
                limit = _positive_int_param(request.query_params, "limit", 20)
                page = _positive_int_param(request.query_params, "page", 1)
            except ValueError as e:
                return self.gm.bad_request(str(e))

            # Get scenarios
            scenarios = limit_to_readable_workspace(
                Scenarios.objects.filter(
                    organization=user_organization,
                    deleted=False,
                ),
                request,
                organization=user_organization,
            ).order_by("-created_at")

            # Apply search filter
            if search_query:
                scenarios = scenarios.filter(name__icontains=search_query)

            # Pagination
            total_count = scenarios.count()
            offset = (page - 1) * limit
            scenarios = scenarios[offset : offset + limit]

            # Serialize with minimal fields for selection
            scenarios_data = [
                {
                    "id": str(s.id),
                    "name": s.name,
                    "description": s.description,
                    "scenario_type": s.scenario_type,
                    "dataset_id": str(s.dataset_id) if s.dataset_id else None,
                    "created_at": s.created_at.isoformat(),
                }
                for s in scenarios
            ]

            return self.gm.success_response(
                {
                    "count": total_count,
                    "page": page,
                    "limit": limit,
                    "results": scenarios_data,
                }
            )

        except Exception as e:
            logger.exception("Error listing scenarios", error=str(e))
            return self.gm.internal_server_error_response("Failed to list scenarios")
