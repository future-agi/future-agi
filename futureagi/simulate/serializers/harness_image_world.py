"""Request and response contracts for container-image world inspections."""

import re

from rest_framework import serializers

from simulate.models.harness_image_world import (
    PERSONAL_DATA_ACTIONS,
    RELEASE_NAME_MAX_LENGTH,
    RELEASE_NAME_REGEX,
    REVIEW_SECTIONS,
)

_CONTROL_CHAR_RE = re.compile(r"[\x00-\x1f\x7f]")
_MAX_SUPPLIED_ARTIFACT_BYTES = 5 * 1024 * 1024  # 5 MiB

CONTAINER_IMAGE_PURPOSES: tuple[str, ...] = ("world", "agent")
DEFAULT_CONTAINER_IMAGE_PURPOSE: str = "world"

CONTAINER_IMAGE_INPUT_MODALITIES: tuple[str, ...] = (
    "auto",
    "text",
    "ocr_document",
    "speech_asr",
    "multimodal_vqa",
    "procedural_sim",
)

AGENT_CONTRACT_PROTOCOLS: tuple[str, ...] = (
    "http_multipart",
    "http_json",
    "http_alk_invoke",
    "cli_subprocess",
    "subprocess",
)


class HarnessImageAgentContractSerializer(serializers.Serializer):
    """Detected or selected invocation contract for an agent container image."""

    protocol = serializers.ChoiceField(choices=AGENT_CONTRACT_PROTOCOLS)
    method = serializers.CharField(
        max_length=16,
        required=False,
        allow_blank=True,
        allow_null=True,
        default="POST",
    )
    path = serializers.CharField(
        max_length=512,
        required=False,
        allow_blank=True,
        allow_null=True,
        default=None,
    )
    port = serializers.IntegerField(
        min_value=1,
        max_value=65535,
        required=False,
        allow_null=True,
        default=None,
    )
    field_name = serializers.CharField(
        max_length=128,
        required=False,
        allow_blank=True,
        allow_null=True,
        default=None,
    )
    content_type = serializers.CharField(
        max_length=128,
        required=False,
        allow_blank=True,
        allow_null=True,
        default=None,
    )
    detected_input_modality = serializers.CharField(
        max_length=64,
        required=False,
        allow_blank=True,
        allow_null=True,
        default=None,
    )
    command = serializers.ListField(
        child=serializers.CharField(max_length=512),
        required=False,
        default=list,
    )
    confidence = serializers.FloatField(
        min_value=0.0,
        max_value=1.0,
        required=False,
        default=0.0,
    )
    evidence = serializers.ListField(
        child=serializers.CharField(max_length=512),
        required=False,
        default=list,
    )


class HarnessImageWorldRegistryAuthSerializer(serializers.Serializer):
    """Ephemeral read-only private registry credentials (never persisted or returned)."""

    username = serializers.CharField(
        max_length=256,
        required=False,
        allow_blank=True,
        default="",
        trim_whitespace=False,
        write_only=True,
    )
    token = serializers.CharField(
        max_length=2048,
        trim_whitespace=False,
        write_only=True,
    )

    def validate_username(self, value: str) -> str:
        if _CONTROL_CHAR_RE.search(value):
            raise serializers.ValidationError(
                "Registry username contains disallowed control characters."
            )
        return value

    def validate_token(self, value: str) -> str:
        if not value.strip():
            raise serializers.ValidationError("Registry token must not be blank.")
        if _CONTROL_CHAR_RE.search(value):
            raise serializers.ValidationError(
                "Registry token contains disallowed control characters."
            )
        return value


