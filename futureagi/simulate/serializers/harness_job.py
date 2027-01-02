from __future__ import annotations

import math
import re
import uuid
from collections.abc import Mapping
from typing import Any, get_args
from urllib.parse import urlsplit

from django.conf import settings
from drf_yasg import openapi
from rest_framework import serializers

from simulate.constants.harness_environment import (
    environment_name_error,
    sanitize_environment_name,
)
from simulate.constants.url_gym import (
    MAX_URL_GYM_EXTRA_ORIGINS,
    MAX_URL_GYM_MAX_STATES,
    MAX_URL_GYM_OPENAPI_BYTES,
    MIN_URL_GYM_MAX_STATES,
    URL_GYM_DEFAULT_MAX_STATES,
    URL_GYM_MAX_URL_LENGTH,
    CaptureWritePolicy,
    UrlGymMode,
    UrlGymTrack,
)
from simulate.credential_validation import (
    MAX_AGENT_ENV_NAMES,
    MAX_CHOICE_NAMES,
    MAX_ENV_CHOICES,
    STORED_PREFIX_ERROR,
    check_credential_values,
    check_variable_values,
    filter_user_environment_names,
    has_encrypted_prefix,
    is_runner_reserved_environment,
    is_sensitive_environment_name,
    usable_env_choices,
)
from simulate.held_back_metadata import FULL_SCOPE_READ_AT, HELD_BACK_METADATA_KEY
from simulate.models.harness_versioning import TaskSplit
from simulate.models.hosted_harness import (
    MAX_SCENARIOS_PER_JOB,
    MAX_SEED,
    HostedHarnessJob,
)
from simulate.models.run_policy import MAX_RUN_CREDITS
from simulate.serializers.harness_source_selection import (
    HarnessDesignSourceSelectionSerializer,
)
from simulate.serializers.hosted_harness_conversation import (
    HarnessConversationReadSerializer,
)
from simulate.serializers.run_policy import RunLimitCreditsField
from simulate.services.connected_agent_config import (
    CHAT_TRANSPORTS,
    PROCESS_NEEDS_CODE,
    TARGET_SYSTEM_PROMPT_MAX_CHARS,
    ChatTransportError,
    ConnectionFieldError,
    chat_transport_config,
    chat_transport_of,
    is_chat_url,
    validate_connection,
)
from simulate.services.harness_build_overrides import (
    NATIVE_PYTHONS,
    NODE_LOCKFILE,
)
from simulate.services.harness_credentials import (
    agent_version_secret_ref,
    infer_credential_purpose,
)
from simulate.services.phone_telephony import (
    E164_PATTERN,
    PHONE_DESTINATION_NOT_ALLOWED,
    dial_destination_error,
)
from simulate.services.run_limit_unit import CREDIT_UNIT_HELP
from simulate.services.url_gym import (
    validate_website_auth_secret_ref,
    validate_website_source,
)
from simulate.types import UnprovedNext
from tfc.utils.api_serializers import StrictInputSerializer
from tfc.utils.serializer_fields import JsonValueField

# A chat endpoint's mapping: JSON structure, never a secret (`chat_transport_config`). A
# process agent's command is never one: `validate_config` refuses the process transport.
_CHAT_MAPPING_FIELDS = frozenset({"request_template", "sse", "frames"})
# Every key `chat_transport_config` reads; the job forwards its checked copy of them.
_CHAT_TRANSPORT_KEYS = frozenset(
    {"transport", "request_template", "response_path", "sse", "frames", "session_path"}
)

HARNESS_OPERATION_KEY = openapi.Parameter(
    "Idempotency-Key",
    openapi.IN_HEADER,
    description="A fresh UUID per build or run; reuse it only to repeat the same operation.",
    type=openapi.TYPE_STRING,
    required=True,
)

# Port-generic loopback pattern for the C4 §7 Channel-1 literal-endpoint scan.
# The declared fixed port is unknowable platform-side (the bundle is authored
# in-sandbox), so the match is any port on localhost / 127.0.0.1 / [::1].

_LOOPBACK_ENDPOINT_RE = re.compile(r"(?:localhost|127\.0\.0\.1|\[::1\]):\d+")

# A folder inside the repository, relative to its root: no leading slash, no "." or
# ".." segment, no empty segment, no trailing slash. Empty means the root.
_RELATIVE_PATH = r"(?!/)(?!.*(^|/)\.{1,2}(/|$))[A-Za-z0-9._-]+(/[A-Za-z0-9._-]+)*"
SUBFOLDER_PATTERN = rf"^{_RELATIVE_PATH}$"
BLANK_OR_SUBFOLDER_PATTERN = rf"^(?:{_RELATIVE_PATH})?$"
_FILE_PATH = re.compile(SUBFOLDER_PATTERN)
MAX_PATH_LENGTH = 512


def source_entry(value: object) -> str:
    """The entry file a source names, a relative path, or blank when it is not one."""
    entry = value.strip() if isinstance(value, str) else ""
    if len(entry) > MAX_PATH_LENGTH or not _FILE_PATH.fullmatch(entry):
        return ""
    return entry


# An agent's own chat reply deadline in the harness job's agent config, as `voice_call_timeout_seconds` is for voice.
CHAT_CALL_TIMEOUT_KEY = "chat_call_timeout_seconds"
# The harness never waits past a build's own budget.
MAX_CHAT_CALL_TIMEOUT_SECONDS = 3300


def _chat_call_timeout(raw: object) -> bool:
    """Whether a chat reply deadline is a number of seconds, or a number written as text, the harness can use."""
    if isinstance(raw, bool) or not isinstance(raw, (int, float, str)):
        return False
    try:
        seconds = float(raw)
    except ValueError:
        return False
    return 0 < seconds <= MAX_CHAT_CALL_TIMEOUT_SECONDS


class RunVersionLabelSerializer(serializers.Serializer):
    """A pinned version as a run shows it: its id and label such as "v3"."""

    id = serializers.UUIDField(read_only=True)
    label = serializers.CharField(read_only=True, allow_null=True)
    git_ref = serializers.CharField(
        read_only=True, required=False, allow_null=True, default=None
    )
    commit_sha = serializers.CharField(
        read_only=True, required=False, allow_null=True, default=None
    )

    def to_representation(self, instance: Any) -> dict[str, Any]:
        data: dict[str, Any] = super().to_representation(instance)
        if data.get("git_ref") is None:
            data.pop("git_ref", None)
        if data.get("commit_sha") is None:
            data.pop("commit_sha", None)
        return data


class RunLockedVersionLabelSerializer(serializers.Serializer):
    """The locked version a run of a split ran under, such as "2026.11.1", and whether
    it is locked still."""

    id = serializers.UUIDField(read_only=True)
    label = serializers.CharField(read_only=True)  # type: ignore[assignment]  # the API field is named label, as Field's own
    locked = serializers.BooleanField(read_only=True)


class SecretReferenceSerializer(serializers.Serializer):
    manager = serializers.ChoiceField(choices=("platform-vault", "platform-config"))
    key = serializers.CharField(max_length=255)
    version = serializers.CharField(max_length=255, required=False, allow_null=True)
    purpose = serializers.ChoiceField(
        choices=(
            "target_provider",
            "simulator_provider",
            "source_checkout",
            "browser_provider",
            "target_site_login",
        )
    )


class HarnessAgentSecretReferenceSerializer(SecretReferenceSerializer):
    manager = serializers.ChoiceField(
        choices=("platform-vault", "platform-config", "harness_environment_file")
    )

    def validate(self, attrs):
        if attrs.get("manager") == "harness_environment_file":
            try:
                uuid.UUID(str(attrs["key"]))
            except (TypeError, ValueError):
                raise serializers.ValidationError(
                    {
                        "key": (
                            "uploaded credential file reference key must be a valid"
                            " UUID"
                        )
                    }
                ) from None
        return attrs


class WebsiteSourceSerializer(StrictInputSerializer):
    """Typed website-capture source payload for URL-to-Gym builds."""

    url = serializers.URLField(max_length=URL_GYM_MAX_URL_LENGTH)
    mode = serializers.ChoiceField(
        choices=UrlGymMode.choices,
        default=UrlGymMode.AUTO,
        required=False,
    )
    auth_secret_alias = serializers.CharField(
        max_length=255,
        required=False,
        allow_blank=False,
        allow_null=True,
    )
    openapi_spec = serializers.CharField(
        max_length=MAX_URL_GYM_OPENAPI_BYTES,
        required=False,
        allow_blank=False,
        allow_null=True,
    )
    extra_origins = serializers.ListField(
        child=serializers.CharField(max_length=255),
        max_length=MAX_URL_GYM_EXTRA_ORIGINS,
        required=False,
        default=list,
    )
    max_states = serializers.IntegerField(
        min_value=MIN_URL_GYM_MAX_STATES,
        max_value=MAX_URL_GYM_MAX_STATES,
        default=URL_GYM_DEFAULT_MAX_STATES,
        required=False,
    )
    capture_write_policy = serializers.ChoiceField(
        choices=CaptureWritePolicy.choices,
        default=CaptureWritePolicy.BLOCK,
        required=False,
    )
    authorization_attested = serializers.BooleanField()
    target_is_test_tenant = serializers.BooleanField(default=False, required=False)


class _FiniteFloatField(serializers.FloatField):
    """FloatField that rejects ``NaN`` and infinite values."""

    def to_internal_value(self, data: Any) -> float:
        value = float(super().to_internal_value(data))
        if not math.isfinite(value):
            raise serializers.ValidationError("Value must be a finite number.")
        return value


class UrlGymProvenanceSerializer(serializers.Serializer):
    """Typed schema validator for ``url-gym-provenance.json`` written by ALK authoring."""

    schema_version = serializers.CharField(
        max_length=64, required=False, allow_blank=True, allow_null=True
    )
    track = serializers.ChoiceField(choices=UrlGymTrack.choices)
    reasons = serializers.ListField(
        child=serializers.CharField(max_length=128),
        required=False,
        default=list,
    )
    target_url = serializers.URLField(
        max_length=URL_GYM_MAX_URL_LENGTH, required=False, allow_null=True
    )
    final_url = serializers.URLField(
        max_length=URL_GYM_MAX_URL_LENGTH,
        required=False,
        allow_blank=True,
        allow_null=True,
    )
    redirect_url = serializers.URLField(
        max_length=URL_GYM_MAX_URL_LENGTH,
        required=False,
        allow_blank=True,
        allow_null=True,
    )
    requested_mode = serializers.ChoiceField(
        choices=UrlGymMode.choices, required=False, allow_null=True
    )
    mode = serializers.ChoiceField(
        choices=UrlGymMode.choices, required=False, allow_null=True
    )
    capture_epoch_ms = serializers.IntegerField(
        min_value=0,
        max_value=9_223_372_036_854_775_807,
        required=False,
        allow_null=True,
    )
    origins = serializers.ListField(
        child=serializers.CharField(max_length=255),
        required=False,
        default=list,
    )
    origins_count = serializers.IntegerField(
        min_value=0, required=False, allow_null=True
    )
    states = serializers.IntegerField(min_value=0, required=False, allow_null=True)
    exchanges = serializers.IntegerField(min_value=0, required=False, allow_null=True)
    miss_rate = _FiniteFloatField(
        min_value=0.0, max_value=1.0, required=False, allow_null=True
    )
    critic_iterations = serializers.IntegerField(
        min_value=0, required=False, allow_null=True
    )
    structural_score = _FiniteFloatField(
        min_value=0.0, max_value=1.0, required=False, allow_null=True
    )
    structural_scores = serializers.DictField(
        child=_FiniteFloatField(min_value=0.0, max_value=1.0),
        required=False,
        default=dict,
    )
    archive_digest = serializers.CharField(
        max_length=128, required=False, allow_blank=True, allow_null=True
    )

    def to_internal_value(self, data: Any) -> dict[str, Any]:
        if not isinstance(data, Mapping):
            raise serializers.ValidationError(
                "provenance payload must be a JSON object"
            )
        normalized = dict(data)
        raw_origins = normalized.get("origins")
        if isinstance(raw_origins, int) and not isinstance(raw_origins, bool):
            normalized.setdefault("origins_count", raw_origins)
            normalized["origins"] = []
        elif isinstance(raw_origins, list):
            coerced_origins: list[Any] = []
            for item in raw_origins:
                if isinstance(item, Mapping) and isinstance(item.get("host"), str):
                    coerced_origins.append(item["host"])
                else:
                    coerced_origins.append(item)
            normalized["origins"] = coerced_origins
        raw_scores = normalized.get("structural_scores")
        if raw_scores == [] or raw_scores is None:
            normalized["structural_scores"] = {}
        return dict(super().to_internal_value(normalized))


class HarnessBuildOptionsSerializer(serializers.Serializer):
    """Allowlisted pre-build overrides persisted to ``payload.metadata.build_overrides``."""

    python_version = serializers.ChoiceField(
        choices=NATIVE_PYTHONS,
        required=False,
        allow_null=True,
    )
    node_lockfile = serializers.ChoiceField(
        choices=NODE_LOCKFILE,
        required=False,
        allow_null=True,
    )
    python_extras = serializers.ListField(
        child=serializers.RegexField(
            r"^[A-Za-z0-9]+(?:[-_.][A-Za-z0-9]+)*$", max_length=40
        ),
        max_length=8,
        required=False,
    )


