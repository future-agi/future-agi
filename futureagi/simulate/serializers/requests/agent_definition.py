from typing import Any
from urllib.parse import urlparse

from django.core.exceptions import ObjectDoesNotExist
from rest_framework import serializers

from simulate.constants.agent_filters import (
    AGENT_ENVIRONMENT_FILTERS,
    AGENT_OBSERVE_FILTERS,
    AGENT_SOURCE_FILTERS,
)
from simulate.models.agent_definition import (
    AgentDefinition,
    AgentDefinitionAuthenticationChoices,
    AgentTypeChoices,
)
from simulate.serializers.agent_epoch_constraints import (
    AgentEpochConstraintsPatchSerializer,
)
from simulate.serializers.harness_job import (
    E164_PATTERN,
    TARGET_SYSTEM_PROMPT_MAX_CHARS,
)
from simulate.serializers.requests.production_project import (
    ProductionProjectFieldsMixin,
)
from simulate.services.connected_agent_config import (
    ConnectionFieldError,
    validate_connection,
)
from simulate.temporal.constants import DEFAULT_ORG_LIMIT
from tracer.models.observability_provider import ProviderChoices

_E164_ERROR = (
    "Enter a valid phone number in E.164 format with country code (e.g. +14155550199)."
)
_LIVEKIT_URL_ERROR = (
    "LiveKit URL must start with wss:// or https:// (for example,"
    " wss://your-project.livekit.cloud)."
)
_LIVEKIT_LEGACY_SCHEMES = ("wss", "https", "ws", "http")
_LIVEKIT_STRICT_SCHEMES = ("wss", "https")


_BLOCKED_LIVEKIT_HOST_SUFFIXES = (
    ".localhost",
    ".local",
    ".internal",
    ".localdomain",
)
_BLOCKED_LIVEKIT_HOSTS = frozenset(
    {
        "localhost",
        "metadata",
        "metadata.google.internal",
        "host.docker.internal",
        "0.0.0.0",
    }
)


def _check_livekit_host_ssrf(hostname: str) -> None:
    """Reject private, loopback, link-local, metadata, or internal LiveKit hosts."""
    import ipaddress
    import socket

    from tfc.utils.ssrf_guard import IPClass, classify_ip

    host_clean = hostname.strip().rstrip(".").lower()
    if (
        not host_clean
        or host_clean in _BLOCKED_LIVEKIT_HOSTS
        or any(host_clean.endswith(sfx) for sfx in _BLOCKED_LIVEKIT_HOST_SUFFIXES)
    ):
        raise serializers.ValidationError(
            "LiveKit URL must point to a public host, not a local or internal address."
        )

    # Check direct IP literals (including IPv4, IPv6, integer/hex/octal IPv4).
    ip_candidate = None
    try:
        ip_candidate = ipaddress.ip_address(host_clean)
    except ValueError:
        try:
            ip_candidate = ipaddress.IPv4Address(socket.inet_aton(host_clean))
        except OSError:
            ip_candidate = None

    if ip_candidate is not None:
        if classify_ip(ip_candidate) is not IPClass.PUBLIC:
            raise serializers.ValidationError(
                "LiveKit URL must point to a public address, not a private or internal IP."
            )
        return

    # If the hostname resolves via DNS, ensure every resolved address is public.
    try:
        infos = socket.getaddrinfo(host_clean, None)
    except OSError:
        return
    for info in infos:
        addr = str(info[4][0]).split("%", 1)[0]
        if classify_ip(addr) is not IPClass.PUBLIC:
            raise serializers.ValidationError(
                "LiveKit URL host resolves to a private or internal address."
            )


def validate_livekit_url_value(
    value: Any, *, allow_legacy_schemes: bool = False
) -> Any:
    if value is None:
        return value
    raw = str(value).strip()
    if not raw:
        return value
    parsed = urlparse(raw)
    schemes = (
        _LIVEKIT_LEGACY_SCHEMES if allow_legacy_schemes else _LIVEKIT_STRICT_SCHEMES
    )
    if (
        parsed.scheme.lower() not in schemes
        or not parsed.hostname
        or parsed.username
        or parsed.password
    ):
        raise serializers.ValidationError(_LIVEKIT_URL_ERROR)
    _check_livekit_host_ssrf(parsed.hostname)
    return raw


