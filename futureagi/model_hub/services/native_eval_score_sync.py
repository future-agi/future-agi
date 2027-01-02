"""Write-through sync from native experiment evaluation cells to ExperimentRunItem.score_refs.

Native prompt experiments run ``EvaluationRunner`` / ``CompositeEvaluationRunner``
after prompt row generation. While HTTP/graph runs seal scores via their dedicated
receipted recorders, classic native prompt runs only wrote judge results to ``Cell``.
Without matching entries in ``ExperimentRunItem.score_refs`` (keyed by the run's
pinned ``metric_id`` and ``evaluator_version_id``), ``run_paths._outcome`` cannot
assess any judged native row and drops it.

This helper mirrors each judged row's outcome onto the bound native
``ExperimentRunItem.score_refs`` atomically under ``select_for_update()``, strictly
honoring the run's pinned ``evaluator_versions`` (never forging unpinned scores and
never overwriting HTTP/external receipted items).

An evaluation added after a run finished scores items whose receipt is already
sealed. Its score is appended beside the sealed ones and named in the item's
envelope (``LATER_SCORES_KEY``), so the receipt still verifies and no sealed score
is ever replaced. An output column holds only the newest output of each row, so
only an item whose own output is the one that was scored gets the score.
"""

from __future__ import annotations

import json
import math
import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

import structlog
from django.db import DatabaseError, transaction
from django.utils import timezone

from model_hub.models.choices import CellStatus
from model_hub.models.develop_dataset import Cell
from model_hub.models.experiments import ExperimentRunItem
from model_hub.models.native_experiment_runs import (
    NativeExampleBinding,
    NativeRunBinding,
)
from model_hub.services.experiment_run_writes import (
    _RUN_KEY,
    LATER_SCORES_KEY,
    RunWriteError,
    evaluator_reason,
    later_score_metrics,
    picked_labels,
    sealed_result,
)

logger = structlog.get_logger(__name__)

_HTTP_RUN_TASK_KIND = "external"


def _parse_uuid(value: object) -> uuid.UUID | None:
    if value is None:
        return None
    try:
        return uuid.UUID(str(value))
    except (ValueError, TypeError):
        return None


def _normalize_numeric_score(
    value: Any,
    response: Any,
    *,
    choice_scores: Mapping[str, Any] | None = None,
) -> float | int | None:
    """Normalize a judge worker result into a finite numeric score when possible."""
    parsed = value
    if isinstance(parsed, str):
        stripped = parsed.strip()
        if stripped in {"Passed", "Failed"}:
            return int(stripped == "Passed")
        if stripped.lower() in {"true", "false"}:
            return int(stripped.lower() == "true")
        try:
            parsed = json.loads(stripped)
        except (TypeError, ValueError):
            try:
                parsed = float(stripped)
            except ValueError:
                parsed = stripped

    if isinstance(parsed, dict):
        if "choice" in parsed or "choices" in parsed:
            from model_hub.utils.scoring import apply_choice_scores

            choices = parsed.get("choices", [parsed.get("choice")])
            if not isinstance(choices, list) or not choices:
                return None
            raw_scores = [
                apply_choice_scores(str(choice), dict(choice_scores or {}))
                for choice in choices
            ]
            numeric_scores: list[float] = []
            for score in raw_scores:
                if (
                    isinstance(score, (int, float))
                    and not isinstance(score, bool)
                    and math.isfinite(float(score))
                ):
                    numeric_scores.append(float(score))
                else:
                    return None
            if numeric_scores:
                return sum(numeric_scores) / len(numeric_scores)
            return None
        numeric = parsed.get("score")
    else:
        numeric = parsed

    if isinstance(numeric, bool):
        numeric = int(numeric)
    elif isinstance(numeric, str):
        stripped = numeric.strip()
        if stripped in {"Passed", "Failed"}:
            numeric = int(stripped == "Passed")
        elif stripped.lower() in {"true", "false"}:
            numeric = int(stripped.lower() == "true")
        else:
            try:
                numeric = float(stripped)
            except ValueError:
                numeric = None

    if numeric is None and isinstance(response, Mapping):
        if isinstance(response.get("failure"), bool):
            numeric = int(not response["failure"])
        elif isinstance(
            response.get("aggregate_score"), (int, float)
        ) and not isinstance(response.get("aggregate_score"), bool):
            numeric = response["aggregate_score"]
        elif isinstance(response.get("aggregate_pass"), bool):
            numeric = int(response["aggregate_pass"])
        elif isinstance(response.get("score"), (int, float)) and not isinstance(
            response.get("score"), bool
        ):
            numeric = response["score"]
        elif isinstance(response.get("score"), bool):
            numeric = int(response["score"])
        elif isinstance(response.get("output"), (int, float)) and not isinstance(
            response.get("output"), bool
        ):
            numeric = response["output"]
        elif isinstance(response.get("output"), bool):
            numeric = int(response["output"])

    if isinstance(numeric, bool):
        numeric = int(numeric)
    if isinstance(numeric, (int, float)) and not isinstance(numeric, bool):
        try:
            if math.isfinite(float(numeric)):
                return numeric
        except (TypeError, ValueError, OverflowError):
            return None
    return None