class HarnessSourceSerializer(serializers.Serializer):
    kind = serializers.ChoiceField(
        choices=("github", "archive", "bundle", "remote", "provider", "website")
    )
    repository = serializers.RegexField(
        r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$", required=False, allow_null=True
    )
    ref = serializers.RegexField(r"^[A-Za-z0-9._/-]+$", required=False, allow_null=True)
    commit_sha = serializers.RegexField(
        r"^[0-9a-fA-F]{40}$", required=False, allow_null=True
    )
    # A scanned branch head is carried for reproducible checkout, but only an
    # explicit pin opts the environment out of subsequent branch watching.
    commit_sha_explicit = serializers.BooleanField(default=False)
    installation_id = serializers.CharField(
        max_length=255, required=False, allow_null=True
    )
    subfolder = serializers.RegexField(
        BLANK_OR_SUBFOLDER_PATTERN,
        max_length=512,
        required=False,
        allow_null=True,
        allow_blank=True,
    )
    entry = serializers.RegexField(
        BLANK_OR_SUBFOLDER_PATTERN,
        max_length=512,
        required=False,
        allow_null=True,
        allow_blank=True,
    )
    archive_artifact_id = serializers.UUIDField(required=False, allow_null=True)
    bundle_artifact_id = serializers.UUIDField(required=False, allow_null=True)
    endpoint = serializers.URLField(required=False, allow_null=True)
    website = WebsiteSourceSerializer(required=False, allow_null=True)
    visibility = serializers.ChoiceField(
        choices=("public", "private"), default="public"
    )
    # Inline plaintext environment values (C4 §7 Channel 1). The most
    # platform-visible literal-endpoint channel: scanned at submit for W>1
    # requests (HarnessJobCreateSerializer.validate).
    environment_values = serializers.DictField(
        child=serializers.CharField(max_length=65_536, trim_whitespace=False),
        required=False,
    )
    build_options = HarnessBuildOptionsSerializer(required=False, allow_null=True)

    def validate_environment_values(self, values):
        problems = check_credential_values(values)
        if problems:
            raise serializers.ValidationError(problems[0])
        sensitive = sorted(
            name for name in values if is_sensitive_environment_name(name)
        )
        if sensitive:
            raise serializers.ValidationError(
                "credential-looking names are not allowed in inline "
                "source.environment_values; submit them via secret_values "
                "(or credential_values / agent.secret_refs): "
                f"{', '.join(sensitive)}"
            )
        if any(has_encrypted_prefix(item) for item in values.values()):
            raise serializers.ValidationError(STORED_PREFIX_ERROR)
        return values

    def validate(self, attrs):
        kind = attrs["kind"]
        if attrs.get("subfolder") and kind != "github":
            raise serializers.ValidationError(
                {"subfolder": "only a github source names a folder"}
            )
        if attrs.get("subfolder") and not getattr(
            settings, "HARNESS_SOURCE_SUBFOLDER_ENABLED", False
        ):
            raise serializers.ValidationError(
                {"subfolder": "not supported yet; builds use the repository root"}
            )
        if attrs.get("website") is not None and kind != "website":
            raise serializers.ValidationError(
                {"website": "only a website source accepts website configuration"}
            )
        if kind == "github":
            if not attrs.get("repository"):
                raise serializers.ValidationError(
                    {"repository": "required for github sources"}
                )
            if attrs["visibility"] == "private" and not attrs.get("installation_id"):
                raise serializers.ValidationError(
                    {
                        "installation_id": (
                            "This repository is private. Install the Future AGI "
                            "GitHub App on it and enter its installation ID."
                        )
                    }
                )
        elif kind == "bundle":
            missing = {
                field: "required for bundle sources"
                for field in ("bundle_artifact_id", "archive_artifact_id")
                if not attrs.get(field)
            }
            if missing:
                raise serializers.ValidationError(missing)
        elif kind == "archive" and not attrs.get("archive_artifact_id"):
            raise serializers.ValidationError(
                {"archive_artifact_id": "required for archive sources"}
            )
        elif kind == "remote" and not attrs.get("endpoint"):
            raise serializers.ValidationError(
                {"endpoint": "required for remote sources"}
            )
        elif kind == "website":
            website = attrs.get("website")
            if not website:
                raise serializers.ValidationError(
                    {"website": "required for website sources"}
                )
            # When nested under HarnessJobCreateSerializer, secret_refs live on the
            # sibling ``agent`` object and are cross-checked in its validate().
            is_standalone = self.parent is None
            try:
                validate_website_source(
                    website,
                    secret_refs=self.context.get("secret_refs") or (),
                    validate_secret_refs=is_standalone,
                )
            except serializers.ValidationError as exc:
                raise serializers.ValidationError({"website": exc.detail}) from exc
        return attrs


# Connectors whose transport carries audio. ``auto`` is unresolved at admission
# time, so it is permitted here and settled during authoring.
VOICE_CONNECTORS = ("livekit", "vapi", "retell", "phone")

# Connectors that reach an already-running agent, so the run carries no source tree.
CUA_ENDPOINT = "cua_endpoint"
PROVIDER_TARGET_CONNECTORS = {
    "vapi",
    "retell",
    "retell_chat",
    "phone",
    "livekit",
    "http",
    CUA_ENDPOINT,
}

# Our own agent (contract §6.4): runs in the harness from a spec, so it has no source either.
HOSTED_AGENT = "hosted_agent"
# A connected code agent on a ready environment, adapted and run as ALK's declared agent
# (`simulate.services.harness_code_agents`).
MCP_CLIENT = "mcp_client"
HOSTED_AGENT_CONFIG = ("name", "instructions", "model")
HOSTED_AGENT_MODELS = ("vertex_ai/gemini-3.7-flash", "vertex_ai/gemini-3.8-flash")
# Matches ALK ``ProviderImportSpec.public_capability`` (``fi/alk/harness/provider_import.py``).
_PUBLIC_CAPABILITY_RE = re.compile(r"^[a-z][a-z0-9_]*$")
_HOSTED_AGENT_MODEL_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/-]{0,127}$")


def is_valid_hosted_agent_model(value: object) -> bool:
    """Accept curated hosted models and self-hosted gateway/BYOK model IDs."""
    if not isinstance(value, str):
        return False
    cleaned = value.strip()
    if not cleaned:
        return False
    return cleaned in HOSTED_AGENT_MODELS or bool(
        _HOSTED_AGENT_MODEL_RE.fullmatch(cleaned)
    )


def names_agent_version(agent, metadata) -> bool:
    metadata = metadata or {}
    return (
        agent.get("connector") == "auto"
        and bool(metadata.get("agent_definition_id"))
        and bool(metadata.get("agent_version_id"))
    )


# Mirrors the SDK's own E.164 rule so a malformed number is refused at admission.
_E164 = E164_PATTERN
_PHONE_FIXED_NATIONAL_DIGITS = (("91", 10), ("1", 10))


def phone_number_error(value: str) -> str | None:
    """The reason ``value`` is not a dialable number, or None when it is."""
    number = str(value or "").strip()
    if not _E164.fullmatch(number):
        return "phone_number must be in E.164 format, e.g. +14155551234"
    digits = number[1:]
    for country, length in _PHONE_FIXED_NATIONAL_DIGITS:
        if digits.startswith(country):
            if len(digits) - len(country) != length:
                return (
                    f"phone_number must have exactly {length} digits after the "
                    f"+{country} country code"
                )
            break
    return None


class HarnessAgentConfigChangeSerializer(StrictInputSerializer):
    phone_number = serializers.CharField(max_length=512, required=False)
    agent_name = serializers.CharField(max_length=512, required=False)
    target_speaks_first = serializers.BooleanField(required=False)

    def validate_phone_number(self, value):
        error = phone_number_error(value)
        if error:
            raise serializers.ValidationError(error)
        cleaned = value.strip()
        if destination_error := dial_destination_error(cleaned):
            raise serializers.ValidationError(
                destination_error, code=PHONE_DESTINATION_NOT_ALLOWED
            )
        return cleaned


def _declared_tools(value: Any) -> bool:
    """A declared agent's tools: each a name, a description and a JSON Schema object."""
    return isinstance(value, list) and all(
        isinstance(tool, dict)
        and set(tool) <= {"name", "description", "parameters"}
        and isinstance(tool.get("name"), str)
        and isinstance(tool.get("description", ""), str)
        and isinstance(tool.get("parameters", {}), dict)
        for tool in value
    )


