"""Tenant-scoped reads of one experiment run and its recorded items (SRV-3).

The callers (the SDK's cross-machine resume, ``rows="failed"`` without a local
journal, ``runs show`` and test verification) need the pinned plan, per-status
counts and each item's receipt, trace link and score evidence. Reads never
change a run. Output and error values are bounded per item so one page stays
small; a bounded value is replaced by a UTF-8-safe prefix of its canonical JSON
and flagged, never silently dropped.
"""

from __future__ import annotations

import json
import math
from collections.abc import Collection, Mapping
from dataclasses import dataclass
from typing import Any
from uuid import UUID

from django.db.models import Count, QuerySet

from model_hub.models.experiments import ExperimentRun, ExperimentRunItem
from model_hub.services.example_order import run_items_in_dataset_order
from model_hub.services.experiment_run_writes import (
    _RUN_KEY,
    RunWriteError,
    _canonical,
)
from model_hub.services.persisted_run_comparison import _bindings
from model_hub.services.results_root_causes import (
    pass_rule_keys,
    pinned_score_passes,
)
from tracer.utils.trace_ids import stored_trace_id

ITEM_STATUSES = ("pending", "running", "completed", "failed", "skipped")
DEFAULT_VALUE_BYTES = 4096
MAX_VALUE_BYTES = 262144
# limit * max_value_bytes may not exceed this; two bounded fields per item.
MAX_PAGE_VALUE_BYTES = 4194304


@dataclass(frozen=True)
class RunItemPage:
    items: list[dict[str, Any]]
    total: int
    limit: int
    offset: int
    has_more: bool


def get_run(*, run_id: UUID | str, datasets: QuerySet) -> ExperimentRun | None:
    """Return the run when its dataset is in ``datasets`` (the caller's scope)."""
    return (
        ExperimentRun.no_workspace_objects.select_related("dataset_version__dataset")
        .filter(
            id=run_id,
            deleted=False,
            dataset_version__deleted=False,
            dataset_version__dataset__in=datasets,
        )
        .first()
    )


def plan_identities(run: ExperimentRun) -> list[dict[str, Any]]:
    metadata = run.metadata if isinstance(run.metadata, Mapping) else {}
    envelope = metadata.get(_RUN_KEY)
    plan = envelope.get("plan") if isinstance(envelope, Mapping) else None
    identities = plan.get("identities") if isinstance(plan, Mapping) else None
    return list(identities) if isinstance(identities, list) else []


def item_counts(run: ExperimentRun) -> dict[str, int]:
    """Counts per item status, plus planned identities with no item yet."""
    counts = dict.fromkeys(ITEM_STATUSES, 0)
    rows = (
        ExperimentRunItem.no_workspace_objects.filter(run_id=run.id, deleted=False)
        .order_by()
        .values("status")
        .annotate(n=Count("id"))
    )
    for row in rows:
        counts[row["status"]] = counts.get(row["status"], 0) + row["n"]
    recorded = sum(counts.values())
    counts["not_started"] = max(len(plan_identities(run)) - recorded, 0)
    return counts


def _item_pass_outcome(
    item_status: str,
    error: Any,
    score_refs: Any,
    bindings: Mapping[str, Mapping[str, Any]],
) -> tuple[bool, bool, bool]:
    """Return ``(completed, passed, scored)`` for one counted run item.

    Execution completion requires ``status == "completed"`` with no error. When
    the item carries uploaded quality scores with pass/fail rules (or explicit
    pass/fail verdicts), ``passed`` reflects those quality verdicts so a run
    whose items finished executing with failed scores never reports 100% pass.
    Pure execution-only uploads without quality verdicts retain completion
    semantics.
    """
    completed = item_status == "completed" and error is None
    if not completed:
        return False, False, False
    if isinstance(score_refs, list) and score_refs:
        rule_keys = pass_rule_keys(bindings)
        verdicts: list[bool] = []
        for ref in score_refs:
            if not isinstance(ref, Mapping):
                continue
            raw_value = ref.get("value", ref.get("score"))
            finite_value = (
                raw_value
                if type(raw_value) in (bool, int, float) and math.isfinite(raw_value)
                else None
            )
            raw_status = ref.get(
                "status", "assessed" if finite_value is not None else "not_assessed"
            )
            metric_id = str(ref.get("metric_id") or "")
            pin = bindings.get(metric_id) if metric_id else None
            verdict: bool | None = None
            if pin is not None and metric_id in rule_keys:
                if raw_status == "assessed" and finite_value is not None:
                    verdict = pinned_score_passes(finite_value, pin)
            elif isinstance(ref.get("passed"), bool):
                verdict = ref["passed"]
            elif raw_status == "failed":
                verdict = False
            if verdict is not None:
                verdicts.append(verdict)
        if verdicts:
            return True, all(verdicts), True
    return True, True, False


