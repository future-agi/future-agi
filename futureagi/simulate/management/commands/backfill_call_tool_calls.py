"""
Rebuild stored hosted-harness tool_calls from sealed tool_trace artifacts using
per-call row identifiers only.

Usage:
    python manage.py backfill_call_tool_calls
    python manage.py backfill_call_tool_calls --dry-run
    python manage.py backfill_call_tool_calls --apply
    python manage.py backfill_call_tool_calls --job <job_id> [--apply]
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from enum import StrEnum
from typing import Any, cast

from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from minio.error import S3Error

from simulate.models import (
    CallExecution,
    HostedHarnessArtifact,
    HostedHarnessExecution,
    HostedHarnessJob,
    HostedHarnessReceipt,
    HostedHarnessScenario,
)
from simulate.services.hosted_harness import HostedHarnessError
from simulate.services.hosted_harness_ingestion import (
    _connected_provider_call_ids,
    _decode_artifact_text,
    _epoch_seconds,
    _load_artifact_json,
    _rebased,
    _timing_number,
    parse_hosted_tool_trace_rows,
)
from simulate.services.hosted_harness_validation import storable_jsonb_strings
from simulate.services.tool_call_ownership import (
    HARNESS_BINDING_TOKEN_KEY,
    HARNESS_PROVIDER_CALL_IDS_KEY,
    HARNESS_TRACE_IDS_KEY,
    build_call_tool_trace_identity,
    extract_transcript_identifiers,
    filter_tool_calls_for_call,
)
from tfc.settings.settings import UPLOAD_BUCKET_NAME
from tfc.utils.storage_client import get_storage_client


class BackfillOutcome(StrEnum):
    WOULD_CHANGE = "would_change"
    UPDATED = "updated"
    UNCHANGED = "unchanged"
    UNFIXABLE = "unfixable"
    SKIPPED = "skipped"


@dataclass
class BackfillCounts:
    inspected: int = 0
    would_change: int = 0
    updated: int = 0
    unchanged: int = 0
    unfixable: int = 0
    skipped: int = 0


def _read_transcript_context(
    job: HostedHarnessJob,
    call: CallExecution,
    metadata: dict[str, Any],
    receipt_body: dict[str, Any],
) -> tuple[float | None, str | None, list[str]]:
    """Derive base_time and optional call identifiers from the call's sealed transcript."""
    stored_artifacts = metadata.get("hosted_harness_artifacts")
    transcript_entry = (
        stored_artifacts.get("transcript")
        if isinstance(stored_artifacts, dict)
        else None
    )
    digest = (
        str(transcript_entry.get("sha256") or "").removeprefix("sha256:")
        if isinstance(transcript_entry, dict)
        else ""
    )
    if not digest:
        receipt_call = receipt_body.get("call")
        raw_ref = (
            receipt_call.get("transcript_artifact")
            if isinstance(receipt_call, dict)
            else None
        )
        if isinstance(raw_ref, str):
            digest = raw_ref.removeprefix("sha256:")
    if not digest:
        return None, None, []

    artifact = HostedHarnessArtifact.no_workspace_objects.filter(
        job=job, sha256=digest, kind="transcript"
    ).first()
    if artifact is None:
        return None, None, []

    response = None
    try:
        response = get_storage_client().get_object(
            UPLOAD_BUCKET_NAME, artifact.object_key
        )
        raw = _decode_artifact_text(response.read(), field="transcript artifact")
        payload = _load_artifact_json(raw, field="transcript artifact")
    except (S3Error, HostedHarnessError, json.JSONDecodeError):
        return None, None, []
    finally:
        if response is not None:
            response.close()
            response.release_conn()

    if not isinstance(payload, dict):
        return None, None, []

    binding_token, trace_ids = extract_transcript_identifiers(payload)
    base_time = _transcript_base_time(call, payload)
    return base_time, binding_token, trace_ids