class HarnessAgentSerializer(serializers.Serializer):
    connector = serializers.ChoiceField(
        choices=(
            "livekit",
            "vapi",
            "retell",
            "retell_chat",
            "http",
            "chat_endpoint",
            "phone",
            "auto",
            HOSTED_AGENT,
            MCP_CLIENT,
            CUA_ENDPOINT,
        )
    )
    mode = serializers.ChoiceField(
        choices=("connect_only", "environment_backed", "provider_import"),
        required=False,
        allow_null=True,
    )
    # Who places the call. Declared on the agent rather than left to an
    # ``config`` scalar so an unsupported value is refused at admission instead
    # of riding to the guest and being ignored there.
    call_direction = serializers.ChoiceField(
        choices=("inbound", "outbound"),
        required=False,
        allow_null=True,
        help_text=(
            "inbound: the simulated caller dials the agent. outbound: the agent "
            "dials the simulated caller. Voice connectors only."
        ),
    )
    # A JSONField, not a DictField: the OpenAPI generator renders an untyped
    # DictField as a map of strings, and the frontend's generated request
    # validator then rejects the booleans the preflight and build forms
    # send here (`inbound`, `target_speaks_first`), which the backend reads
    # as booleans. A JSONField renders as a plain object; `validate_config`
    # still requires an object and rejects secrets.
    config = serializers.JSONField(default=dict)
    secret_refs = serializers.DictField(
        child=HarnessAgentSecretReferenceSerializer(), required=False, default=dict
    )

    def validate_config(self, value):
        if not isinstance(value, dict):
            raise serializers.ValidationError("config must be an object")
        for name in ("inbound", "target_speaks_first"):
            if name in value and not isinstance(value[name], bool):
                raise serializers.ValidationError(f"{name} must be a boolean")
        # How long one chat reply may take; absent, the harness keeps its 300 s default. Capped at the build's budget.
        if CHAT_CALL_TIMEOUT_KEY in value and not _chat_call_timeout(
            value[CHAT_CALL_TIMEOUT_KEY]
        ):
            raise serializers.ValidationError(
                f"{CHAT_CALL_TIMEOUT_KEY} must be a number of seconds above 0 and at most "
                f"{MAX_CHAT_CALL_TIMEOUT_SECONDS}"
            )
        if chat_transport_of(value) == "process":
            # Before the scalar check, so a process agent's command list gets this answer.
            raise serializers.ValidationError(PROCESS_NEEDS_CODE)
        secret_names = ("token", "secret", "password", "api_key", "private_key")
        invalid = []
        for key, item in value.items():
            if any(marker in str(key).lower() for marker in secret_names):
                invalid.append(str(key))
                continue
            if key == "dynamic_variables" and isinstance(item, dict):
                if all(
                    isinstance(name, str) and isinstance(entry, (str, int, float, bool))
                    for name, entry in item.items()
                ):
                    continue
            if key == "tools" and _declared_tools(item):
                # A code agent's declared tools (`validate` allows them on no other connector).
                continue
            if key in _CHAT_MAPPING_FIELDS and isinstance(item, (dict, list)):
                # How a chat endpoint's turns and replies map; `validate` checks its shape.
                continue
            if not isinstance(item, (str, int, float, bool)):
                invalid.append(str(key))
        if invalid:
            raise serializers.ValidationError(
                "config must contain scalar non-secret values; move "
                f"{', '.join(sorted(invalid))} to credential values/secret_refs"
            )
        return value

    def validate_secret_refs(self, value):
        for alias, reference in value.items():
            if not alias or not alias.replace("_", "").isalnum():
                raise serializers.ValidationError(
                    f"invalid environment-variable alias: {alias!r}"
                )
            if alias.upper().startswith("SIMULATOR_"):
                raise serializers.ValidationError(
                    "SIMULATOR_ aliases are reserved for platform-managed credentials"
                )
            if is_runner_reserved_environment(alias):
                raise serializers.ValidationError(
                    f"runner-reserved environment-variable alias: {alias!r}"
                )
            if reference["manager"] not in (
                "platform-vault",
                "harness_environment_file",
            ):
                raise serializers.ValidationError(
                    "agent secret_refs only accept manager platform-vault or "
                    "harness_environment_file"
                )
            if reference["purpose"] not in (
                "target_provider",
                "browser_provider",
                "target_site_login",
            ):
                raise serializers.ValidationError(
                    "agent secret_refs only accept purpose target_provider, "
                    "browser_provider, or target_site_login"
                )
        return value

    def validate(self, attrs):
        connector = attrs["connector"]
        mode = attrs.get("mode")
        config = attrs.get("config") or {}
        if config.get("surface_access") in {"raw_cdp", "raw_vnc"}:
            raise serializers.ValidationError(
                {
                    "config": (
                        "remote_raw_surface_unsupported: use the alk.cua-turn.v1 "
                        "protocol or run the agent in the sandbox"
                    )
                }
            )
        if connector == HOSTED_AGENT:
            return self._validate_hosted_agent(attrs)
        if connector == MCP_CLIENT:
            return self._validate_code_agent(attrs)
        if "tools" in config:
            raise serializers.ValidationError(
                {"config": "only a code agent is declared by its tools"}
            )
        provider_connector = "retell" if connector == "retell_chat" else connector
        # A chat target has no call to place in either direction, so a direction
        # here means the caller has the wrong connector rather than a preference
        # worth silently dropping.
        if attrs.get("call_direction") and connector not in (
            *VOICE_CONNECTORS,
            "auto",
        ):
            raise serializers.ValidationError(
                {
                    "call_direction": (
                        "call_direction applies to voice connectors "
                        f"({', '.join(VOICE_CONNECTORS)}); {connector} is chat"
                    )
                }
            )
        if "phone_number" in config and connector == "livekit":
            if mode != "connect_only":
                raise serializers.ValidationError(
                    {"mode": "LiveKit targets support connect_only only"}
                )
            needs_only = (
                "a LiveKit agent reached by phone needs only phone_number and "
                "target_system_prompt"
            )
            if str(config.get("agent_name") or "").strip():
                raise serializers.ValidationError({"config": needs_only})
            if attrs.get("secret_refs") and not getattr(
                self.root, "checks_phone_routing", False
            ):
                raise serializers.ValidationError({"secret_refs": needs_only})
            attrs["secret_refs"] = {}
            attrs["connector"] = connector = provider_connector = "phone"
        if "phone_number" in config and connector != "phone":
            if connector not in {"vapi", "retell"} or mode != "connect_only":
                raise serializers.ValidationError(
                    {
                        "config": "phone_number is supported only for connect-only Vapi or Retell voice agents"
                    }
                )
            if error := phone_number_error(config.get("phone_number")):
                raise serializers.ValidationError({"config": error})
            if any(
                str(name).lower().startswith(("sip_", "livekit_")) for name in config
            ):
                raise serializers.ValidationError(
                    {"config": "phone dialer and LiveKit settings are platform-owned"}
                )
            target_key = "assistant_id" if connector == "vapi" else "agent_id"
            key_alias = "VAPI_API_KEY" if connector == "vapi" else "RETELL_API_KEY"
            has_id = bool(str(config.get(target_key) or "").strip())
            has_key = bool((attrs.get("secret_refs") or {}).get(key_alias))
            if has_id != has_key:
                raise serializers.ValidationError(
                    {
                        "config": "Supply both provider API key and agent ID, or neither and paste the system prompt"
                    }
                )
            if not has_id:
                attrs["connector"] = connector = provider_connector = "phone"
        if connector == "phone" or (connector == "livekit" and mode is not None):
            if mode != "connect_only":
                label = "LiveKit" if connector == "livekit" else "phone"
                raise serializers.ValidationError(
                    {"mode": f"{label} targets support connect_only only"}
                )
            try:
                validate_connection(connector, config)
            except ConnectionFieldError as exc:
                raise serializers.ValidationError({"config": str(exc)}) from exc
            if connector == "phone":
                # Dialing policy also checks country-specific national lengths.
                if error := phone_number_error(config.get("phone_number")):
                    raise serializers.ValidationError({"config": error})
            return attrs
        if connector in {"http", "chat_endpoint"}:
            if mode is not None and mode != "connect_only":
                raise serializers.ValidationError(
                    {"mode": "HTTP chat endpoint targets support connect_only only"}
                )
            endpoint_url = str(
                config.get("url") or config.get("endpoint_url") or ""
            ).strip()
            transport = chat_transport_of(config)
            if transport not in CHAT_TRANSPORTS:
                raise serializers.ValidationError(
                    {
                        "config": "transport must be one of http, sse, websocket or process"
                    }
                )
            if transport == "process":
                raise serializers.ValidationError({"config": PROCESS_NEEDS_CODE})
            if not is_chat_url(endpoint_url, transport):
                raise serializers.ValidationError(
                    {
                        "config": "url must be a ws:// or wss:// endpoint"
                        if transport == "websocket"
                        else "url must be an http:// or https:// endpoint"
                    }
                )
            try:
                normalized = chat_transport_config(config)
            except ChatTransportError as exc:
                raise serializers.ValidationError(
                    {"config": f"{exc.field}: {exc}"}
                ) from exc
            # Forward what was checked, so an alias ("ws", "https") or SSE rules given as
            # `frames` reach the harness in the form `http_chat_profile` reads.
            attrs["config"] = {
                **{
                    key: value
                    for key, value in config.items()
                    if key not in _CHAT_TRANSPORT_KEYS
                },
                **normalized,
            }
            return attrs
        if mode and provider_connector not in {"vapi", "retell", "phone"}:
            raise serializers.ValidationError(
                {"mode": "provider mode is supported only for Vapi, Retell, and phone"}
            )
        if mode == "connect_only":
            target_key = "assistant_id" if provider_connector == "vapi" else "agent_id"
            if not str(config.get(target_key) or "").strip():
                raise serializers.ValidationError(
                    {"config": f"{target_key} is required for connect_only"}
                )
        if mode == "environment_backed":
            if connector == "retell_chat":
                raise serializers.ValidationError(
                    {
                        "mode": "native Retell chat supports connect_only and provider_import"
                    }
                )
            if "assistant_id" in config or "agent_id" in config:
                raise serializers.ValidationError(
                    {"config": "the provider target ID is produced by repository code"}
                )
            manifest = str(config.get("lifecycle_manifest") or "alk.yaml")
            if manifest.startswith("/") or ".." in manifest.split("/"):
                raise serializers.ValidationError(
                    {"config": "lifecycle_manifest must be repository-relative"}
                )
        if mode == "provider_import":
            target_key = "assistant_id" if provider_connector == "vapi" else "agent_id"
            if not str(config.get(target_key) or "").strip():
                raise serializers.ValidationError(
                    {"config": f"{target_key} is required for provider_import"}
                )
            for path_key in ("event_path", "tool_path"):
                path = str(config.get(path_key) or "")
                if path and (
                    not path.startswith("/")
                    or path.startswith("//")
                    or ".." in path.split("/")
                ):
                    raise serializers.ValidationError(
                        {"config": f"{path_key} must be an absolute safe URL path"}
                    )
            capability = str(config.get("public_capability") or "").strip()
            if capability and not _PUBLIC_CAPABILITY_RE.fullmatch(capability):
                raise serializers.ValidationError(
                    {
                        "config": (
                            "public_capability must be a lowercase identifier "
                            "(letters, digits, underscores, starting with a letter)"
                        )
                    }
                )
        return attrs

    def _validate_code_agent(self, attrs):
        if not (self.context.get("composition") or self.context.get("adaptation")):
            raise serializers.ValidationError(
                {
                    "connector": "a code agent is adapted to a ready environment, then run on it"
                }
            )
        config = attrs.get("config") or {}
        if attrs.get("mode") or attrs.get("call_direction"):
            raise serializers.ValidationError(
                {"agent": "a code agent takes no mode or call direction"}
            )
        if not str(config.get("name") or "").strip() or not isinstance(
            config.get("tools"), list
        ):
            raise serializers.ValidationError(
                {"config": "a code agent is declared by its name and its tools"}
            )
        return attrs

    def _validate_hosted_agent(self, attrs):
        if not self.context.get("composition"):
            raise serializers.ValidationError(
                {
                    "connector": "our hosted agent runs only on an environment it is composed with"
                }
            )
        config = attrs.get("config") or {}
        if attrs.get("mode") or attrs.get("secret_refs") or attrs.get("call_direction"):
            raise serializers.ValidationError(
                {
                    "agent": "our hosted agent takes no mode, credentials or call direction"
                }
            )
        if set(config) != set(HOSTED_AGENT_CONFIG) or not all(
            isinstance(config[name], str) and config[name].strip()
            for name in HOSTED_AGENT_CONFIG
        ):
            raise serializers.ValidationError(
                {
                    "config": f"a hosted agent's config is exactly {', '.join(HOSTED_AGENT_CONFIG)}"
                }
            )
        if not is_valid_hosted_agent_model(config["model"]):
            raise serializers.ValidationError(
                {"config": "model must be a valid non-empty model identifier"}
            )
        if len(config["instructions"]) > TARGET_SYSTEM_PROMPT_MAX_CHARS:
            raise serializers.ValidationError(
                {"config": "instructions are at most 65536 characters"}
            )
        return attrs


class HarnessRuntimeSerializer(serializers.Serializer):
    isolation = serializers.ChoiceField(
        choices=("dedicated_vm",), default="dedicated_vm"
    )
    cpu_units = serializers.IntegerField(default=4, min_value=1)
    memory_mb = serializers.IntegerField(default=8192, min_value=1024)
    parallelism = serializers.IntegerField(default=1, min_value=1, max_value=8)
    concurrency_weight = serializers.IntegerField(default=1, min_value=1, max_value=10)
    max_duration_seconds = serializers.IntegerField(
        default=3600, min_value=60, max_value=86400
    )
    network_policy = serializers.ChoiceField(choices=("live",), default="live")


class HarnessSecuritySerializer(serializers.Serializer):
    untrusted_source = serializers.BooleanField(default=True)
    read_only_source = serializers.BooleanField(default=True)
    allow_privileged = serializers.BooleanField(default=False)
    allow_host_runtime_control = serializers.BooleanField(default=False)
    allowed_egress_domains = serializers.ListField(
        child=serializers.RegexField(r"^(?:[A-Za-z0-9-]+\.)*[A-Za-z0-9-]+$"),
        default=list,
    )

    def validate(self, attrs):
        if (
            not attrs["untrusted_source"]
            or not attrs["read_only_source"]
            or attrs["allow_privileged"]
            or attrs["allow_host_runtime_control"]
        ):
            raise serializers.ValidationError(
                "hosted security invariants cannot be relaxed"
            )
        return attrs


class HarnessBrowserSerializer(serializers.Serializer):
    """The browser an environment gives a browser agent. Its sites are checked, with a coded
    refusal, where the run's egress is checked."""

    allowed_sites = serializers.ListField(
        child=serializers.CharField(max_length=253, allow_blank=True),
        max_length=100,
        help_text=(
            "The sites the environment's browser may open, apart from the additional egress"
            " domains. List every host the site needs: its sign-in, its API, its files. Host"
            " names such as example.com, with no scheme, port, path or address. At least"
            " one, at most 10."
        ),
    )


class HarnessRetrySerializer(serializers.Serializer):
    max_infrastructure_attempts = serializers.IntegerField(
        default=2, min_value=1, max_value=5
    )
    initial_backoff_seconds = serializers.FloatField(
        default=1, min_value=0, max_value=60
    )
    max_backoff_seconds = serializers.FloatField(default=15, min_value=0, max_value=300)
    retryable_domains = serializers.ListField(
        child=serializers.ChoiceField(
            choices=("infrastructure", "connectivity", "platform_sync")
        ),
        default=lambda: ["infrastructure", "connectivity"],
    )

    def validate(self, attrs):
        if attrs["max_backoff_seconds"] < attrs["initial_backoff_seconds"]:
            raise serializers.ValidationError(
                "max_backoff_seconds must be >= initial_backoff_seconds"
            )
        return attrs


class HarnessArtifactSerializer(serializers.Serializer):
    level = serializers.ChoiceField(
        choices=("metadata-only", "traces", "traces-and-recordings", "full")
    )
    retention_days = serializers.IntegerField(default=30, min_value=1, max_value=3650)
    allow_bundle_download = serializers.BooleanField(default=False)
    max_artifact_bytes = serializers.IntegerField(
        default=lambda: settings.HARNESS_MAX_ARTIFACT_BYTES, min_value=0
    )


# One limit for a credential value at preflight and at create.
CREDENTIAL_VALUE_MAX_CHARS = 65_536


