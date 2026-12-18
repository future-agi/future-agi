"""
Request serializers for the run_test module.

These serializers validate inbound request payloads for run-test endpoints.
They are the single source of truth for what fields are accepted on POST/PATCH
requests and what query parameters are valid on GET requests.

Internal/Temporal code should continue to import from
``simulate.serializers.run_test`` directly.
"""

import uuid
from decimal import Decimal
from typing import Any

from rest_framework import serializers

from simulate.models import AgentDefinition, RunTest, Scenarios, SimulateEvalConfig
from simulate.models.run_policy import MAX_RUN_CREDITS
from simulate.serializers.requests.run_test_evals import EvalConfigDefinitionSerializer
from simulate.utils.scenario_ownership import (
    SCENARIOS_NOT_IN_RUN_TEST,
    all_attached_to_run_test,
)
from tracer.serializers.filters import StrictInputSerializer
from tracer.utils.workspace_scope import get_request_organization


class RunTestFilterSerializer(StrictInputSerializer):
    """
    Validates GET /run-tests/ query parameters.
    """

    search = serializers.CharField(required=False, allow_blank=True, default="")
    simulation_type = serializers.ChoiceField(
        choices=[("", ""), *RunTest.SourceTypes.choices],
        required=False,
        allow_blank=True,
        default="",
    )
    agent_type = serializers.ChoiceField(
        choices=AgentDefinition.AgentTypeChoices.choices,
        required=False,
        help_text="Filter by agent type. Text includes prompt simulations.",
    )
    prompt_template_id = serializers.UUIDField(required=False, allow_null=True)
    page = serializers.IntegerField(
        required=False, default=1, min_value=1, max_value=100
    )
    limit = serializers.IntegerField(required=False, min_value=1, max_value=100)
    summary = serializers.BooleanField(
        required=False,
        default=False,
        help_text=(
            "Return the bounded list-card representation instead of the full "
            "nested run-test detail payload."
        ),
    )

    def validate(self, attrs: dict[str, Any]) -> dict[str, Any]:
        if self.initial_data.get("agent_type") == "":
            raise serializers.ValidationError({"agent_type": "Choose voice or text."})
        return attrs


class PromptSimulationListQuerySerializer(StrictInputSerializer):
    """Validates GET prompt-template simulation list query parameters."""

    version_id = serializers.UUIDField(required=False)
    page = serializers.IntegerField(
        required=False, default=1, min_value=1, max_value=100
    )
    limit = serializers.IntegerField(
        required=False, default=10, min_value=1, max_value=100
    )


class CreateRunTestSerializer(StrictInputSerializer):
    """Serializer for creating a new RunTest"""

    name = serializers.CharField(max_length=255)
    description = serializers.CharField(allow_blank=True, required=False)
    agent_definition_id = serializers.UUIDField()
    scenario_ids = serializers.ListField(
        child=serializers.UUIDField(), allow_empty=False
    )
    dataset_row_ids = serializers.ListField(
        child=serializers.CharField(max_length=255), allow_empty=True, required=False
    )
    eval_config_ids = serializers.ListField(
        child=serializers.UUIDField(), allow_empty=True, required=False, default=list
    )
    evaluations_config = serializers.ListField(
        child=EvalConfigDefinitionSerializer(),
        allow_empty=True,
        required=False,
        default=list,
        help_text="Evaluation configurations to create",
    )
    enable_tool_evaluation = serializers.BooleanField(
        required=False,
        default=False,
        help_text="Enable automatic tool evaluation for this test run",
    )
    replay_session_id = serializers.UUIDField(
        required=False,
        allow_null=True,
        help_text="Optional replay session ID to mark as completed after run test creation",
    )
    agent_version = serializers.UUIDField(
        required=False,
        allow_null=True,
        help_text="Optional agent version to bind to this test run",
    )

    def validate_agent_definition_id(self, value):
        """Validate that the agent definition exists"""
        organization = get_request_organization(self.context["request"])
        if not AgentDefinition.objects.filter(
            id=value, organization=organization
        ).exists():
            raise serializers.ValidationError("Agent definition not found.")
        return value

    def validate_scenario_ids(self, value):
        """Validate that all scenario IDs exist"""
        organization = get_request_organization(self.context["request"])
        existing_ids = set(
            Scenarios.objects.filter(
                id__in=value, organization=organization
            ).values_list("id", flat=True)
        )
        invalid_ids = set(value) - existing_ids
        if invalid_ids:
            raise serializers.ValidationError(f"Scenarios not found: {invalid_ids}")
        return value

    def validate_eval_config_ids(self, value):
        """Validate that all evaluation config IDs exist"""
        if not value:
            return []

        valid_uuids = []
        for item in value:
            try:
                uuid.UUID(str(item))
                valid_uuids.append(item)
            except (ValueError, AttributeError):
                continue

        if not valid_uuids:
            return []

        organization = get_request_organization(self.context["request"])
        existing_ids = set(
            SimulateEvalConfig.objects.filter(
                id__in=valid_uuids, run_test__organization=organization
            ).values_list("id", flat=True)
        )
        return list(existing_ids)