def result_summaries(
    run_ids: Collection[UUID], *, include_scored_total: bool = False
) -> dict[UUID, dict[str, Any]]:
    """Pass rate, completion rate and median time of each run's uploaded results.

    Pending, running and skipped tries are not counted. A try is completed when
    it finished without an execution error; it passes when it completed and all
    assessed pass/fail score references on the item passed (or, when no quality
    verdicts were recorded, when it completed). When any quality verdict exists,
    unscored completions are excluded from passed/pass_rate so mixed runs never
    inflate pass rates. The median time is over counted tries that reported a
    latency.
    """
    run_id_list = list(run_ids)
    if not run_id_list:
        return {}
    bindings_by_run: dict[UUID, dict[str, dict[str, Any]]] = {}
    for run in ExperimentRun.no_workspace_objects.filter(id__in=run_id_list).only(
        "id", "evaluator_versions"
    ):
        try:
            bindings_by_run[run.id] = _bindings(run)
        except RunWriteError:
            bindings_by_run[run.id] = {}
    rows = (
        ExperimentRunItem.no_workspace_objects.filter(
            run_id__in=run_id_list,
            deleted=False,
            status__in=("completed", "failed"),
        )
        .order_by()
        .values_list("run_id", "status", "error", "latency_ms", "score_refs")
    )
    tries: dict[UUID, list[tuple[bool, bool, bool, float | None]]] = {
        rid: [] for rid in run_id_list
    }
    for run_id, item_status, error, latency_ms, score_refs in rows:
        done, ok, scored = _item_pass_outcome(
            item_status,
            error,
            score_refs,
            bindings_by_run.get(run_id, {}),
        )
        tries[run_id].append((done, ok, scored, latency_ms))
    summaries: dict[UUID, dict[str, Any]] = {}
    for run_id, counted in tries.items():
        completed = sum(1 for done, _, _, _ in counted if done)
        scored_any = any(has_q for _, _, has_q, _ in counted)
        if scored_any:
            passed = sum(1 for _, ok, has_q, _ in counted if ok and has_q)
            scored_total = sum(1 for done, _, has_q, _ in counted if has_q or not done)
            pass_rate = passed / scored_total if scored_total else None
        else:
            passed = sum(1 for _, ok, _, _ in counted if ok)
            scored_total = len(counted)
            pass_rate = passed / len(counted) if counted else None
        latencies = sorted(
            float(ms)
            for _, _, _, ms in counted
            if ms is not None and not isinstance(ms, bool) and math.isfinite(float(ms))
        )
        middle = len(latencies) // 2
        median = (
            None
            if not latencies
            else latencies[middle]
            if len(latencies) % 2
            else (latencies[middle - 1] + latencies[middle]) / 2
        )
        entry: dict[str, Any] = {
            "passed": passed,
            "completed": completed,
            "total": len(counted),
            "pass_rate": pass_rate,
            "completion_rate": completed / len(counted) if counted else None,
            "scored": scored_any,
            "median_latency_ms": median,
        }
        if include_scored_total:
            entry["scored_total"] = scored_total
        summaries[run_id] = entry
    return summaries