class HarnessJobCreateSerializer(serializers.Serializer):
    test_focus = serializers.CharField(required=False, max_length=4000)
    source_selection = HarnessDesignSourceSelectionSerializer(required=False)
    hold_until_checked = serializers.BooleanField(
        required=False,
        help_text=(
            "When the connected agent version named in metadata.agent_version_id is"
            " still being checked, store the build and start it once the check"
            " passes, instead of refusing it with version_not_ready."
        ),
    )
    # Create refuses a job whose connector has no credentials; preflight reports them as
    # unmet requirements instead, so the readiness panel can tell the user what to add.
    reject_missing_credentials = True
    schema_version = serializers.ChoiceField(
        choices=("futureagi.harness-job.v1",),
        default="futureagi.harness-job.v1",
    )
    run_id = serializers.UUIDField(required=False)
    source = HarnessSourceSerializer(required=False)
    agent = HarnessAgentSerializer()
    scenario_count = serializers.IntegerField(
        default=10,
        min_value=1,
        # The admission ceiling is deployment-settable and never above what the database allows.
        max_value=min(
            int(getattr(settings, "ALK_MAX_SCENARIOS_PER_REQUEST", 1000)),
            MAX_SCENARIOS_PER_JOB,
        ),
    )
    seed = serializers.IntegerField(required=False, allow_null=True)
    runtime = HarnessRuntimeSerializer(default=dict)
    security = HarnessSecuritySerializer(default=dict)
    browser = HarnessBrowserSerializer(required=False)
    retry = HarnessRetrySerializer(default=dict)
    artifacts = HarnessArtifactSerializer()
    platform_run_id = serializers.CharField(
        max_length=255, required=False, allow_null=True
    )
    metadata = serializers.DictField(
        child=JsonValueField(allow_null=True), default=dict
    )
    credential_values = serializers.DictField(
        child=serializers.CharField(
            max_length=CREDENTIAL_VALUE_MAX_CHARS, trim_whitespace=False
        ),
        required=False,
        write_only=True,
        help_text=(
            "Agent credential values by name; stored with the environment's first"
            " agent version, never echoed."
        ),
    )
    required_env_names = serializers.ListField(
        child=serializers.CharField(max_length=255),
        required=False,
        write_only=True,
        max_length=MAX_AGENT_ENV_NAMES,
        help_text=(
            "Names the build form marked required; kept on the environment's first"
            " agent version with the ones its check finds."
        ),
    )
    required_env_choices = serializers.ListField(
        child=serializers.ListField(
            child=serializers.CharField(max_length=255), max_length=MAX_CHOICE_NAMES
        ),
        required=False,
        write_only=True,
        max_length=MAX_ENV_CHOICES,
        help_text=(
            "Groups of names the build form needs one of; kept on the environment's"
            " first agent version."
        ),
    )

    def validate_required_env_names(self, value):
        usable = [
            name
            for name in filter_user_environment_names(value)
            if not check_credential_values({name: ""})
        ]
        return list(dict.fromkeys(usable))

    def validate_required_env_choices(self, value):
        return usable_env_choices(value)

    def to_internal_value(self, data):
        # Names are checked, then seeded as names-only refs, before the fields
        # validate: the agent's own checks see a typed credential as configured.
        if isinstance(data, Mapping) and isinstance(
            data.get("credential_values"), Mapping
        ):
            secret_values = data["credential_values"]
            problems = check_credential_values(secret_values)
            if problems:
                raise serializers.ValidationError({"credential_values": problems})
            agent = data.get("agent")
            refs = agent.get("secret_refs") if isinstance(agent, Mapping) else None
            if isinstance(agent, Mapping) and isinstance(refs or {}, Mapping):
                refs = dict(refs or {})
                for name in sorted(secret_values):
                    if secret_values[name]:
                        # A given value wins over a ref under the same name.
                        refs[name] = agent_version_secret_ref(
                            name, purpose=infer_credential_purpose(name, data)
                        )
                data = {**data, "agent": {**agent, "secret_refs": refs}}
        return super().to_internal_value(data)

    def validate_metadata(self, value):
        reserved = {
            "simulation_only",
            "provided_bundle",
            "admitted_agent_version_id",
            HELD_BACK_METADATA_KEY,
            FULL_SCOPE_READ_AT,
            "agent_definition_owner",
            "agent_source_explicit_commit",
            "agent_source_repository_id",
            "agent_source_seen",
            "attempt_cycle_start",
            "launch_generation",
            "dispatch_follow_up",
            "build_agent_version_id",
            "parallelism_clamped",
            "parallelism_warnings",
            "observability_refusal",
            "requested_agent_definition_id",
            # Written only by the release services; they name the archives a sandbox unpacks.
            "adaptation",
            "adaptation_result",
            "design",
            "design_result",
            "release_composition",
            "benchmark_release",
            "benchmark_job",
            "benchmark_job_result",
            "run_manifest",
            "source_review_basis",
            "accepted_source_review",
            "source_review_receipt",
            "assigned_source_cases",
            "design_source_selection",
            "design_source_pin",
            "build_source_selection",
            "build_source_pin",
            "test_focus",
            "source_review_documents",
            "source_review",
            "source_review_id",
            "design_review",
            "design_edits",
            "suggested_evals",
            # Written only by the build; they name stored archives and its seed.
            "authoring_object_key",
            "authoring_uncertified",
            "resume_point",
            "pending_agent_version_id",
            "build_inputs",
            "build_overrides",
            "build_questions",
            "build_parked",
            "input_requests",
            "rejected_input_requests",
            "sealed_bundle_object_key",
            "authoring_revision",
            "authoring_frozen_evidence",
            "assembly",
            "seeded_contract",
            # Written by builds and default moves; they name each pair's kept archive.
            "default_pairs",
            "default_pair_sealed",
            # Written only when a build or a copy pauses, stops or goes on; they name the
            # workspace kept for it.
            "build_checkpoint",
            "build_resume",
            "build_user_inputs",
            "customization",
            "customization_parked",
            "customization_result",
            "customization_resume_object_key",
            # The environment's own records of its chat, drafts, version moves and checks.
            "conversation_checkpoints",
            "draft_saves",
            "draft_validation",
            "evidence_adds",
            "failed_scenario_changes",
            "scenario_extend",
            "provided_bundle_recorded",
            "agent_check_hold",
            "agent_default_hand_move",
            "first_build_base_agent_version_id",
            "first_build_unread_agent_version_id",
            "validation_move",
            "validation_move_result",
            "validation_move_tries",
            "validation_move_busy_waits",
            "validation_move_busy_wait_since",
            # Written only on the checks and measured runs the platform starts itself.
            "certify_only",
            "agent_reading",
            "scenario_proving",
            "scenario_keys",
            "proving_asked",
            "validation_outcome",
            "scenario_proofs_recorded",
            "held_back_locked_version_id",
            "held_back_read_left_out",
            "rl_test_eval",
            # Written only when a run is made or launched.
            "environment_job_id",
            "run_request",
            "version_pins",
            "release_versions",
            "execution_manifest",
            "rerun_execution_keys",
            "verify_held_back",
            "coding_agent_key_id",
            "rl_api_key_id",
            "policy_endpoint",
            "policy_routed_seen",
            "alk_features",
            # Written only by metering and admission.
            "harness_spend",
            "usage_limit",
            "usage_reports",
            "authoring_usage_reports",
            "run_budget",
            "sandbox_runtime",
            "capacity_wait_from",
        }
        if reserved.intersection(value):
            raise serializers.ValidationError(
                "metadata contains reserved execution-control keys"
            )
        from simulate.services.browser_surface import (
            SurfaceValidationError,
            validate_surface_metadata,
        )

        raw_name = value.get("name")
        if isinstance(raw_name, str):
            name_error = environment_name_error(raw_name)
            if name_error is not None:
                raise serializers.ValidationError({"name": name_error})
        raw_agent_name = value.get("agent_name")
        if (
            isinstance(raw_agent_name, str)
            and environment_name_error(raw_agent_name) is not None
        ):
            value = {**value, "agent_name": sanitize_environment_name(raw_agent_name)}
        try:
            validate_surface_metadata(value)
        except SurfaceValidationError as exc:
            raise serializers.ValidationError(exc.errors) from exc
        return value

    def validate(self, attrs):
        # ``default=dict`` stores a literal ``{}`` for omitted nested objects,
        # which skips the child field defaults. Re-run the child serializer so
        # runtime/security/retry always carry their full defaults.
        for name in ("runtime", "security", "retry"):
            if not attrs.get(name):
                attrs[name] = self.fields[name].run_validation({})
        runtime = attrs["runtime"]
        agent = attrs["agent"]
        source = attrs.get("source")
        release_context = bool(
            self.context.get("composition") or self.context.get("adaptation")
        )
        # Standalone ``provider_import`` rewires custom tools to an HTTP server
        # compiled from the submitted repository (ALK never synthesizes tool
        # implementations without a repo or a release bundle). Only release
        # compositions and adaptations supply ``release_tool_server.py`` without
        # a user repository.
        if (
            agent.get("mode") == "provider_import"
            and not release_context
            and (source is None or source.get("kind") == "provider")
        ):
            raise serializers.ValidationError(
                {
                    "source": (
                        "provider_import requires a repository source (github or archive) "
                        "that implements the agent's tool webhooks; use connect_only "
                        "without a repository or attach the agent to a ready environment"
                    )
                }
            )
        provider_target_mode = (
            agent["connector"] == HOSTED_AGENT
            or (
                agent["connector"] in {"http", "chat_endpoint"}
                and agent.get("mode") in (None, "connect_only")
            )
            or agent.get("mode")
            in (
                {"connect_only", "provider_import"}
                if release_context
                else {"connect_only"}
            )
        )
        no_source = PROVIDER_TARGET_CONNECTORS | {
            "http",
            "chat_endpoint",
            HOSTED_AGENT,
        }
        if source is None:
            if agent["connector"] not in no_source or not provider_target_mode:
                raise serializers.ValidationError(
                    {
                        "source": "required unless a hosted agent ID or phone number is connected"
                    }
                )
            attrs["source"] = {"kind": "provider", "visibility": "public"}
        elif (
            source["kind"] == "provider"
            and not names_agent_version(agent, attrs.get("metadata"))
            and (agent["connector"] not in no_source or not provider_target_mode)
        ):
            raise serializers.ValidationError(
                {
                    "source": "provider sources require a connected Vapi/Retell/LiveKit agent or phone number"
                }
            )
        # Voice scenarios are intentionally sequential by default and may each consume the
        # full conversation plus teardown/retry allowance.  A fixed one-hour ceiling made
        # otherwise healthy large runs expire partway through (typically around scenario
        # 20-30).  Enforce the same conservative per-scenario budget server-side so older
        # UIs and direct API clients cannot reintroduce that failure mode.
        if attrs["scenario_count"] > 10:
            runtime["max_duration_seconds"] = max(
                runtime["max_duration_seconds"], attrs["scenario_count"] * 360
            )
        self._apply_sandbox_runtime_limits(runtime)
        connector = agent["connector"]
        if connector in {"livekit", "vapi", "retell", "phone", "auto"} and (
            runtime["parallelism"] > runtime["cpu_units"]
        ):
            raise serializers.ValidationError(
                {
                    "runtime": (
                        f"You can run up to {runtime['cpu_units']} parallel "
                        "worlds on your current plan. Upgrade your plan to "
                        "run more."
                    )
                }
            )
        if attrs["source"]["kind"] == "remote" and agent["secret_refs"]:
            if connector == CUA_ENDPOINT:
                refs = agent["secret_refs"]
                if len(refs) > 1 or set(refs) != {"CUA_ENDPOINT_TOKEN"}:
                    raise serializers.ValidationError(
                        {
                            "agent": {
                                "secret_refs": (
                                    "cua_endpoint accepts at most one secret ref named "
                                    "CUA_ENDPOINT_TOKEN"
                                )
                            }
                        }
                    )
            else:
                raise serializers.ValidationError(
                    {"agent": "remote sources must own their target credentials"}
                )
        from simulate.services.browser_surface import (
            detect_surface_kind,
            has_live_sites,
            is_internal_or_single_label,
            is_ip_literal,
        )

        surface_kind = detect_surface_kind(attrs, is_payload=True)
        if connector == CUA_ENDPOINT:
            if attrs["source"]["kind"] != "remote":
                raise serializers.ValidationError(
                    {"source": {"endpoint": "cua_endpoint_requires_https"}}
                )
            endpoint_raw = str(attrs["source"].get("endpoint") or "").strip()
            parsed_endpoint = urlsplit(endpoint_raw)
            endpoint_host = (parsed_endpoint.hostname or "").strip().lower().rstrip(".")
            if (
                parsed_endpoint.scheme.lower() != "https"
                or not endpoint_host
                or is_ip_literal(endpoint_host)
                or is_internal_or_single_label(endpoint_host)
            ):
                raise serializers.ValidationError(
                    {"source": {"endpoint": "cua_endpoint_requires_https"}}
                )
            if surface_kind not in {"browser", "desktop"}:
                raise serializers.ValidationError(
                    {"agent": {"connector": "cua_endpoint_requires_surface"}}
                )
        if surface_kind in {"browser", "desktop"}:
            artifacts = attrs.get("artifacts")
            if isinstance(artifacts, Mapping) and artifacts.get("level") not in {
                "traces-and-recordings",
                "full",
            }:
                raise serializers.ValidationError(
                    {"artifacts": {"level": "cua_recordings_required"}}
                )
        if has_live_sites(attrs, is_payload=True):
            attrs["metadata"] = {
                **(attrs.get("metadata") or {}),
                "rl_blocked_reason": "live_site",
            }
        if self.reject_missing_credentials and attrs["source"]["kind"] != "remote":
            connector = agent["connector"]
            missing = missing_provider_credentials(agent)
            if missing:
                raise serializers.ValidationError(
                    {
                        "agent": {
                            "secret_refs": (
                                f"{connector} target needs {', '.join(missing)} in "
                                "secret_refs; without them the agent can never register "
                                "and the run fails after the 180s startup check"
                            )
                        }
                    }
                )
        # Cross-field check: when browser.allowed_sites is supplied alongside metadata.browser_first_page,
        # validate start URL against the canonical browser.allowed_sites list.
        browser_block = attrs.get("browser")
        metadata_block = attrs.get("metadata")
        if isinstance(browser_block, dict) and isinstance(metadata_block, dict):
            raw_browser_sites = browser_block.get("allowed_sites")
            if raw_browser_sites is not None and metadata_block.get(
                "browser_first_page"
            ):
                from simulate.services.browser_surface import (
                    SurfaceValidationError,
                    _canonical_allowed_sites,
                    validate_surface_metadata,
                )

                normalized_sites, site_err = _canonical_allowed_sites(raw_browser_sites)
                if site_err is None and normalized_sites is not None:
                    try:
                        validate_surface_metadata(
                            metadata_block, allowed_sites=normalized_sites
                        )
                    except SurfaceValidationError as exc:
                        raise serializers.ValidationError(
                            {"metadata": exc.errors}
                        ) from exc

        # Cross-check website auth_secret_alias against agent.secret_refs (both operands live here).
        if attrs["source"]["kind"] == "website":
            try:
                validate_website_auth_secret_ref(
                    attrs["source"]["website"],
                    secret_refs=attrs["agent"].get("secret_refs") or {},
                )
            except serializers.ValidationError as exc:
                raise serializers.ValidationError(
                    {"source": {"website": exc.detail}}
                ) from exc

        # An alias may not appear in BOTH the inline plaintext
        # source.environment_values (Channel 1) and agent.secret_refs — only
        # here are both operands visible (secret_refs lives on the sibling agent).
        # Because to_internal_value already seeds non-blank credential_values
        # into agent.secret_refs, an exact-name clash with a non-blank
        # credential_values entry is also refused here.
        source_environment = attrs["source"].get("environment_values") or {}
        if set(source_environment) & set(attrs["agent"]["secret_refs"]):
            raise serializers.ValidationError(
                "an environment variable cannot be both uploaded and a secret reference"
            )
        if (
            source_environment
            and attrs["source"]["kind"] in {"github", "archive", "bundle"}
            and agent["connector"] not in {"phone", HOSTED_AGENT}
        ):
            # Merge inline environment_values into credential_values while keeping
            # source.environment_values intact. On preflight, credential_values may
            # carry blank placeholders; never let a blank entry overwrite a value
            # supplied via source.environment_values.
            existing_credentials = attrs.get("credential_values") or {}
            merged_credentials = dict(source_environment)
            for alias, value in existing_credentials.items():
                if value or alias not in merged_credentials:
                    merged_credentials[alias] = value
            problems = check_credential_values(merged_credentials)
            if problems:
                raise serializers.ValidationError({"credential_values": problems})
            attrs["credential_values"] = merged_credentials
            refs = dict(attrs["agent"].get("secret_refs") or {})
            for name in sorted(source_environment):
                if name not in refs:
                    refs[name] = agent_version_secret_ref(
                        name, purpose=infer_credential_purpose(name, attrs)
                    )
            attrs["agent"] = {**attrs["agent"], "secret_refs": refs}
        self._apply_parallelism_belt(attrs, runtime)
        return attrs

    @staticmethod
    def _apply_sandbox_runtime_limits(runtime: dict[str, Any]) -> None:
        """Resolve provider-owned limits before admission and persistence."""
        from simulate.services.hosted_sandbox import sandbox_runtime_policy

        policy = sandbox_runtime_policy()
        if policy.fixed_resources:
            cpu_units, memory_mb, _disk_gb = policy.fixed_resources
            runtime["cpu_units"] = cpu_units
            runtime["memory_mb"] = memory_mb
        if policy.max_ttl_seconds is None:
            return
        if policy.max_ttl_seconds <= 0:
            raise serializers.ValidationError(
                {"runtime": "sandbox provider maximum lifetime is not configured"}
            )
        authoring_ttl = int(getattr(settings, "ALK_HOSTED_AUTHORING_TIMEOUT", 3900))
        configured_ttl = int(getattr(settings, "ALK_HOSTED_SANDBOX_TTL_SECONDS", 7200))
        if max(authoring_ttl, configured_ttl) > policy.max_ttl_seconds:
            raise serializers.ValidationError(
                {"runtime": "configured sandbox lifetime exceeds the provider limit"}
            )
        authoring_seconds = max(
            0,
            int(
                getattr(
                    settings,
                    "ALK_HOSTED_AUTHORING_MAX_DURATION_SECONDS",
                    3600,
                )
            ),
        )
        execution_limit = policy.max_ttl_seconds - authoring_seconds - 120
        if execution_limit < 60:
            raise serializers.ValidationError(
                {"runtime": "sandbox lifetime leaves no supported execution window"}
            )
        runtime["max_duration_seconds"] = min(
            runtime["max_duration_seconds"], execution_limit
        )

    @staticmethod
    def _reject_undersized_runtime(attrs) -> None:
        """Refuse a runtime that cannot fit one world instead of failing at launch."""
        from simulate.services.harness_capacity import (
            InsufficientSandboxResourcesError,
            configured_capacity,
        )

        try:
            configured_capacity(attrs)
        except InsufficientSandboxResourcesError as exc:
            raise serializers.ValidationError(
                {
                    "runtime": (
                        f"{exc}: cpu_units and memory_mb are too small to run one world"
                    )
                }
            ) from exc
        except ValueError:
            # Other capacity problems are operator-side and surface at launch.
            return

    def _apply_parallelism_belt(self, attrs, runtime):
        """Create-time W>1 admission belt (C4 §5 / §7 Channel 1, Track E).

        This is the EARLY, FRIENDLY surface — ``register_attempt`` is the
        authoritative enforcement. It runs the SAME shared guard at submit so a
        fresh create gets immediate feedback: a W>1 request the guard denies is
        CLAMPED (recorded on ``metadata.parallelism_clamped``), never rejected,
        and the requested ``runtime.parallelism`` is preserved so a later rerun
        re-evaluates honestly. It additionally scans the inline plaintext
        ``source.environment_values`` for loopback literals and WARNS (never
        rejects) at W>1 — the primary platform literal-endpoint channel.
        """
        requested = runtime.get("parallelism") or 1
        if requested <= 1:
            self._reject_undersized_runtime(attrs)
            return
        # Lazy import keeps the serializer module import-cycle-free.
        from simulate.services.hosted_harness import (
            admitted_slots,
            launch_snapshot_digest,
        )

        metadata = dict(attrs.get("metadata") or {})
        try:
            admitted = admitted_slots(attrs, launch_snapshot_digest(attrs))
        except ValueError as exc:
            raise serializers.ValidationError({"runtime": str(exc)}) from exc
        if admitted != requested:
            metadata["parallelism_clamped"] = {
                "requested": requested,
                "admitted": admitted,
            }
        environment_values = attrs["source"].get("environment_values") or {}
        flagged = sorted(
            alias
            for alias, value in environment_values.items()
            if isinstance(value, str) and _LOOPBACK_ENDPOINT_RE.search(value)
        )
        if flagged:
            warnings = list(metadata.get("parallelism_warnings") or [])
            warnings.append(
                {
                    "code": "literal_local_endpoint",
                    "channel": "environment_values",
                    "aliases": flagged,
                }
            )
            metadata["parallelism_warnings"] = warnings
        attrs["metadata"] = metadata


