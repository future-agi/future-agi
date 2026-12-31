from rest_framework import serializers

from model_hub.models.choices import (
    EXCLUDED_SCENARIO_SOURCES,
    DataTypeChoices,
)
from model_hub.utils.workspace_scope import request_organization
from simulate.models import Scenarios
from simulate.serializers.requests.query_params import (
    MAX_JSON_ARRAY_QUERY_ITEMS,
    parse_json_array_query_param,
    parse_uuid_query_item,
)
from simulate.utils.script_url import script_url_error
from tracer.serializers.filters import StrictInputSerializer

SCENARIO_ROWS_MAX = 20000


def validate_usable_persona_ids(request, value):
    """Refuse persona ids that are not built-in or usable by this request.

    Shared by every serializer that accepts persona ids. The message is fixed
    and never echoes the ids.
    """
    if not value:
        return value
    if not request:
        raise serializers.ValidationError("Request context is required.")
    from simulate.views.persona import accessible_persona_queryset

    wanted = set(value)
    found = set(
        accessible_persona_queryset(request)
        .filter(id__in=wanted, deleted=False)
        .values_list("id", flat=True)
    )
    if wanted - found:
        raise serializers.ValidationError("Persona not found or not accessible.")
    return value


class ColumnDefinitionSerializer(StrictInputSerializer):
    """Typed column definition — replaces DictField() in scenario create/add-columns."""

    name = serializers.CharField(max_length=50)
    data_type = serializers.ChoiceField(choices=DataTypeChoices.get_choices())
    description = serializers.CharField(max_length=200)

    def validate_name(self, value):
        if not value.strip():
            raise serializers.ValidationError(
                "Column name cannot be empty or just whitespace."
            )
        return value.strip()

    def validate_description(self, value):
        if not value.strip():
            raise serializers.ValidationError(
                "Column description cannot be empty or just whitespace."
            )
        return value.strip()


class ScenarioFilterSerializer(serializers.Serializer):
    """Validates GET /scenarios/ query parameters."""

    search = serializers.CharField(required=False, allow_blank=True, default="")
    agent_definition_id = serializers.UUIDField(required=False, allow_null=True)
    agent_type = serializers.CharField(required=False, allow_null=True)
    page = serializers.IntegerField(required=False, default=1, min_value=1)
    limit = serializers.IntegerField(required=False, min_value=1)


class ScenarioMultiDatasetFilterSerializer(serializers.Serializer):
    """Validates GET /scenarios/get-columns/ query parameter.

    Phase 0.3: replaces raw json.loads() in ScenariosListView.get_multi_datasets_column_configs().
    """

    scenarios = serializers.CharField(
        required=True, help_text="JSON array of scenario UUIDs"
    )

    def validate_scenarios(self, value):
        return parse_json_array_query_param(
            value,
            allow_empty=True,
            max_items=MAX_JSON_ARRAY_QUERY_ITEMS,
            item_validator=parse_uuid_query_item,
            invalid_json_message="Must be a valid JSON array of scenario UUIDs.",
            not_array_message="Must be a JSON array.",
            too_many_message=(
                f"Cannot specify more than {MAX_JSON_ARRAY_QUERY_ITEMS} scenario IDs."
            ),
        )


