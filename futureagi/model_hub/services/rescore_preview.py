"""Validate-only re-score preview, overwrite confirmation, and score history helpers."""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from typing import Any

PREVIOUS_SCORES_KEY = "previous_scores"
OVERWRITE_CONFIRMATION_CODE = "rescore_overwrite_confirmation_required"
_UNSCORED_STATUSES = frozenset({"", "NOT_STARTED", "RUNNING", "QUEUED", "PENDING"})


def parse_value_infos(raw: Any) -> dict[str, Any]:
    """Normalize Cell.value_infos (dict, JSON string, list, or None) into a fresh dict."""
    if isinstance(raw, dict):
        return dict(raw)
    if isinstance(raw, str):
        text = raw.strip()
        if not text:
            return {}
        try:
            parsed = json.loads(text)
        except (TypeError, ValueError):
            return {}
        return dict(parsed) if isinstance(parsed, dict) else {}
    return {}


def earlier_scores_of_value_infos(raw: Any) -> list[dict[str, Any]]:
    """Return archived earlier scores from a raw Cell.value_infos payload."""
    info = parse_value_infos(raw)
    entries = info.get(PREVIOUS_SCORES_KEY)
    if not isinstance(entries, list):
        return []
    return [dict(entry) for entry in entries if isinstance(entry, Mapping)]


def earlier_scores_of_cell(cell: Any) -> list[dict[str, Any]]:
    """Return archived earlier scores stored on a Cell instance."""
    return earlier_scores_of_value_infos(getattr(cell, "value_infos", None))


def has_existing_score(cell: Any) -> bool:
    """Return True when a cell currently holds a score that a re-score would overwrite."""
    value = getattr(cell, "value", None)
    status = str(getattr(cell, "status", "") or "").upper()
    if value is not None and str(value).strip() != "":
        return True
    return status not in _UNSCORED_STATUSES


def archive_cell_score(
    cell: Any,
    *,
    archived_at: datetime | None = None,
    eval_version_id: Any = None,
    metric_id: Any = None,
) -> dict[str, Any]:
    """Snapshot a cell's current score into value_infos['previous_scores']."""
    info = parse_value_infos(getattr(cell, "value_infos", None))
    history = earlier_scores_of_value_infos(info)
    if has_existing_score(cell):
        timestamp = (archived_at or datetime.now(UTC)).isoformat()
        reason = info.get("reason")
        if reason is None and isinstance(info.get("data"), Mapping):
            reason = info["data"].get("response")
        history.append(
            {
                "value": getattr(cell, "value", None),
                "status": getattr(cell, "status", None),
                "reason": reason,
                "eval_version_id": str(eval_version_id) if eval_version_id else None,
                "metric_id": str(metric_id) if metric_id else None,
                "archived_at": timestamp,
            }
        )
    if history:
        info[PREVIOUS_SCORES_KEY] = history
    return info


def merge_previous_scores_into_value_infos(existing_raw: Any, incoming_raw: Any) -> Any:
    """Carry archived earlier scores forward when a re-score writes new value_infos."""
    existing_history = earlier_scores_of_value_infos(existing_raw)
    if not existing_history:
        return incoming_raw

    incoming_is_str = isinstance(incoming_raw, str)
    incoming_info = parse_value_infos(incoming_raw)
    incoming_history = earlier_scores_of_value_infos(incoming_info)
    if incoming_history:
        # Preserve both lists without duplicating identical snapshots.
        merged = list(existing_history)
        for item in incoming_history:
            if item not in merged:
                merged.append(item)
        incoming_info[PREVIOUS_SCORES_KEY] = merged
    else:
        incoming_info[PREVIOUS_SCORES_KEY] = existing_history

    return json.dumps(incoming_info) if incoming_is_str else incoming_info


def needs_overwrite_confirmation(
    cells: Sequence[Any], *, confirm_overwrite: bool | None
) -> bool:
    """Return True when confirm_overwrite=False and existing scores would be overwritten."""
    if confirm_overwrite is not False:
        return False
    return any(has_existing_score(cell) for cell in cells)


def build_overwrite_confirmation_refusal(*, existing_scores_count: int) -> dict[str, Any]:
    """Return a structured HTTP 409 payload asking to confirm before overwriting scores."""
    noun = "score" if existing_scores_count == 1 else "scores"
    return {
        "status": False,
        "code": OVERWRITE_CONFIRMATION_CODE,
        "requires_confirmation": True,
        "existing_scores_count": existing_scores_count,
        "message": (
            f"Re-score would overwrite {existing_scores_count} existing {noun}. "
            "Pass confirm_overwrite=true to proceed (earlier scores remain readable) "
            "or dry_run=true to preview."
        ),
    }


def _metric_eval_kind_and_model(metric: Any) -> tuple[str, str | None]:
    template = getattr(metric, "template", None)
    eval_type = (
        getattr(metric, "eval_type", None)
        or getattr(template, "eval_type", None)
        or "llm"
    )
    model = getattr(metric, "model", None) or getattr(template, "model", None)
    return str(eval_type).lower(), model


