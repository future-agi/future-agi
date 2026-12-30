"""Shared LiveRunStatus and turn-count helpers for hosted harness runs."""

from __future__ import annotations

import re
import uuid
from collections.abc import Mapping, Sequence
from collections.abc import Set as AbstractSet
from typing import Any

from django.db.models import Count

from simulate.constants.live_view import LiveRunStatus, LiveTurnRole
from simulate.models import (
    CallTranscript,
    ChatMessageModel,
    HostedHarnessJob,
    RunStopRecord,
    Scenarios,
)
from simulate.services.harness_cancel import cancel_status, stop_kind

# Explicit allow-list of agent speaker roles for voice streaming turn counts so
# caller, user, system, worker, or missing roles never inflate streaming counts
# relative to settled voice metrics (which count agent turns only).
VOICE_AGENT_TURN_ROLES: frozenset[str] = frozenset(
    {
        LiveTurnRole.AGENT.value,
        CallTranscript.SpeakerRole.ASSISTANT.value,
        "bot",
    }
)


def derive_canceled_live_run_status(job: HostedHarnessJob) -> LiveRunStatus:
    """Map a CANCELED hosted job to its canonical LiveRunStatus across all surfaces.

    A CANCELED job with no stop confirmation record (``cancel_status(job) is None``)
    resolves to terminal ``STOP_UNCONFIRMED`` so ``ended_at`` and terminal snapshot
    TTLs apply consistently without falsely claiming confirmed ``STOPPED``.
    """
    current_cancel_status = cancel_status(job)
    if current_cancel_status == RunStopRecord.Status.CLEANUP_FAILED.value:
        return LiveRunStatus.CLEANUP_FAILED
    if current_cancel_status == RunStopRecord.Status.CONFIRMED.value:
        return LiveRunStatus.STOPPED
    if current_cancel_status == RunStopRecord.Status.UNCONFIRMED.value:
        return LiveRunStatus.STOP_UNCONFIRMED
    if current_cancel_status is None:
        return LiveRunStatus.STOP_UNCONFIRMED
    payload = getattr(job, "payload", None)
    if (
        isinstance(payload, Mapping)
        and payload
        and stop_kind(payload) == RunStopRecord.Kind.ENDPOINT.value
    ):
        return LiveRunStatus.STOP_UNCONFIRMED
    return LiveRunStatus.STOP_REQUESTED


def resolve_call_turn_count(
    metrics: Mapping[str, Any] | None,
    receipt_call: Mapping[str, Any] | None,
) -> int | None:
    """Resolve settled turn_count from call metrics or receipt, or None if absent."""
    if isinstance(metrics, Mapping):
        for key in ("turn_count", "bot_message_count"):
            value = metrics.get(key)
            if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
                return value
    if isinstance(receipt_call, Mapping):
        turns = receipt_call.get("turns")
        if isinstance(turns, int) and not isinstance(turns, bool) and turns >= 0:
            return turns
    return None


def fallback_transcript_turn_counts(
    call_ids: Sequence[uuid.UUID],
    *,
    voice_call_ids: AbstractSet[uuid.UUID] = frozenset(),
) -> dict[uuid.UUID, int]:
    """Count turns from persisted transcripts/messages when metrics and receipt turns are absent.

    Voice calls count only assistant (agent) transcript rows to match
    ``conversation_metrics_data["turn_count"]`` and live voice streaming parity.
    """
    if not call_ids:
        return {}
    counts: dict[uuid.UUID, int] = {}
    voice_ids = [call_id for call_id in call_ids if call_id in voice_call_ids]
    non_voice_ids = [call_id for call_id in call_ids if call_id not in voice_call_ids]
    if voice_ids:
        for row in (
            CallTranscript.no_workspace_objects.filter(
                call_execution_id__in=voice_ids,
                speaker_role=CallTranscript.SpeakerRole.ASSISTANT,
            )
            .values("call_execution_id")
            .annotate(total=Count("id"))
        ):
            counts[row["call_execution_id"]] = int(row["total"])
    if non_voice_ids:
        for row in (
            CallTranscript.no_workspace_objects.filter(
                call_execution_id__in=non_voice_ids,
            )
            .values("call_execution_id")
            .annotate(total=Count("id"))
        ):
            counts[row["call_execution_id"]] = int(row["total"])
        missing_non_voice_ids = [
            call_id for call_id in non_voice_ids if call_id not in counts
        ]
        if missing_non_voice_ids:
            for row in (
                ChatMessageModel.no_workspace_objects.filter(
                    call_execution_id__in=missing_non_voice_ids,
                )
                .values("call_execution_id")
                .annotate(total=Count("id"))
            ):
                counts[row["call_execution_id"]] = int(row["total"])
    return counts


