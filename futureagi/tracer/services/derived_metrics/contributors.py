"""Bounded drill-down: which frozen units move one persisted rollup value.

Reads only the run's immutable snapshot (never mutable raw telemetry), so the
answer matches the persisted value while its source remains retained. The
group's weighted totals come from the persisted result row, so one pass over the
snapshot ranks the units:

* ``influence`` is the exact leave-one-out change: the persisted value minus
  the value the same group would have without this unit. For a total it is the
  unit's weighted contribution ``y / p``. It is null when removing the unit
  would leave no denominator, or when the group has no value.
* Units are ranked by ``abs(influence)`` (by ``abs(y / p)`` when there is no
  value), then by unit id, and at most ``limit`` (<= 100) are returned.

Missing and invalid units are counted by reason, with at most five example unit
ids per reason (the smallest ids, so the answer is deterministic).
"""

from __future__ import annotations

import json
import math
from datetime import date
from heapq import nsmallest

from tracer.services.derived_metrics.errors import MetricInputError
from tracer.services.derived_metrics.queries import (
    SCOPE_SQL,
    Scope,
    definition_formula,
)
from tracer.services.derived_metrics.snapshot_sketches import (
    frozen_pages,
    reject_scoped,
    window_scope,
)
from tracer.services.derived_metrics.storage import SNAPSHOT_INPUTS, SNAPSHOT_RESULTS

MAX_CONTRIBUTORS = 100
EXAMPLES_PER_REASON = 5
_GROUP_COLUMNS = {
    "session": "session_id",
    "user": "user_id",
    "cohort": "cohort",
    "day": "day",
}


def _trace_id(unit_id: str, selection_unit: str) -> str | None:
    if selection_unit != "span":
        return None
    try:
        trace, _span = json.loads(unit_id)
    except (ValueError, TypeError):
        return None
    return str(trace)


def _influence(n, d, probability, group) -> float | None:
    """``group`` is the persisted (value, numerator, denominator)."""
    value, numerator, denominator = group
    if value is None:
        return None
    if d is None:
        return n / probability
    rest = denominator - d / probability
    return None if rest == 0 else value - (numerator - n / probability) / rest


class _Group:
    """One pass over a group's units: its largest contributors and its counts."""

    def __init__(self, formula, persisted, limit):
        self.formula, self.persisted, self.limit = formula, persisted, limit
        self.ratio = formula.kind not in {"sum", "count_if"}
        self.top: list[dict] = []
        self.missing_examples: list[str] = []
        self.invalid_examples: list[str] = []
        self.counts = dict.fromkeys(
            (
                "unit_count",
                "valid_count",
                "missing_count",
                "invalid_probability_count",
                "outside_denominator_count",
                "undefined_arithmetic_count",
            ),
            0,
        )
        self.missing_by_input = dict.fromkeys(formula.required, 0)

    def add(self, page) -> None:
        counts, found = self.counts, []
        for unit in page:
            inputs = unit["input_values"]
            absent = [
                name
                for name in self.formula.required
                if inputs.get(name) is None or not math.isfinite(inputs[name])
            ]
            n, d, complete = self.formula.parts(inputs)
            invalid = bool(unit["invalid_probability"])
            counts["unit_count"] += 1
            counts["missing_count"] += not complete
            counts["undefined_arithmetic_count"] += not complete and not absent
            counts["invalid_probability_count"] += invalid
            for name in absent:
                self.missing_by_input[name] += 1
            if not complete:
                self.missing_examples = _smallest(self.missing_examples, unit)
            if invalid:
                self.invalid_examples = _smallest(self.invalid_examples, unit)
            if complete and not invalid:
                counts["valid_count"] += 1
                counts["outside_denominator_count"] += self.ratio and d == 0
                found.append(self._contributor(unit, n, d if self.ratio else None))
        self.top = nsmallest(self.limit, [*self.top, *found], key=_rank)

    def _contributor(self, unit, n, d) -> dict:
        probability = unit["probability"]
        return {
            "unit_id": unit["unit_id"],
            "session_id": unit["session_id"],
            "user_id": unit["user_id"],
            "cohort": unit["cohort"],
            "day": unit["day"].isoformat(),
            "probability": probability,
            "weight": 1 / probability,
            "numerator": n,
            "denominator": d,
            "weighted_numerator": n / probability,
            "weighted_denominator": None if d is None else d / probability,
            "influence": _influence(n, d, probability, self.persisted),
        }

    def diagnostics(self) -> dict:
        return {
            **self.counts,
            "missing_examples": self.missing_examples,
            "invalid_probability_examples": self.invalid_examples,
            "missing_by_input": self.missing_by_input,
        }