LIVEKIT_ALIASES = ("LIVEKIT_URL", "LIVEKIT_API_KEY", "LIVEKIT_API_SECRET")
CONNECTOR_ALIASES = {
    "livekit": LIVEKIT_ALIASES,
    "vapi": ("VAPI_API_KEY",),
    "retell": ("RETELL_API_KEY",),
    "retell_chat": ("RETELL_API_KEY",),
    # The platform's simulator owns LiveKit/SIP credentials for a phone target.
    "phone": (),
}


def present_provider_aliases(agent) -> set[str]:
    """Target-provider aliases the job carries, by secret_ref or public config."""
    present = {str(name).upper() for name in (agent.get("secret_refs") or {})}
    config = agent.get("config") or {}
    if str(config.get("livekit_url") or config.get("LIVEKIT_URL") or "").strip():
        present.add("LIVEKIT_URL")
    return present


def complete_provider_families(agent) -> list[str]:
    """Connectors whose whole credential family the job carries."""
    present = present_provider_aliases(agent)
    return [
        connector
        for connector, aliases in CONNECTOR_ALIASES.items()
        if aliases and all(alias in present for alias in aliases)
    ]


def missing_provider_credentials(agent, detected_connectors=()):
    """Aliases the connector needs that the job does not carry.

    ``auto`` is unresolved at admission time: fresh authoring may discover a chat target that
    needs no voice-provider credential at all, so nothing is required by default. When the
    submitted source itself names a voice provider (``detected_connectors``), the run must carry
    at least one complete family or it can only fail after authoring has already been paid for.
    Any complete family satisfies the check: detection is a heuristic and the user may know
    better than a dependency grep, while "no credentials at all" is never right for a voice agent.
    """
    present = present_provider_aliases(agent)
    connector = agent["connector"]
    # The platform dials a phone target with its own dialler, and our hosted agent calls its model
    # on the platform's key, so neither needs a target-provider credential; a code agent's keys are
    # its version's own, whatever its code reads. Kept out of
    # ``CONNECTOR_ALIASES`` so an empty family cannot satisfy ``complete_provider_families`` for
    # every other connector.
    if connector in ("phone", "http", "chat_endpoint", HOSTED_AGENT, MCP_CLIENT):
        return []
    if connector != "auto":
        return [alias for alias in CONNECTOR_ALIASES[connector] if alias not in present]
    detected = [name for name in detected_connectors if name in CONNECTOR_ALIASES]
    if not detected or complete_provider_families(agent):
        return []
    return [
        alias
        for name in detected
        for alias in CONNECTOR_ALIASES[name]
        if alias not in present
    ]


# The provider connectors admission may store for an ``auto`` job.
SETTLED_PROVIDER_CONNECTORS = ("vapi", "retell")


def settled_provider_connector(agent, detected_connectors=()) -> str | None:
    """The provider connector an ``auto`` job is stored with at admission, or ``None``.

    Settled only when the source scan detected the provider, the job carries that
    provider's complete credential family, the family check above passes, no other
    detected provider's family is complete as well, and the job carries no LiveKit
    URL. Credential names alone never settle it: without detection the job stays
    ``auto``.
    """
    if str(agent.get("connector") or "auto").strip().lower() != "auto":
        return None
    # A LiveKit URL decides first at launch, so admission never stores a provider
    # over it.
    if "LIVEKIT_URL" in present_provider_aliases(agent):
        return None
    detected = [name for name in detected_connectors if name in CONNECTOR_ALIASES]
    if not detected or missing_provider_credentials(
        {**agent, "connector": "auto"}, detected
    ):
        return None
    complete = set(complete_provider_families(agent))
    candidates = sorted({name for name in detected if name in complete})
    if len(candidates) != 1 or candidates[0] not in SETTLED_PROVIDER_CONNECTORS:
        return None
    return str(candidates[0])


class HarnessDesignCreateSerializer(HarnessJobCreateSerializer):
    """A design job's payload (contract §7.9): no agent and no source, because the harness designs
    the environment rather than testing an agent. `metadata.design` is written by the design
    service only. It runs one world at a time."""

    def get_fields(self):
        fields = super().get_fields()
        del fields["agent"], fields["source_selection"], fields["hold_until_checked"]
        return fields

    def validate(self, attrs):
        for name in ("runtime", "security", "retry"):
            if not attrs.get(name):
                attrs[name] = self.fields[name].run_validation({})
        attrs["source"] = {"kind": "provider", "visibility": "public"}
        attrs["runtime"]["parallelism"] = 1
        self._apply_sandbox_runtime_limits(attrs["runtime"])
        return attrs


class HarnessJobActionSerializer(serializers.Serializer):
    # Only ``user_canceled`` is accepted on the public cancel endpoint;
    # ``ttl_exceeded`` is reserved for internal deadline enforcement.
    reason = serializers.ChoiceField(
        choices=("user_canceled",), default="user_canceled"
    )


_SEED_DIGITS = len(str(MAX_SEED))


class RunSeedField(serializers.Field[int, Any, str, Any]):
    """A run seed, published as decimal text: seeds go up to 2^63 - 1, past what a JSON number keeps exactly."""

    default_error_messages = {
        "invalid_seed": "A seed is a whole number from 0 to 2^63 - 1."
    }

    def to_internal_value(self, data: Any) -> int:
        text = (
            str(data).strip()
            if isinstance(data, (str, int)) and not isinstance(data, bool)
            else ""
        )
        digits = text.isascii() and text.isdigit() and len(text) <= _SEED_DIGITS
        if not digits or int(text) > MAX_SEED:
            self.fail("invalid_seed")
        return int(text)

    def to_representation(self, value: int) -> str:
        return str(value)

    class Meta:
        # Only its type: the server refuses any other text with its own message, so no client gate holds a seed back.
        swagger_schema_fields = {"type": "string", "minLength": 1}


class HarnessRunCreateSerializer(serializers.Serializer):
    scenario_ids = serializers.ListField(
        child=serializers.CharField(max_length=255),
        allow_empty=False,
        max_length=1000,
        required=False,
        help_text=(
            "The scenarios to run, at most 1000. Leave it out to run every scenario"
            " of the chosen suite version, or of the split when one is given,"
            " resolved by the server; an empty list is refused."
        ),
    )
    exclude_scenario_ids = serializers.ListField(
        child=serializers.CharField(max_length=255),
        max_length=1000,
        required=False,
        help_text=(
            "Run every scenario of the chosen suite version but these, at most 1000;"
            " empty excludes none. Refused with scenario_ids or a split."
        ),
    )
    split = serializers.ChoiceField(
        choices=TaskSplit.choices,
        required=False,
        allow_null=True,
        help_text=(
            "Run this split of the locked version of the run's versions; absent or null runs"
            " scenario_ids, or every scenario when they are left out."
        ),
    )
    trials = serializers.IntegerField(min_value=1, max_value=20, default=1)
    # The run's seed: the same seed draws the same personas and variations again. Absent or null keeps the
    # environment's own.
    seed = RunSeedField(
        required=False,
        allow_null=True,
        help_text=(
            "The same seed draws the same personas and variations again; absent keeps the environment's. A whole"
            " number from 0 to 2^63 - 1, as decimal text."
        ),
    )
    # Absent or null runs the environment's default for that piece.
    agent_version_id = serializers.UUIDField(required=False, allow_null=True)
    environment_version_id = serializers.UUIDField(required=False, allow_null=True)
    suite_version_id = serializers.UUIDField(required=False, allow_null=True)
    max_credits = RunLimitCreditsField(
        required=False,
        help_text=(
            "Per-run credit limit at list rates. Omitting it uses the workspace maximum "
            "if one is configured; a value above the workspace maximum is refused. "
            f"{CREDIT_UNIT_HELP}"
        ),
    )
    source_run_id = serializers.UUIDField(
        required=False,
        help_text=(
            "Re-run this run of the environment (its test execution or run id) with"
            " the versions it was pinned to. With `only`, the server picks its"
            " scenarios; scenario_ids, trials and agent_version_id still win."
        ),
    )
    only = serializers.ChoiceField(
        choices=("failed", "flaky"),
        required=False,
        help_text="The source run's scenarios to re-run, by their result over all trials.",
    )
    persona_id = serializers.UUIDField(
        required=False,
        allow_null=True,
        help_text=(
            "Saved persona to apply to every call in this run. Its channel "
            "(chat or voice) must match the environment's agent."
        ),
    )

    def validate(self, attrs):
        if ("only" in attrs) != ("source_run_id" in attrs):
            raise serializers.ValidationError(
                "source_run_id and only are given together."
            )
        # Absent trials re-run the source run's count; the field default cannot tell.
        attrs["trials_given"] = "trials" in self.initial_data
        return attrs