def _transcript_base_time(call: CallExecution, payload: dict[str, Any]) -> float | None:
    messages = payload.get("messages")
    if not isinstance(messages, list):
        return None
    call_start = _epoch_seconds(call.started_at)

    if call.simulation_call_type == CallExecution.SimulationCallType.TEXT:
        sent: list[float] = []
        for message in messages:
            if not isinstance(message, dict) or message.get("content") is None:
                continue
            value = _timing_number(message.get("at"), field="transcript artifact")
            if value is not None and value > 0:
                sent.append(value)
        if not sent:
            return None
        return (
            call_start
            if call_start is not None and call_start <= min(sent)
            else min(sent)
        )

    speech_starts: list[float] = []
    for message in messages:
        if not isinstance(message, dict):
            continue
        value = _timing_number(
            message.get("started_speaking_at"), field="transcript artifact"
        )
        if value is not None:
            speech_starts.append(value)
    first_speech = min(speech_starts) if speech_starts else None
    recording_offset = _timing_number(
        payload.get("recording_offset_ms"), field="transcript artifact", scale=1000
    )
    if first_speech is not None and recording_offset is not None:
        return first_speech - max(0.0, recording_offset) / 1000
    if (
        first_speech is not None
        and call_start is not None
        and call_start <= first_speech
    ):
        return call_start
    return first_speech


def _fallback_base_time(
    call: CallExecution,
    existing_tool_calls: list[dict[str, Any]] | None,
    matched_rows: list[dict[str, Any]],
) -> float | None:
    if isinstance(existing_tool_calls, list):
        for entry in existing_tool_calls:
            if not isinstance(entry, dict):
                continue
            at = entry.get("at")
            offset_ms = entry.get("start_time_ms")
            if (
                isinstance(at, (int, float))
                and not isinstance(at, bool)
                and at > 0
                and isinstance(offset_ms, (int, float))
                and not isinstance(offset_ms, bool)
            ):
                return float(at) - (float(offset_ms) / 1000.0)
    call_start = _epoch_seconds(call.started_at)
    if call_start is None:
        return None
    timed_ats = [
        float(row["at"])
        for row in matched_rows
        if isinstance(row.get("at"), (int, float))
        and not isinstance(row.get("at"), bool)
        and row["at"] > 0
    ]
    if timed_ats and min(timed_ats) >= call_start:
        return call_start
    return None


def _existing_tool_calls(call: CallExecution) -> list[dict[str, Any]] | None:
    provider_data = call.provider_call_data
    if not isinstance(provider_data, dict):
        return None
    livekit_data = provider_data.get("livekit")
    if not isinstance(livekit_data, dict):
        return None
    stored = livekit_data.get("tool_calls")
    return stored if isinstance(stored, list) else None


def _scenario_tool_trace_artifacts(
    job: HostedHarnessJob, scenario_key: str, metadata: dict[str, Any]
) -> list[HostedHarnessArtifact]:
    artifacts: list[HostedHarnessArtifact] = []
    seen_ids: set[Any] = set()
    stored_artifacts = metadata.get("hosted_harness_artifacts")
    trace_entry = (
        stored_artifacts.get("tool_trace")
        if isinstance(stored_artifacts, dict)
        else None
    )
    if isinstance(trace_entry, dict) and isinstance(trace_entry.get("sha256"), str):
        recorded_sha = trace_entry["sha256"].removeprefix("sha256:")
        recorded = HostedHarnessArtifact.no_workspace_objects.filter(
            job=job, sha256=recorded_sha, kind="tool_trace"
        ).first()
        if recorded is not None:
            artifacts.append(recorded)
            seen_ids.add(recorded.id)

    for artifact in HostedHarnessArtifact.no_workspace_objects.filter(
        job=job, scenario_key=scenario_key, kind="tool_trace"
    ).order_by("-created_at", "-id"):
        if artifact.id not in seen_ids:
            artifacts.append(artifact)
            seen_ids.add(artifact.id)
    return artifacts


