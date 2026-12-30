from typing import Any, cast

import structlog
from drf_yasg.utils import swagger_serializer_method
from rest_framework import serializers

from agentcc.services.credential_manager import mask_key
from simulate.constants.agent_reading import GatewayFailureKind
from simulate.models import AgentVersion
from simulate.serializers.harness_environment import HarnessEnvironmentWorkerSerializer
from simulate.services.agent_definition import (
    has_vapi_public_key,
    resolve_api_key_for_version,
)
from simulate.services.agent_setup import agent_summary
from tfc.permissions.utils import cached_is_read_only_user
from tracer.services.observability_switch import snapshot_as_shown

logger = structlog.get_logger(__name__)

# The non-secret facts a code version's source carries; anything else the
# runtime recorded (installation ids, access hints) stays server-side.
SOURCE_FACTS = ("repository", "ref", "commit_sha", "subfolder", "archive_artifact_id")


def _is_latest(obj, context):
    if "latest_version_id" not in context:
        return obj.is_latest
    return obj.id == context["latest_version_id"]


class AgentVersionSourceSerializer(serializers.Serializer):
    kind = serializers.CharField()
    repository = serializers.CharField(required=False)
    ref = serializers.CharField(required=False)
    commit_sha = serializers.CharField(required=False)
    subfolder = serializers.CharField(required=False)
    archive_artifact_id = serializers.CharField(required=False)


class AgentVersionCheckFailureSerializer(serializers.Serializer):
    code = serializers.CharField()
    message = serializers.CharField(allow_blank=True)
    retryable = serializers.BooleanField()
    missing = serializers.ListField(child=serializers.CharField(), required=False)
    invalid = serializers.ListField(child=serializers.CharField(), required=False)
    files = serializers.ListField(child=serializers.CharField(), required=False)
    calls = serializers.IntegerField(required=False)
    limit = serializers.IntegerField(required=False)
    provider_failure = serializers.ChoiceField(
        choices=(
            GatewayFailureKind.PROVIDER_BUSY.value,
            GatewayFailureKind.PROVIDER_REFUSED.value,
            GatewayFailureKind.GATEWAY_DENIED.value,
        ),
        required=False,
    )


class AgentVersionSkillSelectorResponseSerializer(serializers.Serializer):
    label = serializers.CharField(required=False, read_only=True)  # type: ignore[assignment]
    version_id = serializers.UUIDField(required=False, read_only=True)


class AgentVersionLibrarySkillSerializer(serializers.Serializer):
    """One resolved library skill attached to an agent version."""

    id = serializers.UUIDField(read_only=True)
    skill_id = serializers.UUIDField(read_only=True)
    skill_name = serializers.CharField(read_only=True)
    skill_description = serializers.CharField(read_only=True, allow_blank=True)
    selector = AgentVersionSkillSelectorResponseSerializer(read_only=True)
    selector_kind = serializers.ChoiceField(
        choices=("label", "version"), read_only=True
    )
    label = serializers.CharField(read_only=True, allow_null=True)  # type: ignore[assignment]
    resolved_version_id = serializers.UUIDField(read_only=True, allow_null=True)
    resolved_version_number = serializers.IntegerField(read_only=True, allow_null=True)
    display = serializers.CharField(read_only=True)
    attached_at = serializers.DateTimeField(read_only=True)


class AgentVersionReadingEnvironmentSerializer(serializers.Serializer):
    id = serializers.CharField(read_only=True, allow_null=True)
    name = serializers.CharField(read_only=True, allow_null=True)


