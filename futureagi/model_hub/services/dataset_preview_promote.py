"""Promote a dataset preview evaluation into a persisted, leaderboard-ranked ExperimentRun.

The request only creates the run and its dataset version; the rows are scored by
the job in ``dataset_preview_promote_job``.
"""

from __future__ import annotations

import json
import math
import re
import uuid
from collections.abc import Mapping, Sequence
from copy import deepcopy
from datetime import timedelta
from types import SimpleNamespace
from typing import Any, cast
from uuid import UUID

from django.db import transaction
from django.db.models import Count, Max, Q
from django.utils import timezone

from evaluations.constants import FUTUREAGI_EVAL_TYPES
from evaluations.run_settings import run_settings
from model_hub.models.choices import CellStatus, ModelChoices, OwnerChoices
from model_hub.models.dataset_versions import DatasetVersion, DatasetVersionItem
from model_hub.models.develop_dataset import Cell, Column, Dataset, Row
from model_hub.models.evals_metric import (
    CompositeEvalChild,
    EvalTemplate,
    EvalTemplateVersion,
    UserEvalMetric,
)
from model_hub.models.experiments import ExperimentRun, ExperimentRunItem
from model_hub.services.agent_engine_groups import engine_group
from model_hub.services.composite_versions import composite_version_snapshot
from model_hub.services.dataset_row_state import shown_rows
from model_hub.services.dataset_runs import run_label
from model_hub.services.dataset_version_service import (
    DatasetVersionItemInput,
    create_dataset_version,
)
from model_hub.services.eval_agreement import judge_model_of
from model_hub.services.eval_run_admission import run_refusal
from model_hub.services.evaluator_comparison_identity import comparison_keys
from model_hub.services.experiment_run_creation import create_experiment_run
from model_hub.services.experiment_run_writes import (
    _RUN_KEY,
    RunWriteError,
    _envelope,
    picked_labels,
    transition_run,
)
from model_hub.utils.json_path_resolver import resolve_json_path
from model_hub.utils.workspace_scope import workspace_filter
from model_hub.views.eval_runner import EvaluationRunner

# What one ExperimentRun holds (create_experiment_run). A larger dataset is
# refused with its size, never cut.
MAX_PROMOTE_ROWS = 10_000
_QUERY_ROWS = 1000
RUN_SOURCE = "dataset_preview_promotion"
# In a version item's metadata: the columns of the row whose cell failed.
FAILED_COLUMNS = "failed_columns"
# The same for its evaluation and reason columns: results, not inputs, unless mapped.
FAILED_RESULTS = "failed_results"
# No row finished for this long: the job is gone, and a new request resumes it.
STALLED_AFTER = timedelta(hours=3)
SINGLE_TYPES = {"llm", "code", "agent"}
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
# A version of these holds all they judge by. Others, as code, take arguments that
# only the dataset evaluation has.
_DEFINED_BY_VERSION = {
    "AgentEvaluator",
    "CustomPromptEvaluator",
    "DeterministicEvaluator",
}


class DatasetPreviewPromoteError(ValueError):
    """Typed failure during preview-to-ranked-run promotion."""

    def __init__(
        self, message: str, *, status_code: int = 400, response: Any = None
    ) -> None:
        self.status_code = status_code
        # A plan or credit refusal keeps its own answer, with what to upgrade.
        self.response = response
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


def storable_text(text: str) -> str:
    """Text the run receipt accepts: a paid score is not lost for its wording."""
    return text.replace("\x00", "").encode("utf-8", "replace").decode("utf-8")


def default_row_inputs(item: DatasetVersionItem) -> dict:
    """Previous verdicts are available only through an explicit mapping."""
    hidden = set(
        (getattr(item, "metadata", None) or {}).get("evaluation_columns") or ()
    )
    return {name: value for name, value in item.input.items() if name not in hidden}


