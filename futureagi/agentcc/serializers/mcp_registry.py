"""Request and response contracts for the MCP registry."""

from collections.abc import Mapping
from urllib.parse import urlsplit, urlunsplit

from rest_framework import serializers

from agentcc.models.mcp_registry import AgentccMCPRegistryEntry

DEFAULT_TRANSPORT = "streamable-http"
_TRANSPORTS = (DEFAULT_TRANSPORT, "sse")
STANDALONE_TRANSPORT = "x-futureagi-transport"


def _split_remote_url(value):
    # urlsplit strips some control characters. Check the literal text first.
    if (
        not isinstance(value, str)
        or not value
        or any(c.isspace() or ord(c) < 32 or ord(c) == 127 or c == "\\" for c in value)
    ):
        return None
    try:
        url = urlsplit(value)
        if url.scheme not in {"http", "https"} or not url.hostname:
            return None
        # Accessing .port checks that an explicit port is valid.
        _ = url.port
    except ValueError:
        return None
    return url


class _RegistryWriteSerializer(serializers.Serializer):
    name = serializers.RegexField(
        r"^[A-Za-z0-9][A-Za-z0-9.-]*/[A-Za-z0-9][A-Za-z0-9._-]*$(?!\n)",
        max_length=255,
        required=False,
        trim_whitespace=False,
    )
    version = serializers.RegexField(
        r"^[A-Za-z0-9][A-Za-z0-9.+_-]*$(?!\n)",
        max_length=64,
        required=False,
        trim_whitespace=False,
    )
    description = serializers.CharField(
        max_length=1000, required=False, allow_blank=True, trim_whitespace=False
    )
    remote_url = serializers.CharField(
        max_length=2048,
        required=False,
        allow_blank=True,
        trim_whitespace=False,
        help_text="Absolute HTTP or HTTPS URL without userinfo, query or fragment, or empty.",
    )
    transport = serializers.ChoiceField(
        choices=_TRANSPORTS,
        required=False,
        error_messages={"invalid_choice": "Choose streamable-http or sse."},
    )
    review_status = serializers.ChoiceField(
        choices=AgentccMCPRegistryEntry.ReviewStatus.values,
        required=False,
        error_messages={"invalid_choice": "Choose approved, pending or rejected."},
    )

    class Meta:
        swagger_schema_fields = {"additionalProperties": False}

    def to_internal_value(self, data):
        # CharField otherwise coerces JSON numbers into strings.
        if isinstance(data, Mapping):
            errors = {}
            for field, value in data.items():
                if field not in self.fields:
                    continue
                if not isinstance(value, str):
                    errors[field] = ["Expected a string."]
                elif any(0xD800 <= ord(c) <= 0xDFFF for c in value):
                    errors[field] = ["Expected valid Unicode text."]
            if errors:
                raise serializers.ValidationError(errors)
        return super().to_internal_value(data)

    def validate_remote_url(self, value):
        if not value:
            return value
        url = _split_remote_url(value)
        if url is None or "@" in url.netloc or "?" in value or "#" in value:
            raise serializers.ValidationError(
                "Enter an absolute HTTP or HTTPS URL without userinfo, query or fragment."
            )
        return value


class MCPRegistryCreateRequestSerializer(_RegistryWriteSerializer):
    def get_fields(self):
        fields = super().get_fields()
        fields["name"].required = fields["version"].required = True
        fields["description"].default = fields["remote_url"].default = ""
        fields["transport"].default = DEFAULT_TRANSPORT
        fields["review_status"].default = AgentccMCPRegistryEntry.ReviewStatus.APPROVED
        return fields


class MCPRegistryPatchRequestSerializer(_RegistryWriteSerializer):
    class Meta:
        swagger_schema_fields = {"additionalProperties": False, "minProperties": 1}

    def validate(self, attrs):
        if not attrs:
            raise serializers.ValidationError("Provide at least one registry field.")
        return attrs


class MCPRegistryListQuerySerializer(serializers.Serializer):
    page = serializers.IntegerField(min_value=1, required=False)
    limit = serializers.IntegerField(min_value=1, max_value=200, required=False)


