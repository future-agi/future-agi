"""Attribute a simulation call to its target agent, not its recording transport."""

from typing import Any, cast

from django.db.models import Case, F, Func, JSONField, Q, TextField, Value, When
from django.db.models.fields.json import KeyTextTransform
from django.db.models.functions import Coalesce, NullIf

from simulate.models import (
    AgentDefinition,
    AgentVersion,
    CallExecution,
    TestExecution,
)
from tracer.models.observability_provider import ProviderChoices

HOSTED_TARGET_PROVIDER = "hosted_target_provider"
CHAT_ENDPOINT_LABEL = "Chat endpoint"
# Legacy call-detail order, used only when no target provider was recorded or configured.
_PAYLOAD_PROVIDER_ORDER = (
    ProviderChoices.VAPI.value,
    ProviderChoices.RETELL.value,
    ProviderChoices.LIVEKIT.value,
    ProviderChoices.ELEVEN_LABS.value,
    ProviderChoices.OTHERS.value,
    ProviderChoices.TWILIO.value,
)
_GENUINE_LIVEKIT_KEYS = ("room_name", "egress_id", "usage", "tool_calls")


def public_provider_call_data(data):
    """Project LiveKit retention state without changing the stored provider payload."""
    key = ProviderChoices.LIVEKIT.value
    livekit = data.get(key) if isinstance(data, dict) else None
    if not isinstance(livekit, dict):
        return data
    private = {"recording_cleanup_intent", "recording_history", "recording_scope"}
    return {**data, key: {k: v for k, v in livekit.items() if k not in private}}


def record_hosted_voice_target(calls, version, provider: str) -> None:
    """Stamp only this dispatch's precreated rows. /batch adopts them in place."""
    calls.update(
        agent_version=version,
        call_metadata=Func(
            F("call_metadata"),
            Value([HOSTED_TARGET_PROVIDER]),
            Value(provider, output_field=JSONField()),
            function="jsonb_set",
            output_field=JSONField(),
        ),
    )


def _surface_provider_label(
    metadata: dict[str, Any] | None, *, job: Any = None
) -> str | None:
    """Infer a meaningful surface provider label for browser/desktop CUA agents."""
    if isinstance(metadata, dict):
        visual = metadata.get("alk_visual_artifacts")
        if isinstance(visual, dict) and visual:
            surface = str(visual.get("surface") or "").strip().lower()
            works_by = str(visual.get("works_by") or "").strip().lower()
            if surface == "desktop" or works_by == "screen":
                return "Desktop · E2B"
            if surface == "browser" or works_by == "page" or visual.get("timeline"):
                return "Browser · Playwright"
    if job is not None:
        payload = getattr(job, "payload", None)
        if isinstance(payload, dict):
            from simulate.services.browser_surface import detect_surface_kind

            kind = detect_surface_kind(payload, is_payload=True)
            if kind == "desktop":
                return "Desktop · E2B"
            if kind == "browser":
                return "Browser · Playwright"
    return None


def record_harness_target(
    metadata: dict[str, Any], call: CallExecution, *, job: Any = None
) -> None:
    existing = metadata.get(HOSTED_TARGET_PROVIDER)
    if HOSTED_TARGET_PROVIDER not in metadata or not existing:
        resolved = (
            _configured_provider(call.test_execution, call.agent_version)
            or _surface_provider_label(metadata, job=job)
            or ""
        )
        metadata[HOSTED_TARGET_PROVIDER] = resolved


def _configured_provider(
    execution: TestExecution, call_version: AgentVersion | None = None
) -> str | None:
    for version in (call_version, getattr(execution, "agent_version", None)):
        if version is not None and isinstance(version.configuration_snapshot, dict):
            if provider := version.configuration_snapshot.get("provider"):
                return cast("str", provider)
    return getattr(execution.agent_definition, "provider", None) or None


def _is_legacy_refiled_twilio_payload(data: dict) -> bool:
    livekit = data.get(ProviderChoices.LIVEKIT.value)
    if not isinstance(livekit, dict) or ProviderChoices.TWILIO.value not in livekit:
        return False
    return not any(key in livekit for key in _GENUINE_LIVEKIT_KEYS)


def _payload_provider(data: object) -> str | None:
    if not isinstance(data, dict):
        return None
    if _is_legacy_refiled_twilio_payload(data):
        return ProviderChoices.TWILIO.value
    for provider in _PAYLOAD_PROVIDER_ORDER:
        payload = data.get(provider)
        if isinstance(payload, dict) and payload:
            return provider
    return min(
        (key for key, value in data.items() if isinstance(value, dict) and value),
        default=None,
    )


def execution_agent_provider(execution: TestExecution) -> str | None:
    # A partial rerun may have called a different target. Do not present a
    # single provider for the entire run if the recorded calls disagree.
    providers = list(
        execution.calls.filter(deleted=False)
        .order_by()
        .annotate(result_provider=call_agent_provider_expression())
        .values_list("result_provider", flat=True)
        .distinct()[:2]
    )
    if not providers:
        return _configured_provider(execution)
    return providers[0] if len(providers) == 1 else None


def call_agent_provider(call: CallExecution) -> str | None:
    if hasattr(call, "result_provider"):
        return cast("str | None", call.result_provider)
    metadata = call.call_metadata
    if isinstance(metadata, dict) and HOSTED_TARGET_PROVIDER in metadata:
        recorded = metadata[HOSTED_TARGET_PROVIDER]
        if recorded:
            return cast("str | None", recorded)
        return _surface_provider_label(metadata)
    if isinstance(metadata, dict) and "hosted_harness_receipt" in metadata:
        return _configured_provider(
            call.test_execution, getattr(call, "agent_version", None)
        ) or _surface_provider_label(metadata)
    return (
        _configured_provider(call.test_execution, getattr(call, "agent_version", None))
        or _surface_provider_label(metadata if isinstance(metadata, dict) else None)
        or _payload_provider(call.provider_call_data)
    )


