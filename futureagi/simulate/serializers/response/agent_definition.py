from django.conf import settings
from drf_yasg.utils import swagger_serializer_method
from rest_framework import serializers

from agentcc.services.credential_manager import mask_key
from simulate.models import AgentDefinition, AgentVersion
from simulate.selectors.agent_epoch_constraints import read_epoch_constraints
from simulate.serializers.agent_epoch_constraints import (
    AgentEpochConstraintsSerializer,
    AgentMustPassSummarySerializer,
)
from simulate.serializers.harness_environment import (
    HarnessRunSummarySerializer,
    RunEnvironmentRefSerializer,
)
from simulate.serializers.websocket_fields import (
    WebsocketHeadersField,
    WebsocketUrlField,
)
from simulate.services.agent_definition import (
    has_vapi_public_key as _has_vapi_public_key,
)
from tfc.permissions.utils import cached_is_read_only_user
from tfc.utils.api_serializers import ApiErrorWithDetailsResponseSerializer

MASKED_CREDENTIAL_VALUE = "********"


class AgentDefinitionResponseSerializer(serializers.ModelSerializer):
    """
    Response serializer for AgentDefinition detail endpoints.
    Used by: create, edit, restore, detail responses.
    All fields are read-only — this is a pure output contract.
    """

    livekit_url = serializers.SerializerMethodField()
    livekit_api_key = serializers.SerializerMethodField()
    livekit_agent_name = serializers.SerializerMethodField()
    livekit_config_json = serializers.SerializerMethodField()
    livekit_max_concurrency = serializers.SerializerMethodField()
    api_key = serializers.SerializerMethodField()
    has_vapi_public_key = serializers.SerializerMethodField()
    websocket_url = WebsocketUrlField(
        read_only=True,
        allow_null=True,
        help_text="WebSocket URL for real-time communication with the agent",
    )
    websocket_headers = WebsocketHeadersField(
        read_only=True,
        allow_null=True,
        help_text="Headers to be sent to the websocket server",
    )
    epoch_constraints = serializers.SerializerMethodField()

    class Meta:
        model = AgentDefinition
        fields = [
            "id",
            "agent_name",
            "agent_type",
            "contact_number",
            "inbound",
            "target_speaks_first",
            "description",
            "assistant_id",
            "provider",
            "language",
            "languages",
            "authentication_method",
            "websocket_url",
            "websocket_headers",
            "workspace",
            "knowledge_base",
            "organization",
            "api_key",
            "observability_provider",
            "created_at",
            "updated_at",
            "model",
            "model_details",
            "livekit_url",
            "livekit_api_key",
            "livekit_agent_name",
            "livekit_config_json",
            "livekit_max_concurrency",
            "has_vapi_public_key",
            "epoch_constraints",
        ]
        read_only_fields = fields

    @staticmethod
    def _get_latest_creds(obj):
        """Get ProviderCredentials from the active or latest version."""
        prefetched_versions = getattr(obj, "_prefetched_versions", None)
        if prefetched_versions is None:
            active_version = obj.active_version
            latest_version = obj.latest_version
        else:
            active_version = next(
                (
                    version
                    for version in prefetched_versions
                    if version.status == AgentVersion.StatusChoices.ACTIVE
                ),
                None,
            )
            latest_version = prefetched_versions[0] if prefetched_versions else None
        version = active_version or latest_version
        if not version:
            return None
        try:
            return version.credentials
        except AgentVersion.credentials.RelatedObjectDoesNotExist:
            pass
        # Active version may exist without credentials (e.g. legacy data
        # with multiple active versions). Fall back to latest version.
        fallback = latest_version
        if fallback and fallback.pk != version.pk:
            try:
                return fallback.credentials
            except AgentVersion.credentials.RelatedObjectDoesNotExist:
                pass
        return None

    @staticmethod
    def _get_livekit_creds(obj):
        creds = AgentDefinitionResponseSerializer._get_latest_creds(obj)
        if not creds or creds.provider_type != "livekit":
            return None
        return creds

    def get_livekit_url(self, obj):
        creds = self._get_livekit_creds(obj)
        return creds.server_url if creds else ""

    def get_livekit_api_key(self, obj):
        if cached_is_read_only_user(self.context):
            return ""
        creds = self._get_livekit_creds(obj)
        return self._get_masked_api_key(creds)

    def get_livekit_agent_name(self, obj):
        creds = self._get_livekit_creds(obj)
        return creds.agent_name if creds else ""

    def get_livekit_config_json(self, obj):
        creds = self._get_livekit_creds(obj)
        return creds.config_json if creds else None

    def get_livekit_max_concurrency(self, obj):
        creds = self._get_livekit_creds(obj)
        return (
            creds.max_concurrency if creds else settings.DEFAULT_LIVEKIT_MAX_CONCURRENCY
        )

    def get_api_key(self, obj):
        if cached_is_read_only_user(self.context):
            return ""
        creds = self._get_latest_creds(obj)
        if creds and creds.provider_type != "livekit":
            return self._get_masked_api_key(creds)
        if creds and creds.provider_type == "livekit":
            return ""
        return mask_key(obj.api_key or "")

    def get_has_vapi_public_key(self, obj) -> bool:
        return bool(_has_vapi_public_key(self._get_latest_creds(obj)))

    @staticmethod
    def _get_masked_api_key(creds):
        if not creds or not creds.api_key:
            return ""
        try:
            return creds.get_masked_api_key()
        except ValueError:
            return MASKED_CREDENTIAL_VALUE

    @swagger_serializer_method(serializer_or_field=AgentEpochConstraintsSerializer)
    def get_epoch_constraints(self, obj):
        return read_epoch_constraints(obj).model_dump(mode="json")


