"""Extract plain-language unadapted task and grader substitution notices for benchmark imports."""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from typing import Any

_VENDOR_SANDBOXES_RE = re.compile(
    r"(?<![A-Za-z0-9])(?:e2b|daytona)(?:[\s_-]+sandboxes)(?![A-Za-z0-9])",
    re.IGNORECASE,
)
_VENDOR_RE = re.compile(
    r"(?<![A-Za-z0-9])(?:e2b|daytona)(?:[\s_-]+sandbox)?(?![A-Za-z0-9])",
    re.IGNORECASE,
)
_SPACE_RE = re.compile(r"\s+")
_MAX_REASON_LEN = 240

_DEFAULT_UNADAPTED_REASON = "Task could not be adapted for this runtime."
_DEFAULT_SUBSTITUTION_REASON = "Used a compatible grader for this runtime."


def _strip_vendor_names(text: str) -> str:
    cleaned = _VENDOR_SANDBOXES_RE.sub("sandboxes", text)
    cleaned = _VENDOR_RE.sub("sandbox", cleaned)
    return _SPACE_RE.sub(" ", cleaned).strip()


def _sanitize_identifier(raw: Any) -> str:
    text = str(raw or "").strip()
    if not text:
        return ""
    return _strip_vendor_names(text)


def sanitize_adaptation_reason(raw: Any, default: str) -> str:
    """Return a short, plain-language reason without sandbox vendor names."""
    text = str(raw or "").strip()
    if not text:
        return default
    cleaned = _strip_vendor_names(text)
    if not cleaned:
        return default
    if len(cleaned) > _MAX_REASON_LEN:
        cleaned = cleaned[: _MAX_REASON_LEN - 3].rstrip() + "..."
    return cleaned


def _iter_sources(
    *,
    parity: Mapping[str, Any] | None,
    env_manifest: Mapping[str, Any] | None,
    suite_manifest: Mapping[str, Any] | None,
    adaptation_result: Mapping[str, Any] | None,
    runtime_config: Mapping[str, Any] | None,
) -> tuple[Mapping[str, Any], ...]:
    sources: list[Mapping[str, Any]] = []
    for candidate in (
        parity,
        env_manifest,
        suite_manifest,
        adaptation_result,
        runtime_config,
    ):
        if isinstance(candidate, Mapping) and candidate:
            sources.append(candidate)
    return tuple(sources)


def extract_benchmark_adaptation_notices(
    *,
    expected_grader_kind: str,
    parity: Mapping[str, Any] | None = None,
    env_manifest: Mapping[str, Any] | None = None,
    suite_manifest: Mapping[str, Any] | None = None,
    adaptation_result: Mapping[str, Any] | None = None,
    runtime_config: Mapping[str, Any] | None = None,
) -> tuple[list[dict[str, str]], list[dict[str, str]]]:
    """Return ``(unadapted_tasks, grader_substitutions)`` from recorded adaptation data.

    Always returns two lists (empty by default). Never mutates caller mappings.
    """
    sources = _iter_sources(
        parity=parity,
        env_manifest=env_manifest,
        suite_manifest=suite_manifest,
        adaptation_result=adaptation_result,
        runtime_config=runtime_config,
    )

    unadapted_tasks: list[dict[str, str]] = []
    seen_tasks: set[str] = set()
    for source in sources:
        for key in ("unadapted_tasks", "dropped_tasks", "skipped_tasks"):
            raw_items = source.get(key)
            if not isinstance(raw_items, Sequence) or isinstance(
                raw_items, str | bytes
            ):
                continue
            for item in raw_items:
                if isinstance(item, Mapping):
                    task = _sanitize_identifier(
                        item.get("task")
                        or item.get("task_id")
                        or item.get("id")
                        or item.get("scenario_key")
                        or ""
                    )
                    reason = sanitize_adaptation_reason(
                        item.get("reason") or item.get("message") or item.get("detail"),
                        _DEFAULT_UNADAPTED_REASON,
                    )
                elif isinstance(item, str):
                    task = _sanitize_identifier(item)
                    reason = _DEFAULT_UNADAPTED_REASON
                else:
                    continue
                if not task or task in seen_tasks:
                    continue
                seen_tasks.add(task)
                unadapted_tasks.append({"task": task, "reason": reason})

    grader_substitutions: list[dict[str, str]] = []
    seen_subs: set[tuple[str, str]] = set()
    for source in sources:
        raw_subs = source.get("grader_substitutions")
        if not isinstance(raw_subs, Sequence) or isinstance(raw_subs, str | bytes):
            continue
        for item in raw_subs:
            if not isinstance(item, Mapping):
                continue
            original = _sanitize_identifier(
                item.get("original")
                or item.get("original_grader")
                or item.get("expected_grader_kind")
                or expected_grader_kind
                or ""
            )
            used = _sanitize_identifier(
                item.get("used")
                or item.get("used_grader")
                or item.get("actual_grader_kind")
                or item.get("grader_kind")
                or ""
            )
            if not original or not used or original == used:
                continue
            pair = (original, used)
            if pair in seen_subs:
                continue
            seen_subs.add(pair)
            reason = sanitize_adaptation_reason(
                item.get("reason") or item.get("message") or item.get("detail"),
                _DEFAULT_SUBSTITUTION_REASON,
            )
            grader_substitutions.append(
                {"original": original, "used": used, "reason": reason}
            )

    recorded_expected = ""
    for source in sources:
        candidate = str(
            source.get("expected_grader_kind")
            or source.get("original_grader_kind")
            or ""
        ).strip()
        if candidate:
            recorded_expected = candidate
            break
    expected = _sanitize_identifier(recorded_expected or expected_grader_kind)
    if expected:
        for source in sources:
            recorded = _sanitize_identifier(source.get("grader_kind") or "")
            if not recorded or recorded == expected:
                continue
            pair = (expected, recorded)
            if pair in seen_subs:
                continue
            seen_subs.add(pair)
            grader_substitutions.append(
                {
                    "original": expected,
                    "used": recorded,
                    "reason": _DEFAULT_SUBSTITUTION_REASON,
                }
            )

    return unadapted_tasks, grader_substitutions