class ScenarioCreateRequestSerializer(serializers.Serializer):
    """Request serializer for POST /scenarios/create/.

    Incorporates Phase 0 validations (0.1.1 – 0.1.3) that previously lived in the view.
    """

    name = serializers.CharField(max_length=255)
    description = serializers.CharField(required=False, allow_blank=True)
    dataset_id = serializers.UUIDField(required=False)
    selected_column_ids = serializers.ListField(
        child=serializers.UUIDField(),
        required=False,
        allow_empty=True,
        help_text=(
            "Optional list of source dataset column IDs to import when kind is "
            "'dataset'. If omitted, all eligible columns are imported."
        ),
    )
    kind = serializers.ChoiceField(
        choices=Scenarios.ScenarioTypes.choices,
        required=False,
        default=Scenarios.ScenarioTypes.DATASET,
    )
    script_url = serializers.URLField(required=False, allow_null=True)
    agent_definition_id = serializers.UUIDField(required=False)
    agent_definition_version_id = serializers.UUIDField(required=False, allow_null=True)
    custom_instruction = serializers.CharField(required=False, allow_blank=True)
    no_of_rows = serializers.IntegerField(
        required=False, default=20, min_value=10, max_value=SCENARIO_ROWS_MAX
    )
    generate_graph = serializers.BooleanField(required=False, default=False)
    graph = serializers.JSONField(required=False, allow_null=True)
    source_type = serializers.ChoiceField(
        choices=Scenarios.SourceTypes.choices,
        required=False,
        default=Scenarios.SourceTypes.AGENT_DEFINITION,
    )
    prompt_template_id = serializers.UUIDField(required=False, allow_null=True)
    prompt_version_id = serializers.UUIDField(required=False, allow_null=True)
    add_persona_automatically = serializers.BooleanField(required=False, default=False)
    personas = serializers.ListField(
        child=serializers.UUIDField(),
        required=False,
        allow_empty=True,
    )
    custom_columns = serializers.ListField(
        child=ColumnDefinitionSerializer(),
        required=False,
        allow_empty=True,
        max_length=10,
    )
    agent_name = serializers.CharField(max_length=255, required=False)
    agent_prompt = serializers.CharField(required=False, allow_blank=True)
    voice_provider = serializers.CharField(
        max_length=100, required=False, default="elevenlabs"
    )
    voice_name = serializers.CharField(
        max_length=100, required=False, default="marissa"
    )
    model = serializers.CharField(max_length=100, required=False, default="gpt-4o")
    llm_temperature = serializers.FloatField(required=False, default=0.7)
    initial_message = serializers.CharField(required=False, allow_blank=True)
    max_call_duration_in_minutes = serializers.IntegerField(required=False, default=30)
    interrupt_sensitivity = serializers.FloatField(required=False, default=0.5)
    conversation_speed = serializers.FloatField(required=False, default=1.0)
    finished_speaking_sensitivity = serializers.FloatField(required=False, default=0.5)
    initial_message_delay = serializers.IntegerField(required=False, default=0)

    @classmethod
    def _no_of_rows_min(cls) -> int:
        """Single source of truth for the dataset-rows floor.

        Mirrors the ``no_of_rows.min_value`` so the Import-Dataset path and the
        Workflow-Builder path stay in lockstep.
        """
        return cls().fields["no_of_rows"].min_value

    def validate_name(self, value):
        if not value.strip():
            raise serializers.ValidationError(
                "Name cannot be empty or just whitespace."
            )
        return value.strip()

    def validate_script_url(self, value):
        """Refuse a URL the script fetch would never load: not http(s), with a
        user name or password, naming a private or internal host as written,
        or naming our upload bucket other than as an upload of the caller's
        organization. The fetch checks the resolved address again every time."""
        if value is None:
            return value
        request = self.context.get("request")
        organization = request_organization(request) if request is not None else None
        problem = script_url_error(value, getattr(organization, "id", None))
        if problem:
            raise serializers.ValidationError(problem)
        return value

    def validate_personas(self, value):
        """Accept only built-in personas and ones the caller may use."""
        return validate_usable_persona_ids(self.context.get("request"), value)

    def validate_dataset_id(self, value):
        if not value:
            return value
        request = self.context.get("request")
        if not request:
            raise serializers.ValidationError("Request context is required.")
        from model_hub.models.develop_dataset import Dataset

        organization = request_organization(request)
        if organization is None:
            raise serializers.ValidationError("Dataset not found or not accessible.")
        try:
            Dataset.objects.get(
                id=value,
                deleted=False,
                organization=organization,
            )
            return value
        except Dataset.DoesNotExist as e:
            raise serializers.ValidationError(
                "Dataset not found or not accessible."
            ) from e

    def validate_agent_definition_id(self, value):
        if not value:
            return value
        request = self.context.get("request")
        if not request:
            raise serializers.ValidationError("Request context is required.")
        from simulate.models import AgentDefinition

        organization = request_organization(request)
        if organization is None:
            raise serializers.ValidationError(
                "Agent definition not found or not accessible."
            )
        try:
            AgentDefinition.objects.get(
                id=value,
                deleted=False,
                organization=organization,
            )
            return value
        except AgentDefinition.DoesNotExist as e:
            raise serializers.ValidationError(
                "Agent definition not found or not accessible."
            ) from e

    def validate_prompt_template_id(self, value):
        if not value:
            return value
        request = self.context.get("request")
        if not request:
            raise serializers.ValidationError("Request context is required.")
        from model_hub.models.run_prompt import PromptTemplate

        organization = request_organization(request)
        if organization is None:
            raise serializers.ValidationError(
                "Prompt template not found or not accessible."
            )
        try:
            filters = {
                "id": value,
                "deleted": False,
                "organization": organization,
            }
            request_workspace = getattr(request, "workspace", None) or getattr(
                request.user, "workspace", None
            )
            if request_workspace:
                filters["workspace"] = request_workspace
            PromptTemplate.objects.get(**filters)
            return value
        except PromptTemplate.DoesNotExist as e:
            raise serializers.ValidationError(
                "Prompt template not found or not accessible."
            ) from e

    def validate_prompt_version_id(self, value):
        if not value:
            return value
        request = self.context.get("request")
        if not request:
            raise serializers.ValidationError("Request context is required.")
        from model_hub.models.run_prompt import PromptVersion

        organization = request_organization(request)
        if organization is None:
            raise serializers.ValidationError(
                "Prompt version not found or not accessible."
            )
        try:
            filters = {
                "id": value,
                "deleted": False,
                "original_template__organization": organization,
            }
            request_workspace = getattr(request, "workspace", None) or getattr(
                request.user, "workspace", None
            )
            if request_workspace:
                filters["original_template__workspace"] = request_workspace
            PromptVersion.objects.get(**filters)
            return value
        except PromptVersion.DoesNotExist as e:
            raise serializers.ValidationError(
                "Prompt version not found or not accessible."
            ) from e

    def _validate_agent_version(self, data):
        """Accept only a version of the chosen agent in the caller's organization."""
        version_id = data.get("agent_definition_version_id")
        if not version_id:
            return
        request = self.context.get("request")
        if not request:
            raise serializers.ValidationError("Request context is required.")
        from simulate.models import AgentVersion

        agent_definition_id = data.get("agent_definition_id")
        organization = request_organization(request)
        if (
            organization is None
            or not agent_definition_id
            or not AgentVersion.objects.filter(
                id=version_id,
                agent_definition_id=agent_definition_id,
                deleted=False,
                organization=organization,
            ).exists()
        ):
            raise serializers.ValidationError(
                {
                    "agent_definition_version_id": (
                        "Agent version not found or not accessible."
                    )
                }
            )

    def validate(self, data):
        """Cross-field validation — absorbs Phase 0 checks 0.1.1 – 0.1.3."""
        kind = data.get("kind", Scenarios.ScenarioTypes.DATASET)
        source_type = data.get("source_type", Scenarios.SourceTypes.AGENT_DEFINITION)

        # Basic kind-level requirements
        if kind == Scenarios.ScenarioTypes.DATASET and not data.get("dataset_id"):
            raise serializers.ValidationError(
                {"dataset_id": "dataset_id is required for dataset kind."}
            )

        if kind == Scenarios.ScenarioTypes.SCRIPT and not data.get("script_url"):
            raise serializers.ValidationError(
                {"script_url": "script_url is required for script kind."}
            )

        if source_type == Scenarios.SourceTypes.AGENT_DEFINITION and not data.get(
            "agent_definition_id"
        ):
            raise serializers.ValidationError(
                {
                    "agent_definition_id": (
                        "agent_definition_id is required for agent_definition source type."
                    )
                }
            )

        self._validate_agent_version(data)

        if kind == Scenarios.ScenarioTypes.GRAPH:
            if not data.get("generate_graph") and not data.get("graph"):
                raise serializers.ValidationError(
                    "Either generate_graph=True with agent_definition_id or graph data is required for graph kind."
                )
            if data.get("generate_graph"):
                if source_type != Scenarios.SourceTypes.PROMPT and not data.get(
                    "agent_definition_id"
                ):
                    raise serializers.ValidationError(
                        "agent_definition_id or prompt_template_id is required when generate_graph=True."
                    )

        # Prompt source type requirements
        if source_type == Scenarios.SourceTypes.PROMPT:
            if not data.get("prompt_template_id"):
                raise serializers.ValidationError(
                    {
                        "prompt_template_id": "prompt_template_id is required for prompt source type."
                    }
                )
            if not data.get("prompt_version_id"):
                raise serializers.ValidationError(
                    {
                        "prompt_version_id": "prompt_version_id is required for prompt source type."
                    }
                )
            from model_hub.models.run_prompt import PromptVersion

            try:
                prompt_version = PromptVersion.objects.get(
                    id=data.get("prompt_version_id"), deleted=False
                )
                if prompt_version.original_template_id != data.get(
                    "prompt_template_id"
                ):
                    raise serializers.ValidationError(
                        "Prompt version does not belong to the specified prompt template."
                    )
            except PromptVersion.DoesNotExist:
                pass  # Already caught in validate_prompt_version_id

        # Phase 0.1.1 — duplicate custom column names (script/graph)
        if kind in (Scenarios.ScenarioTypes.SCRIPT, Scenarios.ScenarioTypes.GRAPH):
            custom_columns = data.get("custom_columns", [])
            if custom_columns:
                names = [col["name"] for col in custom_columns]
                duplicates = {n for n in names if names.count(n) > 1}
                if duplicates:
                    raise serializers.ValidationError(
                        {
                            "custom_columns": f"Duplicate column name(s): {', '.join(duplicates)}"
                        }
                    )

        # Phase 0.1.2 + 0.1.3 — persona column type + duplicate DB column names (dataset)
        if kind == Scenarios.ScenarioTypes.DATASET and data.get("dataset_id"):
            request = self.context.get("request")
            from model_hub.models.develop_dataset import Column, Dataset, Row
            from model_hub.services.dataset_row_state import shown_rows

            organization = (
                request_organization(request) if request is not None else None
            )
            if organization is None:
                return data
            try:
                source_dataset = Dataset.objects.get(
                    id=data["dataset_id"],
                    deleted=False,
                    organization=organization,
                )
            except Dataset.DoesNotExist:
                # Already validated in validate_dataset_id; skip DB checks
                return data

            min_rows = ScenarioCreateRequestSerializer._no_of_rows_min()
            # The scenario copies these rows: archived ones are left out.
            row_count = shown_rows(
                Row.objects.filter(dataset=source_dataset, deleted=False)
            ).count()
            if row_count < min_rows:
                raise serializers.ValidationError(
                    {
                        "dataset_id": (
                            f"Source dataset must have at least {min_rows} rows "
                            f"to create a scenario (found {row_count})."
                        )
                    }
                )

            source_cols = Column.objects.filter(
                dataset=source_dataset, deleted=False
            ).exclude(source__in=EXCLUDED_SCENARIO_SOURCES)

            selected_column_ids = data.get("selected_column_ids")
            if selected_column_ids is not None:
                deduped_ids = list(dict.fromkeys(selected_column_ids))
                if not deduped_ids:
                    raise serializers.ValidationError(
                        {
                            "selected_column_ids": (
                                "Select at least one column to import."
                            )
                        }
                    )
                eligible_ids = set(source_cols.values_list("id", flat=True))
                invalid_ids = [cid for cid in deduped_ids if cid not in eligible_ids]
                if invalid_ids:
                    raise serializers.ValidationError(
                        {
                            "selected_column_ids": (
                                "One or more selected columns do not belong to "
                                "the source dataset."
                            )
                        }
                    )
                effective_cols = source_cols.filter(id__in=deduped_ids)
                data["selected_column_ids"] = [str(cid) for cid in deduped_ids]
            else:
                effective_cols = source_cols

            # 0.1.2 — persona column data type
            persona_col = effective_cols.filter(name="persona").first()
            if persona_col and persona_col.data_type != DataTypeChoices.PERSONA.value:
                raise serializers.ValidationError(
                    {
                        "dataset_id": (
                            f"Invalid data type for 'persona' column. "
                            f"Expected '{DataTypeChoices.PERSONA.value}', "
                            f"found '{persona_col.data_type}'."
                        )
                    }
                )

            # 0.1.3 — duplicate column names in source dataset
            col_names = [c.name for c in effective_cols]
            dupes = {n for n in col_names if col_names.count(n) > 1}
            if dupes:
                raise serializers.ValidationError(
                    {
                        "dataset_id": f"Source dataset contains duplicate column name(s): {', '.join(dupes)}"
                    }
                )

        return data