class AgentDefinitionCreateResponseSerializer(serializers.Serializer):
    """
    Response serializer for POST /agent-definitions/create/.
    Shape: {"message": "...", "agent": {...}, "exists": bool}
    """

    message = serializers.CharField(read_only=True)
    agent = AgentDefinitionResponseSerializer(read_only=True)
    exists = serializers.BooleanField(read_only=True)
    connection_check = serializers.JSONField(
        read_only=True,
        required=False,
        help_text=(
            "Only with check_connection: the two-turn session continuity result "
            "(passed, method, transport, turns) and the capability report (start, "
            "one_turn, multi_turn, streaming, cancel). Nothing is saved."
        ),
    )


class AgentDefinitionEditResponseSerializer(serializers.Serializer):
    """
    Response serializer for PUT /agent-definitions/{id}/edit/.
    Shape: {"message": "...", "agent": {...}}
    """

    message = serializers.CharField(read_only=True)
    agent = AgentDefinitionResponseSerializer(read_only=True)


class ObserveProjectRefSerializer(serializers.Serializer):
    id = serializers.UUIDField()
    name = serializers.CharField()


class ObserveProjectDetailRefSerializer(ObserveProjectRefSerializer):
    has_traces = serializers.BooleanField(read_only=True, allow_null=True)


class ProductionProjectLinkedAgentSerializer(serializers.Serializer):
    id = serializers.UUIDField(read_only=True)
    name = serializers.CharField(read_only=True)


class ProductionProjectConflictResponseSerializer(
    ApiErrorWithDetailsResponseSerializer
):
    linked_agent = ProductionProjectLinkedAgentSerializer(
        required=False, allow_null=True, read_only=True
    )
    active_poller = serializers.BooleanField(required=False, read_only=True)


class AgentFoundCheckSerializer(serializers.Serializer):
    """Whether what the first reading found still waits to be confirmed, and when
    it was."""

    required = serializers.BooleanField()  # type: ignore[assignment]  # the API field is named required, as Field's own
    done_at = serializers.DateTimeField(allow_null=True)