def stored_livekit_url(instance: Any) -> str:
    if instance is None:
        return ""
    version = getattr(instance, "active_version", None) or getattr(
        instance, "latest_version", None
    )
    if version is None:
        return ""
    try:
        creds = version.credentials
    except ObjectDoesNotExist:
        return ""
    return str(getattr(creds, "server_url", "") or "").strip()


def validate_contact_number_value(contact_number: str) -> str:
    from simulate.services.phone_telephony import (
        PHONE_DESTINATION_NOT_ALLOWED,
        dial_destination_error,
    )

    cleaned = contact_number.strip()
    if not E164_PATTERN.fullmatch(cleaned):
        raise serializers.ValidationError({"contact_number": _E164_ERROR})
    if destination_error := dial_destination_error(cleaned):
        raise serializers.ValidationError(
            {"contact_number": destination_error},
            code=PHONE_DESTINATION_NOT_ALLOWED,
        )
    return cleaned


def validate_agent_edit_changes(agent: Any, validated: dict[str, Any]) -> None:
    if "livekit_url" in validated:
        cleaned_url = str(validated.get("livekit_url") or "").strip()
        if cleaned_url and (agent is None or cleaned_url != stored_livekit_url(agent)):
            try:
                validate_livekit_url_value(cleaned_url)
            except serializers.ValidationError as exc:
                raise serializers.ValidationError({"livekit_url": exc.detail}) from exc

    if "contact_number" in validated:
        cleaned_phone = str(validated.get("contact_number") or "").strip()
        stored_phone = str(getattr(agent, "contact_number", "") or "").strip()
        if cleaned_phone and (agent is None or cleaned_phone != stored_phone):
            validate_contact_number_value(cleaned_phone)


def _text(value: Any) -> str:
    return str(value or "").strip()


def configured_connector(attrs: Any) -> str | None:
    if attrs.get("agent_type") != AgentTypeChoices.VOICE:
        return None
    provider = _text(attrs.get("provider"))
    if provider in ("livekit", "livekit_bridge"):
        return "livekit"
    if provider == "phone":
        return "phone"
    if (
        provider == ProviderChoices.OTHERS
        and _text(attrs.get("contact_number"))
        and not _text(attrs.get("assistant_id"))
        and not _text(attrs.get("websocket_url"))
    ):
        return "phone"
    return None


def connect_prompt(attrs: Any) -> str:
    if configured_connector(attrs) is None:
        return attrs.get("description") or ""
    return (attrs.get("system_prompt") or "").strip() or (
        attrs.get("description") or ""
    ).strip()


def connection_request_field(field: str, *, prompt_field: str = "description") -> str:
    return {
        "agent_name": "livekit_agent_name",
        "phone_number": "contact_number",
        "target_system_prompt": prompt_field,
        "config": "non_field_errors",
    }.get(field, field)


def validate_connect_fields(attrs: Any, *, prompt_field: str = "system_prompt") -> None:
    """A new LiveKit or phone agent needs what its builds send: a prompt within
    the limit, and a LiveKit dispatch name or a phone number. Every create path
    asks this. A prompt error names the field the prompt came from, or
    ``prompt_field`` (the field the request sends it in) when neither has one."""
    connector = configured_connector(attrs)
    if connector is None:
        return
    if _text(attrs.get("system_prompt")):
        prompt_field = "system_prompt"
    elif _text(attrs.get("description")):
        prompt_field = "description"
    config = {"target_system_prompt": connect_prompt(attrs)}
    if connector == "phone":
        config["phone_number"] = attrs.get("contact_number")
    else:
        config["agent_name"] = attrs.get("livekit_agent_name")
    try:
        validate_connection(connector, config)
    except ConnectionFieldError as exc:
        field = connection_request_field(exc.field, prompt_field=prompt_field)
        raise serializers.ValidationError({field: str(exc)}) from exc