class HarnessRunPinnedVersionsSerializer(serializers.Serializer):
    """The versions a run is pinned to; null for a piece it has none of."""

    agent = RunVersionLabelSerializer(allow_null=True)
    environment = RunVersionLabelSerializer(allow_null=True)
    suite = RunVersionLabelSerializer(allow_null=True)
    split = serializers.ChoiceField(
        choices=TaskSplit.choices,
        allow_null=True,
        help_text="The split the run runs; null for the scenarios selected.",
    )
    locked_version = RunLockedVersionLabelSerializer(
        allow_null=True,
        help_text="The locked version the run of a split runs under; null without a split.",
    )


class HarnessRunWarningSerializer(serializers.Serializer):
    code = serializers.CharField()
    message = serializers.CharField()
    piece = serializers.ChoiceField(
        choices=("agent", "environment", "suite"), allow_null=True
    )
    scenario_keys = serializers.ListField(
        child=serializers.CharField(),
        required=False,
        help_text="Every scenario the warning is about, when it names scenarios.",
    )
    details = serializers.DictField(
        required=False,
        help_text="Optional structured warning metadata such as documentation paths.",
    )


class HarnessCapabilityExcludedSerializer(serializers.Serializer):
    count = serializers.IntegerField(min_value=0)
    keys = serializers.ListField(child=serializers.CharField())
    truncated = serializers.BooleanField()
    reason = serializers.ChoiceField(
        choices=("not_selected",), help_text="Suite cases not selected for this run."
    )


class HarnessCapabilityChangedSinceSerializer(serializers.Serializer):
    run_id = serializers.UUIDField()
    suite_version = RunVersionLabelSerializer(allow_null=True)


class HarnessCapabilityChangedSerializer(serializers.Serializer):
    count = serializers.IntegerField(min_value=0)
    keys = serializers.ListField(child=serializers.CharField())
    truncated = serializers.BooleanField()
    since = HarnessCapabilityChangedSinceSerializer(
        allow_null=True,
        help_text=(
            "The newest run of this agent and environment version the selected cases"
            " are compared with; null when there is none."
        ),
    )


class HarnessCapabilityScopeSerializer(serializers.Serializer):
    suite_total = serializers.IntegerField(
        min_value=0, help_text="Every case of the suite version."
    )
    excluded = HarnessCapabilityExcludedSerializer()
    changed = HarnessCapabilityChangedSerializer(
        help_text=(
            "Selected cases whose contents differ from that run's suite version, or"
            " that it did not have."
        )
    )


class HarnessRunHeldBackSerializer(serializers.Serializer):
    count = serializers.IntegerField(min_value=0)
    keys = serializers.ListField(child=serializers.CharField())
    truncated = serializers.BooleanField()
    names = serializers.DictField(
        child=serializers.CharField(),
        help_text="Each listed case's current name, by its key; a case without one is shown by its key.",
    )
    by = serializers.DictField(
        child=serializers.IntegerField(min_value=0),
        help_text=(
            "Held-back cases per row that held them: a readiness row, worker:<id>, worker_limits, scenario_dropped, "
            "no_world_door, or a lifecycle row (not_validated, not_active, proof_failed, tool_not_on_agent, scenario_archived, and "
            "unreadable for a case whose cited seed records could not be read just now)."
        ),
    )
    by_key = serializers.DictField(
        child=serializers.CharField(),
        required=False,
        help_text="The row each listed case is counted under in `by`, by its key; its words are in `reasons`.",
    )
    reason_by_key = serializers.DictField(
        child=serializers.CharField(),
        required=False,
        help_text=(
            "Each listed case's own reason, by its key, where its lifecycle gives one (not validated, not active, proof"
            " failed, archived, seed records unread): show it for that case instead of the row's `reasons`."
        ),
    )


class HarnessRunReadinessSelectionSerializer(HarnessCapabilityScopeSerializer):
    requested = serializers.IntegerField(min_value=1)
    running = serializers.IntegerField(min_value=0)
    held_back = HarnessRunHeldBackSerializer()
    reasons = serializers.DictField(
        child=serializers.CharField(),
        help_text="Each holding row's reason, in plain words.",
    )
    next = serializers.ChoiceField(
        choices=get_args(UnprovedNext),
        allow_null=True,
        required=False,
        help_text="As the run preview's selection.next.",
    )


class HarnessRunCreateResponseSerializer(serializers.Serializer):
    environment_id = serializers.UUIDField()
    job_id = serializers.UUIDField()
    run_id = serializers.UUIDField()
    run_test_id = serializers.UUIDField()
    test_execution_id = serializers.UUIDField()
    scenario_count = serializers.IntegerField(min_value=1)
    trials = serializers.IntegerField(min_value=1, max_value=20)
    total_calls = serializers.IntegerField(min_value=1)
    state = serializers.CharField()
    stage = serializers.CharField()
    max_credits = serializers.IntegerField(
        allow_null=True,
        required=False,
        help_text="Resolved per-run credit limit at list rates; null when unlimited.",
    )
    versions = HarnessRunPinnedVersionsSerializer()
    warnings = HarnessRunWarningSerializer(many=True)
    selection = HarnessRunReadinessSelectionSerializer(
        allow_null=True,
        help_text=(
            "The cases readiness held back from this run and why; null when runs are"
            " not pinned to versions, and for a coding agent's key."
        ),
    )


class _PreflightCredentialValuesField(serializers.DictField):
    child = serializers.CharField(
        allow_blank=True,
        max_length=CREDENTIAL_VALUE_MAX_CHARS,
        trim_whitespace=False,
    )

    def run_child_validation(self, data: Mapping[str, Any]) -> dict[str, str]:
        # The destination check needs the LiveKit URL exactly as submitted.
        values = {
            name: (
                value.strip()
                if isinstance(value, str) and name.upper() != "LIVEKIT_URL"
                else value
            )
            for name, value in data.items()
        }
        validated: dict[str, str] = super().run_child_validation(values)
        return validated


class HarnessPreflightSerializer(HarnessJobCreateSerializer):
    reject_missing_credentials = False
    checks_phone_routing = True
    # Raw target-provider values the form holds before Run stores them. Preflight exercises
    # them against the provider and discards them; they are never persisted or echoed.
    credential_values = _PreflightCredentialValuesField(
        required=False,
        write_only=True,
        help_text="Target-provider values to verify live; used for this check only.",
    )

    def get_fields(self):
        fields = super().get_fields()
        del fields["hold_until_checked"]
        return fields


class HarnessPreflightEvidenceSerializer(serializers.Serializer):
    path = serializers.CharField()
    line = serializers.IntegerField(min_value=1)


class HarnessPreflightSourceSerializer(serializers.Serializer):
    languages = serializers.ListField(child=serializers.CharField(), required=False)
    candidates = serializers.ListField(
        child=serializers.CharField(), required=False, default=list
    )
    entrypoint_candidates = serializers.ListField(
        child=serializers.CharField(), required=False
    )
    python_extras = serializers.ListField(child=serializers.CharField(), required=False)


class HarnessPreflightCheckSerializer(serializers.Serializer):
    id = serializers.CharField()
    label = serializers.CharField()
    status = serializers.ChoiceField(
        choices=("passed", "failed", "skipped", "pass", "warn", "block")
    )
    detail = serializers.CharField(allow_blank=True)
    missing = serializers.ListField(child=serializers.CharField())
    fix = serializers.CharField(allow_null=True)
    reason_code = serializers.CharField(
        required=False, allow_blank=True, allow_null=True
    )
    attribution = serializers.ChoiceField(
        choices=("outside_scope", "user_actionable", "platform_internal"),
        required=False,
        allow_null=True,
    )
    evidence = HarnessPreflightEvidenceSerializer(many=True, required=False)


class HarnessPreflightCredentialsSerializer(serializers.Serializer):
    scanned_files = serializers.IntegerField()
    detected_connectors = serializers.ListField(child=serializers.CharField())
    requirements = serializers.ListField(child=serializers.JSONField())
    credential_choices = serializers.ListField(child=serializers.JSONField())
    probe = serializers.ListField(child=serializers.JSONField())
    verdict = serializers.ChoiceField(
        choices=("pass", "warn", "block"),
        required=False,
        allow_null=True,
    )


class HarnessPreflightIssueSerializer(serializers.Serializer):
    code = serializers.CharField()
    message = serializers.CharField(allow_blank=True)
    fix_suggestion = serializers.CharField(
        required=False, allow_blank=True, allow_null=True
    )
    evidence = serializers.ListField(
        child=JsonValueField(allow_null=True), required=False, default=list
    )


class HarnessPreflightMissingEnvPromptSerializer(serializers.Serializer):
    required = serializers.ListField(  # type: ignore[assignment]
        child=serializers.CharField(), required=False, default=list
    )
    either_or_groups = serializers.ListField(
        child=serializers.ListField(child=serializers.CharField()),
        required=False,
        default=list,
    )
    optional = serializers.ListField(
        child=serializers.CharField(), required=False, default=list
    )
    missing_required = serializers.ListField(
        child=serializers.CharField(), required=False, default=list
    )
    unsatisfied_groups = serializers.ListField(
        child=serializers.ListField(child=serializers.CharField()),
        required=False,
        default=list,
    )
    all_required = serializers.ListField(
        child=serializers.CharField(), required=False, default=list
    )
    all_optional = serializers.ListField(
        child=serializers.CharField(), required=False, default=list
    )


class HarnessPreflightGatePromptSerializer(serializers.Serializer):
    has_prompt = serializers.BooleanField(required=False)
    text = serializers.CharField(required=False, allow_blank=True, allow_null=True)
    prompt_text = serializers.CharField(
        required=False, allow_blank=True, allow_null=True
    )
    files = serializers.ListField(
        child=serializers.CharField(), required=False, default=list
    )
    prompt_files = serializers.ListField(
        child=serializers.CharField(), required=False, default=list
    )
    prompt_source = serializers.CharField(
        required=False, allow_blank=True, allow_null=True
    )
    evidence = serializers.ListField(
        child=JsonValueField(allow_null=True), required=False, default=list
    )
    confidence = serializers.CharField(
        required=False, allow_blank=True, allow_null=True
    )


class HarnessPreflightGateEnvVarsSerializer(serializers.Serializer):
    required = serializers.ListField(  # type: ignore[assignment]
        child=serializers.CharField(), required=False, default=list
    )
    optional = serializers.ListField(
        child=serializers.CharField(), required=False, default=list
    )
    either_or_groups = serializers.ListField(
        child=serializers.ListField(child=serializers.CharField()),
        required=False,
        default=list,
    )
    all_names = serializers.ListField(
        child=serializers.CharField(), required=False, default=list
    )
    evidence = serializers.DictField(
        child=JsonValueField(allow_null=True), required=False, default=dict
    )
    confidence = serializers.CharField(
        required=False, allow_blank=True, allow_null=True
    )


class HarnessPreflightGateConfidenceSerializer(serializers.Serializer):
    overall = serializers.CharField(required=False, allow_blank=True, allow_null=True)
    framework = serializers.CharField(required=False, allow_blank=True, allow_null=True)
    tools = serializers.CharField(required=False, allow_blank=True, allow_null=True)
    prompt = serializers.CharField(required=False, allow_blank=True, allow_null=True)
    env_vars = serializers.CharField(required=False, allow_blank=True, allow_null=True)
    run_mode = serializers.CharField(required=False, allow_blank=True, allow_null=True)


class HarnessPreflightGateSourceStatsSerializer(serializers.Serializer):
    total_files = serializers.IntegerField(min_value=0, required=False)
    total_bytes = serializers.IntegerField(min_value=0, required=False)
    code_or_config_files = serializers.IntegerField(min_value=0, required=False)
    skipped_oversized_files = serializers.IntegerField(min_value=0, required=False)
    subfolder = serializers.CharField(required=False, allow_blank=True, allow_null=True)


class HarnessPreflightGateComputeSavedSerializer(serializers.Serializer):
    sandbox_skipped = serializers.BooleanField(required=False)
    sandbox_seconds = serializers.FloatField(min_value=0, required=False)
    estimated_credits = serializers.FloatField(min_value=0, required=False)