class AgentTracingSetupSerializer(serializers.Serializer):
    """Detected runtime and repository permission hints for setting up tracing."""

    entry = serializers.CharField(read_only=True, allow_null=True)
    instrumentor_packages = serializers.ListField(
        child=serializers.CharField(), read_only=True
    )
    github_write_access = serializers.BooleanField(read_only=True)
    github_app_configured = serializers.BooleanField(read_only=True)


class AgentDefinitionListResponseSerializer(serializers.ModelSerializer):
    """
    Response serializer for one item in GET /agent-definitions/ (list).
    Includes latest_version and latest_version_id computed fields.
    All fields are read-only.
    """

    latest_version = serializers.SerializerMethodField()
    latest_version_id = serializers.SerializerMethodField()
    agent_kind = serializers.CharField(
        source="_agent_kind", allow_null=True, read_only=True
    )
    source = serializers.CharField(source="_source", allow_null=True, read_only=True)
    version_count = serializers.IntegerField(source="_version_count", read_only=True)
    environment_count = serializers.IntegerField(
        source="_environment_count", read_only=True
    )
    tested_by_environment = serializers.BooleanField(
        source="_tested_by_environment", read_only=True
    )
    managed_by_environment = serializers.BooleanField(
        source="_managed_by_environment", read_only=True
    )
    environments = serializers.SerializerMethodField()
    websocket_url = WebsocketUrlField(
        read_only=True,
        allow_null=True,
        help_text="WebSocket URL for real-time communication with the agent",
    )
    websocket_headers = WebsocketHeadersField(
        read_only=True,
        allow_null=True,
        help_text="Headers to be sent to the websocket server",
    )
    observe_project = serializers.SerializerMethodField()

    class Meta:
        model = AgentDefinition
        fields = [
            "id",
            "agent_name",
            "agent_type",
            "contact_number",
            "inbound",
            "target_speaks_first",
            "description",
            "assistant_id",
            "provider",
            "language",
            "languages",
            "websocket_url",
            "websocket_headers",
            "workspace",
            "knowledge_base",
            "organization",
            "created_at",
            "updated_at",
            "latest_version",
            "latest_version_id",
            "model_details",
            "model",
            "agent_kind",
            "source",
            "version_count",
            "environment_count",
            "tested_by_environment",
            "managed_by_environment",
            "environments",
            "observe_project",
        ]
        read_only_fields = fields

    @swagger_serializer_method(
        serializer_or_field=RunEnvironmentRefSerializer(many=True)
    )
    def get_environments(self, obj) -> list[dict[str, str]]:
        return self.context.get("environments", {}).get(obj.id, [])

    @swagger_serializer_method(
        serializer_or_field=ObserveProjectRefSerializer(allow_null=True)
    )
    def get_observe_project(self, obj) -> dict[str, str] | None:
        from simulate.services.agent_overview import observe_project

        return observe_project(obj, getattr(obj, "_agent_kind", None))

    @swagger_serializer_method(
        serializer_or_field=serializers.IntegerField(allow_null=True)
    )
    def get_latest_version(self, obj):
        """Get the latest version number for the agent."""
        if hasattr(obj, "_latest_version"):
            return obj._latest_version
        version = obj.latest_version
        return version.version_number if version else None

    @swagger_serializer_method(
        serializer_or_field=serializers.UUIDField(allow_null=True)
    )
    def get_latest_version_id(self, obj):
        """Get the latest version id for the agent."""
        if hasattr(obj, "_latest_version_id"):
            return obj._latest_version_id
        version = obj.latest_version
        return version.id if version else None


class AgentDefinitionOptionResponseSerializer(serializers.ModelSerializer):
    """One item in GET /agent-definitions/?view=options."""

    class Meta:
        model = AgentDefinition
        fields = ["id", "agent_name"]
        read_only_fields = fields


