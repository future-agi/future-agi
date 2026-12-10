from contextlib import contextmanager

from django.conf import settings
from django.db import transaction
from rest_framework import serializers

from agentcc.services.credential_manager import mask_key
from model_hub.models.develop_dataset import KnowledgeBaseFile
from simulate.models import AgentDefinition, AgentVersion
from simulate.models.agent_definition import AgentTypeChoices
from simulate.serializers.requests.agent_definition import (
    validate_agent_edit_changes,
    validate_connect_fields,
    validate_livekit_url_value,
)
from simulate.serializers.websocket_fields import (
    WebsocketHeadersField,
    WebsocketUrlField,
)
from simulate.services.agent_definition import (
    WebsocketFields,
    has_vapi_public_key,
    is_masked,
    sync_provider_credentials,
)
from simulate.services.types.agent_definition import ProviderCredentialsInput
from simulate.services.voice_binding import MARKER, scope_workspace
from simulate.services.voice_binding_writer import definitions_for_edit, edit_binding
from simulate.temporal.constants import DEFAULT_ORG_LIMIT
from tfc.permissions.utils import cached_is_read_only_user
from tfc.routers import primary_required
from tracer.models.observability_provider import ProviderChoices
from tracer.services.observability_switch import observability_is_on
from simulate.services.agent_definition import CredentialsNeedReentry, merge_websocket_secrets


def _validate_legacy_livekit_url(value):
    return validate_livekit_url_value(value, allow_legacy_schemes=True)


_LIVEKIT_URL_VALIDATOR = _validate_legacy_livekit_url


def _extract_credentials_input(
    validated_data: dict, fallback_provider: str
) -> ProviderCredentialsInput:
    """Pop the write-only livekit_* fields out of ``validated_data`` and
    return a :class:`ProviderCredentialsInput`.

    Call this **before** ``super().create()``/``update()`` — the livekit
    fields must be removed from ``validated_data`` so ``ModelSerializer``
    doesn't try to write them to non-existent columns on
    ``AgentDefinition``. ``api_key`` stays temporarily for the caller to pop
    and encrypt via set_api_key; ``assistant_id`` remains a model column.
    """
    # Absent keeps the saved Vapi public key, blank keeps it, null removes it.
    vapi_sent = "vapi_public_key" in validated_data
    vapi_public_key = validated_data.pop("vapi_public_key", None)
    result = ProviderCredentialsInput(
        provider=validated_data.get("provider") or fallback_provider,
        api_key=validated_data.get("api_key"),
        assistant_id=validated_data.get("assistant_id"),
        livekit_url=validated_data.pop("livekit_url", None),
        livekit_api_key=validated_data.pop("livekit_api_key", None),
        livekit_api_secret=validated_data.pop("livekit_api_secret", None),
        livekit_agent_name=validated_data.pop("livekit_agent_name", None),
        livekit_config_json=validated_data.pop("livekit_config_json", None),
        livekit_max_concurrency=validated_data.pop("livekit_max_concurrency", None),
        vapi_public_key=vapi_public_key,
        remove_vapi_public_key=vapi_sent and vapi_public_key is None,
        provider_was_provided="provider" in validated_data,
    )
    for key in result.model_fields_set:
        if key.startswith("livekit_"):
            validated_data.pop(key, None)
    return result


def _save_credentials(version, creds_input):
    try:
        sync_provider_credentials(version, creds_input)
    except CredentialsNeedReentry as error:
        raise serializers.ValidationError(error.message, code=error.code) from error


@contextmanager
def _edit_credentials(instance, values, submitted):
    try:
        with edit_binding(
            instance,
            values,
            submitted,
            workspace=scope_workspace(instance.workspace, instance.organization_id),
        ):
            for key in list(values):
                if key.startswith("livekit_"):
                    values.pop(key)
            yield
    except CredentialsNeedReentry as error:
        raise serializers.ValidationError(error.message, code=error.code) from error