class ScenarioEditRequestSerializer(serializers.Serializer):
    """Request serializer for PUT /scenarios/{scenario_id}/edit/."""

    name = serializers.CharField(max_length=255, required=False, allow_blank=True)
    description = serializers.CharField(required=False, allow_blank=True)
    graph = serializers.JSONField(required=False, allow_null=True)
    prompt = serializers.CharField(required=False, allow_blank=True)

    def validate_name(self, value):
        if not value.strip():
            raise serializers.ValidationError(
                "Name cannot be empty or just whitespace."
            )
        return value.strip()


class ScenarioEditPromptsRequestSerializer(serializers.Serializer):
    """Request serializer for PUT /scenarios/{scenario_id}/prompts/."""

    prompts = serializers.CharField(max_length=10000)


class ScenarioAddRowsRequestSerializer(serializers.Serializer):
    """Request serializer for POST /scenarios/{scenario_id}/add-rows/."""

    num_rows = serializers.IntegerField(
        min_value=10,
        max_value=SCENARIO_ROWS_MAX,
        help_text=(
            "Number of rows to generate for the dataset scenario "
            f"(minimum 10, maximum {SCENARIO_ROWS_MAX})."
        ),
    )
    description = serializers.CharField(required=False, allow_blank=True)

    def validate_num_rows(self, value):
        if value < 10:
            raise serializers.ValidationError("Number of rows must be at least 10.")
        if value > SCENARIO_ROWS_MAX:
            raise serializers.ValidationError(
                f"Number of rows cannot exceed {SCENARIO_ROWS_MAX}."
            )
        return value