class AgentDefinitionCreateRequestSerializer(ProductionProjectFieldsMixin):
    """
    Request serializer for POST /agent-definitions/create/.
    Validates all incoming fields for agent definition creation.
    """

    # Required fields
    agent_name = serializers.CharField(max_length=255, required=True)
    agent_type = serializers.ChoiceField(
        choices=AgentTypeChoices.choices,
        required=True,
        help_text="The type of agent. One of: voice, text.",
    )
    commit_message = serializers.CharField(required=True)
    inbound = serializers.BooleanField(required=False, default=True)
    target_speaks_first = serializers.BooleanField(required=False, allow_null=True)

    # Optional fields
    description = serializers.CharField(required=False, allow_blank=True, default="")
    system_prompt = serializers.CharField(
        required=False,
        allow_blank=True,
        default="",
        max_length=TARGET_SYSTEM_PROMPT_MAX_CHARS,
        help_text=(
            "The agent's system prompt, for LiveKit and phone connects only, "
            "where it is used in place of description. Ignored for every other "
            "agent. Scenarios are written from it; the live agent is never "
            "changed."
        ),
    )
    provider = serializers.CharField(
        required=False, allow_blank=True, allow_null=True, default=None
    )
    api_key = serializers.CharField(
        required=False, allow_blank=True, allow_null=True, default=None
    )
    assistant_id = serializers.CharField(
        required=False, allow_blank=True, allow_null=True, default=None
    )
    authentication_method = serializers.ChoiceField(
        choices=AgentDefinitionAuthenticationChoices.choices,
        required=False,
        allow_blank=True,
        allow_null=True,
        default=None,
    )
    language = serializers.CharField(
        required=False, allow_blank=True, allow_null=True, default=None
    )
    languages = serializers.ListField(
        child=serializers.CharField(),
        required=False,
        allow_null=True,
        default=None,
    )
    contact_number = serializers.CharField(
        required=False, allow_blank=True, allow_null=True, default=None
    )
    knowledge_base = serializers.UUIDField(
        required=False, allow_null=True, default=None
    )

    def to_internal_value(self, data):
        if isinstance(data, dict) and data.get("knowledge_base") == "":
            data = data.copy()
            data["knowledge_base"] = None
        return super().to_internal_value(data)

    observability_enabled = serializers.BooleanField(required=False, default=False)
    model = serializers.CharField(
        required=False, allow_blank=True, allow_null=True, default=None
    )
    model_details = serializers.JSONField(required=False, allow_null=True, default=None)
    websocket_url = serializers.URLField(
        required=False, allow_blank=True, allow_null=True, default=None
    )
    websocket_headers = serializers.JSONField(
        required=False, allow_null=True, default=None
    )
    replay_session_id = serializers.UUIDField(
        required=False, allow_null=True, default=None
    )

    # LiveKit fields — CharField + custom validator (not URLField) so
    # ws:// and wss:// schemes pass validation.
    livekit_url = serializers.CharField(
        required=False,
        allow_blank=True,
        allow_null=True,
        default=None,
        max_length=500,
    )
    livekit_api_key = serializers.CharField(
        required=False, allow_blank=True, allow_null=True, default=None
    )
    livekit_api_secret = serializers.CharField(
        required=False, allow_blank=True, allow_null=True, default=None
    )
    livekit_agent_name = serializers.CharField(
        required=False, allow_blank=True, allow_null=True, default=None
    )
    livekit_config_json = serializers.JSONField(
        required=False, allow_null=True, default=None
    )
    livekit_max_concurrency = serializers.IntegerField(
        required=False,
        allow_null=True,
        default=None,
        min_value=1,
        max_value=DEFAULT_ORG_LIMIT,
    )

    # -- Field-level validators --

    def validate_agent_name(self, value):
        """Ensure agent_name is not empty or whitespace-only."""
        if not value or not value.strip():
            raise serializers.ValidationError("Agent name is required")
        return value

    def validate_commit_message(self, value):
        """Ensure commit_message is not empty or whitespace-only."""
        if not value or not value.strip():
            raise serializers.ValidationError("Commit message is required")
        return value

    def validate_language(self, value):
        """Ensure language is a valid choice."""
        if value:
            valid_languages = [
                choice[0] for choice in AgentDefinition.LanguageChoices.choices
            ]
            if value not in valid_languages:
                raise serializers.ValidationError(
                    f"Invalid language. Must be one of: {', '.join(valid_languages)}"
                )
        return value

    def validate_languages(self, value):
        """Ensure languages array has at least one item and all are valid."""
        if value:
            if len(value) == 0:
                raise serializers.ValidationError("At least one language is required")
            valid_languages = [
                choice[0] for choice in AgentDefinition.LanguageChoices.choices
            ]
            for lang in value:
                if lang not in valid_languages:
                    raise serializers.ValidationError(
                        f"Invalid language '{lang}'. Must be one of: "
                        f"{', '.join(valid_languages)}"
                    )
        return value

    def validate_websocket_headers(self, value):
        """Ensure websocket_headers is a valid dictionary."""
        if value is not None and not isinstance(value, dict):
            raise serializers.ValidationError("websocket_headers must be a dictionary")
        return value

    def validate_livekit_url(self, value):
        return validate_livekit_url_value(value)

    # -- Cross-field validation --

    def validate(self, attrs):
        """Object-level validations that depend on multiple fields."""
        attrs = super().validate(attrs)
        agent_type = attrs.get("agent_type")
        contact_number = attrs.get("contact_number")
        inbound = attrs.get("inbound", True)
        provider = attrs.get("provider")
        api_key = attrs.get("api_key")
        assistant_id = attrs.get("assistant_id")
        observability_enabled = attrs.get("observability_enabled", False)

        # Voice agents require provider
        if agent_type == AgentTypeChoices.VOICE:
            if not provider or not provider.strip():
                raise serializers.ValidationError(
                    {"provider": "Please select a provider"}
                )

            is_livekit = provider in ("livekit", "livekit_bridge")

            if is_livekit:
                # Validate livekit_max_concurrency cap
                max_conc = attrs.get("livekit_max_concurrency")
                if max_conc is not None and max_conc > DEFAULT_ORG_LIMIT:
                    raise serializers.ValidationError(
                        {
                            "livekit_max_concurrency": (
                                f"Cannot exceed the organization limit of {DEFAULT_ORG_LIMIT}"
                            )
                        }
                    )
            else:
                # Provider-backed targets can be registered by assistant ID
                # before credentials are attached.
                has_provider_identity = bool(assistant_id and assistant_id.strip())
                if (
                    not contact_number or not contact_number.strip()
                ) and not has_provider_identity:
                    raise serializers.ValidationError(
                        {
                            "contact_number": (
                                "Contact number is required "
                                "(or provide an Assistant ID for a provider target)"
                            )
                        }
                    )

                # Authentication method requirements
                should_require_auth = provider != "others" and (
                    observability_enabled or not inbound
                )
                if should_require_auth:
                    authentication_method = attrs.get("authentication_method")
                    if not authentication_method or not authentication_method.strip():
                        raise serializers.ValidationError(
                            {
                                "authentication_method": (
                                    "Authentication method is required"
                                )
                            }
                        )
                    if authentication_method != "api_key":
                        raise serializers.ValidationError(
                            {"authentication_method": "Invalid authentication method"}
                        )

                # Outbound voice calls require api_key and assistant_id
                if not inbound:
                    if not api_key:
                        raise serializers.ValidationError(
                            {"api_key": "API key is required for outbound calls"}
                        )
                    if not assistant_id:
                        raise serializers.ValidationError(
                            {
                                "assistant_id": (
                                    "Assistant ID is required for outbound calls"
                                )
                            }
                        )

            # Validate contact number format and dial policy whenever non-blank,
            # regardless of provider (including LiveKit).
            if contact_number and contact_number.strip():
                validate_contact_number_value(contact_number)

        # Observability enabled requires api_key and assistant_id
        # (only for non-"others" and non-livekit providers)
        if (
            observability_enabled
            and provider not in ("others", "livekit", "livekit_bridge")
            and inbound
        ):
            if not api_key:
                raise serializers.ValidationError(
                    {"api_key": "API key is required when observability is enabled"}
                )
            if not assistant_id:
                raise serializers.ValidationError(
                    {
                        "assistant_id": (
                            "Assistant ID is required when observability is enabled"
                        )
                    }
                )

        # The Agents page sends its prompt as description; the connect flow as
        # system_prompt.
        validate_connect_fields(
            attrs,
            prompt_field=(
                "system_prompt"
                if "system_prompt" in (getattr(self, "initial_data", None) or {})
                else "description"
            ),
        )
        return attrs