def _rank(item) -> tuple[float, str]:
    influence = item["influence"]
    size = item["weighted_numerator"] if influence is None else influence
    return (-abs(size), item["unit_id"])


def _smallest(examples: list[str], unit) -> list[str]:
    return sorted([*examples, unit["unit_id"]])[:EXAMPLES_PER_REASON]


def read_contributors(run, rollup="overall", group_key="", limit=20):
    from tracer.services.derived_metrics.reads import read_store
    from tracer.services.derived_metrics.snapshots import snapshot_read

    with snapshot_read(run) as current, read_store() as store:
        return _read_contributors(store, current, rollup, group_key, limit)


def _read_contributors(
    store, run, rollup: str = "overall", group_key: str = "", limit: int = 20
) -> dict:
    from tracer.services.derived_metrics.service import _authorized_metric

    if not 1 <= limit <= MAX_CONTRIBUTORS:
        raise MetricInputError({"limit": f"Use 1 to {MAX_CONTRIBUTORS} contributors."})
    if run.result_id is None or run.snapshot_id is None:
        raise MetricInputError("This run does not have a committed result yet.")
    definition = run.definition
    metric = definition.metric
    if not _authorized_metric(metric):
        raise MetricInputError("Metric project scope is no longer available.")
    if getattr(run, "kind", "run") == "snapshot":
        from tracer.services.derived_metrics.unit_reads import field_recipe

        if definition.kind in {"unique_count", "percentile"}:
            raise MetricInputError(
                "Contributor influence is not additive for distinct counts or percentiles."
            )
        formula = field_recipe(definition).formula
        if formula is None:  # e.g. a custom-kind version with an empty formula.
            raise MetricInputError("Contributor influence needs a metric formula.")
    else:
        formula = definition_formula(definition)
    columns =("value", "numerator", "denominator", "status")
    persisted = store.rows(
        SNAPSHOT_RESULTS,
        f"SELECT {', '.join(SNAPSHOT_RESULTS.physical_for(columns))} "
        f"FROM {SNAPSHOT_RESULTS.name} "
        f"WHERE {SCOPE_SQL} AND metric_id = %(metric_id)s AND run_id = %(run_id)s "
        "AND result_id = %(result_id)s AND rollup = %(rollup)s "
        "AND group_key = %(group_key)s LIMIT 2",
        {
            **Scope(
                metric.organization_id, metric.workspace_id, metric.project_id
            ).parameters(),
            "metric_id": str(metric.id),
            "run_id": str(run.id),
            "result_id": str(run.result_id),
            "rollup": rollup,
            "group_key": group_key,
        },
        columns=columns,
    )
    if len(persisted) != 1:
        raise MetricInputError(
            {"group_key": "This group has no persisted result in this run and rollup."}
        )
    result = persisted[0]
    value = result["value"] if result["status"] == "ok" else None
    group = _Group(
        formula, (value, result["numerator"], result["denominator"]), limit + 1
    )
    _, mixed = window_scope(store, run)
    column = _GROUP_COLUMNS.get(rollup)
    for page in frozen_pages(
        store,
        SNAPSHOT_INPUTS,
        run,
        where=f"{column} = %(contributor_group)s" if column else "1",
        params={
            "contributor_group": date.fromisoformat(group_key)
            if rollup == "day"
            else group_key
        }
        if column
        else None,
    ):
        group.add(reject_scoped(page) if mixed else page)
    units = group.top[:limit]
    for item in units:
        if any(
            isinstance(number, float) and not math.isfinite(number)
            for number in item.values()
        ):
            raise MetricInputError(
                "Contributor weights or influence cannot be represented as finite numbers for this group."
            )
        item["trace_id"] = _trace_id(item["unit_id"], definition.selection_unit)
    return {
        "result_id": str(run.result_id),
        "rollup": rollup,
        "group_key": group_key,
        "kind": formula.kind,
        "selection_unit": definition.selection_unit,
        "status": result["status"],
        "value": value,
        "numerator": result["numerator"],
        "denominator": result["denominator"],
        "results": units,
        "truncated": len(group.top) > limit,
        "diagnostics": group.diagnostics(),
    }
