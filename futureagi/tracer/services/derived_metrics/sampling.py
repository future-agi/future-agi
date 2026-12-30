"""Version-one adapter for persisted sampling lineage, without a sibling import.

An evaluation's ``output_metadata`` holds the lineage of its sample under
``_task_selection.sampling``. Every reader answers ``""`` or ``None`` for a
field that is absent or has another type, never a guess.
"""

from __future__ import annotations

import json
import math
from collections.abc import Mapping
from datetime import UTC, datetime
from hashlib import sha256
from typing import Any

FIELDS = frozenset(
    {
        "cohort_id",
        "policy_version",
        "sampling_unit",
        "sampling_unit_id",
        "stratum",
        "membership_mode",
        "cohort_frozen_at",
    }
)


def sampling_lineage(metadata: Any) -> Mapping[str, Any]:
    """The ``sampling`` object of ``output_metadata``, or an empty one."""
    for key in ("_task_selection", "sampling"):
        metadata = metadata.get(key) if isinstance(metadata, Mapping) else None
    return metadata if isinstance(metadata, Mapping) else {}


def sampling_field(lineage: Mapping[str, Any], name: str) -> str:
    if name not in FIELDS:
        raise ValueError("Unknown sampling metadata field")
    value = lineage.get(name)
    return value if isinstance(value, str) else ""


def probability(lineage: Mapping[str, Any]) -> float | None:
    value = lineage.get("inclusion_probability")
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    return float(value)


def population_size(lineage: Mapping[str, Any]) -> int | None:
    """The sampled stratum's population size; closed cohorts persist it per stratum."""
    value = lineage.get("population_size")
    return value if type(value) is int else None


def _time(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.strip())
        return (
            parsed.replace(tzinfo=UTC)
            if parsed.tzinfo is None
            else parsed.astimezone(UTC)
        )
    except (ValueError, OverflowError):
        return None


def _window(lineage: Mapping[str, Any]) -> Mapping[str, Any]:
    value = lineage.get("window")
    return value if isinstance(value, Mapping) else {}


def lineage_valid(
    lineage: Mapping[str, Any], *, start: datetime, end: datetime, as_of: datetime
) -> bool:
    """Whether the sample covers the read window under a consistent design."""
    window = _window(lineage)
    opened, closed = _time(window.get("start")), _time(window.get("end"))
    if opened is None or opened > start:
        return False
    covers = closed is not None and opened < closed and closed >= end
    mode = sampling_field(lineage, "membership_mode")
    frozen_text = sampling_field(lineage, "cohort_frozen_at")
    if mode == "live":
        open_ended = "end" in window and window["end"] is None
        return not frozen_text and (open_ended or covers)
    if mode != "closed" or not covers:
        return False
    frozen = _time(frozen_text)
    size = population_size(lineage)
    return (
        frozen is not None
        and closed is not None
        and closed <= frozen <= as_of
        and size is not None
        and size > 0
    )


def sampling_scope(lineage: Mapping[str, Any]) -> str:
    """One id per sampling design, or ``""`` without a cohort and a policy.

    Equivalent ISO offsets are normalized before hashing. Cohort/policy alone do
    not excuse contradictory window, membership-mode or freeze provenance.
    """
    cohort = sampling_field(lineage, "cohort_id")
    policy = sampling_field(lineage, "policy_version")
    if not cohort or not policy:
        return ""

    def text(value: Any) -> str:
        at = _time(value)
        return "" if at is None else at.strftime("%Y-%m-%d %H:%M:%S.%f")

    window = _window(lineage)
    provenance = json.dumps(
        [
            sampling_field(lineage, "membership_mode"),
            text(lineage.get("cohort_frozen_at")),
            text(window.get("start")),
            text(window.get("end")),
        ],
        ensure_ascii=False,
        separators=(",", ":"),
    )
    return f"{cohort}:{policy}:{sha256(provenance.encode()).hexdigest().upper()}"


def usable_probability(value: float | None) -> bool:
    return value is not None and math.isfinite(value) and 0 < value <= 1