def _build_plan(
    *,
    cell_count: int,
    metrics: Sequence[Any] | None = None,
    counts_by_metric_id: Mapping[str, int] | None = None,
    runs: Sequence[Mapping[str, Any]] | None = None,
    dataset_version: int | None = None,
) -> dict[str, Any]:
    by_model_counts: dict[str | None, int] = {}
    judge_calls = 0
    rule_based = 0
    metric_list = list(metrics or ())
    if metric_list:
        for metric in metric_list:
            mid = str(getattr(metric, "id", ""))
            count = (
                counts_by_metric_id.get(mid, 0)
                if counts_by_metric_id is not None
                else cell_count
            )
            if count <= 0:
                continue
            eval_type, model = _metric_eval_kind_and_model(metric)
            if eval_type == "llm":
                judge_calls += count
                by_model_counts[model] = by_model_counts.get(model, 0) + count
            else:
                rule_based += count
    by_model = [
        {"model": model, "calls": calls}
        for model, calls in by_model_counts.items()
        if calls > 0
    ]
    return {
        "cells": cell_count,
        "judge_calls": judge_calls,
        "by_model": by_model,
        "rule_based": rule_based,
        "kept": 0,
        "no_call": 0,
        "policy_tries": 0,
        "runs": [dict(r) for r in (runs or ())],
        "skipped": [],
        "dataset_version": dataset_version,
    }


def build_rescore_dry_run_preview(
    *,
    cells: Sequence[Any],
    metrics: Sequence[Any] | None = None,
    metric_id_by_column: Mapping[str, str] | None = None,
    runs: Sequence[Mapping[str, Any]] | None = None,
    experiment_id: Any = None,
    dataset_version: int | None = None,
) -> dict[str, Any]:
    """Build a validate-only preview of Cell scores that a re-score would change."""
    col_map = metric_id_by_column or {}
    default_metric_id = (
        str(getattr(metrics[0], "id", ""))
        if metrics and len(metrics) == 1
        else None
    )
    scores: list[dict[str, Any]] = []
    counts_by_metric: dict[str, int] = {}
    existing_count = 0

    for cell in cells:
        col_id = str(getattr(cell, "column_id", "") or "")
        row_id = str(getattr(cell, "row_id", "") or "")
        metric_id = col_map.get(col_id) or default_metric_id
        if metric_id:
            counts_by_metric[metric_id] = counts_by_metric.get(metric_id, 0) + 1
        would_overwrite = has_existing_score(cell)
        if would_overwrite:
            existing_count += 1
        scores.append(
            {
                "cell_id": str(cell.id) if getattr(cell, "id", None) else None,
                "row_id": row_id,
                "column_id": col_id,
                "metric_id": metric_id,
                "current_value": getattr(cell, "value", None),
                "current_status": getattr(cell, "status", None),
                "would_overwrite": would_overwrite,
                "earlier_scores_count": len(earlier_scores_of_cell(cell)),
            }
        )

    plan = _build_plan(
        cell_count=len(scores),
        metrics=metrics,
        counts_by_metric_id=counts_by_metric if counts_by_metric else None,
        runs=runs,
        dataset_version=dataset_version,
    )
    return {
        "message": "Dry-run preview; no scores were modified.",
        "dry_run": True,
        "experiment_id": str(experiment_id) if experiment_id else None,
        "would_change_count": len(scores),
        "existing_scores_count": existing_count,
        "requires_confirmation": existing_count > 0,
        "preserves_earlier_scores": True,
        "scores": scores,
        "plan": plan,
    }


def build_native_run_rescore_preview(
    *,
    run_items: Sequence[Any],
    metrics: Sequence[Any],
    runs: Sequence[Mapping[str, Any]] | None = None,
    experiment_id: Any = None,
    dataset_version: int | None = None,
) -> dict[str, Any]:
    """Build a validate-only preview of ExperimentRunItem scores that would change."""
    scores: list[dict[str, Any]] = []
    counts_by_metric: dict[str, int] = {}
    existing_count = 0

    for item in run_items:
        refs = getattr(item, "score_refs", None) or []
        by_metric = {
            str(ref.get("metric_id")): ref
            for ref in refs
            if isinstance(ref, Mapping) and ref.get("metric_id")
        }
        for metric in metrics:
            mid = str(getattr(metric, "id", ""))
            counts_by_metric[mid] = counts_by_metric.get(mid, 0) + 1
            ref = by_metric.get(mid)
            has_score = bool(
                ref
                and (
                    ref.get("value") is not None
                    or ref.get("status") == "assessed"
                )
            )
            if has_score:
                existing_count += 1
            scores.append(
                {
                    "run_id": str(getattr(item, "run_id", "") or ""),
                    "example_id": str(getattr(item, "example_id", "") or ""),
                    "trial_number": getattr(item, "trial_number", 1),
                    "metric_id": mid,
                    "current_value": ref.get("value") if ref else None,
                    "current_status": ref.get("status") if ref else "not_assessed",
                    "current_version_id": ref.get("evaluator_version_id")
                    if ref
                    else None,
                    "would_overwrite": has_score,
                    "earlier_scores_count": 1 if has_score else 0,
                }
            )

    plan = _build_plan(
        cell_count=len(scores),
        metrics=metrics,
        counts_by_metric_id=counts_by_metric,
        runs=runs,
        dataset_version=dataset_version,
    )
    return {
        "message": "Dry-run preview; no scores were modified.",
        "dry_run": True,
        "experiment_id": str(experiment_id) if experiment_id else None,
        "would_change_count": len(scores),
        "existing_scores_count": existing_count,
        "requires_confirmation": existing_count > 0,
        "preserves_earlier_scores": True,
        "scores": scores,
        "plan": plan,
    }