class VersionCheckFields(serializers.Serializer):
    """Where a version's check stands, from the side rows and environment counts
    in the serializer's context (``version_list_context``)."""

    origin = serializers.SerializerMethodField()
    preflight_status = serializers.SerializerMethodField()
    check_step = serializers.SerializerMethodField()
    check_failure = serializers.SerializerMethodField()
    check_started_at = serializers.SerializerMethodField()
    environments_count = serializers.SerializerMethodField()
    reading_environment = serializers.SerializerMethodField()
    no_code_changes_from = serializers.SerializerMethodField()
    can_settle_connector = serializers.SerializerMethodField()

    def _runtime(self, obj):
        return (self.context.get("runtimes") or {}).get(obj.id)

    @swagger_serializer_method(
        serializer_or_field=serializers.CharField(allow_null=True)
    )
    def get_origin(self, obj) -> str | None:
        runtime = self._runtime(obj)
        return (runtime.trigger or None) if runtime is not None else None

    @swagger_serializer_method(
        serializer_or_field=serializers.CharField(allow_null=True)
    )
    def get_preflight_status(self, obj) -> str | None:
        runtime = self._runtime(obj)
        return runtime.preflight_status if runtime is not None else None

    @swagger_serializer_method(
        serializer_or_field=serializers.DateTimeField(allow_null=True)
    )
    def get_check_started_at(self, obj) -> str | None:
        runtime = self._runtime(obj)
        started = runtime.check_started_at if runtime is not None else None
        return started.isoformat() if started is not None else None

    @swagger_serializer_method(
        serializer_or_field=serializers.ChoiceField(
            choices=("snapshot", "reading", "check"), allow_null=True
        )
    )
    def get_check_step(self, obj) -> str | None:
        """Where a pending check stands: storing the code, reading the agent, or checking its credentials."""
        from simulate.services.agent_version_steps import check_step

        return check_step(self._runtime(obj))

    @swagger_serializer_method(
        serializer_or_field=AgentVersionCheckFailureSerializer(allow_null=True)
    )
    def get_check_failure(self, obj) -> dict | None:
        """Why a failed check failed, when the version carries a reason."""
        from simulate.services.agent_version_steps import check_failure

        return check_failure(self._runtime(obj))

    @swagger_serializer_method(
        serializer_or_field=serializers.IntegerField(allow_null=True)
    )
    def get_no_code_changes_from(self, obj) -> int | None:
        runtime = self._runtime(obj)
        found = (
            (runtime.agent_payload or {}).get("no_code_changes_from")
            if runtime
            else None
        )
        return (
            int(found)
            if isinstance(found, int) and not isinstance(found, bool)
            else None
        )

    def get_environments_count(self, obj) -> int:
        return int((self.context.get("environments_count") or {}).get(obj.id, 0))

    @swagger_serializer_method(
        serializer_or_field=AgentVersionReadingEnvironmentSerializer(allow_null=True)
    )
    def get_reading_environment(self, obj) -> dict | None:
        """The environment still reading this version; nothing is built from it until the read finishes."""
        return (self.context.get("reading_environments") or {}).get(str(obj.id))

    def get_can_settle_connector(self, obj) -> bool:
        """Whether a passed auto-connector version can settle its voice provider via retry."""
        return bool((self.context.get("can_settle_connector") or {}).get(obj.id, False))