def _row_context(item: DatasetVersionItem) -> Any:
    """The whole row as a dataset run gives it: column names to parsed values."""
    if not isinstance(item.input, Mapping):
        return deepcopy(item.input)
    row: dict[str, Any] = {}
    for name, value in default_row_inputs(item).items():
        if isinstance(value, str):
            try:
                value = json.loads(value)
            except ValueError:
                pass
        row[str(name)] = deepcopy(value)
    if item.expected is not None:
        row.setdefault("expected", deepcopy(item.expected))
    return row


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
        ref["explanation"] = storable_text(explanation)[:16384]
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
        return {
            **ref,
            "status": "assessed",
            "value": float(numeric),
            **picked_labels(value),
        }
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
        user_metric.model = (
            judge_model_of(user_metric, eval_template) or user_metric.model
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
            row_input = default_row_inputs(self._item) if self._item else {}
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
        pinned = self._promote_template.config or {}
        text += " " + str(pinned.get("rule_prompt") or "")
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
        self._native_row_context = _row_context(item)
        row = SimpleNamespace(
            id=item.id,
            pk=item.id,
            dataset=self._promote_dataset,
            dataset_id=self._promote_dataset.id,
        )
        with engine_group("eval_column", self._promote_metric.id):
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
            mapped = preprocess_inputs(
                self._promote_template.name,
                mapped,
                evaluator=instance,
                organization_id=self.organization_id,
            )
        injection = (self._promote_template.config or {}).get("data_injection", {})
        if normalize(injection)["full_row"]:
            mapped.setdefault("row_context", deepcopy(self._native_row_context))
        from model_hub.services.eval_criteria_prompt import bind_mapped_context

        bind_mapped_context(self._promote_template.config, mapped)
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
        # A project, or a dataset, without a workspace belongs to the default one.
        in_workspace = (
            workspace_filter(dataset.workspace, "project__workspace")
            if dataset.workspace_id is not None
            else Q(project__workspace__isnull=True)
            | Q(project__workspace__is_default=True)
        )
        cfg = cfg_qs.filter(in_workspace).first()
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
    is_composite = template.template_type == "composite"
    if not is_composite and (
        template.template_type != "single" or template.eval_type not in SINGLE_TYPES
    ):
        raise DatasetPreviewPromoteError(
            "A ranked run needs an LLM, code, agent or composite evaluator.",
            status_code=400,
        )
    # A ranked run pins a saved version. Every organization shares a built-in
    # evaluator, so a version saved here would change it for all of them.
    if template.owner == OwnerChoices.SYSTEM.value:
        raise DatasetPreviewPromoteError(
            "Built-in evaluators cannot be promoted to a ranked run. "
            "Use an evaluator you created.",
            status_code=400,
        )
    if is_composite and not template.aggregation_enabled:
        raise DatasetPreviewPromoteError(
            "This composite does not combine its evaluators into one score, so its "
            "run could not be ranked. Turn on aggregation first.",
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
    if template.template_type == "composite":
        links = list(
            CompositeEvalChild.objects.filter(parent=template, deleted=False)
            .select_related("child")
            .order_by("order")
        )
        if not links:
            raise DatasetPreviewPromoteError("This composite has no evaluators.")
        snapshot = composite_version_snapshot(template, links)
    else:
        snapshot = deepcopy(template.config or {})
    created_version = EvalTemplateVersion.objects.create_version(
        eval_template=template,
        prompt_messages=[],
        config_snapshot=snapshot,
        criteria=template.criteria or "",
        model=template.model or "",
        user=user,
        organization=template.organization,
        workspace=template.workspace,
        make_default=True,
    )
    return cast(EvalTemplateVersion, created_version)


def _require_run_size(count: int) -> None:
    if count > MAX_PROMOTE_ROWS:
        raise DatasetPreviewPromoteError(
            f"This dataset has {count:,} rows. A ranked run holds at most "
            f"{MAX_PROMOTE_ROWS:,}, and scoring only some of them would rank it on "
            "a part. Promote a smaller dataset.",
            status_code=400,
        )


def _selected_items(
    version: DatasetVersion, allowed_row_ids: Sequence[str] | None
) -> list[DatasetVersionItem]:
    items_qs = DatasetVersionItem.no_workspace_objects.filter(
        dataset_version=version, deleted=False
    ).order_by("created_at", "id")
    if allowed_row_ids is None:
        _require_run_size(items_qs.count())
        return list(items_qs)
    allowed = set(allowed_row_ids)
    chosen = [
        pk
        for pk, example_id, row_id in items_qs.values_list(
            "pk", "example_id", "legacy_row_id"
        )
        if str(example_id) in allowed or (row_id and str(row_id) in allowed)
    ]
    _require_run_size(len(chosen))
    return list(items_qs.filter(pk__in=chosen))


def _resolve_or_snapshot_dataset_version(
    dataset: Dataset,
    *,
    user: Any,
    dataset_version_id: UUID | None = None,
    row_ids: Sequence[UUID] | None = None,
) -> tuple[DatasetVersion, list[DatasetVersionItem], set[str]]:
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
        items = _selected_items(version, allowed_row_ids)
        if not items:
            raise DatasetPreviewPromoteError(
                "Dataset version has no rows to evaluate.", status_code=400
            )
        return version, items, set()

    rows_qs = Row.no_workspace_objects.filter(dataset=dataset, deleted=False)
    if allowed_row_ids is not None:
        rows_qs = rows_qs.filter(id__in=allowed_row_ids)
    else:
        # As every run on all rows: the confirmed count leaves archived rows out.
        rows_qs = shown_rows(rows_qs)
    rows_qs = rows_qs.order_by("order", "created_at", "id")
    _require_run_size(rows_qs.count())
    rows = list(rows_qs)

    if rows:
        columns = list(
            Column.no_workspace_objects.filter(dataset=dataset, deleted=False).only(
                "id", "name", "source"
            )
        )
        col_name_by_id = {col.id: col.name for col in columns}
        # "evaluation", "evaluation_reason", "experiment_evaluation" and so on.
        result_ids = {col.id for col in columns if "evaluation" in col.source}
        values_by_row: dict[UUID, dict[str, Any]] = {r.id: {} for r in rows}
        failed_by_row: dict[UUID, dict[str, set[str]]] = {}
        for start in range(0, len(rows), _QUERY_ROWS):
            for row_id, column_id, value, status in Cell.no_workspace_objects.filter(
                row_id__in=[r.id for r in rows[start : start + _QUERY_ROWS]],
                column_id__in=list(col_name_by_id.keys()),
                deleted=False,
            ).values_list("row_id", "column_id", "value", "status"):
                col_name = col_name_by_id.get(column_id)
                if not col_name:
                    continue
                if status == CellStatus.ERROR.value:
                    # A failed cell holds an error, not data.
                    key = FAILED_RESULTS if column_id in result_ids else FAILED_COLUMNS
                    failed = failed_by_row.setdefault(row_id, {})
                    failed.setdefault(key, set()).add(col_name)
                else:
                    values_by_row[row_id][col_name] = value

        item_inputs = [
            DatasetVersionItemInput(
                example_id=DatasetVersionItem.example_id_for_legacy_row(row.id),
                legacy_row_id=row.id,
                input=values_by_row.get(row.id, {}),
                metadata={
                    "row_id": str(row.id),
                    "order": row.order,
                    "evaluation_columns": [
                        *sorted(col_name_by_id[i] for i in result_ids)
                    ],
                    **{
                        key: [*sorted(names)]
                        for key, names in failed_by_row.get(row.id, {}).items()
                    },
                },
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
        return version, items, set(col_name_by_id.values())

    gone = Row.all_objects.filter(dataset=dataset)
    if allowed_row_ids is not None:
        gone = gone.filter(id__in=allowed_row_ids)
    if gone.exists():
        # They are archived or deleted: an older version would bring them back.
        raise DatasetPreviewPromoteError(
            "Dataset has no rows to evaluate.", status_code=400
        )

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
        items = _selected_items(latest_version, allowed_row_ids)
        if items:
            return latest_version, items, set()

    raise DatasetPreviewPromoteError(
        "Dataset has no rows to evaluate.", status_code=400
    )


def _settings_of(metric: UserEvalMetric) -> dict[str, Any]:
    """What a dataset evaluation adds to its evaluator, besides the inputs."""
    config = metric.config if isinstance(metric.config, dict) else {}
    return {
        name: deepcopy(value)
        for name, value in config.items()
        if value not in (None, "", [], {}) and name not in ("mapping", "reason_column")
    }


def _resolve_or_create_metric(
    dataset: Dataset,
    *,
    template: EvalTemplate,
    eval_version: EvalTemplateVersion,
    mapping: Mapping[str, str],
    user: Any,
) -> UserEvalMetric:
    model = (
        eval_version.model
        or template.model
        or (template.config or {}).get("model")
        or ModelChoices.TURING_LARGE.value
    )
    # The evaluations that judge with this evaluator's own model: others may score
    # the same rows with another judge, to compare the two.
    candidates = [
        existing
        for existing in UserEvalMetric.no_workspace_objects.filter(
            dataset=dataset,
            template=template,
            deleted=False,
            organization=dataset.organization,
            workspace=dataset.workspace,
        ).order_by("created_at", "id")
        if judge_model_of(existing, template) in (None, model)
    ]
    eval_type_id = (eval_version.config_snapshot or {}).get("eval_type_id") or (
        template.config or {}
    ).get("eval_type_id")
    # What no version holds: arguments, and a declared direction of the score.
    names = {"higher_is_better"}
    if (
        template.template_type != "composite"
        and eval_type_id not in _DEFINED_BY_VERSION
    ):
        names |= {"config", "params"}
    # Read from the newest evaluation the dataset shows: a hidden one was removed, or
    # only keeps what an earlier promoted run used.
    shown = [existing for existing in candidates if existing.show_in_sidebar]
    held = _settings_of(shown[-1]) if shown else {}
    arguments = {name: held[name] for name in names & held.keys()}
    for existing in candidates:
        # An evaluation the app added holds a copy of the prompt, settings and
        # weights of that day, and a run reads those first. This run judges by the
        # version it names, so it is not a result of that evaluation.
        if _settings_of(existing) == arguments and not (
            existing.composite_weight_overrides
        ):
            return cast(UserEvalMetric, existing)
    return UserEvalMetric.objects.create(
        name=template.name[:255],
        organization=dataset.organization,
        workspace=dataset.workspace,
        template=template,
        dataset=dataset,
        config={**arguments, "mapping": dict(mapping)},
        show_in_sidebar=False,
        user=user,
        model=model,
        pinned_version=eval_version,
    )


def _require_plan_and_credits(template: EvalTemplate, metric: UserEvalMetric) -> None:
    """Refuse a run no row of which could be scored, before it is created."""
    refusal = run_refusal(
        metric.organization_id,
        judge_model_of(metric, template)
        or metric.model
        or ModelChoices.TURING_LARGE.value,
        template,
        metric.config,
    )
    if refusal is not None:
        raise DatasetPreviewPromoteError(
            "This evaluator cannot run now.",
            status_code=refusal.status_code,
            response=refusal,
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
) -> dict[str, Any]:
    """Create a real ExperimentRun and queue the job that scores its rows.

    A ``run_id`` that names a promoted run of this dataset returns that run, and
    queues its job again when it stopped before the last row.
    """
    from model_hub.services.dataset_preview_promote_job import dispatch

    if run_id is not None:
        existing = promoted_run(dataset, run_id)
        if existing is not None:
            result = promotion_result(existing)
            if result["progress"]["stalled"]:
                try:
                    dispatch(existing.id, own_id=True)
                except Exception as exc:
                    raise DatasetPreviewPromoteError(
                        "The ranked run could not be resumed. Try again.",
                        status_code=503,
                    ) from exc
                # Queued again: no longer stopped, and not queued twice.
                ExperimentRun.no_workspace_objects.filter(pk=existing.pk).update(
                    updated_at=timezone.now()
                )
                result["progress"]["stalled"] = False
            return result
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
        version, version_items, columns = _resolve_or_snapshot_dataset_version(
            dataset,
            user=user,
            dataset_version_id=dataset_version_id,
            row_ids=row_ids,
        )
        # A live grid knows columns even before their first cell is written.
        # For an immutable version only its own items establish the names.
        for item in version_items:
            if isinstance(item.input, Mapping):
                columns.update(item.input)
            for key in (FAILED_COLUMNS, FAILED_RESULTS):
                columns.update((item.metadata or {}).get(key) or [])
        for reference in effective_mapping.values():
            if (
                reference not in columns
                and re.split(r"[.\[]", reference, maxsplit=1)[0] not in columns
            ):
                raise DatasetPreviewPromoteError(
                    f"Unknown dataset column '{reference}'. Check the evaluation mapping.",
                    status_code=400,
                )
        metric = _resolve_or_create_metric(
            dataset,
            template=template,
            eval_version=eval_version,
            mapping=effective_mapping,
            user=user,
        )
        _require_plan_and_credits(template, metric)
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
                    "source": RUN_SOURCE,
                    "column_mapping": dict(effective_mapping),
                },
            )
            run = transition_run(
                run_id=run.id,
                status="queued",
                organization_id=dataset.organization_id,
                workspace_id=dataset.workspace_id,
            )
        except RunWriteError as exc:
            raise DatasetPreviewPromoteError(str(exc), status_code=409) from exc

    try:
        dispatch(run.id)
    except Exception as exc:
        # Nothing was scored or charged; a queued run without a job would wait
        # forever.
        transition_run(
            run_id=run.id,
            status="cancelled",
            organization_id=dataset.organization_id,
            workspace_id=dataset.workspace_id,
        )
        raise DatasetPreviewPromoteError(
            "The ranked run could not be started. Nothing was charged. Try again.",
            status_code=503,
        ) from exc
    return promotion_result(promoted_run(dataset, run.id) or run)


def promoted_run(dataset: Dataset, run_id: UUID) -> ExperimentRun | None:
    """A run this dataset's preview was promoted to."""
    run = (
        ExperimentRun.no_workspace_objects.filter(
            pk=run_id,
            dataset_version__dataset=dataset,
            dataset_version__deleted=False,
            deleted=False,
        )
        .select_related("dataset_version")
        .first()
    )
    if run is None or _envelope(run.metadata).get("source") != RUN_SOURCE:
        return None
    return run


def _mean_score(run: ExperimentRun) -> float | None:
    values = [
        float(ref["value"])
        for refs in ExperimentRunItem.no_workspace_objects.filter(
            run=run, deleted=False, status="completed"
        ).values_list("score_refs", flat=True)
        for ref in refs or []
        if ref.get("status") == "assessed"
        and isinstance(ref.get("value"), (int, float))
        and not isinstance(ref["value"], bool)
        and math.isfinite(ref["value"])
    ]
    return round(sum(values) / len(values), 6) if values else None


def promotion_result(run: ExperimentRun) -> dict[str, Any]:
    """The run and its progress, read from the stored items."""
    metadata = _envelope(run.metadata)
    (pin,) = run.evaluator_versions
    items = ExperimentRunItem.no_workspace_objects.filter(run=run, deleted=False)
    counts = dict(items.values_list("status").annotate(n=Count("id")))
    total = len((metadata[_RUN_KEY].get("plan") or {}).get("identities") or [])
    scored = counts.get("completed", 0)
    failed = counts.get("failed", 0)
    done = scored + failed + counts.get("skipped", 0)
    ended = run.completed_at is not None
    last = items.aggregate(last=Max("updated_at"))["last"]
    last = max(last, run.updated_at) if last else run.updated_at
    metric_id = str(pin["metric_id"])
    return {
        "id": str(run.id),
        "run_id": str(run.id),
        "ordinal": run.ordinal,
        "label": run_label(run.ordinal),
        "name": metadata.get("name") or "",
        "status": run.status,
        "dataset_id": str(run.dataset_version.dataset_id),
        "dataset_version_id": str(run.dataset_version_id),
        "evaluator_metric_id": metric_id,
        "evaluator_version_id": str(pin["evaluator_version_id"]),
        "metric_key": comparison_keys(run).get(metric_id, ""),
        "app_url": _promote_app_url(run.dataset_version.dataset_id, run.id),
        # A mean of the rows scored so far is not the run's score.
        "persisted_score": _mean_score(run) if ended else None,
        "progress": {
            "status": run.status,
            "total_rows": total,
            "scored_rows": scored,
            "failed_rows": failed,
            "pending_rows": max(0, total - done),
            "percent_complete": round(done / total * 100.0, 2) if total else 100.0,
            "stalled": not ended and last < timezone.now() - STALLED_AFTER,
        },
    }