def _build_score_ref(
    *,
    pin: Mapping[str, Any],
    value: Any,
    response: Any,
    status: Any,
    choice_scores: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    metric_id = str(pin["metric_id"])
    version_id = str(pin["evaluator_version_id"])
    is_error = str(status) == str(CellStatus.ERROR.value)
    numeric = (
        None
        if is_error
        else _normalize_numeric_score(value, response, choice_scores=choice_scores)
    )
    if is_error:
        ref: dict[str, Any] = {
            "metric_id": metric_id,
            "evaluator_version_id": version_id,
            "status": "error",
            "reason": "evaluator_execution_failed",
        }
    elif numeric is not None:
        ref = {
            "metric_id": metric_id,
            "evaluator_version_id": version_id,
            "status": "assessed",
            "value": numeric,
            **picked_labels(value),
        }
    else:
        ref = {
            "metric_id": metric_id,
            "evaluator_version_id": version_id,
            "status": "not_assessed",
            "reason": "non_numeric_evaluator_output",
        }
    if isinstance(response, Mapping):
        # A composite evaluator's text is its summary.
        explanation = evaluator_reason(response) or evaluator_reason(
            {"reason": response.get("summary")}
        )
        if explanation:
            ref["explanation"] = explanation
    return ref


@dataclass(frozen=True)
class EvalOutcome:
    """One row's evaluation result, as its Cell stores it."""

    value: Any
    response: Any
    status: Any


def _pin_for(run, metric_key: str) -> Mapping[str, Any] | None:
    pins = run.evaluator_versions if isinstance(run.evaluator_versions, list) else []
    return next(
        (
            entry
            for entry in pins
            if isinstance(entry, Mapping)
            and str(entry.get("metric_id", "")) == metric_key
            and entry.get("evaluator_version_id")
        ),
        None,
    )


def _is_sealed(item) -> bool:
    metadata = item.metadata if isinstance(item.metadata, Mapping) else {}
    envelope = metadata.get(_RUN_KEY)
    return isinstance(envelope, Mapping) and bool(envelope.get("result_receipt"))


def _output_text(item, column_id: str) -> str | None:
    """The item's own output, written the way its output Cell stores it."""
    output = item.output
    if item.run.task_kind == "graph":
        from model_hub.services.stored_graph_evaluations import graph_outputs

        try:
            output = graph_outputs(item)[column_id]["output"]
        except (RunWriteError, KeyError, TypeError):
            return None
        return output if isinstance(output, str) else json.dumps(output)
    return str(output)


def _with_ref(refs: Any, metric_key: str, score_ref: dict[str, Any]) -> list[dict]:
    """The item's refs with this metric's entry replaced in place, or appended."""
    result = (
        [dict(ref) for ref in refs if isinstance(ref, Mapping)]
        if isinstance(refs, list)
        else []
    )
    for index, existing in enumerate(result):
        if str(existing.get("metric_id", "")) == metric_key:
            result[index] = score_ref
            return result
    return [*result, score_ref]


def _write_binding_scores(
    binding: NativeRunBinding,
    metric_key: str,
    outcomes: Mapping[uuid.UUID, EvalOutcome],
    *,
    only_run: bool,
    choice_scores: Mapping[str, Any] | None,
    choice_override: Mapping[str, Any] | None,
    trial_number: int,
    only_missing: bool,
) -> int:
    """Write one metric's row outcomes onto one run's items; returns items changed."""
    run = binding.run
    if run.task_kind == _HTTP_RUN_TASK_KIND:
        return 0
    pin = _pin_for(run, metric_key)
    if pin is None:
        return 0
    if choice_scores is None and isinstance(pin.get("choice_scores"), Mapping):
        choice_scores = pin["choice_scores"]
    if choice_override:
        choice_scores = {**(choice_scores or {}), **choice_override}
    examples = {
        example_id: row_id
        for row_id, example_id in NativeExampleBinding.objects.filter(
            snapshot_id=binding.snapshot_id,
            snapshot_row_id__in=list(outcomes),
            version_item__deleted=False,
        ).values_list("snapshot_row_id", "version_item__example_id")
    }
    if not examples:
        return 0
    with transaction.atomic():
        items = list(
            ExperimentRunItem.no_workspace_objects.select_for_update(of=("self",))
            .select_related("run")
            .filter(run_id=run.id, example_id__in=list(examples), deleted=False)
        )
        scored_outputs: dict[uuid.UUID, str | None] | None = None
        changed = []
        now = timezone.now()
        for item in items:
            if only_missing and any(
                str(ref.get("metric_id", "")) == metric_key
                for ref in item.score_refs or []
                if isinstance(ref, Mapping)
            ):
                continue
            row_id = examples[item.example_id]
            outcome = outcomes[row_id]
            metadata = item.metadata
            if not _is_sealed(item):
                # Never guess which run a live row belongs to.
                if not only_run or item.trial_number != trial_number:
                    continue
            else:
                if any(
                    str(ref.get("metric_id", "")) == metric_key
                    for ref in sealed_result(item)["score_refs"] or []
                    if isinstance(ref, Mapping)
                ):
                    # Never replace a score the receipt sealed.
                    continue
                if scored_outputs is None:
                    scored_outputs = dict(
                        Cell.no_workspace_objects.filter(
                            column_id=binding.output_column_id,
                            row_id__in=list(outcomes),
                            deleted=False,
                        ).values_list("row_id", "value")
                    )
                scored = scored_outputs.get(row_id)
                if scored is None or scored != _output_text(
                    item, str(binding.output_column_id)
                ):
                    continue
                envelope = dict(metadata[_RUN_KEY])
                envelope[LATER_SCORES_KEY] = sorted(
                    later_score_metrics(item) | {metric_key}
                )
                metadata = {**metadata, _RUN_KEY: envelope}
            refs = _with_ref(
                item.score_refs,
                metric_key,
                _build_score_ref(
                    pin=pin,
                    value=outcome.value,
                    response=outcome.response,
                    status=outcome.status,
                    choice_scores=choice_scores,
                ),
            )
            if refs == item.score_refs and metadata == item.metadata:
                continue
            item.score_refs, item.metadata, item.updated_at = refs, metadata, now
            changed.append(item)
        ExperimentRunItem.no_workspace_objects.bulk_update(
            changed, ["score_refs", "metadata", "updated_at"], batch_size=500
        )
        return len(changed)


def sync_native_eval_scores(
    *,
    experiment_id: uuid.UUID,
    metric_id: uuid.UUID,
    outcomes: Mapping[uuid.UUID, EvalOutcome],
    output_column_id: uuid.UUID | None = None,
    variant_id: uuid.UUID | None = None,
    run_id: uuid.UUID | None = None,
    choice_scores: Mapping[str, Any] | None = None,
    choice_override: Mapping[str, Any] | None = None,
    trial_number: int = 1,
    only_missing: bool = False,
) -> int:
    """Write one variant's row outcomes onto its recorded runs; returns items changed.

    ``choice_scores`` is the map the evaluator scored with (the pin's own when not
    given); ``choice_override`` is laid over it. ``only_missing`` leaves an item
    that already carries a score of this metric.
    """
    qs = NativeRunBinding.objects.select_related("run").filter(
        snapshot__experiment_id=experiment_id,
        run__deleted=False,
    )
    if run_id is not None:
        qs = qs.filter(run_id=run_id)
    if output_column_id is not None:
        qs = qs.filter(output_column_id=output_column_id)
    elif variant_id is not None:
        qs = qs.filter(variant_id=variant_id)
    else:
        return 0
    bindings = list(qs.order_by("created_at", "id"))
    return sum(
        _write_binding_scores(
            binding,
            str(metric_id),
            outcomes,
            only_run=len(bindings) == 1,
            choice_scores=choice_scores,
            choice_override=choice_override,
            trial_number=trial_number,
            only_missing=only_missing,
        )
        for binding in bindings
    )


def sync_native_eval_score_ref(
    *,
    source_configs: Mapping[str, Any] | None,
    user_eval_metric_id: Any,
    row_id: Any,
    value: Any,
    response: Any,
    status: Any,
    output_column_id: Any = None,
    choice_scores: Mapping[str, Any] | None = None,
    trial_number: int = 1,
) -> bool:
    """Upsert the pinned metric's score_ref onto the bound native ExperimentRunItem.

    Returns True when a native ExperimentRunItem was updated, False otherwise.
    Never raises into the caller's Cell persistence path.
    """
    if not isinstance(source_configs, Mapping):
        return False
    # HTTP runs own their own canonical receipted evaluation recorder.
    if source_configs.get("http_context") is not None:
        return False

    experiment_uuid = _parse_uuid(source_configs.get("experiment_id"))
    metric_uuid = _parse_uuid(user_eval_metric_id)
    row_uuid = _parse_uuid(row_id)
    if experiment_uuid is None or metric_uuid is None or row_uuid is None:
        return False

    try:
        return bool(
            sync_native_eval_scores(
                experiment_id=experiment_uuid,
                metric_id=metric_uuid,
                outcomes={row_uuid: EvalOutcome(value, response, status)},
                output_column_id=_parse_uuid(
                    output_column_id or source_configs.get("input")
                ),
                variant_id=_parse_uuid(source_configs.get("dataset_id")),
                run_id=_parse_uuid(
                    source_configs.get("run_id")
                    or source_configs.get("experiment_run_id")
                ),
                choice_scores=choice_scores,
                trial_number=trial_number,
            )
        )
    except (DatabaseError, ImportError, ValueError, TypeError, RuntimeError) as exc:
        logger.warning("native_eval_score_ref_sync_skipped", error=str(exc))
        return False