MACHINE_SCENARIO_NAME_PATTERN = r"^(?:evidence-[0-9a-f]{8,}|case-\d+)$"
_MACHINE_SCENARIO_NAME_RE = re.compile(MACHINE_SCENARIO_NAME_PATTERN, re.IGNORECASE)
_SAFE_SCENARIO_TITLE_KEYS: tuple[str, ...] = (
    "title",
    "display_name",
    "scenario_title",
)
_HUMAN_SCENARIO_TITLE_KEYS: tuple[str, ...] = (
    "title",
    "display_name",
    "summary",
    "scenario_title",
    "description",
)


def _clean_title_value(raw: Any) -> str:
    if not isinstance(raw, str):
        return ""
    first_line = raw.strip().splitlines()[0].strip() if raw.strip() else ""
    return first_line


def is_machine_scenario_name(name: str) -> bool:
    return bool(_MACHINE_SCENARIO_NAME_RE.match(name.strip()))


def _extract_human_title_from_mapping(
    mapping: Any,
    *,
    allow_description_fallback: bool = True,
) -> str:
    if not isinstance(mapping, Mapping):
        return ""
    title_keys = (
        _HUMAN_SCENARIO_TITLE_KEYS
        if allow_description_fallback
        else _SAFE_SCENARIO_TITLE_KEYS
    )
    for key in title_keys:
        candidate = _clean_title_value(mapping.get(key))
        if candidate and not is_machine_scenario_name(candidate):
            return candidate
    raw_name = _clean_title_value(mapping.get("name"))
    if raw_name and not is_machine_scenario_name(raw_name):
        return raw_name
    if allow_description_fallback:
        evidence = mapping.get("evidence")
        if isinstance(evidence, Mapping):
            for key in ("title", "display_name", "summary", "name", "description"):
                candidate = _clean_title_value(evidence.get(key))
                if candidate and not is_machine_scenario_name(candidate):
                    return candidate
    return ""


def resolve_human_scenario_name(
    *,
    raw_name: str | None,
    scenario_key: str,
    fallback_name: str | None = None,
    suite_doc: Any = None,
    scenario_metadata: Any = None,
    call_metadata: Any = None,
    max_length: int = 512,
    allow_description_fallback: bool = True,
) -> str:
    """Resolve a human-readable scenario title consistently across Live View, Results, Retry, and Share."""
    cleaned_raw = _clean_title_value(raw_name)
    if cleaned_raw and not is_machine_scenario_name(cleaned_raw):
        return cleaned_raw[:max_length]
    for source_mapping in (suite_doc, scenario_metadata, call_metadata):
        extracted = _extract_human_title_from_mapping(
            source_mapping,
            allow_description_fallback=allow_description_fallback,
        )
        if extracted:
            return extracted[:max_length]
    cleaned_fallback = _clean_title_value(fallback_name)
    if cleaned_fallback and not is_machine_scenario_name(cleaned_fallback):
        return cleaned_fallback[:max_length]
    return (cleaned_raw or cleaned_fallback or scenario_key)[:max_length]


def resolve_call_scenario_name(
    *,
    source_scenario_name: str | None,
    call_scenario_name: str | None,
    call_scenario_type: str | None = None,
    call_scenario_dataset_id: Any = None,
    has_harness_source: bool = False,
    scenario_key: str,
    suite_doc: Any = None,
    scenario_metadata: Any = None,
    call_metadata: Any = None,
    max_length: int = 512,
    allow_description_fallback: bool = True,
) -> str:
    """Resolve a call/trial scenario name with identical precedence across Results, Live View, and Share."""
    is_suite_placeholder = has_harness_source and (
        call_scenario_type == Scenarios.ScenarioTypes.DATASET
        or call_scenario_dataset_id is not None
    )
    cleaned_call_name = _clean_title_value(call_scenario_name)
    use_call_name = (
        not is_suite_placeholder
        and bool(cleaned_call_name)
        and not is_machine_scenario_name(cleaned_call_name)
    )
    preferred_name = cleaned_call_name if use_call_name else source_scenario_name
    fallback_name = None if is_suite_placeholder else call_scenario_name
    return resolve_human_scenario_name(
        raw_name=preferred_name,
        scenario_key=scenario_key,
        fallback_name=fallback_name,
        suite_doc=suite_doc,
        scenario_metadata=scenario_metadata,
        call_metadata=call_metadata,
        max_length=max_length,
        allow_description_fallback=allow_description_fallback,
    )


__all__ = [
    "MACHINE_SCENARIO_NAME_PATTERN",
    "VOICE_AGENT_TURN_ROLES",
    "derive_canceled_live_run_status",
    "fallback_transcript_turn_counts",
    "is_machine_scenario_name",
    "resolve_call_scenario_name",
    "resolve_call_turn_count",
    "resolve_human_scenario_name",
]
