"""Pure helpers for revising a draft from failing examples. No I/O."""

from __future__ import annotations

from datetime import datetime
from typing import TYPE_CHECKING

from django.utils.dateparse import parse_datetime

from model_hub.services.skills_hub.types import FileInput

if TYPE_CHECKING:
    from model_hub.models.skills_hub_v11 import HubSkillTestRun

_VERDICTS = ("routing", "delivery", "answer")


def merge_revision(base: list[FileInput], changed: list[FileInput]) -> list[FileInput]:
    """Overlay changed or added files onto the base; unchanged files stay as-is."""
    replacements = {file["path"]: file["content"] for file in changed}
    merged: list[FileInput] = []
    for file in base:
        content = replacements.pop(file["path"], file["content"])
        merged.append({"path": file["path"], "content": content})
    for file in changed:
        if file["path"] in replacements:
            merged.append({"path": file["path"], "content": file["content"]})
    return merged


def changed_paths(base: list[FileInput], merged: list[FileInput]) -> list[str]:
    before = {file["path"]: file["content"] for file in base}
    return sorted(
        file["path"] for file in merged if before.get(file["path"]) != file["content"]
    )


def revise_comparison(base: list[FileInput], proposed: list[FileInput]) -> dict:
    """The exact file diff and recognized capability changes, computed server-side."""
    from model_hub.services.skills_hub.compare import compare_file_sets
    from model_hub.services.skills_hub.r3.capability_changes import capability_changes

    return {
        "diff": compare_file_sets(base, proposed),
        "capabilities": capability_changes(before=base, after=proposed),
    }


def _arm(attempts: list[dict], variant: str) -> dict:
    cells = [item for item in attempts if item["variant"] == variant]
    counts = {
        "planned": len(cells),
        "completed": sum(item["status"] == "completed" for item in cells),
    }
    for name in _VERDICTS:
        verdicts = [item[f"{name}_verdict"] for item in cells]
        counts[f"{name}_passed"] = sum(value == "pass" for value in verdicts)
        counts[f"{name}_graded"] = sum(value in {"pass", "fail"} for value in verdicts)
    return counts


def stored_answer_comparisons(run: HubSkillTestRun) -> list[dict]:
    """Older summaries can contain a base delta calculated on only the matched cases."""
    expected = len(run.selected_case_ids)
    comparisons = []
    for row in run.summary.get("answer_comparisons", []):
        if row.get("baseline") == "base" and (
            run.validity != "reviewed"
            or not expected
            or row.get("matched_cases") != expected
            or row.get("expected_cases") != expected
        ):
            row = {**row, "delta_percentage_points": None}
        comparisons.append(row)
    return comparisons


def verification_summary(*, run: HubSkillTestRun, attempts: list[dict]) -> dict:
    """Raw counts from attempt rows plus the stored reducer decision.

    Attempt verdicts survive the payload purge. Improvement is never redefined
    here: decision counts and the answer delta come from the run's reducer.
    """
    decision = {
        "improved_cases": 0,
        "regressed_cases": 0,
        "unchanged_cases": 0,
        "unmatched_cases": len(run.selected_case_ids),
    }
    stored = run.summary.get("decision") or {}
    for key in decision:
        if type(stored.get(key)) is int:
            decision[key] = stored[key]
    delta = None
    for row in stored_answer_comparisons(run):
        if row.get("baseline") == "base":
            delta = row.get("delta_percentage_points")
    return {
        "run_id": run.pk,
        "status": run.job.status,
        "validity": run.validity,
        "validity_reasons": list(run.validity_reasons),
        "proposal": _arm(attempts, "candidate"),
        "base": _arm(attempts, "base"),
        "decision": decision,
        "delta_percentage_points": delta,
    }


def capped_expiry(expires_at: datetime, cap: str | None) -> datetime:
    """Never retain derived failure evidence longer than its source run."""
    limit = parse_datetime(cap) if cap else None
    return expires_at if limit is None else min(expires_at, limit)