def _receipt_key(item: ExperimentRunItem) -> str | None:
    metadata = item.metadata if isinstance(item.metadata, Mapping) else {}
    envelope = metadata.get(_RUN_KEY)
    if not isinstance(envelope, Mapping):
        return None
    for key in ("result_receipt", "claim_receipt"):
        receipt = envelope.get(key)
        if isinstance(receipt, Mapping) and isinstance(receipt.get("receipt_key"), str):
            return receipt["receipt_key"]
    return None


def _bounded(value: Any, limit: int) -> tuple[Any, bool, int]:
    """Return (value or UTF-8-safe JSON prefix, truncated flag, canonical byte size)."""
    if value is None:
        return None, False, 0
    try:
        encoded = _canonical(value)
    except RunWriteError:
        encoded = json.dumps(value, sort_keys=True, separators=(",", ":"), default=str)
    raw = encoded.encode("utf-8")
    if len(raw) <= limit:
        return value, False, len(raw)
    return raw[:limit].decode("utf-8", errors="ignore"), True, len(raw)


def _score_ref(ref: Any) -> dict[str, Any]:
    """Normalise stored evidence (external and internal runner aliases)."""
    ref = ref if isinstance(ref, Mapping) else {}
    value = ref.get("value", ref.get("score"))
    if (
        isinstance(value, bool)
        or not isinstance(value, (int, float))
        or not math.isfinite(value)
    ):
        value = None
    return {
        "metric_id": ref.get("metric_id"),
        "evaluator_version_id": ref.get("evaluator_version_id", ref.get("version_id")),
        "status": ref.get(
            "status", "assessed" if value is not None else "not_assessed"
        ),
        "value": value,
        "explanation": ref.get("explanation"),
        "trace_id": stored_trace_id(ref.get("trace_id")),
        "span_id": ref.get("span_id"),
    }


def item_view(item: ExperimentRunItem, max_value_bytes: int) -> dict[str, Any]:
    output, output_truncated, output_bytes = _bounded(item.output, max_value_bytes)
    error, error_truncated, error_bytes = _bounded(item.error, max_value_bytes)
    refs = item.score_refs if isinstance(item.score_refs, list) else []
    return {
        "id": item.id,
        "example_id": item.example_id,
        "trial_number": item.trial_number,
        "status": item.status,
        "receipt_key": _receipt_key(item),
        # Runs record OpenTelemetry's 32 hex digits; trace views use the span
        # store's dashed form of the same id. The stored row is unchanged.
        "trace_id": stored_trace_id(item.trace_id),
        "root_span_id": item.root_span_id,
        "latency_ms": item.latency_ms,
        "cost": item.cost,
        "token_usage": item.token_usage,
        "score_refs": [_score_ref(ref) for ref in refs],
        "output": output,
        "output_truncated": output_truncated,
        "output_bytes": output_bytes,
        "error": error,
        "error_truncated": error_truncated,
        "error_bytes": error_bytes,
        "created_at": item.created_at,
        "updated_at": item.updated_at,
    }


def stop_reason_of(run: ExperimentRun) -> dict[str, Any] | None:
    """Typed stop reason recorded on a run (e.g. spend_cap_reached), or None."""
    from model_hub.services.experiment_spend_cap import run_stop_reason

    return run_stop_reason(run)


def list_items(
    run: ExperimentRun,
    *,
    statuses: Collection[str] | None = None,
    limit: int = 100,
    offset: int = 0,
    max_value_bytes: int = DEFAULT_VALUE_BYTES,
) -> RunItemPage:
    """One page of recorded items in the dataset's row order, then by trial."""
    queryset = ExperimentRunItem.no_workspace_objects.filter(
        run_id=run.id, deleted=False
    )
    if statuses:
        queryset = queryset.filter(status__in=sorted(set(statuses)))
    total = queryset.count()
    page = list(
        run_items_in_dataset_order(queryset, run.dataset_version_id)[
            offset : offset + limit + 1
        ]
    )
    has_more = len(page) > limit
    return RunItemPage(
        items=[item_view(item, max_value_bytes) for item in page[:limit]],
        total=total,
        limit=limit,
        offset=offset,
        has_more=has_more,
    )