class HarnessImageWorldInspectRequestSerializer(serializers.Serializer):
    image_ref = serializers.CharField(
        max_length=1024,
        trim_whitespace=False,
        allow_blank=True,
        help_text=(
            "OCI image reference pinned with @sha256:<64-hex> or a tagged ref "
            "(resolved and pinned to its digest during inspect)."
        ),
    )
    runtime = serializers.CharField(
        max_length=64,
        required=False,
        trim_whitespace=True,
        allow_blank=True,
        help_text=(
            "Container world runtime (auto, postgres_rest, postgres_mcp, "
            "mysql_rest, mysql_mcp, sqlite_rest, sqlite_mcp). Optional when purpose='agent'."
        ),
    )
    name = serializers.RegexField(
        RELEASE_NAME_REGEX,
        max_length=RELEASE_NAME_MAX_LENGTH,
        required=False,
        allow_blank=False,
        allow_null=True,
        help_text="Optional release slug matching ^[a-z][a-z0-9_]*$.",
    )
    purpose = serializers.ChoiceField(
        choices=CONTAINER_IMAGE_PURPOSES,
        required=False,
        default=DEFAULT_CONTAINER_IMAGE_PURPOSE,
        help_text=(
            "Container image purpose: 'world' (default, simulate the world this image serves) "
            "or 'agent' (test the agent in this image)."
        ),
    )
    input_modality = serializers.ChoiceField(
        choices=CONTAINER_IMAGE_INPUT_MODALITIES,
        required=False,
        allow_null=True,
        help_text=(
            "Optional agent input modality hint/override when purpose is 'agent' "
            "(auto, text, ocr_document, speech_asr, multimodal_vqa, procedural_sim)."
        ),
    )
    registry_auth = HarnessImageWorldRegistryAuthSerializer(
        required=False,
        allow_null=True,
        write_only=True,
        help_text="Optional ephemeral read-only registry credentials.",
    )
    openapi_spec = serializers.CharField(
        required=False,
        allow_blank=True,
        allow_null=True,
        trim_whitespace=False,
        max_length=_MAX_SUPPLIED_ARTIFACT_BYTES,
        write_only=True,
        help_text="Optional customer-supplied OpenAPI spec (JSON or YAML string); marked 'supplied' in review and sealed metadata.",
    )
    mcp_tools = serializers.CharField(
        required=False,
        allow_blank=True,
        allow_null=True,
        trim_whitespace=False,
        max_length=_MAX_SUPPLIED_ARTIFACT_BYTES,
        write_only=True,
        help_text="Optional customer-supplied MCP tools definition (JSON string); marked 'supplied' in review and sealed metadata.",
    )
    schema_sql = serializers.CharField(
        required=False,
        allow_blank=True,
        allow_null=True,
        trim_whitespace=False,
        max_length=_MAX_SUPPLIED_ARTIFACT_BYTES,
        write_only=True,
        help_text="Optional customer-supplied SQL DDL dump (schema only; row values are never kept); marked 'supplied' in review and sealed metadata.",
    )

    def _check_supplied_size(self, value: str | None, label: str) -> str | None:
        if value is None or not value.strip():
            return None
        if len(value.encode("utf-8")) > _MAX_SUPPLIED_ARTIFACT_BYTES:
            raise serializers.ValidationError(
                f"Supplied {label} exceeds the 5 MiB maximum size."
            )
        return value

    def validate_openapi_spec(self, value):
        return self._check_supplied_size(value, "openapi_spec")

    def validate_mcp_tools(self, value):
        return self._check_supplied_size(value, "mcp_tools")

    def validate_schema_sql(self, value):
        return self._check_supplied_size(value, "schema_sql")

    def validate(self, attrs):
        purpose = attrs.get("purpose", DEFAULT_CONTAINER_IMAGE_PURPOSE)
        if "runtime" not in attrs:
            if purpose == "agent":
                attrs["runtime"] = "auto"
            else:
                raise serializers.ValidationError(
                    {"runtime": ["This field is required."]}
                )
        return attrs


class HarnessImageWorldReviewRequestSerializer(serializers.Serializer):
    section = serializers.ChoiceField(choices=REVIEW_SECTIONS)
    approved = serializers.BooleanField()
    personal_data_actions = serializers.DictField(
        child=serializers.ChoiceField(choices=PERSONAL_DATA_ACTIONS),
        required=False,
        help_text="Optional per-column personal data action overrides keyed by 'table.column'.",
    )


class HarnessImageWorldPublishRequestSerializer(serializers.Serializer):
    name = serializers.RegexField(
        RELEASE_NAME_REGEX,
        max_length=RELEASE_NAME_MAX_LENGTH,
        required=False,
        allow_blank=False,
        allow_null=True,
        help_text="Optional release slug matching ^[a-z][a-z0-9_]*$.",
    )