def _rebuild_call_tool_calls(
    job: HostedHarnessJob,
    call: CallExecution,
    scenario_key: str,
    receipt_body: dict[str, Any],
    *,
    apply: bool,
) -> BackfillOutcome:
    metadata = (
        dict(call.call_metadata or {}) if isinstance(call.call_metadata, dict) else {}
    )
    existing = _existing_tool_calls(call)

    scenario_artifacts = _scenario_tool_trace_artifacts(job, scenario_key, metadata)
    job_has_any_trace = (
        bool(scenario_artifacts)
        or HostedHarnessArtifact.no_workspace_objects.filter(
            job=job, kind="tool_trace"
        ).exists()
    )
    if not job_has_any_trace:
        return (
            BackfillOutcome.UNFIXABLE
            if existing is not None
            else BackfillOutcome.SKIPPED
        )

    transcript_base_time, transcript_binding, transcript_trace_ids = (
        _read_transcript_context(job, call, metadata, receipt_body)
    )
    connected_provider_call_ids = sorted(
        _connected_provider_call_ids(job, scenario_key)
    )
    call_identity = build_call_tool_trace_identity(
        call,
        metadata=metadata,
        receipt_body=receipt_body,
        execution_key=scenario_key,
        binding_tokens=(transcript_binding,) if transcript_binding else (),
        trace_ids=transcript_trace_ids,
        provider_call_ids=connected_provider_call_ids,
    )

    matched_rows: list[dict[str, Any]] | None = None
    saw_exact_empty_match = False
    checked_ids: set[Any] = set()

    for artifact in scenario_artifacts:
        checked_ids.add(artifact.id)
        try:
            raw_rows = parse_hosted_tool_trace_rows(artifact)
        except (S3Error, HostedHarnessError):
            return BackfillOutcome.UNFIXABLE
        filtered = filter_tool_calls_for_call(
            raw_rows, call_identity, require_identified=True
        )
        if not filtered.is_exact:
            return BackfillOutcome.UNFIXABLE
        if filtered.matched > 0:
            matched_rows = filtered.kept
            break
        if filtered.other_call > 0:
            saw_exact_empty_match = True

    if matched_rows is None:
        other_artifacts = (
            HostedHarnessArtifact.no_workspace_objects.filter(
                job=job, kind="tool_trace"
            )
            .exclude(id__in=checked_ids)
            .order_by("-created_at", "-id")
        )
        for artifact in other_artifacts:
            try:
                raw_rows = parse_hosted_tool_trace_rows(artifact)
            except (S3Error, HostedHarnessError):
                continue
            filtered = filter_tool_calls_for_call(
                raw_rows, call_identity, require_identified=True
            )
            if filtered.is_exact and filtered.matched > 0:
                matched_rows = filtered.kept
                break

    if matched_rows is None:
        if saw_exact_empty_match:
            matched_rows = []
        elif scenario_artifacts:
            return BackfillOutcome.UNFIXABLE if existing else BackfillOutcome.UNCHANGED
        else:
            return (
                BackfillOutcome.UNFIXABLE
                if existing is not None
                else BackfillOutcome.SKIPPED
            )

    base_time = (
        transcript_base_time
        if transcript_base_time is not None
        else _fallback_base_time(call, existing, matched_rows)
    )
    try:
        rebuilt = cast(
            list[dict[str, Any]],
            storable_jsonb_strings(
                [
                    _rebased(dict(row), base_time, field="tool trace artifact")
                    for row in matched_rows
                ]
            ),
        )
    except HostedHarnessError:
        return BackfillOutcome.UNFIXABLE

    if existing == rebuilt:
        return BackfillOutcome.UNCHANGED

    if not apply:
        return BackfillOutcome.WOULD_CHANGE

    with transaction.atomic():
        locked_call = CallExecution.no_workspace_objects.select_for_update().get(
            id=call.id
        )
        provider_data = dict(locked_call.provider_call_data or {})
        livekit_data = dict(provider_data.get("livekit") or {})
        livekit_data["tool_calls"] = rebuilt
        provider_data["livekit"] = livekit_data
        locked_call.provider_call_data = provider_data
        update_fields = ["provider_call_data", "updated_at"]
        locked_metadata = (
            dict(locked_call.call_metadata or {})
            if isinstance(locked_call.call_metadata, dict)
            else {}
        )
        metadata_changed = False
        if transcript_binding and not locked_metadata.get(HARNESS_BINDING_TOKEN_KEY):
            locked_metadata[HARNESS_BINDING_TOKEN_KEY] = transcript_binding
            metadata_changed = True
        if transcript_trace_ids and not locked_metadata.get(HARNESS_TRACE_IDS_KEY):
            locked_metadata[HARNESS_TRACE_IDS_KEY] = transcript_trace_ids
            metadata_changed = True
        if connected_provider_call_ids and not locked_metadata.get(
            HARNESS_PROVIDER_CALL_IDS_KEY
        ):
            locked_metadata[HARNESS_PROVIDER_CALL_IDS_KEY] = connected_provider_call_ids
            metadata_changed = True
        if metadata_changed:
            locked_call.call_metadata = locked_metadata
            update_fields.append("call_metadata")
        locked_call.save(update_fields=update_fields)
    return BackfillOutcome.UPDATED


