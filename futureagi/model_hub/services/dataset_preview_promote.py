"""Promote a dataset preview evaluation into a persisted, leaderboard-ranked ExperimentRun."""

from __future__ import annotations

import math
import re
import uuid
from collections.abc import Callable, Mapping, Sequence
from copy import deepcopy
from types import SimpleNamespace
from typing import Any, cast
from uuid import UUID

from django.db import transaction

from evaluations.constants import FUTUREAGI_EVAL_TYPES
from evaluations.run_settings import run_settings
from model_hub.models.choices import CellStatus, ModelChoices
from model_hub.models.dataset_versions import DatasetVersion, DatasetVersionItem
from model_hub.models.develop_dataset import Cell, Column, Dataset, Row
from model_hub.models.evals_metric import (
    EvalTemplate,
    EvalTemplateVersion,
    UserEvalMetric,
)
from model_hub.models.experiments import ExperimentRun
from model_hub.services.dataset_runs import run_label
from model_hub.services.dataset_version_service import (
    DatasetVersionItemInput,
    create_dataset_version,
)
from model_hub.services.evaluator_comparison_identity import comparison_keys
from model_hub.services.experiment_run_creation import create_experiment_run
from model_hub.services.experiment_run_writes import (
    RunWriteError,
    claim_run_item,
    finalize_run,
    record_run_item_result,
    transition_run,
)
from model_hub.utils.json_path_resolver import resolve_json_path
from model_hub.views.eval_runner import EvaluationRunner

MAX_PROMOTE_ROWS = 500
_MAX_ERROR_CHARS = 500
_TEMPLATE_FIELDS = (
    "name",
    "owner",
    "eval_type",
    "template_type",
    "config",
    "criteria",
    "model",
    "output_type_normalized",
    "pass_threshold",
    "choice_scores",
    "choices",
    "multi_choice",
)


class DatasetPreviewPromoteError(ValueError):
    """Typed failure during preview-to-ranked-run promotion."""

    def __init__(self, message: str, *, status_code: int = 400) -> None:
        self.status_code = status_code
        super().__init__(message)


def _ws_filter(workspace_id: UUID | None) -> dict[str, Any]:
    if workspace_id is not None:
        return {"workspace_id": workspace_id}
    return {"workspace_id__isnull": True}


def _resolve_mapped_value(row_input: Any, column_ref: str) -> Any:
    if not isinstance(row_input, Mapping):
        return None
    if column_ref in row_input:
        return row_input[column_ref]
    dot = column_ref.find(".")
    bracket = column_ref.find("[")
    split = (
        dot
        if dot > 0 and (bracket < 0 or dot < bracket)
        else bracket
        if bracket > 0
        else -1
    )
    if split > 0:
        base = column_ref[:split]
        if base in row_input:
            path = (
                column_ref[split + 1 :]
                if column_ref[split] == "."
                else column_ref[split:]
            )
            try:
                return resolve_json_path(row_input[base], path)
            except Exception:  # noqa: BLE001
                return None
    return None