def manifest_remotes(manifest):
    remotes = manifest.get("remotes") if isinstance(manifest, dict) else None
    return remotes if isinstance(remotes, list) else []


def manifest_transport(manifest, primary_remote):
    transport = primary_remote.get("type")
    if transport not in _TRANSPORTS and isinstance(manifest, dict):
        transport = manifest.get(STANDALONE_TRANSPORT)
    return transport if transport in _TRANSPORTS else DEFAULT_TRANSPORT


def _public_manifest(manifest):
    if not isinstance(manifest, dict):
        return {}
    public = {
        field: manifest[field]
        for field in ("name", "version", "description")
        if isinstance(manifest.get(field), str)
    }
    if remotes := manifest_remotes(manifest):
        public_remotes = []
        for remote in remotes:
            public_remote = {}
            if isinstance(remote, dict):
                if remote.get("type") in _TRANSPORTS:
                    public_remote["type"] = remote["type"]
                if url := _split_remote_url(remote.get("url")):
                    # An existing endpoint may contain userinfo, URL credentials
                    # or private annotations; expose only its origin and path.
                    host = url.netloc.rsplit("@", 1)[-1]
                    public_remote["url"] = urlunsplit(
                        (url.scheme, host, url.path, "", "")
                    )
            public_remotes.append(public_remote)
        public["remotes"] = public_remotes
    return public


def _public_probe(probe):
    # Do not expose upstream errors or other arbitrary upstream data.
    if not isinstance(probe, dict):
        return None
    result = {}
    if isinstance(probe.get("ok"), bool):
        result["ok"] = probe["ok"]
    for field in ("tool_count", "latency_ms"):
        if type(probe.get(field)) is int and probe[field] >= 0:
            result[field] = probe[field]
    return result


class MCPRegistryEntrySerializer(serializers.Serializer):
    id = serializers.IntegerField()
    name = serializers.CharField()
    version = serializers.CharField()
    description = serializers.CharField(allow_blank=True)
    remote_url = serializers.CharField(allow_blank=True)
    transport = serializers.CharField()
    source = serializers.ChoiceField(  # type: ignore[assignment]
        choices=AgentccMCPRegistryEntry.Source.values
    )
    review_status = serializers.ChoiceField(
        choices=AgentccMCPRegistryEntry.ReviewStatus.values
    )
    mirror = serializers.BooleanField()
    editable = serializers.BooleanField()
    server_json = serializers.JSONField()
    probe = serializers.JSONField(allow_null=True)
    reviewed_at = serializers.DateTimeField(allow_null=True)
    created_at = serializers.DateTimeField()
    updated_at = serializers.DateTimeField()

    def to_representation(self, instance):
        mirror = instance.organization_id is None
        manifest = _public_manifest(instance.server_json)
        remotes = manifest_remotes(manifest)
        primary = remotes[0] if remotes else {}
        return super().to_representation(
            {
                "description": manifest.get("description", ""),
                "remote_url": primary.get("url", ""),
                "transport": manifest_transport(instance.server_json, primary),
                "id": instance.pk,
                "name": instance.name,
                "version": instance.version,
                "source": instance.source,
                "review_status": instance.review_status,
                "mirror": mirror,
                "editable": not mirror and self.context["gateway_admin"],
                "server_json": manifest,
                "probe": _public_probe(instance.probe),
                "reviewed_at": instance.reviewed_at,
                "created_at": instance.created_at,
                "updated_at": instance.updated_at,
            }
        )


class MCPRegistryResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField()
    result = MCPRegistryEntrySerializer()


class MCPRegistryListResponseSerializer(serializers.Serializer):
    count = serializers.IntegerField()
    next = serializers.CharField(allow_null=True)
    previous = serializers.CharField(allow_null=True)
    total_pages = serializers.IntegerField()
    current_page = serializers.IntegerField()
    results = MCPRegistryEntrySerializer(many=True)


class MCPRegistryDeleteResultSerializer(serializers.Serializer):
    deleted = serializers.BooleanField()
    id = serializers.IntegerField()


class MCPRegistryDeleteResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField()
    result = MCPRegistryDeleteResultSerializer()
