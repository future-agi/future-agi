from typing import Any

from rest_framework import serializers

from simulate.serializers.harness_job import (
    BLANK_OR_SUBFOLDER_PATTERN,
    SUBFOLDER_PATTERN,
    source_entry,
)

AGENT_SCAN_SCHEMA = "futureagi.agent-scan.v1"
MAX_AGENTS = 50
INSTRUMENTATION_NAMES = ("traceai", "opentelemetry", "none")
FRAMEWORK_NAMES = (
    "langchain",
    "langgraph",
    "livekit",
    "claude_agent_sdk",
    "openai_agents",
    "pydantic_ai",
    "google_adk",
    "crewai",
    "pipecat",
    "deepagents",
    "other",
    "none",
    "unknown",
)


ENTRY_OPTION_REASONS = ("start_command", "serves", "picked", "runnable")
MAX_ENTRY_OPTIONS = 10


def clean_entry_options(raw: Any) -> list[dict[str, str]]:
    """The entry files a scan offers for one agent, each a relative path and a known
    reason, without repeats and at most ``MAX_ENTRY_OPTIONS``; anything else is dropped."""
    if not isinstance(raw, (list, tuple)):
        return []
    options: list[dict[str, str]] = []
    seen: set[str] = set()
    for item in raw:
        if not isinstance(item, dict):
            continue
        path, reason = source_entry(item.get("path")), item.get("reason")
        if not path or path in seen or reason not in ENTRY_OPTION_REASONS:
            continue
        seen.add(path)
        options.append({"path": path, "reason": reason})
        if len(options) == MAX_ENTRY_OPTIONS:
            break
    return options


class EntryOptionsField(serializers.Field):
    def to_internal_value(self, data):
        return clean_entry_options(data)

    def to_representation(self, value):
        return clean_entry_options(value)


class FrameworkSerializer(serializers.Serializer):
    name = serializers.ChoiceField(choices=FRAMEWORK_NAMES)
    version = serializers.CharField(max_length=64, allow_null=True)
    label = serializers.CharField(max_length=128, allow_null=True)  # type: ignore[assignment]  # the API field is named label, as Field's own

    def validate(self, attrs):
        if (attrs["name"] == "other") != bool(attrs["label"]):
            raise serializers.ValidationError(
                {"label": "set for 'other' and only for 'other'"}
            )
        return attrs


class EstimatesSerializer(serializers.Serializer):
    tools = serializers.IntegerField(min_value=0)
    prompt_files = serializers.IntegerField(min_value=0)


class FoundAgentSerializer(serializers.Serializer):
    name = serializers.CharField(max_length=255)
    subfolder = serializers.RegexField(
        BLANK_OR_SUBFOLDER_PATTERN, max_length=512, allow_blank=True
    )
    entry = serializers.RegexField(SUBFOLDER_PATTERN, max_length=512)
    entry_options = EntryOptionsField(required=False)
    framework = FrameworkSerializer()
    confidence = serializers.ChoiceField(choices=("high", "medium", "low"))
    evidence = serializers.ListField(
        child=serializers.CharField(max_length=200), max_length=5
    )
    env_names = serializers.ListField(
        child=serializers.RegexField(r"^[A-Za-z_][A-Za-z0-9_]*$", max_length=128),
        max_length=200,
    )
    required_env_names = serializers.ListField(
        child=serializers.RegexField(r"^[A-Za-z_][A-Za-z0-9_]*$", max_length=128),
        max_length=200,
        required=False,
        default=list,
    )
    required_env_choices = serializers.ListField(
        child=serializers.ListField(
            child=serializers.RegexField(r"^[A-Za-z_][A-Za-z0-9_]*$", max_length=128),
            max_length=20,
        ),
        max_length=8,
        required=False,
        default=list,
    )
    estimates = EstimatesSerializer()
    instrumentation = serializers.ChoiceField(
        choices=INSTRUMENTATION_NAMES,
        required=False,
        default="none",
    )


class ScanErrorSerializer(serializers.Serializer):
    code = serializers.RegexField(r"^[a-z0-9_]+$", max_length=64)
    message = serializers.CharField(max_length=2000)


class AgentScanSerializer(serializers.Serializer):
    schema_version = serializers.ChoiceField(choices=(AGENT_SCAN_SCHEMA,))
    status = serializers.ChoiceField(choices=("found", "none", "error"))
    commit_sha = serializers.RegexField(r"^[0-9a-f]{40}$", allow_null=True)
    agents: serializers.ListSerializer[Any] = serializers.ListSerializer(
        child=FoundAgentSerializer(), max_length=MAX_AGENTS
    )
    truncated = serializers.BooleanField()
    error = ScanErrorSerializer(allow_null=True)

    def validate(self, attrs):
        status, agents, error = attrs["status"], attrs["agents"], attrs["error"]
        if status == "found" and (not agents or error is not None):
            raise serializers.ValidationError(
                "'found' lists at least one agent and no error"
            )
        if status == "none" and (agents or error is not None):
            raise serializers.ValidationError("'none' lists no agent and no error")
        if status == "error" and (agents or error is None):
            raise serializers.ValidationError("'error' lists no agent and an error")
        return attrs
