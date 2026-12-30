"""Authorized physical-span reads and allowlisted request/tool-result extraction."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from uuid import UUID

from django.utils import timezone

from model_hub.services.skills_hub.errors import SkillsHubError
from model_hub.services.skills_hub.packages import file_sha256
from model_hub.services.skills_hub.v11.principals import (
    require_private_principal,
    require_scope_access,
)
from model_hub.services.skills_hub.v11.types import SkillPrincipal
from model_hub.services.skills_hub.v12.credentials import canonical_digest
from model_hub.services.skills_hub.v12.limits import MAX_CAPTURE_BYTES
from tracer.models.project import Project
from tracer.services.analysis_retention import (
    AnalysisSourceExpired,
    require_retained_source,
)
from tracer.services.read_deadlines import ReadDeadline
from tracer.services.trajectdb import is_read_unavailable_error
from tracer.services.trajectdb.span_reader import SpanReadScope, get_reader

_SOURCE_READ_MS = 10_000
_SOURCE_FIELDS = (
    "observation_type",
    "service_name",
    "version_ns",
    "start_time",
    "input",
    "output",
    "metadata",
    "attributes_extra",
    "attrs_string",
)


def normalize_trace_ref(trace_ref: dict) -> dict:
    if not isinstance(trace_ref, dict) or set(trace_ref) != {
        "project_id",
        "trace_id",
        "span_id",
        "start_time",
    }:
        raise SkillsHubError(
            "capture_unsafe", "Use the complete physical trace reference.", status=422
        )
    try:
        project_id = str(UUID(str(trace_ref["project_id"])))
        stamp = trace_ref["start_time"]
        if isinstance(stamp, str):
            stamp = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
        if not isinstance(stamp, datetime) or not timezone.is_aware(stamp):
            raise ValueError
        for key in ("trace_id", "span_id"):
            value = trace_ref[key]
            if (
                not isinstance(value, str)
                or not 1 <= len(value) <= 200
                or any(ord(c) < 32 for c in value)
            ):
                raise ValueError
    except (TypeError, ValueError):
        raise SkillsHubError(
            "capture_unsafe", "Invalid physical trace reference.", status=422
        ) from None
    return {
        "project_id": project_id,
        "trace_id": trace_ref["trace_id"],
        "span_id": trace_ref["span_id"],
        "start_time": stamp.astimezone(UTC).isoformat(),
    }


def authorize_trace_source(*, principal: SkillPrincipal, trace_ref: dict) -> Project:
    require_private_principal(principal=principal)
    require_scope_access(principal=principal, write=False)
    ref = normalize_trace_ref(trace_ref)
    # Simulation-owned projects are excluded by the existing project selector.
    # No shared-link token or default-workspace fallback confers capture authority.
    project = Project.no_workspace_objects.filter(
        pk=ref["project_id"],
        organization_id=principal.scope.organization_id,
        workspace_id=principal.scope.workspace_id,
        deleted=False,
    ).first()
    if project is None:
        raise SkillsHubError(
            "resource_not_found", "Trace source not found.", status=404
        )
    try:
        require_retained_source(
            principal.scope.organization_id, datetime.fromisoformat(ref["start_time"])
        )
    except AnalysisSourceExpired as exc:
        raise SkillsHubError(
            "capture_expired", "The source trace is no longer retained.", status=410
        ) from exc
    return project


def _decode(value: object) -> object:
    if isinstance(value, str):
        try:
            return json.loads(value)
        except (ValueError, RecursionError):
            return value
    return value


def _text_content(value: object) -> str | None:
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        # Never copy reasoning/thinking blocks, image bodies or arbitrary objects.
        parts = [
            item["text"]
            for item in value
            if isinstance(item, dict)
            and item.get("type") in {"text", "input_text"}
            and isinstance(item.get("text"), str)
        ]
        return "\n".join(parts) if parts else None
    return None


def extract_segments(row: dict) -> list[dict]:
    value = _decode(row.get("input"))
    entries = []
    if isinstance(value, str):
        entries.append(("request", value))
    elif isinstance(value, (dict, list)):
        messages = value.get("messages") if isinstance(value, dict) else value
        if isinstance(messages, list):
            for message in messages:
                if not isinstance(message, dict) or message.get("role") not in {
                    "user",
                    "tool",
                }:
                    continue
                text = _text_content(message.get("content"))
                if text:
                    entries.append(
                        (
                            "request" if message["role"] == "user" else "tool_result",
                            text,
                        )
                    )
        elif isinstance(value, dict) and isinstance(value.get("request"), str):
            entries.append(("request", value["request"]))
    if str(row.get("observation_type", "")).lower() == "tool":
        text = _text_content(_decode(row.get("output")))
        if text:
            entries.append(("tool_result", text))
    if (
        len(entries) > 200
        or sum(len(text.encode("utf-8")) for _, text in entries) > MAX_CAPTURE_BYTES
    ):
        raise SkillsHubError(
            "payload_too_large",
            "Selected source text exceeds the capture bound.",
            status=413,
        )
    return [
        {
            "id": canonical_digest(
                {"kind": kind, "index": index, "sha256": file_sha256(text)}
            ),
            "kind": kind,
            "text": text,
            "sha256": file_sha256(text),
        }
        for index, (kind, text) in enumerate(entries)
    ]


def _newest_spans(ref: dict) -> list[dict]:
    """The newest version of the span ``ref`` names, or nothing."""
    try:
        return get_reader(ReadDeadline.start(_SOURCE_READ_MS)).load(
            SpanReadScope.of(project_id=ref["project_id"]),
            [
                {
                    "project_id": ref["project_id"],
                    "trace_id": ref["trace_id"],
                    "id": ref["span_id"],
                }
            ],
            _SOURCE_FIELDS,
        )
    except Exception as exc:
        if is_read_unavailable_error(exc):
            raise SkillsHubError(
                "capture_unavailable",
                "The source span cannot be read now, so it cannot be captured.",
                status=503,
            ) from exc
        raise


def read_trace_source(*, principal: SkillPrincipal, trace_ref: dict) -> dict:
    """Read the newest span before matching mutable start_time; ambiguity fails closed.

    The frozen four-field TraceRef does not name the service, the observation
    type or the version, so the capture keeps them as part of its identity.
    """
    ref = normalize_trace_ref(trace_ref)
    project = authorize_trace_source(principal=principal, trace_ref=ref)
    rows = _newest_spans(ref)
    if len(rows) != 1:
        raise SkillsHubError(
            "capture_unsafe",
            "The source span is unavailable or physically ambiguous.",
            status=422,
        )
    row = rows[0]
    if row["start_time"] != datetime.fromisoformat(ref["start_time"]):
        raise SkillsHubError(
            "resource_not_found", "The source span changed or was removed.", status=404
        )
    physical = {
        **ref,
        "service_name": row["service_name"],
        "observation_type": row["observation_type"],
        "version": str(row["version_ns"]),
    }
    segments = extract_segments(row)
    attributes = _decode(row["attributes_extra"])
    attributes = attributes if isinstance(attributes, dict) else {}
    metadata = _decode(row["metadata"])
    metadata = metadata if isinstance(metadata, dict) else {}
    # J2: the real collector stores scalar identities as text attributes, not
    # in the JSON overflow. Retain legacy metadata support without silently
    # resolving conflicting physical-source identities by precedence.
    scalar_attributes = row["attrs_string"]
    identity = {}
    for key in (
        "fi.context.id",
        "fi.context.version_id",
        "fi.context.digest",
        "gen_ai.trace.source",
    ):
        values = [
            source[key]
            for source in (scalar_attributes, attributes, metadata)
            if key in source and source[key] is not None
        ]
        if any(not isinstance(value, str) for value in values) or len(set(values)) > 1:
            raise SkillsHubError(
                "capture_unsafe",
                "The recorded source identity is ambiguous.",
                status=422,
            )
        identity[key] = values[0] if values else None
    recorded = {
        key: identity[f"fi.context.{key}"] for key in ("id", "version_id", "digest")
    }
    if identity["gen_ai.trace.source"] == "langsmith":
        raise SkillsHubError(
            "capture_unsafe",
            "LangSmith-origin capture is not supported in this pilot.",
            status=422,
        )
    external = None
    raw_external = metadata.get("fi.external.langfuse")
    if isinstance(raw_external, dict):
        from model_hub.services.skills_hub.r3.external_trace_capture import (
            retained_external_lineage,
        )

        fields = ("origin", "project_id", "trace_id", "observation_id")
        if all(
            isinstance(raw_external.get(key), str) and len(raw_external[key]) <= 255
            for key in fields
        ):
            try:
                external = retained_external_lineage(
                    **{key: raw_external[key] for key in fields}
                )
                external["trust"] = "source_reported"
            except ValueError:
                external = None
    source_hashes = {segment["id"]: segment["sha256"] for segment in segments}
    return {
        "trace_ref": ref,
        "physical": physical,
        "segments": segments,
        "source_hashes": source_hashes,
        "source_fingerprint": canonical_digest(
            {
                "physical": physical,
                "hashes": source_hashes,
                "recorded": recorded,
                "external": external,
            }
        ),
        "recorded_context": recorded,
        "external": external,
        "project_generation": project.analysis_source_generation,
    }
