"""Keep trace-level mapped inputs bound to the spans that proved row filters."""

from __future__ import annotations

from collections.abc import Iterable
from typing import TYPE_CHECKING

from tracer.models.eval_task import RowType
from tracer.selectors.eval_tasks.row_resolver import (
    EvalTaskSelectionRejected,
    TraceFilterWitness,
    _selection_error,
    _task_ui_filters,
    eligible_rows_for_filters,
    trace_filter_witnesses,
)
from tracer.services.eval_tasks.sampling.query import BATCH_SIZE, PREVIEW_READ_MS
from tracer.services.read_deadlines import ReadDeadline

if TYPE_CHECKING:
    from tracer.models.eval_task import EvalTask
    from tracer.selectors.eval_tasks.eligible_rows import EligibleRows


class TraceWitnessReader:
    def __init__(self, task: EvalTask) -> None:
        self._eligible: EligibleRows | None = None
        if task.row_type != RowType.TRACES:
            return
        filters = _task_ui_filters(
            task.filters or {}, row_type=task.row_type, bounded_trace_root=True
        )
        try:
            eligible = eligible_rows_for_filters(
                str(task.project_id), task.row_type, filters, all_history=True
            )
            if eligible.any_span_filters():
                self._eligible = eligible
        except Exception as exc:  # noqa: BLE001 - re-raised, typed or as it is
            raise _selection_error(exc) from exc

    def read(self, ids: Iterable[str]) -> tuple[TraceFilterWitness, ...]:
        """The spans that proved the filters of each of these traces: of all of
        them, or it raises."""
        identities = list(ids)
        if not identities or self._eligible is None:
            return ()
        if len(identities) > BATCH_SIZE:
            raise ValueError(
                "Trace witness batches must not exceed the sampling batch size."
            )
        deadline = ReadDeadline.start(PREVIEW_READ_MS)
        try:
            rows = self._eligible.among(identities, deadline=deadline)
            if {row.id for row in rows} != set(identities):
                raise EvalTaskSelectionRejected(
                    "Trace filters changed during sampling. Retry the bounded window."
                )
            return trace_filter_witnesses(self._eligible, rows, deadline=deadline)
        except Exception as exc:  # noqa: BLE001 - re-raised, typed or as it is
            raise _selection_error(exc) from exc