def _iter_targets(
    job_ids: list[str], call_ids: list[str]
) -> list[tuple[HostedHarnessJob, CallExecution, str, dict[str, Any]]]:
    targets: list[tuple[HostedHarnessJob, CallExecution, str, dict[str, Any]]] = []
    seen_call_ids: set[Any] = set()

    executions = (
        HostedHarnessExecution.no_workspace_objects.select_related(
            "job", "call_execution"
        )
        .filter(call_execution__deleted=False)
        .order_by("created_at", "id")
    )
    if job_ids:
        executions = executions.filter(job_id__in=job_ids)
    if call_ids:
        executions = executions.filter(call_execution_id__in=call_ids)

    execution_receipts = {
        receipt.execution_id: receipt.body
        for receipt in HostedHarnessReceipt.no_workspace_objects.filter(
            execution_id__in=executions.values_list("id", flat=True)
        )
        if isinstance(receipt.body, dict)
    }
    for execution in executions:
        if execution.call_execution_id in seen_call_ids:
            continue
        seen_call_ids.add(execution.call_execution_id)
        targets.append(
            (
                execution.job,
                execution.call_execution,
                execution.execution_key,
                execution_receipts.get(execution.id) or {},
            )
        )

    scenarios = (
        HostedHarnessScenario.no_workspace_objects.select_related(
            "job", "call_execution"
        )
        .filter(call_execution__isnull=False, call_execution__deleted=False)
        .order_by("created_at", "id")
    )
    if job_ids:
        scenarios = scenarios.filter(job_id__in=job_ids)
    if call_ids:
        scenarios = scenarios.filter(call_execution_id__in=call_ids)

    scenario_receipts = {
        receipt.scenario_id: receipt.body
        for receipt in HostedHarnessReceipt.no_workspace_objects.filter(
            scenario_id__in=scenarios.values_list("id", flat=True),
            execution__isnull=True,
        )
        if isinstance(receipt.body, dict)
    }
    for scenario in scenarios:
        if (
            scenario.call_execution is None
            or scenario.call_execution_id in seen_call_ids
        ):
            continue
        seen_call_ids.add(scenario.call_execution_id)
        targets.append(
            (
                scenario.job,
                scenario.call_execution,
                scenario.scenario_key,
                scenario_receipts.get(scenario.id) or {},
            )
        )
    return targets


class Command(BaseCommand):
    help = (
        "Re-read sealed hosted harness tool_trace artifacts and rebuild each call's "
        "provider_call_data.livekit.tool_calls only where every trace row carries a "
        "verifiable call identifier. Defaults to dry-run; pass --apply to write."
    )

    def add_arguments(self, parser):
        parser.add_argument(
            "--dry-run",
            action="store_true",
            help="Report counts without modifying any calls (default).",
        )
        parser.add_argument(
            "--apply",
            action="store_true",
            help="Write rebuilt tool_calls for calls whose trace rows are identifiable.",
        )
        parser.add_argument(
            "--job",
            action="append",
            default=[],
            help="Limit to these hosted harness job IDs (repeatable).",
        )
        parser.add_argument(
            "--call",
            action="append",
            default=[],
            help="Limit to these CallExecution IDs (repeatable).",
        )

    def handle(self, *args, **options):
        if options["dry_run"] and options["apply"]:
            raise CommandError("Cannot pass both --dry-run and --apply.")

        apply_changes = bool(options["apply"])
        counts = BackfillCounts()
        targets = _iter_targets(options["job"], options["call"])

        for job, call, scenario_key, receipt_body in targets:
            outcome = _rebuild_call_tool_calls(
                job, call, scenario_key, receipt_body, apply=apply_changes
            )
            if outcome is BackfillOutcome.SKIPPED:
                counts.skipped += 1
                continue
            counts.inspected += 1
            if outcome is BackfillOutcome.WOULD_CHANGE:
                counts.would_change += 1
            elif outcome is BackfillOutcome.UPDATED:
                counts.updated += 1
            elif outcome is BackfillOutcome.UNCHANGED:
                counts.unchanged += 1
            elif outcome is BackfillOutcome.UNFIXABLE:
                counts.unfixable += 1

        if apply_changes:
            summary = (
                f"APPLIED: inspected={counts.inspected} updated={counts.updated} "
                f"unchanged={counts.unchanged} unfixable={counts.unfixable} "
                f"skipped={counts.skipped}"
            )
        else:
            summary = (
                f"DRY RUN: inspected={counts.inspected} "
                f"would_change={counts.would_change} unchanged={counts.unchanged} "
                f"unfixable={counts.unfixable} skipped={counts.skipped}"
            )
        self.stdout.write(self.style.SUCCESS(summary))
