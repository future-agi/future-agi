from rest_framework import serializers

from simulate.models import AgentDefinition
from simulate.models.run_test import RunTest
from simulate.models.scenarios import Scenarios
from simulate.serializers.requests.scenarios import SCENARIO_ROWS_MAX
from tracer.models.project import Project
from tracer.models.replay_session import ReplaySession, ReplayType
from tracer.serializers.filters import session_bounded_filter_list_field
from tracer.utils.workspace_scope import project_queryset_for_request

STALE_SELECT_ALL_MESSAGE = (
    "This page is out of date. Reload it and select the sessions again."
)


class AgentDefinitionNestedSerializer(serializers.ModelSerializer):
    """Nested serializer for agent definition in replay session responses."""

    version_name = serializers.SerializerMethodField()

    class Meta:
        model = AgentDefinition
        fields = [
            "id",
            "agent_name",
            "agent_type",
            "description",
            "version_name",
        ]

    def get_version_name(self, obj):
        """Get the version name from the latest version."""
        version = obj.latest_version
        return version.version_name if version else None


class ScenarioNestedSerializer(serializers.ModelSerializer):
    """Nested serializer for scenario in replay session responses."""

    class Meta:
        model = Scenarios
        fields = [
            "id",
            "name",
            "status",
            "description",
        ]


class RunTestNestedSerializer(serializers.ModelSerializer):
    """Nested serializer for run test in replay session responses."""

    class Meta:
        model = RunTest
        fields = [
            "id",
            "name",
            "description",
        ]


class ReplaySessionSerializer(serializers.ModelSerializer):
    """Serializer for retrieving replay session with nested related data."""

    agent_definition = AgentDefinitionNestedSerializer(read_only=True)
    scenario = ScenarioNestedSerializer(read_only=True)
    run_test = RunTestNestedSerializer(read_only=True)

    class Meta:
        model = ReplaySession
        fields = [
            "id",
            "project",
            "replay_type",
            "ids",
            "select_all",
            "current_step",
            "agent_definition",
            "scenario",
            "run_test",
        ]
        read_only_fields = [
            "id",
            "current_step",
            "agent_definition",
            "scenario",
            "run_test",
        ]


class ReplaySessionResponseSerializer(serializers.ModelSerializer):
    """Lightweight serializer for create/generate-scenario responses with just IDs."""

    agent_definition_id = serializers.UUIDField(
        source="agent_definition.id", read_only=True, allow_null=True
    )
    agent_definition_latest_version_id = serializers.SerializerMethodField()
    scenario_id = serializers.UUIDField(
        source="scenario.id", read_only=True, allow_null=True
    )
    run_test_id = serializers.UUIDField(
        source="run_test.id", read_only=True, allow_null=True
    )
    selected_count = serializers.SerializerMethodField()

    class Meta:
        model = ReplaySession
        fields = [
            "id",
            "project",
            "replay_type",
            "ids",
            "select_all",
            "current_step",
            "agent_definition_id",
            "agent_definition_latest_version_id",
            "scenario_id",
            "run_test_id",
            "selected_count",
        ]

    def get_agent_definition_latest_version_id(self, obj):
        """Get the latest version ID from the agent definition."""
        if obj.agent_definition:
            latest_version = obj.agent_definition.latest_version
            return latest_version.id if latest_version else None
        return None

    def get_selected_count(self, obj: ReplaySession) -> int | None:
        """How many sessions/traces the replay reads; unknown for a legacy
        select-all row, whose ids are the rows left out."""
        if obj.select_all:
            return None
        return len(obj.ids or [])


class ReplaySessionSuggestionsSerializer(serializers.Serializer):
    """The agent and scenario names a new replay session suggests."""

    agent_name = serializers.CharField()
    agent_description = serializers.CharField(allow_blank=True)
    agent_type = serializers.CharField()
    scenario_name = serializers.CharField()
    version_name = serializers.CharField(allow_null=True)
    original_voice_config = serializers.DictField(required=False, allow_null=True)
    agent_editable = serializers.BooleanField(required=False)