class UpdateRunTestSerializer(StrictInputSerializer):
    """Serializer for updating a RunTest (PATCH)"""

    name = serializers.CharField(max_length=255, required=False)
    description = serializers.CharField(allow_blank=True, required=False)
    agent_definition_id = serializers.UUIDField(required=False)
    scenario_ids = serializers.ListField(
        child=serializers.UUIDField(), allow_empty=False, required=False
    )
    dataset_row_ids = serializers.ListField(
        child=serializers.CharField(max_length=255), allow_empty=True, required=False
    )
    eval_config_ids = serializers.ListField(
        child=serializers.UUIDField(), allow_empty=True, required=False
    )


class RunTestComponentsUpdateSerializer(StrictInputSerializer):
    """Serializer for updating run-test component references."""

    agent_definition_id = serializers.UUIDField(required=False)
    version = serializers.UUIDField(required=False)
    simulator_agent_id = serializers.UUIDField(required=False)
    scenarios = serializers.ListField(
        child=serializers.UUIDField(), allow_empty=True, required=False
    )
    enable_tool_evaluation = serializers.BooleanField(required=False)


class ExecuteRunTestSerializer(StrictInputSerializer):
    """Serializer for POST /run-tests/{run_test_id}/execute/.

    ``scenario_ids`` may name only live scenarios of the caller's organization
    (and, through the ``Scenarios.objects`` manager, the caller's workspace)
    that the run test includes. Any other id is refused with one fixed
    error, see ``simulate.utils.scenario_ownership``. The check needs
    ``request`` and ``run_test_id`` in the serializer context.
    """

    scenario_ids = serializers.ListField(
        child=serializers.UUIDField(), allow_empty=True, required=False, default=list
    )
    simulator_id = serializers.UUIDField(required=False, allow_null=True)
    select_all = serializers.BooleanField(required=False, default=False)
    # Per-run credit limit at list rates; defaults to the workspace maximum when omitted.
    max_credits = serializers.DecimalField(
        max_digits=12,
        decimal_places=2,
        coerce_to_string=False,
        min_value=Decimal("0.01"),
        max_value=Decimal(str(MAX_RUN_CREDITS)),
        required=False,
        allow_null=True,
    )

    def validate_scenario_ids(self, value):
        if not value:
            # Nothing named: the view runs every scenario the run test includes.
            return value

        from simulate.views.scoping import run_test_workspace_filter

        request = self.context.get("request")
        resolver_kwargs = (
            getattr(getattr(request, "resolver_match", None), "kwargs", None) or {}
        )
        run_test_id = self.context.get("run_test_id") or resolver_kwargs.get(
            "run_test_id"
        )
        organization = (
            get_request_organization(request) if request is not None else None
        )
        if organization is None or run_test_id is None:
            raise serializers.ValidationError(SCENARIOS_NOT_IN_RUN_TEST)

        run_test_visible = (
            RunTest.objects.filter(
                run_test_workspace_filter(request),
                id=run_test_id,
                organization=organization,
                deleted=False,
            )
            .values_list("id", flat=True)
            .first()
        )
        if run_test_visible is None:
            # The view looks the run test up with these same filters and answers
            # "Run test not found" before anything runs, as it does when no
            # scenario_ids are sent. It also re-checks the selection itself.
            return value

        if not all_attached_to_run_test(
            value, organization=organization, run_test_id=run_test_id
        ):
            raise serializers.ValidationError(SCENARIOS_NOT_IN_RUN_TEST)
        return value