class AgentVersionResponseSerializer(VersionCheckFields, serializers.ModelSerializer):
    """
    Response serializer for AgentVersion detail endpoints.
    Used by: create, activate, restore, detail responses.
    All fields are read-only — this is a pure output contract.
    """

    is_active = serializers.ReadOnlyField()
    is_latest = serializers.SerializerMethodField()
    version_name_display = serializers.SerializerMethodField()
    status_display = serializers.CharField(source="get_status_display", read_only=True)
    agent_kind = serializers.SerializerMethodField()
    api_key = serializers.SerializerMethodField()
    source = serializers.SerializerMethodField()  # type: ignore[assignment]  # the API field is named source, as Field's own
    library_skills = serializers.SerializerMethodField()

    class Meta:
        model = AgentVersion
        fields = [
            "id",
            "version_number",
            "version_name",
            "version_name_display",
            "status",
            "status_display",
            "score",
            "test_count",
            "pass_rate",
            "description",
            "commit_message",
            "release_notes",
            "agent_definition",
            "organization",
            "configuration_snapshot",
            "is_active",
            "is_latest",
            "agent_kind",
            "api_key",
            "source",
            "library_skills",
            "origin",
            "preflight_status",
            "check_step",
            "check_failure",
            "check_started_at",
            "environments_count",
            "reading_environment",
            "no_code_changes_from",
            "can_settle_connector",
            "created_at",
            "updated_at",
        ]
        read_only_fields = fields

    def to_representation(self, instance):
        """Ensure configuration_snapshot is JSON-safe by stringifying UUIDs."""
        data = super().to_representation(instance)
        snapshot = data.get("configuration_snapshot")
        if isinstance(snapshot, dict):
            for key in ["organization", "knowledge_base", "workspace", "id"]:
                if key in snapshot and snapshot[key] is not None:
                    snapshot[key] = str(snapshot[key])
        snapshot = snapshot_as_shown(snapshot, instance.agent_definition)
        data["configuration_snapshot"] = snapshot
        try:
            creds = instance.credentials
            # The persisted snapshot omits secrets, so the edit form's LiveKit
            # key/secret fields render blank. Surface display-only masked
            # values here (never persisted) so the form shows a credential is
            # set; a masked value round-trips untouched via ``_apply_secrets``.
            if (
                isinstance(snapshot, dict)
                and creds.provider_type == "livekit"
                and not cached_is_read_only_user(self.context)
            ):
                snapshot = {**snapshot}
                snapshot["livekit_api_key"] = (
                    creds.get_masked_api_key() if creds.api_key else ""
                )
                snapshot["livekit_api_secret"] = creds.get_masked_api_secret()
                data["configuration_snapshot"] = snapshot
            # Display-only, never persisted: whether a Vapi public key is saved.
            # The key itself is never returned.
            if isinstance(snapshot, dict) and creds.provider_type == "vapi":
                snapshot = {**snapshot}
                snapshot["has_vapi_public_key"] = has_vapi_public_key(creds)
                data["configuration_snapshot"] = snapshot
        except AgentVersion.credentials.RelatedObjectDoesNotExist:
            pass
        return data

    @swagger_serializer_method(serializer_or_field=serializers.ReadOnlyField())
    def get_is_latest(self, obj):
        return _is_latest(obj, self.context)

    def get_version_name_display(self, obj):
        """Get formatted version name for display."""
        if obj.version_name:
            return obj.version_name
        return f"v{obj.version_number}"

    @swagger_serializer_method(
        serializer_or_field=serializers.CharField(allow_null=True)
    )
    def get_agent_kind(self, obj) -> str | None:
        try:
            return agent_summary(obj.agent_definition_id).kind
        except Exception:
            logger.warning(
                "agent_kind_unavailable",
                agent_version_id=str(obj.id),
                exc_info=True,
            )
            return None

    @swagger_serializer_method(
        serializer_or_field=serializers.CharField(allow_null=True)
    )
    def get_api_key(self, obj) -> str | None:
        if cached_is_read_only_user(self.context):
            return None
        api_key = resolve_api_key_for_version(obj)
        return mask_key(api_key) if api_key else None

    @swagger_serializer_method(
        serializer_or_field=AgentVersionSourceSerializer(allow_null=True)
    )
    def get_source(self, obj) -> dict | None:
        """Where a versioned agent was read from; null for a version without a runtime."""
        try:
            runtime = obj.harness_runtime
        except AgentVersion.harness_runtime.RelatedObjectDoesNotExist:
            return None
        facts = runtime.source or {}
        return {
            "kind": runtime.source_kind,
            **{name: facts[name] for name in SOURCE_FACTS if facts.get(name)},
        }

    @swagger_serializer_method(
        serializer_or_field=AgentVersionLibrarySkillSerializer(many=True)
    )
    def get_library_skills(self, obj) -> list[dict[str, Any]]:
        by_version = self.context.get("library_skills")
        if by_version is not None:
            return cast(
                list[dict[str, Any]],
                AgentVersionLibrarySkillSerializer(
                    by_version.get(obj.id, []), many=True
                ).data,
            )
        from simulate.services.agent_skills import resolve_version_skills

        return cast(
            list[dict[str, Any]],
            AgentVersionLibrarySkillSerializer(
                resolve_version_skills([obj]).get(obj.id, []), many=True
            ).data,
        )