def _merged_websocket(data, instance: AgentDefinition) -> WebsocketFields:
    try:
        return merge_websocket_secrets(
            data, instance.websocket_url, instance.websocket_headers
        )
    except CredentialsNeedReentry as error:
        raise serializers.ValidationError(error.message, code=error.code) from error


class AgentDefinitionOperationSerializer(serializers.Serializer):
    """Serializer for operations on agent definition apart from CRUD"""

    assistant_id = serializers.CharField()
    api_key = serializers.CharField(write_only=True)
    provider = serializers.ChoiceField(
        choices=[
            ProviderChoices.VAPI,
            ProviderChoices.RETELL,
            ProviderChoices.ELEVEN_LABS,
            ProviderChoices.BLAND,
            ProviderChoices.OTHERS,
        ],
        default=ProviderChoices.VAPI,
    )
    name = serializers.CharField(required=False, allow_null=True)
    prompt = serializers.CharField(required=False, allow_null=True)
    commit_message = serializers.CharField(required=False, allow_null=True)


class AgentDefinitionSerializer(serializers.ModelSerializer):
    """Serializer for AgentDefinition model"""

    api_key = serializers.CharField(
        write_only=True,
        required=False,
        allow_null=True,
        allow_blank=True,
        max_length=255,
    )

    # LiveKit fields are write-only — validated by DRF but routed to the
    # ProviderCredentials table by create()/update() instead of being
    # written to AgentDefinition columns (they don't exist on the model).
    # `livekit_url` is a CharField (not URLField) because URLField rejects
    # ws:// and wss:// schemes — LiveKit Cloud surfaces wss:// URLs and
    # users naturally paste them in. We accept all four schemes via a
    # custom URLValidator and the backend converts at use-time.
    livekit_url = serializers.CharField(
        write_only=True,
        required=False,
        allow_blank=True,
        max_length=500,
        validators=[_LIVEKIT_URL_VALIDATOR],
    )
    livekit_api_key = serializers.CharField(
        write_only=True, required=False, allow_blank=True, max_length=255
    )
    livekit_api_secret = serializers.CharField(
        write_only=True, required=False, allow_blank=True
    )
    # Write-only: blank keeps the saved key, null removes it. The answer
    # carries ``has_vapi_public_key`` instead, never the key.
    vapi_public_key = serializers.CharField(
        write_only=True,
        required=False,
        allow_null=True,
        allow_blank=True,
        max_length=500,
    )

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
            "livekit_api_secret",
            "vapi_public_key",
        ]
        read_only_fields = [
            "id",
            "created_at",
            "updated_at",
            "organization",
            "workspace",
            "observability_provider",
        ]

    def to_internal_value(self, data):
        if isinstance(data, dict):
            unknown_fields = sorted(set(data) - set(self.fields))
            if unknown_fields:
                raise serializers.ValidationError(
                    {field: ["Unknown field."] for field in unknown_fields}
                )
        return super().to_internal_value(data)

    def to_representation(self, instance):
        """Read credentials from the latest version's ProviderCredentials.

        Serialized ``api_key`` / ``assistant_id`` describe the VAPI/Retell
        credentials and are populated from ``ProviderCredentials`` only when
        the agent's provider actually uses them. For LiveKit agents the
        credentials live under the ``livekit_*`` keys instead, so the
        generic fields are left blank to avoid leaking the masked LiveKit
        key into a VAPI-shaped field.
        """
        data = super().to_representation(instance)
        version = instance.active_version or instance.latest_version
        creds = None
        if version:
            try:
                creds = version.credentials
            except AgentVersion.credentials.RelatedObjectDoesNotExist:
                pass

        hide_keys = cached_is_read_only_user(self.context)
        if creds:
            if creds.provider_type == "livekit":
                data["livekit_url"] = creds.server_url
                data["livekit_api_key"] = (
                    "" if hide_keys else creds.get_masked_api_key()
                )
                data["livekit_agent_name"] = creds.agent_name
                data["livekit_config_json"] = creds.config_json or {}
                data["livekit_max_concurrency"] = (
                    creds.max_concurrency or settings.DEFAULT_LIVEKIT_MAX_CONCURRENCY
                )
                data["api_key"] = ""
                data["assistant_id"] = ""
            else:
                data["api_key"] = "" if hide_keys else creds.get_masked_api_key()
                data["assistant_id"] = creds.assistant_id or data.get(
                    "assistant_id", ""
                )
        else:
            data["api_key"] = mask_key(instance.get_api_key())
        data.pop("livekit_api_secret", None)
        data["has_vapi_public_key"] = has_vapi_public_key(creds)
        return data

    def validate_agent_name(self, value):
        """Ensure agent_name is not empty or whitespace-only"""
        if not value or not value.strip():
            raise serializers.ValidationError("Agent name is required")
        return value

    def validate_language(self, value):
        """Ensure language is a valid choice"""
        valid_languages = [
            choice[0] for choice in AgentDefinition.LanguageChoices.choices
        ]
        if value not in valid_languages:
            raise serializers.ValidationError(
                f"Invalid language. Must be one of: {', '.join(valid_languages)}"
            )
        return value

    def validate_languages(self, value):
        """Ensure languages array has at least one item and all are valid"""
        if not value or len(value) == 0:
            raise serializers.ValidationError("At least one language is required")
        valid_languages = [
            choice[0] for choice in AgentDefinition.LanguageChoices.choices
        ]
        for lang in value:
            if lang not in valid_languages:
                raise serializers.ValidationError(
                    f"Invalid language '{lang}'. Must be one of: {', '.join(valid_languages)}"
                )
        return value

    def validate_websocket_headers(self, value):
        """Ensure websocket_headers is a valid dictionary"""
        if value is not None and not isinstance(value, dict):
            raise serializers.ValidationError("websocket_headers must be a dictionary")
        return value

    def validate_inbound(self, value):
        if value:  # inbound True → no extra checks
            return value

        # LiveKit reaches an outbound target over WebRTC (managed dispatch) with
        # no Bearer api_key/assistant_id — its credentials are livekit_api_key/
        # secret. The provider-aware object-level ``validate`` owns LiveKit's
        # requirements; this field-level check would otherwise wrongly demand
        # api_key/assistant_id for an outbound WebRTC agent.
        provider = (self.initial_data or {}).get("provider") or getattr(
            self.instance, "provider", None
        )
        if str(provider or "").strip().lower() in ("livekit", "livekit_bridge"):
            return value

        # outbound: require api_key and assistant_id from incoming data or existing instance
        api_key = (self.initial_data or {}).get("api_key") or (
            self.instance.get_api_key() if self.instance is not None else None
        )
        assistant_id = (self.initial_data or {}).get("assistant_id") or getattr(
            self.instance, "assistant_id", None
        )

        if not api_key:
            raise serializers.ValidationError("API key is required for outbound calls")
        if not assistant_id:
            raise serializers.ValidationError(
                "Assistant ID is required for outbound calls"
            )
        return value

    def validate(self, attrs):
        """Object-level validations that depend on multiple fields"""
        # Use incoming data with fallback to existing instance for partial updates
        agent_type = attrs.get("agent_type", getattr(self.instance, "agent_type", None))
        contact_number = attrs.get(
            "contact_number", getattr(self.instance, "contact_number", None)
        )
        inbound = attrs.get("inbound", getattr(self.instance, "inbound", True))
        provider = attrs.get("provider", getattr(self.instance, "provider", None))
        # Determine observability_enabled in a way that works for both create
        # (client-supplied boolean) and update (derive from existing provider).
        observability_enabled_raw = (self.initial_data or {}).get(
            "observability_enabled", None
        )
        if observability_enabled_raw is not None:
            observability_enabled_effective = bool(observability_enabled_raw)
        else:
            # A deleted row or project counts as off.
            observability_enabled_effective = (
                self.instance is not None and observability_is_on(self.instance)
            )

        validate_agent_edit_changes(self.instance, attrs)

        # Voice agents: match UI requirements for creation
        if agent_type == AgentTypeChoices.VOICE:
            if not provider or not provider.strip():
                raise serializers.ValidationError(
                    {"provider": "Please select a provider"}
                )

            # LiveKit provider uses direct WebRTC — no phone number or
            # API key/assistant ID needed.
            is_livekit = provider in ("livekit", "livekit_bridge")

            if is_livekit:
                max_conc = attrs.get(
                    "livekit_max_concurrency",
                    getattr(
                        self.instance,
                        "livekit_max_concurrency",
                        settings.DEFAULT_LIVEKIT_MAX_CONCURRENCY,
                    ),
                )
                if max_conc is not None:
                    if max_conc < 1:
                        raise serializers.ValidationError(
                            {"livekit_max_concurrency": "Must be at least 1"}
                        )
                    # Cap at org-level limit
                    if max_conc > DEFAULT_ORG_LIMIT:
                        raise serializers.ValidationError(
                            {
                                "livekit_max_concurrency": f"Cannot exceed the organization limit of {DEFAULT_ORG_LIMIT}"
                            }
                        )

            if not is_livekit:
                # Contact number is optional when API key + assistant ID are
                # provided (web bridge will be used instead of SIP/phone).
                api_key = (
                    attrs["api_key"]
                    if "api_key" in attrs
                    else (
                        self.instance.get_api_key()
                        if self.instance is not None
                        else None
                    )
                )
                assistant_id = attrs.get(
                    "assistant_id", getattr(self.instance, "assistant_id", None)
                )
                has_web_bridge_creds = bool(
                    api_key
                    and api_key.strip()
                    and assistant_id
                    and assistant_id.strip()
                )

                if (
                    not contact_number or not contact_number.strip()
                ) and not has_web_bridge_creds:
                    raise serializers.ValidationError(
                        {
                            "contact_number": "Contact number is required (or provide API Key and Assistant ID for web bridge)"
                        }
                    )

            if not is_livekit:
                # When provider is not "others", UI requires authentication_method in two cases:
                # - observability_enabled=true (inbound voice)
                # - inbound=false (outbound voice)
                should_require_auth = provider != "others" and (
                    observability_enabled_effective or not inbound
                )
                if should_require_auth:
                    authentication_method = attrs.get(
                        "authentication_method",
                        getattr(self.instance, "authentication_method", None),
                    )
                    if not authentication_method or not authentication_method.strip():
                        raise serializers.ValidationError(
                            {
                                "authentication_method": "Authentication method is required"
                            }
                        )
                    if authentication_method != "api_key":
                        raise serializers.ValidationError(
                            {"authentication_method": "Invalid authentication method"}
                        )

                # Outbound voice calls require api_key and assistant_id
                if not inbound:
                    api_key = (
                        attrs["api_key"]
                        if "api_key" in attrs
                        else (
                            self.instance.get_api_key()
                            if self.instance is not None
                            else None
                        )
                    )
                    assistant_id = attrs.get(
                        "assistant_id",
                        getattr(self.instance, "assistant_id", None),
                    )
                    if not api_key:
                        raise serializers.ValidationError(
                            {"api_key": "API key is required for outbound calls"}
                        )
                    if not assistant_id:
                        raise serializers.ValidationError(
                            {
                                "assistant_id": "Assistant ID is required for outbound calls"
                            }
                        )

        # Observability enabled requires api_key and assistant_id
        # (only for non-"others" and non-"livekit" providers)
        if (
            observability_enabled_effective
            and provider not in ("others", "livekit", "livekit_bridge")
            and inbound
        ):
            api_key = (
                attrs["api_key"]
                if "api_key" in attrs
                else (
                    self.instance.get_api_key() if self.instance is not None else None
                )
            )
            assistant_id = attrs.get(
                "assistant_id", getattr(self.instance, "assistant_id", None)
            )
            if not api_key:
                raise serializers.ValidationError(
                    {"api_key": "API key is required when observability is enabled"}
                )
            if not assistant_id:
                raise serializers.ValidationError(
                    {
                        "assistant_id": "Assistant ID is required when observability is enabled"
                    }
                )

        if self.instance is not None:
            _merged_websocket(attrs, self.instance)
        else:
            # Checked as the agent is stored: an omitted type is the model's default.
            stored = dict(attrs)
            if not stored.get("agent_type"):
                stored["agent_type"] = AgentDefinition._meta.get_field(
                    "agent_type"
                ).get_default()
            validate_connect_fields(stored, prompt_field="description")
        return attrs

    @primary_required
    @transaction.atomic
    def create(self, validated_data):
        creds_input = _extract_credentials_input(validated_data, fallback_provider="")
        api_key = validated_data.pop("api_key", None)
        instance = AgentDefinition(**validated_data)
        if not is_masked(api_key or ""):
            instance.set_api_key(api_key)
        instance.save()

        creds_input.provider = instance.provider or creds_input.provider
        version = instance.latest_version
        if not version:
            version = instance.create_version(
                description=instance.description or "",
                commit_message="Initial version",
                status="draft",
                organization_id=instance.organization_id,
                workspace=instance.workspace,
            )
        _save_credentials(version, creds_input)
        return instance

    @primary_required
    @transaction.atomic
    def update(self, instance, validated_data):
        instance = definitions_for_edit(
            organization_id=instance.organization_id,
            workspace=scope_workspace(instance.workspace, instance.organization_id),
        ).get(pk=instance.pk)
        validated_data.update(_merged_websocket(validated_data, instance))

        creds_input = _extract_credentials_input(
            validated_data, fallback_provider=instance.provider or ""
        )

        if "api_key" in validated_data:
            new_api_key = validated_data.pop("api_key")
            if not is_masked(new_api_key or ""):
                instance.set_api_key(new_api_key)

        instance = super().update(instance, validated_data)

        creds_input.provider = instance.provider or creds_input.provider
        version = instance.active_version or instance.latest_version
        if version:
            sync_provider_credentials(version, creds_input)
        return instance


