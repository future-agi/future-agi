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
"""

from __future__ import annotations

import json
import math
import uuid
from collections.abc import Mapping
from typing import Any

import structlog
from django.db import DatabaseError, transaction

from model_hub.models.choices import CellStatus
from model_hub.models.experiments import ExperimentRunItem
from model_hub.models.native_experiment_runs import (
    NativeExampleBinding,
    NativeRunBinding,
)
from model_hub.services.experiment_run_writes import (
    _RUN_KEY,
    evaluator_reason,
    picked_labels,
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

    col_uuid = _parse_uuid(output_column_id or source_configs.get("input"))
    run_uuid = _parse_uuid(
        source_configs.get("run_id") or source_configs.get("experiment_run_id")
    )
    variant_uuid = _parse_uuid(source_configs.get("dataset_id"))

    try:
        qs = NativeRunBinding.objects.select_related("run", "snapshot").filter(
            snapshot__experiment_id=experiment_uuid,
            run__deleted=False,
        )
        if run_uuid is not None:
            qs = qs.filter(run_id=run_uuid)
        if col_uuid is not None:
            qs = qs.filter(output_column_id=col_uuid)
        elif variant_uuid is not None:
            qs = qs.filter(variant_id=variant_uuid)
        else:
            return False

        # Never guess newest if multiple bindings exist for the same scope.
        matches = list(qs[:2])
        if len(matches) != 1:
            return False
        binding = matches[0]
        run = binding.run
        if run.task_kind == _HTTP_RUN_TASK_KIND:
            return False

        metric_key = str(metric_uuid)
        pins = (
            run.evaluator_versions if isinstance(run.evaluator_versions, list) else []
        )
        pin = next(
            (
                entry
                for entry in pins
                if isinstance(entry, Mapping)
                and str(entry.get("metric_id", "")) == metric_key
                and entry.get("evaluator_version_id")
            ),
            None,
        )
        if pin is None:
            return False

        example_link = (
            NativeExampleBinding.objects.select_related("version_item")
            .filter(
                snapshot=binding.snapshot,
                snapshot_row_id=row_uuid,
                version_item__deleted=False,
            )
            .first()
        )
        if example_link is None:
            return False

        effective_choice_scores = choice_scores
        if effective_choice_scores is None and isinstance(
            pin.get("choice_scores"), Mapping
        ):
            effective_choice_scores = pin["choice_scores"]

        score_ref = _build_score_ref(
            pin=pin,
            value=value,
            response=response,
            status=status,
            choice_scores=effective_choice_scores,
        )

        with transaction.atomic():
            item = (
                ExperimentRunItem.no_workspace_objects.select_for_update()
                .filter(
                    run_id=run.id,
                    example_id=example_link.version_item.example_id,
                    trial_number=trial_number,
                    deleted=False,
                )
                .first()
            )
            if item is None:
                return False
            # Never mutate an item sealed through receipted claim/record_attempt.
            envelope = item.metadata if isinstance(item.metadata, Mapping) else {}
            run_envelope = envelope.get(_RUN_KEY)
            if isinstance(run_envelope, Mapping) and run_envelope.get("result_receipt"):
                return False

            existing_refs = (
                [dict(ref) for ref in item.score_refs if isinstance(ref, Mapping)]
                if isinstance(item.score_refs, list)
                else []
            )
            replaced = False
            for idx, existing_ref in enumerate(existing_refs):
                if str(existing_ref.get("metric_id", "")) == metric_key:
                    existing_refs[idx] = score_ref
                    replaced = True
                    break
            if not replaced:
                existing_refs.append(score_ref)

            item.score_refs = existing_refs
            item.save(update_fields=["score_refs", "updated_at"])
            return True
    except (DatabaseError, ImportError, ValueError, TypeError, RuntimeError) as exc:
        logger.debug("native_eval_score_ref_sync_skipped", error=str(exc))
        return False