class AgentVersionListResponseSerializer(
    VersionCheckFields, serializers.ModelSerializer
):
    """
    Response serializer for GET /agent-definitions/{id}/versions/ (list).
    Simplified fields for list view. All fields are read-only.
    """

    version_name_display = serializers.SerializerMethodField()
    status_display = serializers.CharField(source="get_status_display", read_only=True)
    is_active = serializers.ReadOnlyField()
    is_latest = serializers.SerializerMethodField()
    in_production = serializers.BooleanField(source="is_active", read_only=True)
    source = serializers.SerializerMethodField()  # type: ignore[assignment]  # the API field is named source, as Field's own
    library_skills = serializers.SerializerMethodField()

    class Meta:
        model = AgentVersion
        fields = [
            "id",
            "version_number",
            "version_name",
            "version_name_display",
            "status",
            "status_display",
            "score",
            "test_count",
            "pass_rate",
            "description",
            "commit_message",
            "is_active",
            "is_latest",
            "in_production",
            "origin",
            "preflight_status",
            "check_step",
            "check_failure",
            "check_started_at",
            "environments_count",
            "reading_environment",
            "no_code_changes_from",
            "can_settle_connector",
            "source",
            "library_skills",
            "created_at",
        ]
        read_only_fields = fields

    @swagger_serializer_method(serializer_or_field=serializers.ReadOnlyField())
    def get_is_latest(self, obj):
        return _is_latest(obj, self.context)

    def get_version_name_display(self, obj):
        """Get formatted version name for display."""
        if obj.version_name:
            return obj.version_name
        return f"v{obj.version_number}"

    @swagger_serializer_method(
        serializer_or_field=AgentVersionSourceSerializer(allow_null=True)
    )
    def get_source(self, obj) -> dict | None:
        runtime = self._runtime(obj)
        if runtime is None or not runtime.source_kind:
            return None
        facts = {
            name: value
            for name, value in (runtime.source or {}).items()
            if name in SOURCE_FACTS and value
        }
        return {"kind": str(runtime.source_kind), **facts}

    @swagger_serializer_method(
        serializer_or_field=AgentVersionLibrarySkillSerializer(many=True)
    )
    def get_library_skills(self, obj) -> list[dict[str, Any]]:
        by_version = self.context.get("library_skills")
        if by_version is not None:
            return cast(
                list[dict[str, Any]],
                AgentVersionLibrarySkillSerializer(
                    by_version.get(obj.id, []), many=True
                ).data,
            )
        from simulate.services.agent_skills import resolve_version_skills

        return cast(
            list[dict[str, Any]],
            AgentVersionLibrarySkillSerializer(
                resolve_version_skills([obj]).get(obj.id, []), many=True
            ).data,
        )


class AgentVersionCreateResponseSerializer(serializers.Serializer):
    """
    Response serializer for POST /agent-definitions/{id}/versions/create/.
    Shape: {"message": "...", "version": {...}}
    """

    message = serializers.CharField(read_only=True)
    version = AgentVersionResponseSerializer(read_only=True)


class AgentVersionActivateResponseSerializer(serializers.Serializer):
    """
    Response serializer for POST /agent-definitions/{id}/versions/{id}/activate/.
    Shape: {"message": "...", "version": {...}}
    """

    message = serializers.CharField(read_only=True)
    version = AgentVersionResponseSerializer(read_only=True)


class AgentVersionRestoreResponseSerializer(serializers.Serializer):
    """
    Response serializer for POST /agent-definitions/{id}/versions/{id}/restore/.
    Shape: {"message": "...", "agent": {...}, "version": {...}}
    """

    message = serializers.CharField(read_only=True)
    agent = serializers.DictField(read_only=True)
    version = AgentVersionResponseSerializer(read_only=True)


class AgentVersionDetailResponseSerializer(AgentVersionResponseSerializer):
    """The version detail, with the workers its newest built environment declares (Agent > Definition > Participants)."""

    participants = serializers.SerializerMethodField()
    chat_transport = serializers.SerializerMethodField(
        help_text="How a chat endpoint is talked to; null for any other agent."
    )

    class Meta(AgentVersionResponseSerializer.Meta):
        fields = [
            *AgentVersionResponseSerializer.Meta.fields,
            "participants",
            "chat_transport",
        ]
        read_only_fields = fields

    @swagger_serializer_method(
        serializer_or_field=HarnessEnvironmentWorkerSerializer(many=True)
    )
    def get_participants(self, obj):
        # Imported here: the environment service reaches this module back through the run results.
        from simulate.services.harness_environment import version_participants

        return version_participants(obj)

    @swagger_serializer_method(
        serializer_or_field=serializers.ChoiceField(
            choices=("http", "sse", "websocket", "process"), allow_null=True
        )
    )
    def get_chat_transport(self, obj) -> str | None:
        from simulate.services.connected_agent_config import chat_transport_of
        from simulate.services.harness_releases import chat_endpoint_config

        config = chat_endpoint_config(obj)
        return chat_transport_of(config) if config else None


