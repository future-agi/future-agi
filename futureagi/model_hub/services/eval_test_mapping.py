"""Test panel inputs saved with an eval template version.

The Eval Detail page's Tracing and Dataset test tabs ask the user to map each
template variable to a trace field or a dataset column, and the Tracing tab
also asks for a project and a row type. Save Version keeps those choices on
the new version (``EvalTemplateVersion.test_mapping``) so that reloading the
page or switching versions brings them back.

The stored value is display state only and is never read when grading. Its
shape, one bucket per tab, keeps the two value spaces apart (a dataset column
name is not a trace field path)::

    {
        "tracing": {"mapping": {"input": "span.input"},
                    "project_id": "<uuid>", "row_type": "Span"},
        "dataset": {"mapping": {"input": "question"}},
    }

An empty string in the Tracing mapping is a box the user cleared. It is kept so
that the page does not map that variable by name again. A Dataset box cannot be
cleared, so an empty string there is dropped.
"""

from __future__ import annotations

import copy
import uuid
from typing import Any

TRACING = "tracing"
DATASET = "dataset"

ROW_TYPES = frozenset({"Span", "Trace", "Session", "VoiceCall"})
MAX_VARIABLES = 200
MAX_TEXT_LENGTH = 2048

_BUCKET_KEYS = {
    TRACING: frozenset({"mapping", "project_id", "row_type"}),
    DATASET: frozenset({"mapping"}),
}


class EvalTestMappingError(ValueError):
    """The submitted test panel inputs do not have the expected shape."""


def _normalize_variable_mapping(raw: Any, tab: str) -> dict[str, str]:
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise EvalTestMappingError(f"test_mapping.{tab}.mapping must be an object.")
    if len(raw) > MAX_VARIABLES:
        raise EvalTestMappingError(
            f"test_mapping.{tab}.mapping has more than {MAX_VARIABLES} variables."
        )
    mapping: dict[str, str] = {}
    for variable, value in raw.items():
        if not isinstance(value, str):
            raise EvalTestMappingError(
                f"test_mapping.{tab}.mapping values must be strings."
            )
        if len(variable) > MAX_TEXT_LENGTH or len(value) > MAX_TEXT_LENGTH:
            raise EvalTestMappingError(
                f"test_mapping.{tab}.mapping has an entry that is too long."
            )
        if value or tab == TRACING:
            mapping[variable] = value
    return mapping


def normalize_test_mapping(raw: Any) -> dict[str, dict[str, Any]]:
    """Validate a submitted ``test_mapping`` and drop empty buckets.

    Returns only the tabs that carry something. An empty result means the
    request leaves every saved tab as it was.
    """
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise EvalTestMappingError("test_mapping must be an object.")
    unknown_tabs = set(raw) - set(_BUCKET_KEYS)
    if unknown_tabs:
        raise EvalTestMappingError(
            "test_mapping only accepts the keys 'tracing' and 'dataset'."
        )

    normalized: dict[str, dict[str, Any]] = {}
    for tab, allowed_keys in _BUCKET_KEYS.items():
        bucket = raw.get(tab)
        if bucket is None:
            continue
        if not isinstance(bucket, dict):
            raise EvalTestMappingError(f"test_mapping.{tab} must be an object.")
        unknown_keys = set(bucket) - allowed_keys
        if unknown_keys:
            raise EvalTestMappingError(
                f"test_mapping.{tab} has unknown keys: {', '.join(sorted(unknown_keys))}."
            )

        out: dict[str, Any] = {}
        mapping = _normalize_variable_mapping(bucket.get("mapping"), tab)
        if mapping:
            out["mapping"] = mapping

        if tab == TRACING:
            project_id = bucket.get("project_id")
            if project_id not in (None, ""):
                try:
                    out["project_id"] = str(uuid.UUID(str(project_id)))
                except (TypeError, ValueError, AttributeError) as exc:
                    raise EvalTestMappingError(
                        "test_mapping.tracing.project_id must be a UUID."
                    ) from exc
            row_type = bucket.get("row_type")
            if row_type not in (None, ""):
                if row_type not in ROW_TYPES:
                    raise EvalTestMappingError(
                        "test_mapping.tracing.row_type must be one of "
                        f"{', '.join(sorted(ROW_TYPES))}."
                    )
                out["row_type"] = row_type

        if out:
            normalized[tab] = out
    return normalized


def merge_test_mapping(
    previous: Any, update: dict[str, dict[str, Any]]
) -> dict[str, dict[str, Any]] | None:
    """Replace the updated tabs and keep every other saved tab.

    Only one test tab is on screen at a time, so a save that carries the
    Tracing tab must not wipe what was saved for the Dataset tab.
    """
    merged: dict[str, dict[str, Any]] = {}
    if isinstance(previous, dict):
        merged.update(
            {
                tab: copy.deepcopy(bucket)
                for tab, bucket in previous.items()
                if tab in _BUCKET_KEYS and isinstance(bucket, dict)
            }
        )
    merged.update(copy.deepcopy(update))
    return merged or None


def tracing_project_id(test_mapping: Any) -> str | None:
    if not isinstance(test_mapping, dict):
        return None
    bucket = test_mapping.get(TRACING)
    if not isinstance(bucket, dict):
        return None
    project_id = bucket.get("project_id")
    return project_id if isinstance(project_id, str) and project_id else None


def without_tracing_project(
    test_mapping: dict[str, dict[str, Any]],
) -> dict[str, dict[str, Any]]:
    """Drop the Tracing tab's project (and any tab left empty by that)."""
    result = copy.deepcopy(test_mapping)
    bucket = result.get(TRACING)
    if isinstance(bucket, dict):
        bucket.pop("project_id", None)
        if not bucket:
            result.pop(TRACING, None)
    return result
