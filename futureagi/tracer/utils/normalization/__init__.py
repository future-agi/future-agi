"""Version-qualified producer semantics, shared with fi-collector.

profiles.json is authoritative; scripts/sync_trace_normalization.py generates the
Go embedded copy. Matching uses instrumentation scope, never a model or span
name. Unknown producers/versions retain existing semantics. No native/source
identity join or immutable admission is claimed by this module.
"""

from __future__ import annotations

import json
from fnmatch import fnmatchcase
from importlib.resources import files
from typing import Any

CONTRACT = json.loads(files(__package__).joinpath("profiles.json").read_text())
KIND_KEYS = (
    "fi.span.kind",
    "gen_ai.span.kind",
    "traceloop.span.kind",
    "llm.request.type",
    "openinference.span.kind",
)
# Profiles whose spans use presence-based native GenAI content (an explicit
# empty or redacted value is kept, never replaced by other content).
CONTENT_PRESENCE_PROFILES = frozenset(
    p["id"] for p in CONTRACT["profiles"] if p.get("content_presence")
)


def uses_content_presence(attributes: dict[str, Any]) -> bool:
    """True when the span's normalization profile opts in to content presence."""
    profile = attributes.get("fi.normalization.profile")
    return isinstance(profile, str) and profile in CONTENT_PRESENCE_PROFILES


def requires_immutable_admission(attributes: dict[str, Any]) -> bool:
    return any(key in attributes for key in CONTRACT["reserved_admission_keys"]) or (
        "fi.usage.contribution" in attributes
        and attributes["fi.usage.contribution"] not in ("none", "additive")
    )


def normalize_attributes(
    attributes: dict[str, Any], scope: dict[str, Any] | None = None, *, name: str = ""
) -> dict[str, Any]:
    """Return normalized attributes without modifying the caller's source dict.

    A qualified summary is non-additive even when its children arrive later or
    not at all. Absence of request spans is incomplete capture, not permission
    to reinterpret a source summary as independent usage. Unmarked non-LLM usage from other producers remains additive; explicit
    immutable turn plans require admission and are held by the ingress. No value-based sibling deduplication.
    """
    result = dict(attributes)
    scope = scope or {}
    profile = next(
        (
            p
            for p in CONTRACT["profiles"]
            if scope.get("name") == p["scope_name"]
            and (scope.get("version") or "") in p["scope_versions"]
        ),
        None,
    )
    operation = result.get("gen_ai.operation.name")
    if not isinstance(operation, str):
        operation = ""
    if profile:
        result["fi.normalization.profile"] = profile["id"]
        if not any(result.get(key) for key in KIND_KEYS):
            kind = profile["operations"].get(operation)
            if kind:
                result["fi.span.kind"] = kind.upper()
                result["fi.source.operation"] = operation
        # Only qualified, timing-only telemetry is collapsible. Never hide a
        # model/tool operation, an explicit producer kind, or usage-bearing work.
        if (
            not operation
            and not any(result.get(key) for key in KIND_KEYS)
            and not any(
                key.startswith(tuple(CONTRACT["usage_prefixes"]))
                or key in CONTRACT["usage_keys"]
                for key in result
            )
            and (
                name in profile.get("timing_names", [])
                or name.startswith(tuple(profile.get("timing_prefixes", [])))
                or any(
                    fnmatchcase(name, p)
                    for p in profile.get("timing_name_patterns", [])
                )
            )
        ):
            result["fi.span.kind"] = "INTERNAL"
            result["fi.observation.category"] = "timing"
        # By default a falsy session.id ("", 0, False) still takes the fallback.
        # With session_presence, any explicit session.id blocks it; None counts
        # as absent, matching OTLP ingestion, which drops empty values.
        session = result.get(profile["session_fallback"])
        if profile.get("session_presence"):
            needs_session = result.get("session.id") is None
        else:
            needs_session = not result.get("session.id")
        if (
            needs_session
            and isinstance(session, str)
            and 0 < len(session.encode("utf-8")) <= 4096
        ):
            result["session.id"] = session
        if operation in profile["summary_operations"] and result.get(
            "fi.usage.contribution"
        ) in (None, "none"):
            result["fi.usage.contribution"] = "none"
            result["fi.usage.scope"] = "turn"
    else:
        # Honor OTel GenAI gen_ai.conversation.id as a generic session fallback
        # when no named profile matches and session.id is absent or empty.
        session = result.get("gen_ai.conversation.id")
        if (
            not result.get("session.id")
            and isinstance(session, str)
            and 0 < len(session.encode("utf-8")) <= 4096
        ):
            result["session.id"] = session

    if result.get("fi.usage.contribution") == "none":
        for key in list(result):
            if (
                key.startswith(tuple(CONTRACT["usage_prefixes"]))
                or key in CONTRACT["usage_keys"]
            ):
                # The incoming accounting value wins over a conflicting raw alias.
                result["fi.source.summary." + key] = result.pop(key)
        result["fi.cost.kind"] = "unknown"
    return result


def normalize_span(span: dict[str, Any]) -> dict[str, Any]:
    attributes = span.setdefault("attributes", {})
    normalized = normalize_attributes(
        attributes, span.get("scope"), name=span.get("name", "")
    )
    attributes.clear()
    attributes.update(normalized)
    return attributes