class AgentVersionChangeResponseSerializer(serializers.Serializer):
    """The version a change made, or the one already standing for that content."""

    version = AgentVersionResponseSerializer(read_only=True)
    created = serializers.BooleanField(read_only=True)
    up_to_date = serializers.BooleanField(read_only=True)
    # Names the reading lists as required that the version has no value for: a
    # build and a run each warn of them.
    missing_required_names = serializers.ListField(
        child=serializers.CharField(), read_only=True
    )
    missing_required_choices = serializers.ListField(
        child=serializers.ListField(child=serializers.CharField()), read_only=True
    )
    # For a values change: how many environments that follow production keep their
    # values until they are rebuilt, because nothing can be prepared for them here.
    followers_to_rebuild = serializers.IntegerField(read_only=True)


class AgentValueNameSerializer(serializers.Serializer):
    name = serializers.CharField(read_only=True)
    # The reading lists it as a value the agent needs.
    required = serializers.BooleanField(read_only=True)  # type: ignore[assignment]  # the API field is named required, as Field's own
    # The test environment makes this value itself; a value of the user's is refused.
    made_by_environment = serializers.BooleanField(read_only=True)
    # A voice provider's key this agent is reached with: changed, never removed.
    provider_key = serializers.BooleanField(read_only=True)


class AgentVersionValuesResponseSerializer(serializers.Serializer):
    """A version's value names; never a value."""

    names = AgentValueNameSerializer(many=True, read_only=True)
    missing_required_names = serializers.ListField(
        child=serializers.CharField(), read_only=True
    )
    required_choices = serializers.ListField(
        child=serializers.ListField(child=serializers.CharField()), read_only=True
    )
    missing_required_choices = serializers.ListField(
        child=serializers.ListField(child=serializers.CharField()), read_only=True
    )
    made_by_environment = serializers.ListField(
        child=serializers.CharField(), read_only=True
    )


class AgentVersionProductionResponseSerializer(serializers.Serializer):
    version = AgentVersionResponseSerializer(read_only=True)
    moved_environment_ids = serializers.ListField(
        child=serializers.CharField(), read_only=True
    )


class AgentVersionActionResponseSerializer(serializers.Serializer):
    message = serializers.CharField(read_only=True)


class AgentToolSignatureSerializer(serializers.Serializer):
    arguments = serializers.ListField(child=serializers.CharField(), read_only=True)
    required = serializers.ListField(child=serializers.CharField(), read_only=True)  # type: ignore[assignment]  # the API field is named required, as Field's own
    kind = serializers.CharField(read_only=True, allow_null=True)


class AgentVersionToolChangeSerializer(serializers.Serializer):
    name = serializers.CharField(read_only=True)
    before = AgentToolSignatureSerializer(read_only=True)
    after = AgentToolSignatureSerializer(read_only=True)


class AgentVersionCompatibilityResponseSerializer(serializers.Serializer):
    """How a version fits the world an environment was built from."""

    environment_id = serializers.CharField(read_only=True)
    version_id = serializers.CharField(read_only=True)
    status = serializers.ChoiceField(
        choices=(
            "clean",
            "new_tool",
            "tool_removed_or_changed",
            "new_rule",
            "unmeasured",
        ),
        read_only=True,
    )
    base = serializers.CharField(read_only=True, allow_null=True)
    reason = serializers.CharField(read_only=True, required=False)
    same_version = serializers.BooleanField(read_only=True, required=False)
    tools_added = serializers.ListField(
        child=serializers.CharField(), read_only=True, required=False
    )
    tools_removed = serializers.ListField(
        child=serializers.CharField(), read_only=True, required=False
    )
    tools_changed = AgentVersionToolChangeSerializer(
        many=True, read_only=True, required=False
    )
    services_added = serializers.ListField(
        child=serializers.CharField(), read_only=True, required=False
    )
    rules_added = serializers.ListField(
        child=serializers.CharField(), read_only=True, required=False
    )
    prompt_changed = serializers.BooleanField(read_only=True, required=False)
    model_changed = serializers.BooleanField(read_only=True, required=False)


class AgentBuildPreflightCheckSerializer(serializers.Serializer):
    name = serializers.CharField(read_only=True)
    status = serializers.ChoiceField(
        choices=("ok", "warning", "pending", "in_progress", "blocked"),
        read_only=True,
    )
    message = serializers.CharField(read_only=True)


