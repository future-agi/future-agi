"""Provider- and direction-aware transcript speaker-role resolution.

Provider raw shape:

  Provider | Direction | assistant / bot | user
  ---------|-----------|-----------------|-----------------
  VAPI     | inbound   | simulator       | tested agent
  VAPI     | outbound  | tested agent    | simulator
  LiveKit  | both      | tested agent    | simulator
  Bland    | outbound  | tested agent    | simulator
  Retell   | outbound  | tested agent    | simulator
  Twilio   | both      | tested agent    | simulator

Direction is tested-agent-perspective: inbound = tested agent receives, outbound
= tested agent dials out. LiveKit rows are pre-normalised at the agent worker.
Twilio rows come from calls that already happened and arrive in the same
convention.
"""

from __future__ import annotations

from typing import Any

import structlog

from tracer.models.observability_provider import ProviderChoices

logger = structlog.get_logger(__name__)


class SpeakerRoleResolver:
    """Interprets CallTranscript.speaker_role by provider + call direction.

    READ-SIDE ONLY. Translates raw provider role labels stored in the DB
    into the platform-perspective convention that the FE, LLM eval inputs,
    and downstream analytics expect. Do NOT call from write paths:
    transcript rows, recording URLs and ended_reason are all persisted in
    their raw provider shape. Using the resolver at write time
    re-introduces the coincidental-no-op-that-flips-when-the-map-is-fixed
    bug that motivated this class.

    The single legitimate compute-time use is derived-metric normalization
    (bot_wpm / user_wpm / talk_ratio / interruption counts) whose column
    contract binds bot_* to the tested agent. That is a derivation, not a
    raw-storage decision.
    """

    _VAPI_INBOUND: dict[str, str] = {
        "bot": "simulator",
        "assistant": "simulator",
        "agent": "simulator",
        "user": "tested_agent",
        "customer": "tested_agent",
    }

    _VAPI_OUTBOUND: dict[str, str] = {
        "bot": "tested_agent",
        "assistant": "tested_agent",
        "agent": "tested_agent",
        "user": "simulator",
        "customer": "simulator",
    }

    _LIVEKIT_INBOUND: dict[str, str] = {
        "bot": "tested_agent",
        "assistant": "tested_agent",
        "agent": "tested_agent",
        "user": "simulator",
        "customer": "simulator",
    }
    _LIVEKIT_OUTBOUND: dict[str, str] = _LIVEKIT_INBOUND

    # Bland is a customer-only outbound provider (inbound Bland flows through
    # VAPI). Its own maps — same values as VAPI today, but independent so a Bland
    # payload change is edited here directly, not through a shared alias.
    _BLAND_INBOUND: dict[str, str] = {
        "bot": "simulator",
        "assistant": "simulator",
        "agent": "simulator",
        "user": "tested_agent",
        "customer": "tested_agent",
    }
    _BLAND_OUTBOUND: dict[str, str] = {
        "bot": "tested_agent",
        "assistant": "tested_agent",
        "agent": "tested_agent",
        "user": "simulator",
        "customer": "simulator",
    }

    # Retell is a customer-only outbound provider (inbound Retell flows through
    # VAPI). Its own maps — same values as VAPI today, but independent so a
    # Retell payload change is edited here directly, not through a shared alias.
    _RETELL_INBOUND: dict[str, str] = {
        "bot": "simulator",
        "assistant": "simulator",
        "agent": "simulator",
        "user": "tested_agent",
        "customer": "tested_agent",
    }
    _RETELL_OUTBOUND: dict[str, str] = {
        "bot": "tested_agent",
        "assistant": "tested_agent",
        "agent": "tested_agent",
        "user": "simulator",
        "customer": "simulator",
    }

    # Twilio results come from calls that already happened and arrive in the
    # same shape as LiveKit's. Its own maps, so a Twilio payload change is edited
    # here directly, not through a shared alias.
    _TWILIO_INBOUND: dict[str, str] = {
        "bot": "tested_agent",
        "assistant": "tested_agent",
        "agent": "tested_agent",
        "user": "simulator",
        "customer": "simulator",
    }
    _TWILIO_OUTBOUND: dict[str, str] = _TWILIO_INBOUND

    _NON_LIVEKIT_BUCKETS: tuple[str, ...] = (
        ProviderChoices.VAPI.value,
        ProviderChoices.BLAND.value,
        ProviderChoices.RETELL.value,
        ProviderChoices.TWILIO.value,
    )

    @staticmethod
    def _is_livekit_call_metadata(call_metadata: Any) -> bool:
        if not isinstance(call_metadata, dict):
            return False
        return (
            str(call_metadata.get("call_channel") or "").strip().lower()
            == ProviderChoices.LIVEKIT.value
            or str(call_metadata.get("external_runner") or "").strip().lower() == "alk"
            or "hosted_harness_receipt" in call_metadata
        )

    @classmethod
    def detect_provider(
        cls,
        provider_call_data: dict[str, Any] | None,
        call_metadata: dict[str, Any] | None = None,
    ) -> ProviderChoices:
        """Detect provider from CallExecution.provider_call_data; default VAPI."""
        if not isinstance(provider_call_data, dict):
            if provider_call_data is not None:
                logger.error(
                    "speaker_role_resolver_invalid_provider_call_data",
                    provider_call_data_type=type(provider_call_data).__name__,
                )
            elif cls._is_livekit_call_metadata(call_metadata):
                return ProviderChoices.LIVEKIT
            return ProviderChoices.VAPI
        if provider_call_data.get(ProviderChoices.LIVEKIT.value):
            return ProviderChoices.LIVEKIT
        if provider_call_data.get(ProviderChoices.VAPI.value):
            return ProviderChoices.VAPI
        if provider_call_data.get(ProviderChoices.BLAND.value):
            return ProviderChoices.BLAND
        if provider_call_data.get(ProviderChoices.RETELL.value):
            return ProviderChoices.RETELL
        if provider_call_data.get(ProviderChoices.TWILIO.value):
            return ProviderChoices.TWILIO
        # Ingest files a Twilio result under "twilio" even when its bucket is
        # empty; that is still a Twilio call, not an unknown provider.
        if ProviderChoices.TWILIO.value in provider_call_data:
            return ProviderChoices.TWILIO
        has_non_livekit_bucket = any(
            bucket in provider_call_data for bucket in cls._NON_LIVEKIT_BUCKETS
        )
        if not has_non_livekit_bucket and (
            ProviderChoices.LIVEKIT.value in provider_call_data
            or cls._is_livekit_call_metadata(call_metadata)
        ):
            return ProviderChoices.LIVEKIT
        logger.error(
            "speaker_role_resolver_unknown_provider",
            provider_call_data_keys=list(provider_call_data.keys()),
        )
        return ProviderChoices.VAPI

    @staticmethod
    def detect_is_outbound(call_execution: Any) -> bool:
        """True when the tested agent initiated the call.

        Defaults to True on indeterminate direction. For VAPI, True selects the
        outbound map (no swap); the raw outbound shape already matches the
        platform convention, so a records missing both call_direction and a
        parseable call_type still reads correctly. A False default would
        silently invert outbound records that lost their metadata.
        """
        if call_execution is None:
            return True
        call_metadata = getattr(call_execution, "call_metadata", None) or {}
        call_direction = str(call_metadata.get("call_direction", "")).strip().lower()
        if call_direction == "outbound":
            return True
        if call_direction == "inbound":
            return False
        call_type = str(getattr(call_execution, "call_type", "") or "").strip().lower()
        if "outbound" in call_type:
            return True
        if "inbound" in call_type:
            return False
        return True

    @classmethod
    def _get_map(
        cls,
        *,
        provider: ProviderChoices,
        is_outbound: bool = False,
    ) -> dict[str, str]:
        if provider == ProviderChoices.VAPI:
            return cls._VAPI_OUTBOUND if is_outbound else cls._VAPI_INBOUND
        if provider == ProviderChoices.LIVEKIT:
            return cls._LIVEKIT_OUTBOUND if is_outbound else cls._LIVEKIT_INBOUND
        if provider == ProviderChoices.BLAND:
            return cls._BLAND_OUTBOUND if is_outbound else cls._BLAND_INBOUND
        if provider == ProviderChoices.RETELL:
            return cls._RETELL_OUTBOUND if is_outbound else cls._RETELL_INBOUND
        if provider == ProviderChoices.TWILIO:
            return cls._TWILIO_OUTBOUND if is_outbound else cls._TWILIO_INBOUND
        logger.error(
            "speaker_role_resolver_unsupported_provider",
            provider=str(provider),
            is_outbound=is_outbound,
        )
        return cls._VAPI_INBOUND

    @classmethod
    def is_tested_agent(
        cls,
        role: str,
        *,
        provider: ProviderChoices,
        is_outbound: bool = False,
    ) -> bool:
        role_map = cls._get_map(provider=provider, is_outbound=is_outbound)
        return role_map.get((role or "").lower()) == "tested_agent"

    @classmethod
    def is_simulator(
        cls,
        role: str,
        *,
        provider: ProviderChoices,
        is_outbound: bool = False,
    ) -> bool:
        role_map = cls._get_map(provider=provider, is_outbound=is_outbound)
        return role_map.get((role or "").lower()) == "simulator"

    # Where our own recorder's stereo file is noted in call_metadata:
    # (bucket, artifact kind, key holding its URL).
    _OWN_STEREO_ARTIFACTS: tuple[tuple[str, str, str], ...] = (
        ("hosted_harness_artifacts", "recording_stereo", "url"),
        ("alk_recording_artifacts", "stereo", "recording_url"),
    )

    @classmethod
    def stereo_channel_roles(
        cls,
        stereo_url: str,
        call_metadata: dict[str, Any],
        *,
        provider: ProviderChoices,
        is_outbound: bool,
    ) -> dict[str, str]:
        """Display role on each channel of the stereo recording at ``stereo_url``.

        "customer" is the simulator and "assistant" the tested agent.
        """
        # Our recorder always writes simulator left, tested agent right. The URL
        # must match: a rerun can leave an old artifact note beside a new
        # provider recording.
        own_recording = any(
            cls._noted_url(call_metadata.get(bucket), kind, url_key) == stereo_url
            for bucket, kind, url_key in cls._OWN_STEREO_ARTIFACTS
        )
        # A provider recording carries the provider's own "assistant" on the
        # right, which is the simulator when the provider account is ours.
        if not own_recording and cls.is_simulator(
            "assistant", provider=provider, is_outbound=is_outbound
        ):
            return {"left": "assistant", "right": "customer"}
        return {"left": "customer", "right": "assistant"}

    @staticmethod
    def _noted_url(artifacts: Any, kind: str, url_key: str) -> Any:
        artifact = artifacts.get(kind) if isinstance(artifacts, dict) else None
        return artifact.get(url_key) if isinstance(artifact, dict) else None

    @classmethod
    def align_transcript_rows(
        cls,
        rows: list[dict[str, Any]],
        *,
        provider: ProviderChoices,
        is_outbound: bool = False,
    ) -> list[dict[str, Any]]:
        """Rewrite each row's speaker_role to platform convention in place."""
        for row in rows:
            raw = row.get("speaker_role")
            if cls.is_tested_agent(raw, provider=provider, is_outbound=is_outbound):
                row["speaker_role"] = "assistant"
            elif cls.is_simulator(raw, provider=provider, is_outbound=is_outbound):
                row["speaker_role"] = "user"
        return rows

    @classmethod
    def get_eval_role_label(
        cls,
        role: str,
        *,
        provider: ProviderChoices,
        is_outbound: bool = False,
    ) -> str:
        """Return "agent" | "customer" | passthrough for LLM eval transcripts."""
        role_map = cls._get_map(provider=provider, is_outbound=is_outbound)
        classification = role_map.get((role or "").lower())
        if classification == "tested_agent":
            return "agent"
        if classification == "simulator":
            return "customer"
        return role

    @classmethod
    def get_transcript_role_sets(
        cls,
        *,
        provider: ProviderChoices,
        is_outbound: bool = False,
    ) -> tuple[frozenset[str], frozenset[str]]:
        """(tested_agent_roles, simulator_roles) as raw DB speaker_role strings."""
        role_map = cls._get_map(provider=provider, is_outbound=is_outbound)
        ta = frozenset(k for k, v in role_map.items() if v == "tested_agent")
        sim = frozenset(k for k, v in role_map.items() if v == "simulator")
        return ta, sim

    @classmethod
    def get_skip_decision_role_sets(
        cls,
        *,
        provider: ProviderChoices,
        is_outbound: bool = False,
    ) -> tuple[frozenset[str], frozenset[str]]:
        return cls.get_transcript_role_sets(provider=provider, is_outbound=is_outbound)

    @staticmethod
    def get_conversational_roles() -> list[str]:
        """User + assistant turns only; excludes system, tool_calls, unknown."""
        from simulate.models.test_execution import CallTranscript

        return [
            CallTranscript.SpeakerRole.USER,
            CallTranscript.SpeakerRole.ASSISTANT,
        ]

    @staticmethod
    def get_displayable_roles() -> list[str]:
        """Same as conversational; system prompt is hidden from the transcript view."""
        from simulate.models.test_execution import CallTranscript

        return [
            CallTranscript.SpeakerRole.USER,
            CallTranscript.SpeakerRole.ASSISTANT,
        ]