class CreateReplaySessionResponseSerializer(ReplaySessionResponseSerializer):
    """The create response: the session plus its agent suggestions."""

    exists = serializers.BooleanField()
    suggestions = ReplaySessionSuggestionsSerializer()

    class Meta(ReplaySessionResponseSerializer.Meta):
        fields = [*ReplaySessionResponseSerializer.Meta.fields, "exists", "suggestions"]


class ReplaySessionListSerializer(serializers.ModelSerializer):
    """Lightweight serializer for listing replay sessions."""

    project_name = serializers.CharField(source="project.name", read_only=True)

    class Meta:
        model = ReplaySession
        fields = [
            "id",
            "project",
            "project_name",
            "replay_type",
            "current_step",
            "created_at",
        ]


class CreateReplaySessionSerializer(serializers.Serializer):
    """Serializer for creating a new replay session."""

    project_id = serializers.UUIDField(required=True)
    replay_type = serializers.ChoiceField(
        choices=ReplayType.choices,
        default=ReplayType.SESSION,
    )
    ids = serializers.ListField(
        child=serializers.UUIDField(),
        required=False,
        default=list,
        help_text=(
            "The picked ids; with select_all, the rows left out of the selection."
        ),
    )
    select_all = serializers.BooleanField(default=False)
    # The sessions grid's own filter rules, so a replay takes what the grid does.
    filters = session_bounded_filter_list_field(required=False)

    def validate(self, attrs):
        """Validate that either ids or select_all is provided."""
        ids = attrs.get("ids", [])
        select_all = attrs.get("select_all", False)

        if not ids and not select_all:
            raise serializers.ValidationError(
                "Either 'ids' must be provided or 'select_all' must be True."
            )
        session_select_all = (
            select_all and attrs.get("replay_type") == ReplayType.SESSION
        )
        if "filters" in attrs and not session_select_all:
            raise serializers.ValidationError(
                {"filters": "Filters apply only to a session select_all."}
            )
        # A session select-all is the grid's filtered set; without the filters
        # it would be the whole project.
        if session_select_all and "filters" not in attrs:
            raise serializers.ValidationError(STALE_SELECT_ALL_MESSAGE)

        return attrs

    def validate_project_id(self, value):
        """Validate project exists and belongs to user's organization. Cache project instance."""
        request = self.context.get("request")
        if not request:
            return value

        try:
            project = project_queryset_for_request(request).get(id=value)
            # Cache project instance in context for use in view
            self.context["project"] = project
        except Project.DoesNotExist:
            raise serializers.ValidationError("Project not found.")

        return value


class GenerateScenarioSerializer(serializers.Serializer):
    """Serializer for generate-scenario action."""

    agent_name = serializers.CharField(max_length=255, required=True)
    agent_description = serializers.CharField(
        required=False, allow_blank=True, default=""
    )
    scenario_name = serializers.CharField(max_length=255, required=True)
    agent_type = serializers.ChoiceField(
        choices=["text", "voice"],
        default="text",
    )
    no_of_rows = serializers.IntegerField(
        default=20, min_value=1, max_value=SCENARIO_ROWS_MAX
    )
    personas = serializers.ListField(
        child=serializers.UUIDField(),
        required=False,
        default=list,
    )
    custom_columns = serializers.ListField(
        child=serializers.DictField(),
        required=False,
        default=list,
    )
    graph = serializers.DictField(required=False, allow_null=True)
    generate_graph = serializers.BooleanField(default=True)

    def validate_personas(self, value):
        """Accept only built-in personas and ones the caller may use."""
        from simulate.serializers.requests.scenarios import (
            validate_usable_persona_ids,
        )

        return validate_usable_persona_ids(self.context.get("request"), value)

    def validate_custom_columns(self, value):
        """Validate custom columns don't have duplicate names."""
        if not value:
            return value

        column_names = [col.get("name") for col in value if col.get("name")]
        seen = set()
        duplicates = set()

        for name in column_names:
            if name in seen:
                duplicates.add(name)
            seen.add(name)

        if duplicates:
            raise serializers.ValidationError(
                f"Duplicate column names found: {', '.join(duplicates)}"
            )

        return value