class AgentDefinitionListPaginatedResponseSerializer(serializers.Serializer):
    """ExtendedPageNumberPagination envelope for agent-definition lists."""

    count = serializers.IntegerField()
    next = serializers.URLField(allow_null=True)
    previous = serializers.URLField(allow_null=True)
    total_pages = serializers.IntegerField()
    current_page = serializers.IntegerField()
    results = AgentDefinitionListResponseSerializer(many=True)


class AgentDefinitionDetailResponseSerializer(AgentDefinitionResponseSerializer):
    """
    Response serializer for GET /agent-definitions/{id}/.
    Shape: {**agent_data, "versions": [...], "active_version": {...}, "version_count": N}
    """

    versions = serializers.ListField(read_only=True)
    active_version = serializers.DictField(read_only=True, allow_null=True)
    version_count = serializers.IntegerField(read_only=True)
    agent_kind = serializers.CharField(read_only=True, allow_null=True)
    source = serializers.CharField(read_only=True, allow_null=True)
    environment_count = serializers.IntegerField(read_only=True)
    tested_by_environment = serializers.BooleanField(read_only=True)
    observability_enabled = serializers.BooleanField(read_only=True)
    observe_project = ObserveProjectDetailRefSerializer(read_only=True, allow_null=True)
    connected = serializers.BooleanField(read_only=True)
    managed_by = RunEnvironmentRefSerializer(read_only=True, allow_null=True)
    managed_by_environment = serializers.BooleanField(read_only=True)
    found_check = AgentFoundCheckSerializer(read_only=True)
    source_checked_at = serializers.DateTimeField(read_only=True, allow_null=True)
    source_check_interval_seconds = serializers.IntegerField(
        read_only=True, allow_null=True
    )
    must_pass_summary = AgentMustPassSummarySerializer(read_only=True, allow_null=True)
    tracing_setup = AgentTracingSetupSerializer(read_only=True)

    class Meta(AgentDefinitionResponseSerializer.Meta):
        fields = [
            *AgentDefinitionResponseSerializer.Meta.fields,
            "versions",
            "active_version",
            "version_count",
            "agent_kind",
            "source",
            "environment_count",
            "tested_by_environment",
            "observability_enabled",
            "observe_project",
            "connected",
            "managed_by",
            "managed_by_environment",
            "found_check",
            "source_checked_at",
            "source_check_interval_seconds",
            "must_pass_summary",
            "tracing_setup",
        ]
        read_only_fields = fields


class AgentRunsResponseSerializer(serializers.Serializer):
    results = HarnessRunSummarySerializer(many=True, read_only=True)


class AgentDefinitionBulkDeleteResponseSerializer(serializers.Serializer):
    """
    Response serializer for DELETE /agent-definitions/ (bulk delete).
    Shape: {"message": "...", "agents_updated": N, "versions_updated": N,
    "skipped_agent_ids": [...]}; an agent still used by an environment is
    skipped and keeps its versions.
    """

    message = serializers.CharField(read_only=True)
    agents_updated = serializers.IntegerField(read_only=True)
    versions_updated = serializers.IntegerField(read_only=True)
    skipped_agent_ids = serializers.ListField(
        child=serializers.UUIDField(), read_only=True
    )


class AgentDefinitionDeleteResponseSerializer(serializers.Serializer):
    """
    Response serializer for DELETE /agent-definitions/{id}/delete/.
    Shape: {"message": "..."}
    """

    message = serializers.CharField(read_only=True)


class FetchAssistantResponseSerializer(serializers.Serializer):
    """
    Response serializer for POST fetch_assistant_from_provider.
    Inner shape (wrapped by _gm.success_response):
    {name, assistant_id, prompt, provider, commit_message}
    """

    name = serializers.CharField(read_only=True, allow_null=True)
    assistant_id = serializers.CharField(read_only=True)
    prompt = serializers.CharField(read_only=True, allow_null=True)
    provider = serializers.CharField(read_only=True)
    commit_message = serializers.CharField(read_only=True, allow_null=True)
