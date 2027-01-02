"""
CompositeEvaluationRunner — Phase 7 wiring, Phase B.

Runs a composite `EvalTemplate` against a dataset/experiment row batch the
same way `EvaluationRunner` runs a single-template eval. Every downstream
flow (experiments, datasets, trace evaluations) that funnels through
`process_eval_batch_async_task` picks up composite support for free once
that task branches on `template_type`.

Scope of Phase B:
- Load composite + children once, resolve weights once
- For each row: resolve mapping → call shared `execute_composite_children_sync`
  → write one aggregate Cell and one parent Evaluation row linked to N
  child Evaluation rows via `parent_evaluation` FK
- Works for both `aggregation_enabled=True` (aggregate score populates the
  cell) and `aggregation_enabled=False` (cell carries a summary payload,
  children stand alone but are still linked to the parent row for UI
  drill-down)

Out of scope for Phase B (tracked in Phase C / F):
- Per-child Column layout when aggregation is off — for now we still use
  a single aggregate column. Phase C decides the experiment/dataset
  column model change.
- Per-child Cell fan-out — drill-down uses Evaluation rows, not cells.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Callable, Collection
from dataclasses import dataclass
from functools import partial
from typing import Any

from django.db.models import prefetch_related_objects

from evaluations.usage_step import (
    UsageStep,
    log_unreadable_step,
    scheduled_activity,
)
from model_hub.models.choices import (
    CellStatus,
    ModelChoices,
    SourceChoices,
    StatusType,
)
from model_hub.models.develop_dataset import Cell, Column, Dataset, Row
from model_hub.models.evals_metric import (
    CompositeEvalChild,
    EvalTemplate,
    UserEvalMetric,
)
from model_hub.models.evaluation import Evaluation, StatusChoices
from model_hub.services.agent_engine_groups import (
    engine_group,
    settings_of_children,
    settle_group_inside,
)
from model_hub.utils.composite_execution import (
    CompositeRunOutcome,
    execute_composite_children_sync,
    incomplete_composite_reason,
)
from model_hub.utils.eval_result_columns import infer_eval_result_column_data_type
from tfc.utils.safe_traceback import sanitized_exception_traceback

logger = logging.getLogger(__name__)


@dataclass
class _V2Outcome(CompositeRunOutcome):
    """A composite whose agent judges ran on a v2 engine, with their grading."""

    profile: str = ""


class CompositeEvaluationRunner:
    """Dataset/experiment-aware composite runner.

    Public surface mirrors `EvaluationRunner` so the async task can
    dispatch between single and composite without any shape change at the
    call site.
    """

    # The scheduled activity that evaluates the rows, read by run_prompt.
    usage_scope: tuple[str, str] | None = None

    def __init__(
        self,
        user_eval_metric_id,
        experiment_dataset=None,
        column=None,
        optimize=None,
        source: str | None = None,
        source_id: str | None = None,
        source_configs: dict | None = None,
        metric: UserEvalMetric | None = None,
        workspace=None,
        **_ignored,
    ):
        self.user_eval_metric_id = user_eval_metric_id
        self.experiment_dataset = experiment_dataset
        self.column = column  # input column for experiment flows
        self.optimize = optimize
        self.source = source
        self.source_id = str(source_id) if source_id else None
        self.source_configs = source_configs or {}
        # Set by the experiment's base evaluation, as on EvaluationRunner.
        self.base_column: Column | None = None
        self.run_prompter: Any = None

        self.user_eval_metric: UserEvalMetric | None = None
        self.template: EvalTemplate | None = None
        self.dataset: Dataset | None = None
        self.children: list[CompositeEvalChild] = []
        self.organization = None
        self.workspace: Any = None
        self.jury_version: Any = None
        self.jury_run: Any = None
        try:
            from model_hub.views.eval_runner import _workflow_run

            self._usage_run = _workflow_run()
        except ImportError:
            self._usage_run = None
        except Exception:  # noqa: BLE001 - fail open so step-id lookup never blocks eval billing
            log_unreadable_step()
            self._usage_run = None

        self._load(metric, workspace)

    # ------------------------------------------------------------------
    # Loading
    # ------------------------------------------------------------------

    def _load(self, metric: UserEvalMetric | None = None, workspace=None) -> None:
        # A native experiment row hands over the metric it runs: the pinned
        # definition, or a preview's unsaved one.
        self.user_eval_metric = metric or UserEvalMetric.objects.select_related(
            "template", "dataset"
        ).get(id=self.user_eval_metric_id)
        self.template = self.user_eval_metric.template

        if self.template.template_type != "composite":
            raise ValueError(
                f"CompositeEvaluationRunner called with non-composite template "
                f"{self.template.id} (template_type={self.template.template_type!r})"
            )

        self.dataset = self.user_eval_metric.dataset
        self.organization = (
            self.dataset.organization if self.dataset else self.template.organization
        )
        self.workspace = workspace or (self.dataset.workspace if self.dataset else None)

        from evaluations.engine.version_switch import build_from_version_enabled
        from model_hub.services.jury_versions import resolve_jury_runtime

        self.template, saved_links, self.jury_version = resolve_jury_runtime(
            self.user_eval_metric, self.organization, self.workspace
        )
        self.jury_run = None

        # Avoid joining the version table on unpinned composites when the switch is off.
        build_from_version = build_from_version_enabled()
        child_related = (
            ("child", "pinned_version") if build_from_version else ("child",)
        )
        self.children = (
            saved_links
            if saved_links is not None
            else list(
                CompositeEvalChild.objects.filter(parent=self.template, deleted=False)
                .select_related(*child_related)
                .order_by("order")
            )
        )
        if not self.children:
            raise ValueError(f"Composite template {self.template.id} has no children.")

        if not build_from_version:
            pinned_links = [
                link for link in self.children if link.pinned_version_id is not None
            ]
            if pinned_links:
                prefetch_related_objects(pinned_links, "pinned_version")

    # ------------------------------------------------------------------
    # Column plumbing
    # ------------------------------------------------------------------

    @classmethod
    def build_column_config(
        cls,
        user_eval_metric: UserEvalMetric,
        dataset: Dataset,
        experiment_dataset=None,
        column: Column | None = None,
        optimize=None,
        template: EvalTemplate | None = None,
    ) -> dict:
        """Build the result-column config for a composite metric.

        Exposed as a classmethod so experiment pre-creation call sites
        can produce the correct column shape without instantiating the
        full runner (which loads children + validates the metric).

        Aggregation on → numeric score column. Aggregation off → text
        (the cell carries the summary string; individual child values
        live on the child Evaluation rows linked via `parent_evaluation`).

        A jury binding's column follows the aggregation of the jury version
        it runs; the runner passes the template it resolved.
        """
        source = SourceChoices.EVALUATION.value
        source_id = str(user_eval_metric.id)
        name = user_eval_metric.name

        if experiment_dataset and column:
            source = SourceChoices.EXPERIMENT_EVALUATION.value
            source_id = (
                f"{experiment_dataset.id}-{column.id}-sourceid-{user_eval_metric.id}"
            )
            name = f"{user_eval_metric.name}-{column.name}"
        elif optimize and column:
            source = SourceChoices.OPTIMISATION_EVALUATION.value
            source_id = f"{optimize.id}-sourceid-{user_eval_metric.id}"
            name = f"{user_eval_metric.name}-{column.name}"

        if template is not None:
            data_type = infer_eval_result_column_data_type(template)
        else:
            from rest_framework.exceptions import ValidationError

            from model_hub.services.jury_versions import jury_result_column_type

            data_type = infer_eval_result_column_data_type(user_eval_metric.template)
            try:
                data_type = jury_result_column_type(user_eval_metric, data_type)
            except ValidationError:
                # An unavailable jury version is refused when the run starts;
                # pre-creation keeps the live type, as before.
                pass

        return {
            "name": name,
            "data_type": data_type,
            "source": source,
            "source_id": source_id,
            "dataset": dataset,
        }

    def _get_column_config(self) -> dict:
        return self.build_column_config(
            user_eval_metric=self.user_eval_metric,
            dataset=self.dataset,
            experiment_dataset=self.experiment_dataset,
            column=self.column,
            optimize=self.optimize,
            template=self.template,
        )

    def _get_or_create_column(self, row_ids: list[str] | None = None) -> Column:
        # Identity is dataset/source/source_id; a saved-version switch retypes
        # the existing column instead of creating a second one. The retype
        # resets only the rows this run evaluates (row_ids when row-scoped);
        # in an experiment it keeps each settled failed-row outcome.
        from model_hub.services.composite_result_columns import (
            get_or_create_result_column,
        )

        return get_or_create_result_column(
            self._get_column_config(),
            experiment_dataset=self.experiment_dataset,
            upstream_column=self.column,
            row_ids=row_ids,
        )

    # ------------------------------------------------------------------
    # Row mapping resolution
    # ------------------------------------------------------------------

    def _mapped_without_a_value(self, row: Row, values: dict[str, Any]) -> list[str]:
        """The inputs mapped to a column in which this row has no cell."""
        from model_hub.views.eval_runner import mapped_columns

        assert self.user_eval_metric is not None
        mappings = (self.user_eval_metric.config or {}).get("mapping")
        if not isinstance(mappings, dict):
            return []
        absent = {key: col for key, col in mappings.items() if key not in values}
        return mapped_columns(absent, row.dataset_id)

    def _resolve_row_mapping(self, row: Row) -> dict[str, Any]:
        """Pull cell values from a row into the `{var_name: value}` shape
        `run_eval_func` expects.

        Reuses `process_mapping` from the single-eval runner so JSON path
        resolution, KB UUIDs, and special values all behave identically.
        """
        from model_hub.views.eval_runner import process_mapping

        mappings = (self.user_eval_metric.config or {}).get("mapping") or {}
        if not isinstance(mappings, dict) or not mappings:
            return {}

        replace_column_id = self.column.id if self.column else None
        active_column_id = self.column.id if self.column else None

        required_field, mapping_values = process_mapping(
            mappings,
            row,
            replace_column_id=replace_column_id,
            column_id=active_column_id,
            run_prompt_column=False,
            # An experiment maps "output" (the answer of the variant it scores)
            # and "prompt_chain": both resolve on this run's own column.
            runner=self,
            eval_template_name=self.template.name,
        )

        return self._decode_mapping(
            dict(zip(required_field, mapping_values, strict=False))
        )

    def _decode_mapping(self, mapping: dict[str, Any]) -> dict[str, Any]:
        template = self.template
        if template is not None and (template.config or {}).get("jury"):
            # A jury reads its steps and checks columns as JSON arrays.
            from model_hub.services.jury_dataset_reports import decode_jury_mapping

            decoded: dict[str, Any] = decode_jury_mapping(mapping)
            return decoded
        return mapping

    # ------------------------------------------------------------------
    # Scoring
    # ------------------------------------------------------------------

    def score_mapping(
        self,
        mapping: dict[str, Any],
        weight_overrides: dict[str, float] | None,
        *,
        usage_step: UsageStep | None = None,
        mapped_keys: Collection[str] = (),
        row_source: Callable[..., dict[str, Any]] | None = None,
    ) -> CompositeRunOutcome:
        """Run the children on resolved input values and aggregate them.

        ``mapped_keys`` are inputs that are mapped, also where this row has no value.
        ``row_source`` gives the whole row to a child that reads it.
        """
        assert self.user_eval_metric is not None
        assert self.template is not None
        # `run_eval_func` expects `config` in its nested form:
        # `{"config": {...}, "mapping": {...}, ...}`. Composite parent
        # bindings don't carry per-child runtime params — each child
        # template has its own config — so forward the binding's
        # top-level runtime overrides untouched and let the helper
        # thread them through.
        parent_config = self.user_eval_metric.config or {}
        profile = settle_group_inside(
            getattr(self.organization, "id", None), settings_of_children(self.children)
        )
        outcome = execute_composite_children_sync(
            parent=self.template,
            child_links=self.children,
            mapping=mapping,
            config={k: v for k, v in parent_config.items() if k != "mapping"},
            org=self.organization,
            workspace=self.workspace,
            model=self.user_eval_metric.model or ModelChoices.TURING_LARGE.value,
            source="composite_eval_dataset",
            weight_overrides=weight_overrides,
            usage_step=usage_step,
            mapped_keys=mapped_keys,
            row_source=row_source,
        )
        return _V2Outcome(**vars(outcome), profile=profile) if profile else outcome

    def value_infos(self, outcome: CompositeRunOutcome) -> dict[str, Any]:
        """What the result cell stores beside its value."""
        assert self.template is not None
        record = {}
        if isinstance(outcome, _V2Outcome):
            # Where a single judge has it, so that a copy of the cell still says how it
            # was graded (``agent_engine_groups``).
            record = {"metadata": {"agent_metadata": {"profile": outcome.profile}}}
        return {
            "composite_id": str(self.template.id),
            "aggregation_enabled": self.template.aggregation_enabled,
            "aggregate_score": outcome.aggregate_score,
            "aggregate_pass": outcome.aggregate_pass,
            "aggregation_function": self.template.aggregation_function,
            "summary": outcome.summary,
            "children": [cr.model_dump() for cr in outcome.child_results],
            **record,
        }

    @staticmethod
    def all_children_failed(outcome: CompositeRunOutcome) -> bool:
        return bool(outcome.child_results) and all(
            cr.status == "failed" for cr in outcome.child_results
        )

    @classmethod
    def reason_text(cls, outcome: CompositeRunOutcome) -> str:
        """What the paired reason cell says; never blank."""
        if outcome.summary:
            return outcome.summary
        if cls.all_children_failed(outcome):
            # Surface a concise rollup instead of a blank cell.
            return "All child evaluations failed. See child evals for details."
        return "No reasoning available."

    # ------------------------------------------------------------------
    # Persistence
    # ------------------------------------------------------------------

    def _get_reason_column(self, column: Column) -> Column | None:
        """Return the EVALUATION_REASON column paired with this composite
        parent column, if one exists. Composite creation flows materialize
        it via source_id = "{column.id}-sourceid-{user_eval_metric.id}"
        (see develop_dataset.py composite eval creation).
        """
        return (
            Column.objects.filter(
                dataset=self.dataset,
                source=SourceChoices.EVALUATION_REASON.value,
                source_id=f"{column.id}-sourceid-{self.user_eval_metric.id}",
                deleted=False,
            )
            .order_by("created_at", "id")
            .first()
        )

    def _write_cell(
        self,
        column: Column,
        row: Row,
        outcome: CompositeRunOutcome,
    ) -> None:
        """Write a single aggregate Cell for this row's composite result,
        plus the paired reason cell if a reason column exists. Keeping the
        reason cell in lockstep prevents the UI from leaving a loading
        skeleton next to a finished composite.
        """
        assert self.template is not None
        value_infos = self.value_infos(outcome)
        incomplete = incomplete_composite_reason(self.template, outcome)
        if incomplete is not None:
            # A child failed: the score of the others is not this row's result.
            cell_value: str = CellStatus.ERROR.value
            cell_status = CellStatus.ERROR.value
            value_infos["reason"] = incomplete
        elif self.template.aggregation_enabled and outcome.aggregate_score is not None:
            cell_value = f"{outcome.aggregate_score:.4f}"
            cell_status = CellStatus.PASS.value
        else:
            # Aggregation off (or no child was scored) — store the summary
            # string. Pass/fail is surfaced in value_infos for the UI; the
            # Cell model only has pass/running/error, so the cell itself
            # is marked PASS once the run finishes cleanly.
            cell_value = outcome.summary or ""
            cell_status = CellStatus.PASS.value

        Cell.objects.update_or_create(
            dataset=self.dataset,
            column=column,
            row=row,
            defaults={
                "value_infos": json.dumps(value_infos),
                "value": cell_value,
                "status": cell_status,
            },
        )
        from model_hub.services.native_eval_score_sync import (
            sync_native_eval_score_ref,
        )

        sync_native_eval_score_ref(
            source_configs=self.source_configs,
            user_eval_metric_id=self.user_eval_metric_id,
            row_id=row.id,
            value=cell_value,
            response=value_infos,
            status=cell_status,
            output_column_id=self.column.id if self.column is not None else None,
        )

        # Mirror the composite outcome onto the paired reason cell so its
        # column is never left empty / stuck in a loading state.
        reason_column = self._get_reason_column(column)
        if reason_column is None:
            return

        reason_text = self.reason_text(outcome)

        # If every child errored, or one did and the row has no result, mark the
        # reason cell ERROR so the UI can style it consistently. Otherwise
        # the composite produced usable output (even if NaN aggregate), so
        # PASS is the right terminal state.
        reason_status = (
            CellStatus.ERROR.value
            if incomplete is not None or self.all_children_failed(outcome)
            else CellStatus.PASS.value
        )

        Cell.objects.update_or_create(
            dataset=self.dataset,
            column=reason_column,
            row=row,
            defaults={
                "value_infos": json.dumps({"reason": reason_text}),
                "value": reason_text,
                "status": reason_status,
            },
        )

    def _write_evaluation_rows(
        self,
        row: Row,
        outcome: CompositeRunOutcome,
    ) -> Evaluation:
        """Write the parent Evaluation row + N child Evaluation rows.

        Children always link back to the parent via `parent_evaluation`
        even when `aggregation_enabled` is False — the UI uses that
        linkage for drill-down.
        """
        user = self.user_eval_metric.user
        assert self.template is not None
        incomplete = incomplete_composite_reason(self.template, outcome)

        parent_row = Evaluation.objects.create(
            user=user,
            organization=self.organization,
            workspace=self.workspace,
            eval_template=self.template,
            status=(
                StatusChoices.COMPLETED if incomplete is None else StatusChoices.FAILED
            ),
            error_message=incomplete,
            input_data={"row_id": str(row.id)},
            eval_config={
                # The dataset jury report finds a run's rows by this key.
                **({"jury_run_id": str(self.jury_run.id)} if self.jury_run else {}),
                "composite": True,
                "aggregation_enabled": self.template.aggregation_enabled,
                "aggregation_function": self.template.aggregation_function,
            },
            data={
                "aggregate_score": outcome.aggregate_score,
                "aggregate_pass": outcome.aggregate_pass,
                "summary": outcome.summary,
                **(
                    {"jury": outcome.jury_report}
                    if outcome.jury_report is not None
                    else {}
                ),
            },
            reason=outcome.summary or "",
            value=(
                outcome.aggregate_score if self.template.aggregation_enabled else None
            ),
        )

        for cr in outcome.child_results:
            try:
                child_template = next(
                    link.child
                    for link in self.children
                    if str(link.child_id) == cr.child_id
                )
            except StopIteration:
                logger.warning(
                    "Composite child result references unknown child_id=%s", cr.child_id
                )
                continue

            Evaluation.objects.create(
                user=user,
                organization=self.organization,
                workspace=self.workspace,
                eval_template=child_template,
                parent_evaluation=parent_row,
                status=(
                    StatusChoices.COMPLETED
                    if cr.status in ("completed", "skipped")
                    else StatusChoices.FAILED
                ),
                metadata={"status": "skipped"} if cr.status == "skipped" else None,
                input_data={"row_id": str(row.id)},
                eval_config={"child_of": str(self.template.id), "order": cr.order},
                data={
                    "score": cr.score,
                    "output": cr.output,
                    "output_type": cr.output_type,
                    "weight": cr.weight,
                },
                reason=cr.reason or "",
                value=cr.score,
                error_message=cr.error or "",
            )

        return parent_row

    def _is_stopped(self) -> bool:
        from model_hub.services.experiment_utils import is_user_eval_stopped

        return is_user_eval_stopped(self.user_eval_metric_id)

    def _stop_requested(self) -> bool:
        """Whether a user stopped this evaluation.

        A failed attempt also leaves the metric in ERROR; only a stop sets
        the cancel flag as well.
        """
        from tfc.utils.distributed_state import evaluation_tracker

        return self._is_stopped() and evaluation_tracker.should_cancel(
            self.user_eval_metric_id
        )

    def _finish_stopped_run(self) -> None:
        """Settle cells still running, so none keeps loading after a stop.

        The cancel flag stays: other queued batches of this run read it.
        """
        from model_hub.utils.eval_cell_status import mark_eval_cells_stopped

        reason = (
            "Evaluation stopped by user"
            if self._stop_requested()
            else "Evaluation stopped. Please rerun the evaluation."
        )
        mark_eval_cells_stopped(self.user_eval_metric, reason=reason)

    def _set_metric_status(self, status: str) -> None:
        # Use update() to bypass UserEvalMetric.save() -> full_clean() FK checks on the version table.
        if self.user_eval_metric is not None:
            self.user_eval_metric.status = status
        UserEvalMetric.objects.filter(id=self.user_eval_metric_id).update(status=status)

    # ------------------------------------------------------------------
    # Entry point
    # ------------------------------------------------------------------

    def run_prompt(self, row_ids: list[str] | None = None) -> None:
        """Entry point called by `process_eval_batch_async_task`.

        Shape mirrors `EvaluationRunner.run_prompt` — the async task can
        swap runners without changing its call site.
        """
        logger.info(
            "CompositeEvaluationRunner.run_prompt template=%s metric=%s row_ids=%s",
            self.template.id,
            self.user_eval_metric_id,
            row_ids,
        )
        try:
            # A retry of a failed attempt also finds ERROR, and must run.
            if self._stop_requested():
                self._finish_stopped_run()
                return
            self._set_metric_status(StatusType.RUNNING.value)

            column = self._get_or_create_column(row_ids)

            rows_qs = Row.objects.filter(
                dataset_id=self.dataset.id, deleted=False
            ).select_related("dataset")
            if row_ids:
                rows_qs = rows_qs.filter(id__in=row_ids)
            rows = list(rows_qs.order_by("order"))

            # Mark any missing cells as running so the UI has something
            # to show while we work through the rows. Prime both the
            # aggregate column and its paired reason column (if any) so
            # neither side is left in a phantom loading state when the
            # run finishes.
            try:
                from model_hub.views.eval_runner import bulk_update_or_create_cells

                row_ids_list = [r.id for r in rows]
                running_defaults = {
                    "value_infos": json.dumps({}),
                    "value": "",
                    "status": CellStatus.RUNNING.value,
                }
                bulk_update_or_create_cells(
                    row_ids_list,
                    column.id,
                    self.dataset.id,
                    running_defaults,
                )
                reason_column = self._get_reason_column(column)
                if reason_column is not None:
                    bulk_update_or_create_cells(
                        row_ids_list,
                        reason_column.id,
                        self.dataset.id,
                        running_defaults,
                    )
            except Exception:
                logger.exception("bulk_update_or_create_cells failed — continuing")

            if self.experiment_dataset is not None or self.source == "experiment":
                from model_hub.services.composite_weights import (
                    metric_weight_overrides,
                )

                weight_overrides = metric_weight_overrides(self.user_eval_metric)
            else:
                weight_overrides = (
                    self.user_eval_metric.composite_weight_overrides or None
                )

            from model_hub.services.jury_dataset_reports import begin_run

            self.jury_run = begin_run(self, rows)
            self.usage_scope = scheduled_activity()

            # Stopped or deleted on the way: no more rows are sent or charged.
            for row in rows:
                if self._is_stopped():
                    self._finish_stopped_run()
                    return
                self._run_single_row(row, column, weight_overrides)

            if self._is_stopped():
                self._finish_stopped_run()
                return

            if self.jury_run:
                self.jury_run.status = StatusChoices.COMPLETED
                self.jury_run.save(update_fields=["status"])

            if not row_ids:
                column.status = StatusType.COMPLETED.value
                column.save(update_fields=["status"])

            # Only a run still going completes: a Stop that came last stays.
            updated = UserEvalMetric.objects.filter(
                id=self.user_eval_metric_id, status=StatusType.RUNNING.value
            ).update(status=StatusType.COMPLETED.value)
            if updated and self.user_eval_metric is not None:
                self.user_eval_metric.status = StatusType.COMPLETED.value
        except Exception as e:
            from model_hub.views.utils.evals import failed_evaluation_reason

            # The run's exception text can quote a judge's reply: log the
            # class and frames, and record the fixed reason.
            logger.error(
                "CompositeEvaluationRunner.run_prompt failed: %s",
                type(e).__name__,
                extra={"exception_traceback": sanitized_exception_traceback(e)},
            )
            try:
                self._set_metric_status(StatusType.ERROR.value)
            except Exception as status_error:  # noqa: BLE001 - best-effort status write; error re-raised
                logger.error(
                    "Failed to mark user_eval_metric as ERROR: %s",
                    type(status_error).__name__,
                )
            # Flip any still-running composite cells (+ paired reason cells)
            # to ERROR so the UI doesn't leave a loading skeleton behind.
            try:
                from model_hub.utils.eval_cell_status import (
                    mark_eval_cells_stopped,
                )

                mark_eval_cells_stopped(
                    self.user_eval_metric,
                    reason=failed_evaluation_reason(e),
                )
            except Exception as mark_error:  # noqa: BLE001 - best-effort cell cleanup; error re-raised
                logger.error(
                    "Failed to mark composite cells as ERROR: %s",
                    type(mark_error).__name__,
                )
            raise e

    def _row_usage_step(self, row: Row, column: Column) -> UsageStep | None:
        """The step this row's composite is, so that a child is billed once when the
        task runs again. None when the task is not known."""
        if self.usage_scope is None or self.dataset is None or self.template is None:
            return None
        return UsageStep(
            evaluated=(self.dataset.id, column.id, row.id),
            run=self.usage_scope,
            evaluator=(self.user_eval_metric_id, self.template.id),
        )

    def _run_single_row(
        self,
        row: Row,
        column: Column,
        weight_overrides: dict[str, float] | None,
    ) -> None:
        try:
            with engine_group("eval_column", self.user_eval_metric_id):
                from model_hub.views.eval_runner import whole_row

                values = self._resolve_row_mapping(row)
                outcome = self.score_mapping(
                    values,
                    weight_overrides,
                    usage_step=self._row_usage_step(row, column),
                    mapped_keys=self._mapped_without_a_value(row, values),
                    row_source=partial(whole_row, row),
                )

            # Drop a late result, so it does not replace the stop marker. One
            # check covers both writes, so a stop cannot come between them.
            if self._is_stopped():
                return
            self._write_cell(column, row, outcome)
            self._write_evaluation_rows(row, outcome)
        except Exception as e:  # noqa: BLE001 - failed row stores the fixed reason; class only
            from model_hub.views.utils.evals import failed_evaluation_reason

            logger.error(
                "Composite row %s failed: %s",
                row.id,
                type(e).__name__,
                extra={"exception_traceback": sanitized_exception_traceback(e)},
            )
            try:
                error_payload = json.dumps(
                    {
                        "error": failed_evaluation_reason(e),
                        "debug_info": (
                            f"Composite evaluation failed for row {row.id}. "
                            "Check child eval configs and input mappings."
                        ),
                    }
                )
                Cell.objects.filter(
                    column=column, row=row, dataset=self.dataset, deleted=False
                ).update(
                    status=CellStatus.ERROR.value,
                    value=error_payload,
                )
                # Mirror the failure onto any paired EVALUATION_REASON cell
                # for this row so the UI doesn't leave a loading skeleton
                # next to the failed aggregate cell. Reason columns use
                # source_id = "{eval_column_id}-sourceid-{user_eval_metric_id}".
                Cell.objects.filter(
                    row=row,
                    dataset=self.dataset,
                    deleted=False,
                    column__source=SourceChoices.EVALUATION_REASON.value,
                    column__source_id__endswith=(
                        f"-sourceid-{self.user_eval_metric.id}"
                    ),
                ).update(
                    status=CellStatus.ERROR.value,
                    value="Evaluation failed",
                    value_infos=error_payload,
                )
            except Exception as mark_error:  # noqa: BLE001 - error-cell write is best-effort; class only
                logger.error(
                    "Failed to mark composite cell as ERROR: %s",
                    type(mark_error).__name__,
                )