class ScenarioAddColumnsRequestSerializer(StrictInputSerializer):
    """Request serializer for POST /scenarios/{scenario_id}/add-columns/.

    Incorporates Phase 0 validations (0.2.1 – 0.2.2) that previously lived in the view.
    """

    # Use many=True so drf-yasg renders this as a proper array-of-objects schema.
    # ListField(child=Serializer()) causes drf-yasg to hoist child fields to the top level.
    columns = ColumnDefinitionSerializer(many=True, required=True)

    def validate_columns(self, value):
        """min_length=1, max_length=10 (replaces allow_empty=False / max_length on ListField)."""
        if not value:
            raise serializers.ValidationError("At least one column is required.")
        if len(value) > 10:
            raise serializers.ValidationError(
                "Cannot add more than 10 columns at once."
            )
        return value

    def validate(self, data):
        """Phase 0.2.1 — duplicate names in request; Phase 0.2.2 — already exists in DB."""
        columns = data.get("columns", [])

        # 0.2.1 — duplicates within the request payload
        names = [col["name"] for col in columns]
        duplicates = {n for n in names if names.count(n) > 1}
        if duplicates:
            raise serializers.ValidationError(
                {"columns": f"Duplicate column name(s): {', '.join(duplicates)}"}
            )

        # 0.2.2 — names already present in the scenario's dataset
        scenario = self.context.get("scenario")
        if scenario and scenario.dataset:
            from model_hub.models.develop_dataset import Column

            existing = set(
                Column.objects.filter(
                    dataset=scenario.dataset, deleted=False
                ).values_list("name", flat=True)
            )
            for col in columns:
                if col["name"] in existing:
                    raise serializers.ValidationError(
                        {
                            "columns": f"Column '{col['name']}' already exists in the dataset."
                        }
                    )

        return data