class AgentDefinitionEditRequestSerializer(ProductionProjectFieldsMixin):
    """
    Request serializer for PUT /agent-definitions/{id}/edit/.
    All fields are optional to support partial updates.
    """

    source_version_id = serializers.UUIDField(required=False)
    observability_enabled = serializers.BooleanField(required=False)
    agent_name = serializers.CharField(max_length=255, required=False)
    agent_type = serializers.ChoiceField(
        choices=AgentTypeChoices.choices, required=False
    )
    description = serializers.CharField(
        required=False, allow_blank=True, allow_null=True
    )
    provider = serializers.CharField(required=False, allow_blank=True, allow_null=True)
    api_key = serializers.CharField(required=False, allow_blank=True, allow_null=True)
    assistant_id = serializers.CharField(
        required=False, allow_blank=True, allow_null=True
    )
    authentication_method = serializers.ChoiceField(
        choices=AgentDefinitionAuthenticationChoices.choices,
        required=False,
        allow_blank=True,
        allow_null=True,
    )
    language = serializers.CharField(required=False, allow_blank=True, allow_null=True)
    languages = serializers.ListField(
        child=serializers.CharField(),
        required=False,
        allow_null=True,
    )
    contact_number = serializers.CharField(
        required=False, allow_blank=True, allow_null=True
    )
    inbound = serializers.BooleanField(required=False)
    target_speaks_first = serializers.BooleanField(required=False, allow_null=True)
    knowledge_base = serializers.UUIDField(required=False, allow_null=True)
    model = serializers.CharField(required=False, allow_blank=True, allow_null=True)
    model_details = serializers.JSONField(required=False, allow_null=True)
    websocket_url = serializers.URLField(
        required=False, allow_blank=True, allow_null=True
    )
    websocket_headers = serializers.JSONField(required=False, allow_null=True)

    # LiveKit fields — CharField (not URLField) so wss:// passes.
    livekit_url = serializers.CharField(
        required=False,
        allow_blank=True,
        allow_null=True,
        max_length=500,
    )
    livekit_api_key = serializers.CharField(
        required=False, allow_blank=True, allow_null=True
    )
    livekit_api_secret = serializers.CharField(
        required=False, allow_blank=True, allow_null=True
    )
    livekit_agent_name = serializers.CharField(
        required=False, allow_blank=True, allow_null=True
    )
    livekit_config_json = serializers.JSONField(required=False, allow_null=True)
    livekit_max_concurrency = serializers.IntegerField(
        required=False, allow_null=True, min_value=1, max_value=DEFAULT_ORG_LIMIT
    )
    epoch_constraints = AgentEpochConstraintsPatchSerializer(
        required=False, allow_null=True
    )

    def validate_agent_name(self, value):
        """Ensure agent_name is not empty or whitespace-only."""
        if value is not None and not value.strip():
            raise serializers.ValidationError("Agent name cannot be empty")
        return value

    def validate_language(self, value):
        """Ensure language is a valid choice."""
        if value:
            valid_languages = [
                choice[0] for choice in AgentDefinition.LanguageChoices.choices
            ]
            if value not in valid_languages:
                raise serializers.ValidationError(
                    f"Invalid language. Must be one of: {', '.join(valid_languages)}"
                )
        return value

    def validate_languages(self, value):
        """Ensure languages array items are valid."""
        if value:
            valid_languages = [
                choice[0] for choice in AgentDefinition.LanguageChoices.choices
            ]
            for lang in value:
                if lang not in valid_languages:
                    raise serializers.ValidationError(
                        f"Invalid language '{lang}'. Must be one of: "
                        f"{', '.join(valid_languages)}"
                    )
        return value

    def validate_websocket_headers(self, value):
        """Ensure websocket_headers is a valid dictionary."""
        if value is not None and not isinstance(value, dict):
            raise serializers.ValidationError("websocket_headers must be a dictionary")
        return value

    def validate_livekit_url(self, value):
        return validate_livekit_url_value(value, allow_legacy_schemes=True)

    def validate_livekit_max_concurrency(self, value):
        """Ensure livekit_max_concurrency does not exceed the org limit."""
        if value is not None and value > DEFAULT_ORG_LIMIT:
            raise serializers.ValidationError(
                f"Cannot exceed the organization limit of {DEFAULT_ORG_LIMIT}"
            )
        return value