class HarnessPreflightPrebuildGateSerializer(serializers.Serializer):
    verdict = serializers.ChoiceField(choices=("pass", "warn", "block"))
    should_start_sandbox = serializers.BooleanField(required=False)
    agent_found = serializers.BooleanField(required=False)
    entrypoints = serializers.ListField(
        child=serializers.CharField(), required=False, default=list
    )
    framework = serializers.CharField(required=False, allow_blank=True, allow_null=True)
    framework_version = serializers.CharField(
        required=False, allow_blank=True, allow_null=True
    )
    secondary_frameworks = serializers.ListField(
        child=serializers.CharField(), required=False, default=list
    )
    tools = serializers.ListField(
        child=JsonValueField(allow_null=True), required=False, default=list
    )
    tool_names = serializers.ListField(
        child=serializers.CharField(), required=False, default=list
    )
    prompt = HarnessPreflightGatePromptSerializer(required=False, allow_null=True)
    env_vars = HarnessPreflightGateEnvVarsSerializer(required=False, allow_null=True)
    run_mode = serializers.CharField(required=False, allow_blank=True, allow_null=True)
    install_command = serializers.CharField(
        required=False, allow_blank=True, allow_null=True
    )
    install_family = serializers.CharField(
        required=False, allow_blank=True, allow_null=True
    )
    start_command = serializers.CharField(
        required=False, allow_blank=True, allow_null=True
    )
    confidence = HarnessPreflightGateConfidenceSerializer(
        required=False, allow_null=True
    )
    evidence = JsonValueField(required=False, allow_null=True)
    suggested_subfolders = serializers.ListField(
        child=serializers.CharField(), required=False, default=list
    )
    source_stats = HarnessPreflightGateSourceStatsSerializer(
        required=False, allow_null=True
    )
    estimated_compute_saved = HarnessPreflightGateComputeSavedSerializer(
        required=False, allow_null=True
    )
    elapsed_ms = serializers.FloatField(min_value=0, required=False)


class HarnessPreflightResponseSerializer(serializers.Serializer):
    ready_to_submit = serializers.BooleanField()
    state = serializers.ChoiceField(choices=("connected", "failed"))
    verdict = serializers.ChoiceField(
        choices=("pass", "warn", "block"),
        required=False,
        allow_null=True,
    )
    warnings = HarnessPreflightIssueSerializer(many=True, required=False)
    blocks = HarnessPreflightIssueSerializer(many=True, required=False)
    info_notes = HarnessPreflightIssueSerializer(many=True, required=False)
    missing_env_prompt = HarnessPreflightMissingEnvPromptSerializer(
        required=False, allow_null=True
    )
    prebuild_gate = HarnessPreflightPrebuildGateSerializer(
        required=False, allow_null=True
    )
    checks = HarnessPreflightCheckSerializer(many=True)
    credentials = HarnessPreflightCredentialsSerializer()
    parallelism_enabled = serializers.BooleanField()
    effective_parallelism = serializers.IntegerField()
    resource_profile = serializers.JSONField(allow_null=True)
    snapshot = serializers.JSONField()
    rejected = serializers.ListField(child=serializers.CharField())
    credential_files = serializers.ListField(child=serializers.CharField())
    agent_definition_id = serializers.CharField(required=False)
    elapsed_ms = serializers.IntegerField(required=False, min_value=0)
    source = HarnessPreflightSourceSerializer(  # type: ignore[assignment]
        required=False, allow_null=True
    )


class HarnessJobAdjustmentSerializer(serializers.Serializer):
    instruction = serializers.CharField(
        min_length=1,
        max_length=2000,
        trim_whitespace=True,
        help_text="A user correction to apply at the next safe harness stage boundary.",
    )
    client_request_id = serializers.CharField(
        max_length=128, required=False, allow_blank=False
    )
    target_stage = serializers.ChoiceField(
        choices=("understand", "environment", "scenarios"), required=False
    )
    scenario_delta = serializers.IntegerField(min_value=1, required=False)


class HarnessJobExtendSerializer(serializers.Serializer):
    # The finished-run chat box adds scenarios through an explicit "Add scenarios" action, so
    # the request carries a structured ``count`` plus optional free-text ``guidance`` rather
    # than prose we have to infer intent from. Rerun is a separate action, not this endpoint.
    count = serializers.IntegerField(
        min_value=1,
        max_value=50,
        help_text="How many new scenarios to add to the saved world.",
    )
    guidance = serializers.CharField(
        max_length=2000,
        trim_whitespace=True,
        required=False,
        allow_blank=True,
        default="",
        help_text=(
            "Optional natural-language steering for the added scenarios (e.g. 'calm "
            "first-time riders booking an airport pickup'). Existing scenarios are preserved."
        ),
    )
    client_request_id = serializers.CharField(
        max_length=128, required=False, allow_blank=False
    )


class HarnessSourceUploadResponseSerializer(serializers.Serializer):
    source_id = serializers.UUIDField()
    name = serializers.CharField()
    file_count = serializers.IntegerField()
    total_bytes = serializers.IntegerField()


class HarnessSecretFileUploadResponseSerializer(serializers.Serializer):
    environment_name = serializers.RegexField(r"^[A-Za-z_][A-Za-z0-9_]*$")
    secret_ref = SecretReferenceSerializer()
    size = serializers.IntegerField(min_value=0)


class HarnessSecretValuesSerializer(serializers.Serializer):
    environment_values = serializers.DictField(
        child=serializers.CharField(max_length=65_536, trim_whitespace=False),
        allow_empty=True,
        help_text=(
            "Values by name; may be empty only when an environment's files are given."
        ),
    )
    environment_id = serializers.UUIDField(
        help_text=(
            "Change this environment's agent credentials: the values make its next"
            " agent version."
        ),
    )
    files = serializers.ListField(
        child=SecretReferenceSerializer(),
        required=False,
        max_length=10,
        help_text="Credential files staged through secret-files/, by their refs.",
    )

    def validate(self, attrs):
        if not attrs["environment_values"] and not attrs.get("files"):
            raise serializers.ValidationError(
                {"environment_values": "give at least one value or file"}
            )
        return attrs

    def validate_environment_values(self, values):
        problems = check_variable_values(values)
        if problems:
            raise serializers.ValidationError(problems[0])
        return values


# ── Read DTO response serializers ───────────────────────────────────────


class HarnessJobSourceReviewSerializer(serializers.Serializer):
    id = serializers.UUIDField()
    state = serializers.CharField()
    revision = serializers.IntegerField()
    draft_digest = serializers.CharField(allow_blank=True)
    schema_digest = serializers.CharField(allow_null=True)


class HarnessJobInfoSerializer(serializers.Serializer):
    job_id = serializers.UUIDField()
    run_id = serializers.UUIDField()
    source = serializers.DictField()
    metadata = serializers.DictField(child=JsonValueField(allow_null=True))
    source_review = HarnessJobSourceReviewSerializer(required=False)
    runtime = serializers.DictField(required=False)
    run_test_id = serializers.UUIDField(allow_null=True)
    test_execution_id = serializers.UUIDField(allow_null=True)


class CapacityQueueSerializer(serializers.Serializer):
    state = serializers.ChoiceField(choices=("waiting_for_capacity",))
    position = serializers.IntegerField(min_value=1)
    reason = serializers.ChoiceField(
        choices=("platform_capacity", "org_capacity", "provider_rate_limited"),
    )
    queued_at = serializers.DateTimeField()
    max_wait_seconds = serializers.IntegerField(min_value=1)
    wait_exceeded = serializers.BooleanField()


class HarnessBuildFailureSummarySerializer(serializers.Serializer):
    """Actionable, secret-safe diagnosis of a failed environment build."""

    owner = serializers.ChoiceField(
        choices=("agent_code", "agent_config", "infrastructure", "environment")
    )
    title = serializers.CharField()
    message = serializers.CharField()
    action_hint = serializers.CharField()
    evidence_excerpt = serializers.CharField(allow_null=True, allow_blank=True)
    cause = serializers.CharField(allow_null=True, allow_blank=True)
    code = serializers.CharField()


class HarnessBuildInputOptionSerializer(serializers.Serializer):
    """One selectable choice for a paused build's input field."""

    value = serializers.CharField()
    description = serializers.CharField(allow_blank=True, required=False, default="")

    def get_fields(self) -> dict[str, serializers.Field]:
        return {**super().get_fields(), "label": serializers.CharField()}


class HarnessBuildInputValidationSerializer(serializers.Serializer):
    """Safe client-side validation hints for a paused build's input field."""

    min_length = serializers.IntegerField(min_value=0, max_value=65536, required=False)
    max_length = serializers.IntegerField(min_value=0, max_value=65536, required=False)
    accept = serializers.ListField(child=serializers.CharField(), required=False)


class HarnessBuildInputFieldSerializer(serializers.Serializer):
    """One requested input field for a paused environment build."""

    key = serializers.CharField()
    kind = serializers.ChoiceField(
        choices=("secret", "env_var", "file", "agent_config", "choice", "text")
    )
    description = serializers.CharField(allow_blank=True, required=False, default="")
    sensitive = serializers.BooleanField(default=False)
    process = serializers.CharField(allow_null=True, required=False)
    source_location = serializers.CharField(allow_null=True, required=False)
    options = HarnessBuildInputOptionSerializer(many=True, required=False, default=list)
    validation = HarnessBuildInputValidationSerializer(required=False)

    def get_fields(self) -> dict[str, serializers.Field]:
        fields = super().get_fields()
        fields["label"] = serializers.CharField()
        fields["required"] = serializers.BooleanField(default=True)
        return fields


class HarnessBuildInputRequestSerializer(serializers.Serializer):
    """Structured request for missing customer inputs on a parked build."""

    schema_version = serializers.CharField()
    reason_code = serializers.CharField()
    failed_stage = serializers.CharField()
    resume_stage = serializers.ChoiceField(
        choices=("start", "world", "scenarios", "validation", "checks")
    )
    summary = serializers.CharField()
    allow_start_over = serializers.BooleanField(default=True)
    allow_cancel = serializers.BooleanField(default=True)

    def get_fields(self) -> dict[str, serializers.Field]:
        fields = super().get_fields()
        fields["fields"] = HarnessBuildInputFieldSerializer(many=True)
        return fields


class HarnessBuildCheckpointSerializer(serializers.Serializer):
    """Public summary of a saved partial build checkpoint (never exposes storage keys)."""

    resume_stage = serializers.ChoiceField(
        choices=("start", "world", "scenarios", "validation", "checks"),
        allow_null=True,
    )
    failed_stage = serializers.CharField(allow_null=True, allow_blank=True)
    completed_stages = serializers.ListField(
        child=serializers.ChoiceField(
            choices=("understand", "world", "scenarios", "validation")
        )
    )
    saved_at = serializers.CharField(allow_null=True)
    rounds = serializers.IntegerField(min_value=0)
    reason = serializers.CharField(allow_null=True, allow_blank=True)


class HarnessCredentialProbeResultSerializer(serializers.Serializer):
    """Result of one live read-only provider or target probe."""

    provider = serializers.CharField()
    aliases = serializers.ListField(child=serializers.CharField())
    ok = serializers.BooleanField()
    message = serializers.CharField(allow_blank=True)
    target_name = serializers.CharField(required=False, allow_blank=True)
    retryable = serializers.BooleanField(required=False)
    rejected = serializers.BooleanField(required=False)
    unverified = serializers.BooleanField(required=False)
    reason_code = serializers.CharField(required=False, allow_blank=True)

    def get_fields(self) -> dict[str, serializers.Field]:
        return {**super().get_fields(), "label": serializers.CharField()}


class HarnessBuildSecretFileRefSerializer(serializers.Serializer):
    """Reference to an uploaded credential file staged via secret-files/ or stored in the workspace."""

    manager = serializers.CharField(max_length=255, required=False)
    key = serializers.CharField(max_length=255, required=False)
    version = serializers.CharField(max_length=255, required=False, allow_null=True)
    purpose = serializers.CharField(max_length=255, required=False)
    credential_file_id = serializers.UUIDField(required=False)
    id = serializers.UUIDField(required=False)

    def validate(self, attrs: dict[str, Any]) -> dict[str, Any]:
        if not (attrs.get("key") or attrs.get("credential_file_id") or attrs.get("id")):
            raise serializers.ValidationError(
                "Provide either a staged secret reference (key) or credential_file_id."
            )
        return attrs


class HarnessPublicFailureFieldsSerializer(serializers.Serializer):
    name = serializers.CharField(required=False)
    path = serializers.CharField(required=False)
    line = serializers.IntegerField(required=False)
    options = serializers.ListField(child=serializers.CharField(), required=False)


class HarnessPublicFailureSerializer(serializers.Serializer):
    attribution = serializers.ChoiceField(
        choices=("outside_scope", "user_actionable", "platform_internal")
    )
    code = serializers.CharField()
    title = serializers.CharField()
    message = serializers.CharField()
    fields = HarnessPublicFailureFieldsSerializer(required=False)  # type: ignore[assignment]
    actions = serializers.ListField(
        child=serializers.ChoiceField(
            choices=("retry", "answer", "edit_source", "contact_support", "continue")
        )
    )
    incident_ref = serializers.CharField(allow_null=True)
    charge_waived = serializers.BooleanField()
    retryable = serializers.BooleanField()


class HarnessJobStatusSerializer(serializers.Serializer):
    state = serializers.CharField()
    stage = serializers.CharField()
    capacity_queue = CapacityQueueSerializer(allow_null=True, required=False)
    updated_at = serializers.CharField()
    attempt = serializers.IntegerField()
    attempt_started_at = serializers.CharField(
        allow_null=True,
        required=False,
        help_text="When the current attempt was created; null before the first one.",
    )
    completed_scenarios = serializers.IntegerField()
    failed_scenarios = serializers.IntegerField()
    active_scenarios = serializers.IntegerField(required=False)
    queued_scenarios = serializers.IntegerField(required=False)
    total_scenarios = serializers.IntegerField()
    deadline_at = serializers.CharField()
    cancel_requested_at = serializers.CharField(allow_null=True, required=False)
    cancel_confirmed_at = serializers.CharField(allow_null=True, required=False)
    cancel_confirmed_by = serializers.ChoiceField(
        choices=HostedHarnessJob.CancelConfirmation.choices,
        allow_null=True,
        required=False,
    )
    cancel_status = serializers.ChoiceField(
        choices=("requested", "confirmed", "unconfirmed", "cleanup_failed"),
        allow_null=True,
        required=False,
    )
    failure = serializers.JSONField(allow_null=True)
    failure_summary = HarnessBuildFailureSummarySerializer(
        allow_null=True, required=False
    )
    input_request = HarnessBuildInputRequestSerializer(allow_null=True, required=False)
    checkpoint = HarnessBuildCheckpointSerializer(allow_null=True, required=False)
    public_failure = HarnessPublicFailureSerializer(allow_null=True, required=False)
    retry_from = serializers.ChoiceField(
        choices=("start", "world", "scenarios", "validation", "checks"),
        allow_null=True,
        required=False,
        help_text="Where trying or resuming a stopped build starts; null when it cannot be resumed.",
    )