class AgentDefinitionListSerializer(serializers.ModelSerializer):
    """Serializer for listing AgentDefinitions with latest version"""

    latest_version = serializers.SerializerMethodField()
    latest_version_id = serializers.SerializerMethodField()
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
        ]
        read_only_fields = fields

    def get_latest_version(self, obj):
        """Get the latest version number for the agent"""
        if hasattr(obj, "_latest_version"):
            return obj._latest_version
        version = obj.latest_version
        return version.version_number if version else None

    def get_latest_version_id(self, obj):
        """Get the latest version id for the agent"""
        if hasattr(obj, "_latest_version_id"):
            return obj._latest_version_id
        version = obj.latest_version
        return version.id if version else None


class AgentDefinitionUpdateSerializer(serializers.ModelSerializer):
    """Serializer for updating AgentDefinition model from version creation"""

    api_key = serializers.CharField(
        write_only=True,
        required=False,
        allow_null=True,
        allow_blank=True,
        max_length=255,
    )

    knowledge_base = serializers.PrimaryKeyRelatedField(
        queryset=KnowledgeBaseFile.objects.none(),
        required=False,
        allow_null=True,
        default=None,
        many=False,
    )

    # LiveKit fields are write-only (see AgentDefinitionSerializer for the
    # same pattern). Routed to ProviderCredentials via
    # ``AgentDefinitionSerializer._sync_provider_credentials`` from
    # ``update()`` below. CharField + custom validator (not URLField) so
    # ws:// and wss:// schemes pass validation.
    livekit_url = serializers.CharField(
        write_only=True,
        required=False,
        allow_blank=True,
        max_length=500,
        validators=[_LIVEKIT_URL_VALIDATOR],
    )
    livekit_api_key = serializers.CharField(
        write_only=True, required=False, allow_blank=True, max_length=255
    )
    livekit_api_secret = serializers.CharField(
        write_only=True, required=False, allow_blank=True
    )
    livekit_agent_name = serializers.CharField(
        write_only=True, required=False, allow_blank=True, max_length=255
    )
    livekit_config_json = serializers.JSONField(
        write_only=True, required=False, allow_null=True
    )
    livekit_max_concurrency = serializers.IntegerField(
        write_only=True, required=False, min_value=1, max_value=DEFAULT_ORG_LIMIT
    )
    vapi_public_key = serializers.CharField(
        write_only=True,
        required=False,
        allow_null=True,
        allow_blank=True,
        max_length=500,
    )

    class Meta:
        model = AgentDefinition
        fields = [
            "agent_name",
            "language",
            "languages",
            "authentication_method",
            "description",
            "contact_number",
            "provider",
            "api_key",
            "knowledge_base",
            "agent_type",
            "assistant_id",
            "inbound",
            "model",
            "model_details",
            "livekit_url",
            "livekit_api_key",
            "livekit_api_secret",
            "livekit_agent_name",
            "livekit_config_json",
            "livekit_max_concurrency",
            "vapi_public_key",
        ]

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        organization = None
        instance = self.instance
        request = self.context.get("request")
        if (
            isinstance(instance, AgentDefinition)
            and getattr(instance, "organization", None)
            and getattr(instance, "workspace", None)
        ):
            organization = instance.organization
        if organization is None:
            if request is not None and hasattr(request.user, "organization"):
                organization = (
                    getattr(request, "organization", None) or request.user.organization
                )
        else:
            self.fields["knowledge_base"].queryset = KnowledgeBaseFile.objects.filter(
                organization=organization
            )

    @transaction.atomic
    def update(self, instance, validated_data):
        # Serialize concurrent writes on this agent (see
        # AgentDefinitionSerializer.update for the same pattern).
        instance = AgentDefinition.objects.select_for_update(of=("self",)).get(
            pk=instance.pk
        )

        creds_input = _extract_credentials_input(
            validated_data, fallback_provider=instance.provider or ""
        )

        instance.agent_name = validated_data.get("agent_name", instance.agent_name)
        instance.language = validated_data.get("language", instance.language)
        instance.languages = validated_data.get("languages", instance.languages)
        instance.description = validated_data.get("description", instance.description)
        instance.contact_number = validated_data.get(
            "contact_number", instance.contact_number
        )
        instance.authentication_method = validated_data.get(
            "authentication_method", instance.authentication_method
        )
        instance.provider = validated_data.get("provider", instance.provider)
        instance.assistant_id = validated_data.get(
            "assistant_id", instance.assistant_id
        )
        instance.inbound = validated_data.get("inbound", instance.inbound)
        instance.agent_type = validated_data.get("agent_type", instance.agent_type)
        if "api_key" in validated_data:
            new_api_key = validated_data.pop("api_key")
            if not is_masked(new_api_key or ""):
                instance.set_api_key(new_api_key)
        instance.model = validated_data.get("model", instance.model)
        instance.model_details = validated_data.get(
            "model_details", instance.model_details
        )
        if "knowledge_base" in validated_data:
            # allow clearing when explicitly passed as null
            instance.knowledge_base = validated_data.get("knowledge_base")
        instance.save()

        creds_input.provider = instance.provider or creds_input.provider
        version = instance.active_version or instance.latest_version
        if version:
            sync_provider_credentials(version, creds_input)
        return instance

    def to_representation(self, instance):
        """Ensure snapshot is JSON-serializable (convert UUIDs to strings)."""
        data = super().to_representation(instance)
        if data.get("knowledge_base") is not None:
            data["knowledge_base"] = str(data["knowledge_base"])
        return data