class AgentBuildPreflightResponseSerializer(serializers.Serializer):
    """Whether an environment can be built from the agent, and from which version."""

    ok = serializers.BooleanField(read_only=True)
    version_id = serializers.CharField(read_only=True, allow_null=True)
    checks = AgentBuildPreflightCheckSerializer(many=True, read_only=True)
    invalid = serializers.ListField(
        child=serializers.CharField(), read_only=True, required=False
    )
    missing = serializers.ListField(
        child=serializers.CharField(), read_only=True, required=False
    )
    credential_files = serializers.ListField(
        child=serializers.CharField(), read_only=True, required=False
    )


class AgentCodeEntrySerializer(serializers.Serializer):
    path = serializers.CharField(read_only=True)
    size = serializers.IntegerField(read_only=True)
    kind = serializers.ChoiceField(
        choices=("text", "binary", "too_large"), read_only=True
    )


class AgentCodeTreeResponseSerializer(serializers.Serializer):
    """Every file of a version's code, relative to the archive root."""

    subfolder = serializers.CharField(read_only=True, allow_blank=True)
    files = AgentCodeEntrySerializer(many=True, read_only=True)
    truncated = serializers.BooleanField(read_only=True)


class AgentCodeFileResponseSerializer(serializers.Serializer):
    """One file of a version's code; content only for text under the cap."""

    path = serializers.CharField(read_only=True)
    size = serializers.IntegerField(read_only=True)
    kind = serializers.ChoiceField(
        choices=("text", "binary", "too_large"), read_only=True
    )
    language = serializers.CharField(read_only=True)
    content = serializers.CharField(read_only=True, required=False, allow_blank=True)


class AgentCodeChangeSerializer(serializers.Serializer):
    path = serializers.CharField(read_only=True)
    status = serializers.ChoiceField(
        choices=("added", "removed", "modified"), read_only=True
    )


class AgentCodeCompareFileSerializer(serializers.Serializer):
    path = serializers.CharField(read_only=True)
    previous_path = serializers.CharField(read_only=True, allow_null=True)
    status = serializers.ChoiceField(
        choices=("added", "removed", "modified", "renamed"), read_only=True
    )
    kind = serializers.ChoiceField(
        choices=("text", "binary", "too_large"), read_only=True
    )
    additions = serializers.IntegerField(read_only=True, allow_null=True)
    deletions = serializers.IntegerField(read_only=True, allow_null=True)
    collapsed = serializers.BooleanField(read_only=True)


class AgentCodeCompareResponseSerializer(serializers.Serializer):
    version = serializers.CharField(read_only=True)
    against = serializers.CharField(read_only=True, allow_null=True)
    unavailable = serializers.CharField(read_only=True, required=False)
    same_code = serializers.BooleanField(read_only=True)
    env_changed = serializers.BooleanField(read_only=True)
    files = AgentCodeCompareFileSerializer(many=True, read_only=True)
    total_files = serializers.IntegerField(read_only=True)
    additions = serializers.IntegerField(read_only=True)
    deletions = serializers.IntegerField(read_only=True)
    truncated = serializers.BooleanField(read_only=True)


class AgentCodeHunkSerializer(serializers.Serializer):
    old_start = serializers.IntegerField(read_only=True)
    old_lines = serializers.IntegerField(read_only=True)
    new_start = serializers.IntegerField(read_only=True)
    new_lines = serializers.IntegerField(read_only=True)
    lines = serializers.ListField(
        child=serializers.CharField(allow_blank=True, trim_whitespace=False),
        read_only=True,
    )


class AgentCodePatchSerializer(serializers.Serializer):
    path = serializers.CharField(read_only=True)
    kind = serializers.ChoiceField(
        choices=("text", "binary", "too_large"), read_only=True, allow_null=True
    )
    unchanged = serializers.BooleanField(read_only=True)
    hunks = AgentCodeHunkSerializer(many=True, read_only=True)


class AgentCodePatchesResponseSerializer(serializers.Serializer):
    version = serializers.CharField(read_only=True)
    against = serializers.CharField(read_only=True)
    files = AgentCodePatchSerializer(many=True, read_only=True)


class AgentCodeChangesResponseSerializer(serializers.Serializer):
    """The files that changed between two versions, by content."""

    against = serializers.CharField(read_only=True, allow_null=True)
    files = AgentCodeChangeSerializer(many=True, read_only=True)
    unavailable = serializers.CharField(read_only=True, required=False)