class PromptSimulationCreateFieldsSerializer(StrictInputSerializer):
    """Shared body fields for prompt-based simulation creation."""

    name = serializers.CharField(max_length=255)
    description = serializers.CharField(allow_blank=True, required=False)
    prompt_version_id = serializers.CharField(
        max_length=255, help_text="Prompt version ID (UUID) or template_version string"
    )
    scenario_ids = serializers.ListField(
        child=serializers.UUIDField(), allow_empty=False
    )
    dataset_row_ids = serializers.ListField(
        child=serializers.CharField(max_length=255), allow_empty=True, required=False
    )
    evaluations_config = serializers.ListField(
        child=EvalConfigDefinitionSerializer(),
        allow_empty=True,
        required=False,
        default=list,
        help_text="Evaluation configurations to create",
    )
    enable_tool_evaluation = serializers.BooleanField(
        required=False,
        default=False,
        help_text="Enable automatic tool evaluation for this simulation run",
    )


class CreatePromptSimulationRequestSerializer(PromptSimulationCreateFieldsSerializer):
    """Public request body for creating a prompt-based simulation run."""

    class Meta:
        ref_name = "CreatePromptSimulationRequest"


class CreatePromptSimulationSerializer(PromptSimulationCreateFieldsSerializer):
    """Internal serializer for validating path-owned prompt simulation data."""

    prompt_template_id = serializers.UUIDField(
        help_text="Prompt template to use as the agent source"
    )

    def validate_prompt_template_id(self, value):
        """Validate that the prompt template exists"""
        from model_hub.models.run_prompt import PromptTemplate

        organization = get_request_organization(self.context["request"])
        if not PromptTemplate.objects.filter(
            id=value, organization=organization, deleted=False
        ).exists():
            raise serializers.ValidationError("Prompt template not found.")
        return value

    def validate_prompt_version_id(self, value):
        """
        Store the raw value — actual validation happens in validate() with
        cross-field context. This allows us to use prompt_template_id to
        find the correct version.
        """
        return value

    def validate_scenario_ids(self, value):
        """Validate that all scenario IDs exist"""
        organization = get_request_organization(self.context["request"])
        existing_ids = set(
            Scenarios.objects.filter(
                id__in=value, organization=organization
            ).values_list("id", flat=True)
        )
        invalid_ids = set(value) - existing_ids
        if invalid_ids:
            raise serializers.ValidationError(f"Scenarios not found: {invalid_ids}")
        return value

    def validate(self, data):
        """Cross-field validation — resolve prompt_version_id to actual UUID"""
        import uuid as uuid_module

        from model_hub.models.run_prompt import PromptVersion

        prompt_template_id = data.get("prompt_template_id")
        prompt_version_id = data.get("prompt_version_id")
        prompt_version = None

        # Strategy 1: Try as UUID first
        try:
            version_uuid = uuid_module.UUID(str(prompt_version_id))
            prompt_version = PromptVersion.objects.filter(
                id=version_uuid,
                original_template_id=prompt_template_id,
                deleted=False,
            ).first()
        except (ValueError, AttributeError):
            pass

        # Strategy 2: Try as template_version string (e.g. 'v1')
        if not prompt_version:
            prompt_version = PromptVersion.objects.filter(
                template_version=prompt_version_id,
                original_template_id=prompt_template_id,
                deleted=False,
            ).first()

        if not prompt_version:
            raise serializers.ValidationError(
                {
                    "prompt_version_id": (
                        f"Prompt version '{prompt_version_id}' not found for this template."
                    )
                }
            )

        data["prompt_version_id"] = str(prompt_version.id)
        return data