class HarnessImageWorldBuildRequestSerializer(serializers.Serializer):
    name = serializers.RegexField(
        RELEASE_NAME_REGEX,
        max_length=RELEASE_NAME_MAX_LENGTH,
        required=False,
        allow_blank=False,
        allow_null=True,
        help_text="Optional release slug matching ^[a-z][a-z0-9_]*$.",
    )
    purpose = serializers.ChoiceField(
        choices=CONTAINER_IMAGE_PURPOSES,
        required=False,
        allow_null=True,
        help_text=(
            "Optional build purpose ('world' or 'agent'). Defaults to the inspected image's purpose."
        ),
    )
    agent_contract = HarnessImageAgentContractSerializer(
        required=False,
        allow_null=True,
        help_text="Selected invocation contract candidate when purpose is 'agent'.",
    )
    input_modality = serializers.ChoiceField(
        choices=CONTAINER_IMAGE_INPUT_MODALITIES,
        required=False,
        allow_null=True,
        help_text=(
            "Optional agent input modality ('auto', 'text', 'ocr_document', "
            "'speech_asr', 'multimodal_vqa', 'procedural_sim')."
        ),
    )


class HarnessImageWorldResponseSerializer(serializers.Serializer):
    id = serializers.UUIDField()
    name = serializers.CharField()
    image_ref = serializers.CharField()
    runtime = serializers.CharField()
    purpose = serializers.SerializerMethodField()
    agent_contract_candidates = serializers.SerializerMethodField()
    agent_contract = serializers.SerializerMethodField()
    input_modality = serializers.SerializerMethodField()
    probe_source = serializers.CharField(allow_blank=True)
    resolved_image_digest = serializers.CharField(allow_blank=True)
    status = serializers.SerializerMethodField()
    design_job_id = serializers.UUIDField(allow_null=True, read_only=True)
    tables = serializers.ListField(child=serializers.DictField())
    tools = serializers.ListField(child=serializers.DictField())
    personal_data = serializers.ListField(child=serializers.DictField())
    relationships = serializers.ListField(child=serializers.DictField())
    stages = serializers.ListField(child=serializers.DictField())
    not_read = serializers.ListField(child=serializers.DictField())
    artifact_sources = serializers.SerializerMethodField()
    reviews = serializers.DictField(child=serializers.BooleanField())
    checks = serializers.DictField(child=serializers.CharField())
    check_details = serializers.DictField()
    release_digest = serializers.CharField(allow_null=True, allow_blank=True)
    suite_digest = serializers.CharField(allow_null=True, allow_blank=True)
    scenario_count = serializers.IntegerField()
    inspected_at = serializers.DateTimeField(allow_null=True)
    created_at = serializers.DateTimeField()
    updated_at = serializers.DateTimeField()

    def get_status(self, obj) -> str:
        from simulate.services.harness_image_worlds import effective_inspection_status

        return effective_inspection_status(obj)

    def get_artifact_sources(self, obj) -> dict[str, str]:
        from simulate.services.harness_image_worlds import normalize_artifact_sources

        return normalize_artifact_sources(getattr(obj, "artifact_sources", None))

    def get_purpose(self, obj) -> str:
        from simulate.services.harness_image_worlds import extract_inspection_purpose

        return extract_inspection_purpose(obj)

    def get_agent_contract_candidates(self, obj) -> list[dict]:
        from simulate.services.harness_image_worlds import (
            extract_agent_contract_candidates,
        )

        return extract_agent_contract_candidates(obj)

    def get_agent_contract(self, obj) -> dict | None:
        from simulate.services.harness_image_worlds import (
            extract_selected_agent_contract,
        )

        return extract_selected_agent_contract(obj)

    def get_input_modality(self, obj) -> str | None:
        from simulate.services.harness_image_worlds import extract_input_modality

        return extract_input_modality(obj)


class HarnessImageWorldListResponseSerializer(serializers.Serializer):
    results = HarnessImageWorldResponseSerializer(many=True)


class HarnessReleaseContainerImageSerializer(serializers.Serializer):
    """Pinned container image provenance when a release was built from a container image."""

    image_ref = serializers.CharField(allow_null=True)
    resolved_image_digest = serializers.CharField(allow_null=True)
    runtime = serializers.CharField(allow_null=True)
    inspected_at = serializers.CharField(allow_null=True)
    artifact_sources = serializers.DictField(
        child=serializers.CharField(), required=False, allow_null=True
    )