def call_provider_label(call: CallExecution) -> str | None:
    """The provider as a person reads it on one call. An agent reached at its own
    endpoint is stored as "others", which covers a chat endpoint, a browser or
    desktop agent, and anything else; this says which. It reads the run's job and
    the version's runtime, so it is for one call, not a page of them."""
    from simulate.models import HarnessAgentVersionRuntime, HostedHarnessJob
    from simulate.services.agent_definition import ENDPOINT_CONNECTORS

    provider = call_agent_provider(call)
    if provider != ProviderChoices.OTHERS.value:
        return provider
    job = (
        HostedHarnessJob.no_workspace_objects.filter(
            test_execution_id=call.test_execution_id
        )
        .only("id", "payload")
        .first()
    )
    metadata = call.call_metadata if isinstance(call.call_metadata, dict) else None
    if surface := _surface_provider_label(metadata, job=job):
        return surface
    version_id = call.agent_version_id or call.test_execution.agent_version_id
    runtime = (
        HarnessAgentVersionRuntime.no_workspace_objects.filter(
            agent_version_id=version_id
        )
        .only("id", "agent_payload")
        .first()
        if version_id
        else None
    )
    connector = ((runtime.agent_payload if runtime else None) or {}).get("connector")
    if connector:
        is_chat = connector in ENDPOINT_CONNECTORS
    else:
        definition = call.test_execution.agent_definition
        is_chat = getattr(definition, "agent_type", None) == (
            AgentDefinition.AgentTypeChoices.TEXT
        )
    return CHAT_ENDPOINT_LABEL if is_chat else provider


class _FirstObjectPayloadKey(Func):
    """Lexically first custom key whose stored payload is a non-empty object."""

    output_field = TextField()
    # JSONB's storage order and the database's default collation may differ
    # from Python's lexical order. C collation compares the raw UTF-8 bytes.
    template = (
        "(CASE WHEN jsonb_typeof(%(expressions)s) = 'object' THEN "
        "(SELECT p.key FROM jsonb_each(%(expressions)s) AS p "
        "WHERE jsonb_typeof(p.value) = 'object' AND p.value <> '{}'::jsonb "
        'ORDER BY p.key COLLATE "C" LIMIT 1) END)'
    )


def call_agent_provider_expression() -> Case:
    """SQL equivalent of call_agent_provider for pages, exports and aggregation."""
    empty = Value("", output_field=TextField())
    recorded = NullIf(KeyTextTransform(HOSTED_TARGET_PROVIDER, "call_metadata"), empty)
    surface_fallback = Case(
        When(
            call_metadata__alk_visual_artifacts__surface="desktop",
            then=Value("Desktop · E2B"),
        ),
        When(
            call_metadata__alk_visual_artifacts__works_by="screen",
            then=Value("Desktop · E2B"),
        ),
        When(
            call_metadata__has_key="alk_visual_artifacts",
            then=Value("Browser · Playwright"),
        ),
        default=Value(None, output_field=TextField()),
        output_field=TextField(),
    )
    return Case(
        When(
            call_metadata__has_key=HOSTED_TARGET_PROVIDER,
            then=Coalesce(recorded, surface_fallback, output_field=TextField()),
        ),
        When(
            call_metadata__has_key="hosted_harness_receipt",
            then=Coalesce(
                _configured_provider_expression(empty),
                surface_fallback,
                output_field=TextField(),
            ),
        ),
        default=Coalesce(
            _resolved_provider(empty), surface_fallback, output_field=TextField()
        ),
        output_field=TextField(),
    )


def _configured_provider_expression(empty: Value) -> Coalesce:
    return Coalesce(
        NullIf(
            KeyTextTransform("provider", "agent_version__configuration_snapshot"), empty
        ),
        NullIf(
            KeyTextTransform(
                "provider", "test_execution__agent_version__configuration_snapshot"
            ),
            empty,
        ),
        NullIf(F("test_execution__agent_definition__provider"), empty),
        output_field=TextField(),
    )


def _resolved_provider(empty: Value) -> Coalesce:
    return Coalesce(
        _configured_provider_expression(empty),
        Case(
            # Legacy v1.65/v1.66 Twilio ingests were re-filed under {"livekit": {"twilio": ...}}.
            # Genuine LiveKit payloads carry room_name/egress_id/usage/tool_calls.
            When(
                Q(provider_call_data__livekit__has_key=ProviderChoices.TWILIO.value)
                & ~Q(
                    provider_call_data__livekit__has_any_keys=list(
                        _GENUINE_LIVEKIT_KEYS
                    )
                ),
                then=Value(ProviderChoices.TWILIO.value),
            ),
            *(
                # PostgreSQL sorts all non-objects below objects, and an empty
                # object below every non-empty object: > {} matches exactly the
                # same payloads as `isinstance(payload, dict) and payload`.
                When(
                    provider_call_data__has_key=provider,
                    **{f"provider_call_data__{provider}__gt": {}},
                    then=Value(provider),
                )
                for provider in _PAYLOAD_PROVIDER_ORDER
            ),
            default=_FirstObjectPayloadKey("provider_call_data"),
            output_field=TextField(),
        ),
        output_field=TextField(),
    )