def _normalize_score_ref(
    pair: dict[str, str],
    response: Mapping[str, Any],
    status: str,
    value: Any,
    choice_scores: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    ref: dict[str, Any] = dict(pair)
    explanation = response.get("reason", response.get("explanation"))
    if isinstance(explanation, str) and explanation:
        ref["explanation"] = explanation[:16384]
    if status == CellStatus.ERROR.value:
        return {**ref, "status": "error"}
    numeric = value.get("score") if isinstance(value, dict) else value
    if isinstance(numeric, bool):
        numeric = int(numeric)
    elif numeric in ("Passed", "Failed"):
        numeric = (
            int(numeric == "Passed")
            if isinstance(response.get("failure"), bool)
            else None
        )
    if isinstance(value, dict) and "choice" in value:
        from model_hub.utils.scoring import apply_choice_scores

        numeric = apply_choice_scores(value["choice"], dict(choice_scores or {}))
    elif isinstance(value, dict) and "choices" in value:
        from model_hub.utils.scoring import apply_choice_scores

        scores = [
            apply_choice_scores(str(choice), dict(choice_scores or {}))
            for choice in value["choices"]
        ]
        valid_scores = [float(score) for score in scores if score is not None]
        numeric = (
            sum(valid_scores) / len(valid_scores)
            if valid_scores and len(valid_scores) == len(scores)
            else None
        )
    if (
        isinstance(numeric, (int, float))
        and not isinstance(numeric, bool)
        and math.isfinite(numeric)
    ):
        return {**ref, "status": "assessed", "value": float(numeric)}
    return {**ref, "status": "not_assessed"}


class PreviewPromoteEvaluationRunner(EvaluationRunner):
    """Execute one pinned evaluator version against immutable dataset version items."""

    def __init__(
        self,
        *,
        run: ExperimentRun,
        dataset: Dataset,
        template: EvalTemplate,
        eval_version: EvalTemplateVersion,
        metric: UserEvalMetric,
        mapping: Mapping[str, str],
        actor_user_id: str | None = None,
    ) -> None:
        (pin,) = run.evaluator_versions
        super().__init__(
            metric.id,
            format_output=True,
            source="experiment",
            source_id=str(template.id),
            organization_id=dataset.organization_id,
            workspace_id=dataset.workspace_id,
            version_number=pin["version_number"],
            source_configs={"run_id": str(run.id), "version_id": str(eval_version.id)},
            actor_user_id=actor_user_id,
        )
        self._promote_dataset: Dataset = dataset
        self.dataset = dataset
        self._promote_version: EvalTemplateVersion = eval_version
        self._resolved_version = eval_version
        template_snapshot = {
            name: deepcopy(getattr(template, name)) for name in _TEMPLATE_FIELDS
        }
        template_snapshot["config"] = run_settings(template_snapshot["config"] or {})
        template_snapshot["config"].update(deepcopy(pin.get("config_snapshot") or {}))
        for name in (
            "criteria",
            "model",
            "output_type_normalized",
            "pass_threshold",
            "choice_scores",
        ):
            if name in pin:
                template_snapshot[name] = deepcopy(pin[name])
        eval_template = EvalTemplate(
            id=template.id,
            organization=dataset.organization,
            workspace=dataset.workspace,
            **template_snapshot,
        )
        eval_template._state.adding = False
        eval_template._state.db = dataset._state.db
        eval_template.error_localizer_enabled = False
        self._promote_template: EvalTemplate = eval_template
        self.eval_template = eval_template
        binding_cfg = deepcopy(pin.get("binding_config") or {})
        binding_cfg["mapping"] = dict(mapping)
        user_metric = UserEvalMetric(
            id=metric.id,
            dataset=dataset,
            organization=dataset.organization,
            workspace=dataset.workspace,
            template=eval_template,
            model=pin.get("binding_model") or metric.model,
            config=binding_cfg,
            pinned_version=eval_version,
            kb_id=metric.kb_id,
            error_localizer=False,
        )
        self._promote_metric: UserEvalMetric = user_metric
        self.user_eval_metric = user_metric
        self.futureagi_eval = (self.eval_template.config or {}).get(
            "eval_type_id"
        ) in FUTUREAGI_EVAL_TYPES
        self._usage_run = str(run.id)
        self._pair = {
            "metric_id": str(pin["metric_id"]),
            "evaluator_version_id": str(pin["evaluator_version_id"]),
        }
        self._mapping: dict[str, str] = dict(mapping)
        self._item: DatasetVersionItem | None = None
        self._native_row_context: dict[str, Any] = {}

    def _saved_choice_version(self) -> EvalTemplateVersion:
        return self._promote_version

    def get_few_shot_examples(
        self, mapping: Any, required_field: Any = None
    ) -> list[Any]:
        return []

    def _prepare_mapping_data(
        self, row: Any, mappings: Mapping[str, str]
    ) -> tuple[list[str], list[Any]]:
        row_input = self._item.input if self._item is not None else {}
        if mappings:
            keys = list(mappings.keys())
            values = [
                _resolve_mapped_value(row_input, col_ref)
                for col_ref in mappings.values()
            ]
            return keys, values
        if isinstance(row_input, Mapping):
            keys = [str(k) for k in row_input.keys()]
            return keys, [row_input[k] for k in row_input.keys()]
        return [], []

    def _get_required_fields_and_mappings(
        self,
        user_eval_metric: Any = None,
        mapping: Any = None,
        config: Any = None,
        required_field: Any = None,
    ) -> tuple[list[str], list[Any]]:
        return list(self._mapping.keys()), list(mapping or [])

    def _replace_dynamic_ids(self, value: str, row: Any) -> str:
        row_input = self._item.input if self._item is not None else {}
        return re.sub(
            r"\{\{(.*?)\}\}",
            lambda match: str(
                _resolve_mapped_value(row_input, match.group(1).strip()) or ""
            ),
            value,
        )

    def _get_input_token_count(
        self,
        row: Any,
        mappings: Mapping[str, str],
        config: Mapping[str, Any] | None = None,
    ) -> int:
        from model_hub.services.experiment_run_writes import _canonical
        from model_hub.views.eval_runner import count_tiktoken_tokens

        _, values = self._prepare_mapping_data(row, mappings)
        text = " ".join(_canonical(value) for value in values)
        text += " " + str((config or {}).get("rule_prompt", ""))
        return int(count_tiktoken_tokens(text, []))

    def _create_reason_column(self, *args: Any, **kwargs: Any) -> None:
        return None

    def format_output(
        self,
        result_data: Any,
        row: Any = None,
        eval_template: Any = None,
        *,
        multi_choice: Any = None,
    ) -> Any:
        return super().format_output(
            result_data,
            row=None,
            eval_template=eval_template,
            multi_choice=multi_choice,
        )

    def evaluate_item(
        self, item: DatasetVersionItem
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        self._item = item
        self._native_row_context = {
            "input": deepcopy(item.input),
            "expected": deepcopy(item.expected),
            "output": None,
        }
        row = SimpleNamespace(
            id=item.id,
            pk=item.id,
            dataset=self._promote_dataset,
            dataset_id=self._promote_dataset.id,
        )
        response, status, value = self._process_eval_result(row, {})
        score_ref = _normalize_score_ref(
            self._pair,
            response if isinstance(response, Mapping) else {},
            status,
            value,
            choice_scores=(
                self._promote_version.choice_scores
                or self._promote_template.choice_scores
                or {}
            ),
        )
        output_payload = {
            "status": score_ref["status"],
            "value": score_ref.get("value"),
            "explanation": score_ref.get("explanation"),
        }
        return score_ref, output_payload

    def _run_evaluation(
        self, row: Any, mappings: Mapping[str, str], config: dict[str, Any]
    ) -> tuple[Any, list[str], list[Any], Any, Any, Any]:
        from common.utils.data_injection import normalize
        from evaluations.engine.preprocessing import preprocess_inputs
        from model_hub.utils.eval_input_validation import validate_eval_inputs
        from model_hub.utils.function_eval_params import merge_code_eval_kwargs

        fields, values = self._prepare_mapping_data(row, self._mapping)
        warning, _ = validate_eval_inputs(
            self._promote_template,
            dict(zip(fields, values, strict=True)),
            mapped_keys=fields,
        )
        instance = self._create_eval_instance(
            config=config,
            model=self._promote_metric.model,
            kb_id=self._promote_metric.kb_id,
            managed_judge_billing=self._managed_judge_billing(),
        )
        error_config = self._prepare_eval_config(deepcopy(config))
        mapped = self.map_fields(
            required_field=list(fields),
            mapping=list(values),
            config=config,
        )
        mapped = merge_code_eval_kwargs(
            mapped,
            self._promote_template,
            self._promote_metric.config,
        )
        if self._promote_template.eval_type == "code":
            mapped = preprocess_inputs(self._promote_template.name, mapped)
        binding = self._promote_metric.config or {}
        injection = (binding.get("run_config") or {}).get("data_injection")
        injection = injection or binding.get("data_injection")
        injection = injection or (self._promote_template.config or {}).get(
            "data_injection", {}
        )
        if normalize(injection)["full_row"]:
            mapped.setdefault("row_context", deepcopy(self._native_row_context))
        return instance.run(**mapped), fields, values, error_config, instance, warning

    def _handle_api_call(
        self,
        row: Any,
        mappings: Any,
        config: Any = None,
        eval_template: Any = None,
        org: Any = None,
        preview: Any = False,
        req_map: Any = None,
    ) -> Any:
        return super()._handle_api_call(
            row,
            self._mapping,
            config,
            eval_template=eval_template,
            org=org,
            preview=preview,
            req_map=req_map,
        )


def _is_accessible_template(template: EvalTemplate, dataset: Dataset) -> bool:
    if template.deleted:
        return False
    is_system = (
        template.owner == "system"
        and template.organization_id is None
        and template.workspace_id is None
    )
    if is_system:
        return True
    return (
        template.organization_id == dataset.organization_id
        and template.workspace_id
        in (
            None,
            dataset.workspace_id,
        )
    )


def _resolve_template_and_pin(
    dataset: Dataset,
    *,
    eval_template_id: UUID | None,
    custom_eval_config_id: UUID | None,
) -> tuple[EvalTemplate, EvalTemplateVersion | None, dict[str, str]]:
    pinned_version: EvalTemplateVersion | None = None
    config_mapping: dict[str, str] = {}
    template: EvalTemplate | None = None

    if eval_template_id is not None:
        candidate = EvalTemplate.no_workspace_objects.filter(
            id=eval_template_id, deleted=False
        ).first()
        if candidate is None or not _is_accessible_template(candidate, dataset):
            raise DatasetPreviewPromoteError(
                "Evaluator template not found", status_code=404
            )
        template = candidate

    if custom_eval_config_id is not None:
        from tracer.models.custom_eval_config import CustomEvalConfig

        cfg_qs = CustomEvalConfig.no_workspace_objects.select_related(
            "eval_template", "project", "pinned_version"
        ).filter(
            id=custom_eval_config_id,
            deleted=False,
            project__organization_id=dataset.organization_id,
            project__deleted=False,
        )
        if dataset.workspace_id is not None:
            cfg_qs = cfg_qs.filter(
                project__workspace_id__in=[dataset.workspace_id, None]
            )
        cfg = cfg_qs.first()
        if (
            cfg is None
            or cfg.eval_template is None
            or not _is_accessible_template(cfg.eval_template, dataset)
        ):
            raise DatasetPreviewPromoteError(
                "Evaluator config not found", status_code=404
            )
        if template is not None and cfg.eval_template_id != template.id:
            raise DatasetPreviewPromoteError(
                "Evaluator config does not match the selected evaluator template.",
                status_code=400,
            )
        template = cfg.eval_template
        pinned_version = cfg.live_pinned_version()
        if isinstance(cfg.mapping, dict):
            config_mapping = {
                str(k).strip(): str(v).strip()
                for k, v in cfg.mapping.items()
                if str(k).strip() and str(v).strip()
            }

    if template is None:
        raise DatasetPreviewPromoteError(
            "Either eval_template_id or custom_eval_config_id is required.",
            status_code=400,
        )
    if template.template_type != "single" or template.eval_type not in {"llm", "code"}:
        raise DatasetPreviewPromoteError(
            "Preview promotion supports single LLM and code evaluators.",
            status_code=400,
        )
    return template, pinned_version, config_mapping


def _ensure_eval_version(
    template: EvalTemplate,
    *,
    user: Any,
    pinned_version: EvalTemplateVersion | None = None,
) -> EvalTemplateVersion:
    if (
        pinned_version is not None
        and not pinned_version.deleted
        and pinned_version.eval_template_id == template.id
    ):
        return pinned_version
    default_version = EvalTemplateVersion.objects.get_default(template)
    if default_version is not None:
        return cast(EvalTemplateVersion, default_version)
    created_version = EvalTemplateVersion.objects.create_version(
        eval_template=template,
        prompt_messages=[],
        config_snapshot=deepcopy(template.config or {}),
        criteria=template.criteria or "",
        model=template.model or "",
        user=user,
        organization=template.organization,
        workspace=template.workspace,
        make_default=True,
    )
    return cast(EvalTemplateVersion, created_version)


def _resolve_or_snapshot_dataset_version(
    dataset: Dataset,
    *,
    user: Any,
    dataset_version_id: UUID | None = None,
    row_ids: Sequence[UUID] | None = None,
) -> tuple[DatasetVersion, list[DatasetVersionItem]]:
    allowed_row_ids = [str(rid) for rid in row_ids] if row_ids else None

    if dataset_version_id is not None:
        version = DatasetVersion.no_workspace_objects.filter(
            id=dataset_version_id,
            dataset=dataset,
            deleted=False,
            organization_id=dataset.organization_id,
            **_ws_filter(dataset.workspace_id),
        ).first()
        if version is None:
            raise DatasetPreviewPromoteError(
                "Dataset version not found", status_code=404
            )
        items_qs = DatasetVersionItem.no_workspace_objects.filter(
            dataset_version=version, deleted=False
        ).order_by("created_at", "id")
        items = list(items_qs[: MAX_PROMOTE_ROWS + 1])
        if allowed_row_ids is not None:
            allowed_set = set(allowed_row_ids)
            items = [
                item
                for item in items
                if str(item.example_id) in allowed_set
                or (item.legacy_row_id and str(item.legacy_row_id) in allowed_set)
            ]
        items = items[:MAX_PROMOTE_ROWS]
        if not items:
            raise DatasetPreviewPromoteError(
                "Dataset version has no rows to evaluate.", status_code=400
            )
        return version, items

    rows_qs = Row.no_workspace_objects.filter(dataset=dataset, deleted=False).order_by(
        "order", "created_at", "id"
    )
    if allowed_row_ids is not None:
        rows_qs = rows_qs.filter(id__in=allowed_row_ids)
    rows = list(rows_qs[:MAX_PROMOTE_ROWS])

    if rows:
        columns = list(
            Column.no_workspace_objects.filter(dataset=dataset, deleted=False).only(
                "id", "name"
            )
        )
        col_name_by_id = {col.id: col.name for col in columns}
        cells = Cell.no_workspace_objects.filter(
            row_id__in=[r.id for r in rows],
            column_id__in=list(col_name_by_id.keys()),
            deleted=False,
        ).only("row_id", "column_id", "value")
        values_by_row: dict[UUID, dict[str, Any]] = {r.id: {} for r in rows}
        for cell in cells:
            col_name = col_name_by_id.get(cell.column_id)
            if col_name:
                values_by_row[cell.row_id][col_name] = cell.value

        item_inputs = [
            DatasetVersionItemInput(
                example_id=DatasetVersionItem.example_id_for_legacy_row(row.id),
                legacy_row_id=row.id,
                input=values_by_row.get(row.id, {}),
                metadata={"row_id": str(row.id), "order": row.order},
            )
            for row in rows
        ]
        version = create_dataset_version(
            dataset=dataset,
            items=item_inputs,
            created_by=user,
            description="Promoted from dataset preview",
            metadata={"source": "dataset_preview_promotion"},
        )
        items = list(
            DatasetVersionItem.no_workspace_objects.filter(
                dataset_version=version, deleted=False
            ).order_by("created_at", "id")
        )
        return version, items

    # Fall back to the latest non-deleted immutable version if dataset uses version items directly.
    latest_version = (
        DatasetVersion.no_workspace_objects.filter(
            dataset=dataset,
            deleted=False,
            organization_id=dataset.organization_id,
            **_ws_filter(dataset.workspace_id),
        )
        .order_by("-created_at", "-id")
        .first()
    )
    if latest_version is not None:
        items = list(
            DatasetVersionItem.no_workspace_objects.filter(
                dataset_version=latest_version, deleted=False
            ).order_by("created_at", "id")[:MAX_PROMOTE_ROWS]
        )
        if allowed_row_ids is not None:
            allowed_set = set(allowed_row_ids)
            items = [
                item
                for item in items
                if str(item.example_id) in allowed_set
                or (item.legacy_row_id and str(item.legacy_row_id) in allowed_set)
            ]
        if items:
            return latest_version, items

    raise DatasetPreviewPromoteError(
        "Dataset has no rows to evaluate.", status_code=400
    )


def _resolve_or_create_metric(
    dataset: Dataset,
    *,
    template: EvalTemplate,
    eval_version: EvalTemplateVersion,
    mapping: Mapping[str, str],
    user: Any,
) -> UserEvalMetric:
    existing = (
        UserEvalMetric.no_workspace_objects.filter(
            dataset=dataset,
            template=template,
            deleted=False,
            organization=dataset.organization,
            workspace=dataset.workspace,
        )
        .order_by("-created_at", "-id")
        .first()
    )
    if existing is not None:
        return existing
    return UserEvalMetric.objects.create(
        name=template.name[:255],
        organization=dataset.organization,
        workspace=dataset.workspace,
        template=template,
        dataset=dataset,
        config={"mapping": dict(mapping)},
        show_in_sidebar=False,
        user=user,
        model=template.model or ModelChoices.TURING_LARGE.value,
        pinned_version=eval_version,
    )


def _promote_app_url(dataset_id: UUID, run_id: UUID) -> str:
    return f"/dashboard/develop/{dataset_id}/compare/data?runs={run_id}"


def promote_dataset_preview_to_experiment_run(
    *,
    dataset: Dataset,
    user: Any,
    name: str = "",
    eval_template_id: UUID | None = None,
    custom_eval_config_id: UUID | None = None,
    dataset_version_id: UUID | None = None,
    column_mapping: Mapping[str, str] | None = None,
    row_ids: Sequence[UUID] | None = None,
    run_id: UUID | None = None,
    row_evaluator: Callable[
        [DatasetVersionItem, Mapping[str, str], dict[str, str]],
        tuple[dict[str, Any], dict[str, Any]],
    ]
    | None = None,
) -> dict[str, Any]:
    """Create, execute, and finalize a real ExperimentRun rankable on leaderboards."""
    template, pinned_from_cfg, cfg_mapping = _resolve_template_and_pin(
        dataset,
        eval_template_id=eval_template_id,
        custom_eval_config_id=custom_eval_config_id,
    )
    normalized_mapping = {
        str(k).strip(): str(v).strip()
        for k, v in (column_mapping or {}).items()
        if str(k).strip() and str(v).strip()
    }
    effective_mapping = normalized_mapping or cfg_mapping
    run_name = (name.strip() if isinstance(name, str) else "") or (
        f"{dataset.name} ranked run"
    )
    run_name = run_name[:255]

    with transaction.atomic():
        eval_version = _ensure_eval_version(
            template, user=user, pinned_version=pinned_from_cfg
        )
        version, version_items = _resolve_or_snapshot_dataset_version(
            dataset,
            user=user,
            dataset_version_id=dataset_version_id,
            row_ids=row_ids,
        )
        metric = _resolve_or_create_metric(
            dataset,
            template=template,
            eval_version=eval_version,
            mapping=effective_mapping,
            user=user,
        )
        resolved_run_id = run_id or uuid.uuid4()
        try:
            run = create_experiment_run(
                run_id=resolved_run_id,
                dataset_version=version,
                created_by=user,
                task_kind="external",
                expected_items=[(item.example_id, 1) for item in version_items],
                evaluator_metrics=[metric],
                evaluator_version_ids={str(metric.id): str(eval_version.id)},
                metadata={
                    "name": run_name,
                    "source": "dataset_preview_promotion",
                    "column_mapping": dict(effective_mapping),
                },
            )
        except RunWriteError as exc:
            raise DatasetPreviewPromoteError(str(exc), status_code=409) from exc

    try:
        run = transition_run(
            run_id=run.id,
            status="queued",
            organization_id=dataset.organization_id,
            workspace_id=dataset.workspace_id,
        )
        run = transition_run(
            run_id=run.id,
            status="running",
            organization_id=dataset.organization_id,
            workspace_id=dataset.workspace_id,
        )
    except RunWriteError as exc:
        raise DatasetPreviewPromoteError(str(exc), status_code=409) from exc

    (pin,) = run.evaluator_versions
    pair = {
        "metric_id": str(pin["metric_id"]),
        "evaluator_version_id": str(pin["evaluator_version_id"]),
    }

    runner: PreviewPromoteEvaluationRunner | None = None
    if row_evaluator is None:
        runner = PreviewPromoteEvaluationRunner(
            run=run,
            dataset=dataset,
            template=template,
            eval_version=eval_version,
            metric=metric,
            mapping=effective_mapping,
            actor_user_id=str(getattr(user, "id", "")) or None,
        )

    scored_rows = 0
    failed_rows = 0
    assessed_values: list[float] = []

    for item in version_items:
        receipt_key = f"preview-promote:{run.id}:{item.example_id}:1"
        claimed = claim_run_item(
            run_id=run.id,
            example_id=item.example_id,
            trial_number=1,
            receipt_key=receipt_key,
            organization_id=dataset.organization_id,
            workspace_id=dataset.workspace_id,
        )
        try:
            if row_evaluator is not None:
                score_ref, output_payload = row_evaluator(item, effective_mapping, pair)
            else:
                assert runner is not None
                score_ref, output_payload = runner.evaluate_item(item)
            item_status = (
                "failed" if score_ref.get("status") == "error" else "completed"
            )
            if item_status == "completed":
                scored_rows += 1
                val = score_ref.get("value")
                if (
                    score_ref.get("status") == "assessed"
                    and isinstance(val, (int, float))
                    and not isinstance(val, bool)
                    and math.isfinite(val)
                ):
                    assessed_values.append(float(val))
                record_run_item_result(
                    item_id=claimed.id,
                    status="completed",
                    receipt_key=receipt_key,
                    organization_id=dataset.organization_id,
                    output=output_payload,
                    score_refs=[score_ref],
                )
            else:
                failed_rows += 1
                record_run_item_result(
                    item_id=claimed.id,
                    status="failed",
                    receipt_key=receipt_key,
                    organization_id=dataset.organization_id,
                    error={
                        "message": str(
                            score_ref.get("explanation")
                            or "Evaluator returned an error."
                        )[:_MAX_ERROR_CHARS]
                    },
                    score_refs=[score_ref],
                )
        except Exception as exc:  # noqa: BLE001 - isolate per-row failures so run finalizes cleanly
            failed_rows += 1
            record_run_item_result(
                item_id=claimed.id,
                status="failed",
                receipt_key=receipt_key,
                organization_id=dataset.organization_id,
                error={"message": str(exc)[:_MAX_ERROR_CHARS]},
                score_refs=[{**pair, "status": "error"}],
            )

    run = finalize_run(
        run_id=run.id,
        organization_id=dataset.organization_id,
        workspace_id=dataset.workspace_id,
    )
    total_rows = len(version_items)
    pending_rows = max(0, total_rows - scored_rows - failed_rows)
    percent_complete = (
        round(((scored_rows + failed_rows) / total_rows) * 100.0, 2)
        if total_rows > 0
        else 100.0
    )
    persisted_score = (
        round(sum(assessed_values) / len(assessed_values), 6)
        if assessed_values
        else None
    )
    metric_keys = comparison_keys(run)
    metric_key = metric_keys.get(str(metric.id), "")

    return {
        "id": str(run.id),
        "run_id": str(run.id),
        "ordinal": run.ordinal,
        "label": run_label(run.ordinal),
        "name": run_name,
        "status": run.status,
        "dataset_id": str(dataset.id),
        "dataset_version_id": str(version.id),
        "evaluator_metric_id": str(metric.id),
        "evaluator_version_id": str(eval_version.id),
        "metric_key": metric_key,
        "app_url": _promote_app_url(dataset.id, run.id),
        "persisted_score": persisted_score,
        "progress": {
            "status": run.status,
            "total_rows": total_rows,
            "scored_rows": scored_rows,
            "failed_rows": failed_rows,
            "pending_rows": pending_rows,
            "percent_complete": percent_complete,
        },
    }