class AgentDefinitionBulkDeleteRequestSerializer(serializers.Serializer):
    """
    Request serializer for DELETE /agent-definitions/ (bulk delete).
    Validates the agent_ids list.
    """

    agent_ids = serializers.ListField(
        child=serializers.UUIDField(),
        required=True,
        min_length=1,
        help_text="List of agent definition UUIDs to delete.",
    )


class OneOrManyField(serializers.ListField):
    swagger_collection_format = "multi"

    def to_internal_value(self, data):
        if isinstance(data, str):
            data = [data]
        return super().to_internal_value(data)


class AgentDefinitionFilterSerializer(serializers.Serializer):
    """
    Serializer for validating GET /agent-definitions/ query parameters.
    """

    search = serializers.CharField(required=False, allow_blank=True, default="")
    agent_type = OneOrManyField(
        child=serializers.ChoiceField(
            choices=AgentTypeChoices.choices, allow_blank=True
        ),
        required=False,
    )
    source: Any = OneOrManyField(
        child=serializers.ChoiceField(choices=AGENT_SOURCE_FILTERS),
        required=False,
    )
    environments = OneOrManyField(
        child=serializers.ChoiceField(choices=AGENT_ENVIRONMENT_FILTERS),
        required=False,
    )
    observe = OneOrManyField(
        child=serializers.ChoiceField(choices=AGENT_OBSERVE_FILTERS),
        required=False,
    )
    agent_definition_id = serializers.UUIDField(required=False, allow_null=True)
    page = serializers.IntegerField(required=False, default=1, min_value=1)
    limit = serializers.IntegerField(required=False, min_value=1)

    def validate_agent_type(self, value):
        return [agent_type for agent_type in value if agent_type]


class AgentRunsQuerySerializer(serializers.Serializer):
    limit = serializers.IntegerField(
        required=False, default=5, min_value=1, max_value=20
    )


class FetchAssistantRequestSerializer(serializers.Serializer):
    """
    Request serializer for POST fetch_assistant_from_provider.
    Validates api_key, assistant_id, and provider.
    """

    assistant_id = serializers.CharField(required=True)
    api_key = serializers.CharField(required=True)
    agent_id = serializers.UUIDField(required=False, allow_null=True)
    provider = serializers.ChoiceField(
        choices=[
            ProviderChoices.VAPI,
            ProviderChoices.RETELL,
            ProviderChoices.ELEVEN_LABS,
            ProviderChoices.BLAND,
            ProviderChoices.OTHERS,
        ],
        default=ProviderChoices.VAPI,
        help_text="Voice provider. One of: vapi, retell, eleven_labs, bland, others.",
    )