class HarnessJobEventSerializer(serializers.Serializer):
    event_id = serializers.CharField()
    sequence = serializers.IntegerField()
    stage = serializers.CharField()
    type = serializers.CharField()
    payload = serializers.JSONField(allow_null=True)
    emitted_at = serializers.CharField()


class HarnessScenarioChangeSerializer(serializers.Serializer):
    op = serializers.ChoiceField(choices=["drop", "set_field", "set_persona"])
    # A name, a scenario key, a number, a range ("12-30") or a comma list.
    scenario = serializers.CharField(required=False, allow_blank=True)
    scenarios = serializers.ListField(
        child=serializers.CharField(), required=False, allow_empty=False
    )
    field = serializers.CharField(required=False, allow_blank=True)
    # Any JSON type: a plain JSONField is published as `type: object`.
    value = JsonValueField(required=False, allow_null=True)
    persona = serializers.DictField(
        required=False, child=JsonValueField(allow_null=True)
    )


class HarnessScenarioAmendSerializer(serializers.Serializer):
    changes = HarnessScenarioChangeSerializer(many=True, allow_empty=False)
    rework = serializers.BooleanField(required=False, default=True)


SCENARIO_AMEND_CODES = (
    "applied",
    "unchanged",
    "fault_invalid",
    "needs_rework",
    "not_editable",
    "scenario_unknown",
    "unknown_change",
    "edit_invalid",
    "not_saved",
)


class HarnessFaultProblemSerializer(serializers.Serializer):
    """Why the test world cannot apply one test condition."""

    index = serializers.IntegerField(
        allow_null=True,
        help_text="Its place in the scenario's list; null when the list itself is unreadable.",
    )
    field = serializers.CharField(
        allow_null=True,
        help_text="The test-condition field it is shown under; null when it is no one field's.",
    )
    message = serializers.CharField()


class HarnessScenarioAmendReceiptSerializer(serializers.Serializer):
    """What became of one change to one scenario."""

    scenario = serializers.CharField(allow_blank=True)
    outcome = serializers.ChoiceField(choices=("applied", "queued", "refused"))
    why = serializers.CharField()
    code = serializers.ChoiceField(
        choices=SCENARIO_AMEND_CODES,
        help_text="applied (also when queued); unchanged: the field already had that value (outcome applied); "
        "fault_invalid: the test world cannot apply the test condition; "
        "needs_rework: the change needs a re-proof; not_editable; scenario_unknown; unknown_change; edit_invalid: "
        "the edited scenario fails its checks; not_saved: the edit could not be written, nothing changed.",
    )
    field = serializers.CharField(
        allow_null=True,
        help_text="The scenario field the receipt is about: `faults` for a test condition, `persona`, or the set "
        "field; null for a whole-scenario change.",
    )
    problems = HarnessFaultProblemSerializer(
        many=True,
        help_text="For fault_invalid: every test condition the world cannot apply, each by its place in the list; "
        "empty on any other receipt.",
    )


class HarnessScenarioAmendDraftSerializer(serializers.Serializer):
    id = serializers.UUIDField()
    revision = serializers.IntegerField()


class HarnessScenarioAmendResponseSerializer(serializers.Serializer):
    receipts = HarnessScenarioAmendReceiptSerializer(many=True)
    draft = HarnessScenarioAmendDraftSerializer(required=False, allow_null=True)


class HarnessStageOutputSerializer(serializers.Serializer):
    id = serializers.UUIDField()
    title = serializers.CharField()
    summary = serializers.CharField(allow_blank=True)
    kind = serializers.CharField()
    data = JsonValueField()  # type: ignore[assignment]  # shadows Serializer.data


class HarnessScenarioSerializer(serializers.Serializer):
    scenario_key = serializers.CharField()
    scenario_id = serializers.UUIDField(allow_null=True)
    name = serializers.CharField(allow_blank=True)
    instruction = serializers.CharField(
        allow_null=True, allow_blank=True, required=False
    )
    use_case = serializers.CharField(allow_null=True, allow_blank=True, required=False)
    call_execution_id = serializers.UUIDField(allow_null=True, required=False)
    status = serializers.CharField(allow_null=True, required=False)
    surface_kind = serializers.CharField(
        allow_blank=True, required=False, read_only=True
    )
    surface_task = serializers.JSONField(
        allow_null=True, required=False, read_only=True
    )


class HarnessPlatformSerializer(serializers.Serializer):
    run_test_id = serializers.UUIDField(allow_null=True)
    test_execution_id = serializers.UUIDField(allow_null=True)
    url = serializers.CharField(allow_null=True)


class HarnessDiagnosticsSerializer(serializers.Serializer):
    object_key = serializers.CharField(required=False)
    sha256 = serializers.CharField(required=False)
    size = serializers.IntegerField()
    captured_at = serializers.CharField(required=False)
    final = serializers.BooleanField()
    error = serializers.CharField(allow_blank=True)


class HarnessRuntimeReadSerializer(serializers.Serializer):
    sandbox_id = serializers.CharField(required=False)
    diagnostics = HarnessDiagnosticsSerializer(required=False)


class HarnessParallelismSerializer(serializers.Serializer):
    requested = serializers.IntegerField()
    admitted = serializers.IntegerField()
    effective = serializers.IntegerField()
    degrade_reasons = serializers.ListField(child=serializers.CharField())


class HarnessConsumptionSerializer(serializers.Serializer):
    text_sim_tokens = serializers.IntegerField(min_value=0)
    voice_sim_minutes = serializers.FloatField(min_value=0)
    ai_credits = serializers.FloatField(min_value=0, allow_null=True)
    sandbox_seconds = serializers.FloatField(min_value=0)


class HarnessVersioningFlagsSerializer(serializers.Serializer):
    """Whether environment versioning and its nudges are switched on."""

    enabled = serializers.BooleanField()
    nudges_enabled = serializers.BooleanField()


class RunLimitRefusalSerializer(serializers.Serializer):
    """Structured refusal when a run credit limit or workspace policy rejects a request."""

    # Refusal codes: run_limit_over_policy, run_limit_too_low, run_limit_reached,
    # run_limit_unpriced, run_limit_unavailable, usage_check_failed.
    error = serializers.CharField()
    message = serializers.CharField()
    retryable = serializers.BooleanField(required=False, default=False)
    # Workspace ceiling in credits (run_limit_over_policy).
    max_allowed = serializers.IntegerField(required=False, allow_null=True)
    # Credits already used on this run (run_limit_too_low).
    current_usage = serializers.FloatField(required=False, allow_null=True)


class RunCostByActionSerializer(serializers.Serializer):
    """One metered action line in a run's Cost drawer (simulation or evaluations)."""

    action = serializers.ChoiceField(choices=("simulation", "evaluations"))
    quantity = serializers.FloatField(allow_null=True, min_value=0)
    unit = serializers.ChoiceField(choices=("tokens", "minutes"), allow_null=True)
    rate_credits = serializers.FloatField(allow_null=True, min_value=0)
    # On the sandbox compute row only, whose credits also cover memory.
    memory_gib_hours = serializers.FloatField(
        required=False, allow_null=True, min_value=0
    )
    memory_rate_credits = serializers.FloatField(
        required=False, allow_null=True, min_value=0
    )
    credits = serializers.FloatField(min_value=0)


class RunCostNotInTotalSerializer(serializers.Serializer):
    """Uncharged calls excluded from the run's credit total."""

    item = serializers.ChoiceField(choices=("not_started", "platform_failure"))
    count = serializers.IntegerField(min_value=0)


class RunCostSummarySerializer(serializers.Serializer):
    """Header-level run cost summary at list rates."""

    # Total list-rate credits used (provisional until final); null if unavailable.
    credits = serializers.FloatField(allow_null=True, min_value=0)
    basis = serializers.ChoiceField(choices=("list_rate",))
    state = serializers.ChoiceField(choices=("running", "provisional", "final"))
    max_credits = serializers.IntegerField(
        allow_null=True, min_value=1, max_value=MAX_RUN_CREDITS
    )
    limit_reached_at = serializers.DateTimeField(allow_null=True)
    stopped_by = serializers.ChoiceField(
        choices=("run_limit", "org_limit"), allow_null=True
    )
    not_started = serializers.IntegerField(min_value=0)
    # Credits locked at first finalization; differs from credits if late usage arrived.
    final_credits = serializers.FloatField(allow_null=True, min_value=0)
    cost_final_at = serializers.DateTimeField(allow_null=True)
    cost_adjusted_at = serializers.DateTimeField(allow_null=True)
    # Net credit adjustment from late usage arriving after cost_final_at.
    late_usage_credits = serializers.FloatField(allow_null=True)
    reason = serializers.ChoiceField(
        choices=("billing_off", "pricing_unavailable"),
        allow_null=True,
        required=False,
    )


class RunCostDetailSerializer(RunCostSummarySerializer):
    """Full Cost drawer breakdown for a hosted run."""

    by_action = RunCostByActionSerializer(many=True)
    not_in_total = RunCostNotInTotalSerializer(many=True)
    # Metered items not gated by the per-run credit limit.
    uncounted = serializers.ListField(
        child=serializers.ChoiceField(choices=("error_localizer", "eval_only_reruns"))
    )


class HarnessJobReadSerializer(serializers.Serializer):
    """Consolidated public read DTO for list/create/retrieve/cancel/poll."""

    job = HarnessJobInfoSerializer()
    status = HarnessJobStatusSerializer()
    events = HarnessJobEventSerializer(many=True)
    stage_outputs = HarnessStageOutputSerializer(many=True)
    scenarios = HarnessScenarioSerializer(many=True)
    receipts = serializers.ListField(child=serializers.JSONField())
    platform = HarnessPlatformSerializer()
    runtime = HarnessRuntimeReadSerializer(required=False)
    parallelism = HarnessParallelismSerializer(required=False)
    conversation = HarnessConversationReadSerializer(allow_null=True, required=False)
    consumption = HarnessConsumptionSerializer(required=False, allow_null=True)
    cost = RunCostDetailSerializer(required=False, allow_null=True)
    usage_limit = serializers.JSONField(required=False, allow_null=True)
    versioning = HarnessVersioningFlagsSerializer(required=False)


class RunStopSerializer(serializers.Serializer):
    status = serializers.ChoiceField(
        choices=("requested", "confirmed", "unconfirmed", "cleanup_failed"),
        help_text="requested until the agent's side is seen to stop, confirmed once it"
        " is, unconfirmed when the provider check gave up, cleanup_failed when it"
        " stayed unverified for 10 minutes.",
    )
    kind = serializers.ChoiceField(
        choices=("sandbox", "provider", "endpoint"),
        help_text="How a stop can be confirmed: our sandbox, the provider's calls, or"
        " never for an agent at its own URL.",
    )
    provider = serializers.CharField(
        allow_null=True,
        help_text="Provider display name when kind is provider or LiveKit; null otherwise.",
    )
    requested_at = serializers.DateTimeField(
        help_text="Timestamp when the stop was requested.",
    )
    confirmed_at = serializers.DateTimeField(
        allow_null=True,
        help_text="Timestamp when stop confirmation completed, or null while pending.",
    )
    confirmed_by = serializers.ChoiceField(
        choices=HostedHarnessJob.CancelConfirmation.choices,
        allow_null=True,
        help_text="Mechanism or outcome that settled the stop confirmation, or null while pending.",
    )
    reason = serializers.ChoiceField(
        choices=("no_key", "key_rejected", "no_target", "no_calls", "too_many_calls"),
        allow_null=True,
        help_text="Why the provider could not be checked, when confirmed_by is"
        " provider_unchecked.",
    )
    check_window_minutes = serializers.IntegerField(
        help_text="How long the provider check waits for open calls to end."
    )
    cleanup_grace_minutes = serializers.IntegerField(
        help_text="How long a stop stays unverified before it reads cleanup_failed."
    )


class HarnessBundleUploadResponseSerializer(serializers.Serializer):
    bundle_artifact_id = serializers.UUIDField()
    digest = serializers.CharField()
    source_digest = serializers.CharField()
    generator_version = serializers.CharField()


class HarnessBundleUploadSerializer(serializers.Serializer):
    file = serializers.FileField(help_text="Environment authoring archive.")


class HarnessSecretFileUploadSerializer(serializers.Serializer):
    file = serializers.FileField(
        allow_empty_file=True,
        help_text="Credential file; transferred without entering job JSON.",
    )
    environment_name = serializers.CharField(
        help_text="Environment variable that will point to the mounted file.",
    )


class BuildSecretAnswerSerializer(serializers.Serializer):
    """Write-only secret submission for an open secret build question (PLAT-3 §6.6)."""

    value = serializers.CharField(
        max_length=4096,
        write_only=True,
        trim_whitespace=False,
    )


class BuildSecretAnswerResponseSerializer(serializers.Serializer):
    status = serializers.ChoiceField(choices=("accepted",))
