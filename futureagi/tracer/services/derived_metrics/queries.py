"""The metric compiler: spans and evaluations of a scope become unit evidence.

TrajectDB returns bounded pages of spans (``sources``) and everything after that
is computed here, once per definition: which spans are members, which selection
unit owns them, each input's reduction, and the sampling facts of the unit.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any
from uuid import UUID

from tracer.services.derived_metrics import sampling
from tracer.services.derived_metrics.formula import Formula, compile_formula
from tracer.services.derived_metrics.sources import Evaluation, Span, known_id
from tracer.services.derived_metrics.storage import (
    from_ns,
    quarter,
    timestamp_text,
    to_ns,
    utc,
)
from tracer.services.derived_metrics.typed_fields import (
    Value,
    compile_conditions,
    eval_value,
    observes,
    reduce_values,
    reduced_type,
    span_attribute_key,
    span_order,
    span_value,
)


@dataclass(frozen=True)
class Scope:
    organization: UUID
    workspace: UUID
    project: UUID

    def parameters(self) -> dict:
        return {
            "org_id": str(self.organization),
            "workspace_id": str(self.workspace),
            "project_id": str(self.project),
        }


SCOPE_SQL = "org_id = %(org_id)s AND workspace_id = %(workspace_id)s AND project_id = %(project_id)s"

# Persisted after the original result columns, in this order.
UNCERTAINTY_COLUMNS = (
    "std_error",
    "ci_low",
    "ci_high",
    "effective_n",
    "ci_df",
    "ci_method",
    "ci_status",
    "ci_reason",
    "ci_interval",
)
MAX_COHORT_BYTES = 2048
SPAN_FIELDS = frozenset({"model", "provider", "status", "name", "service_name"})
MISSING, MIXED = '["missing"]', '["mixed"]'


def utc_timestamp(value: datetime) -> str:
    return timestamp_text(value)


class MetricCohortTooLong(ValueError):
    """A group label is longer than a stored key may be."""


# The spans store keeps these measures in non-null columns with default 0, so the
# zero written for "never saw a value" is identical to a measured zero. Rules
# (documented in docs/derived-metrics.rst):
#   * latency_ms is missing when the span never ended and no latency was stored
#     for it. A span that ended with 0 ms keeps a real 0, and a non-zero latency
#     reported without an end time is a reported measurement.
#   * cost and token counts of exactly 0 are treated as NOT REPORTED (missing), never
#     as a measurement. When an explicit zero must count, bind an attribute_number
#     input to the reported attribute instead: an absent attribute is missing and a
#     present 0 is a 0.
# Missing values are excluded as complete-case omissions and counted in
# missing_count; they are never silently averaged in as zero.
SPAN_MEASURES: dict[str, Callable[[Span], float | None]] = {
    "latency_ms": lambda s: s.duration_ms if s.duration_ms or s.ended else None,
    "cost": lambda s: s.cost or None,
    "total_tokens": lambda s: s.total_tokens or None,
    "prompt_tokens": lambda s: float(s.prompt_tokens) or None,
    "completion_tokens": lambda s: float(s.completion_tokens) or None,
}


def _tagged(value: str) -> str:
    return json.dumps(["value", value], ensure_ascii=False, separators=(",", ":"))


def _attribute_label(span: Span, key: str) -> str:
    value = span.attributes.get(key)
    return _tagged(value) if isinstance(value, str) else MISSING


def _only(values: Iterable[str], mixed: str = "") -> str:
    distinct = set(values)
    return distinct.pop() if len(distinct) == 1 else mixed


class UnitCompiler:
    """One definition's recipe over one window.

    ``definition`` needs ``inputs``, ``selection_unit``, ``weighting`` and
    ``cohort_key``; ``group_dims`` and ``field_spec`` are optional.
    """

    def __init__(
        self,
        definition,
        scope: Scope,
        *,
        start: datetime,
        end: datetime,
        as_of: datetime,
        filters: Sequence[Mapping[str, str]] = (),
    ):
        self.scope = scope
        self.start, self.end, self.as_of = utc(start), utc(end), utc(as_of)
        self.unit = definition.selection_unit
        if self.unit not in {"span", "session", "user"}:
            raise ValueError("Unsupported selection unit")
        self.inputs = list(definition.inputs)
        self.weighted = definition.weighting == "inverse_probability"
        self.cohort_key = definition.cohort_key or ""
        self.group_dims = tuple(getattr(definition, "group_dims", ()) or ())
        if len(self.group_dims) > 2:
            raise ValueError("Use at most two group dimensions")
        self.filters = [(item["field"], item["value"]) for item in filters]
        # Fields come from an allowlist even when called by a worker, not only DRF.
        if any(name not in SPAN_FIELDS for name, _ in self.filters):
            raise ValueError("Unsupported metric filter field")
        self._labels = [self._dimension(name) for name in self.group_dims]
        self._readers = [
            (item, span_value(item, SPAN_MEASURES))
            for item in self.inputs
            if item["source"] == "span"
        ]
        self.eval_inputs = [item for item in self.inputs if item["source"] == "eval"]
        if self.weighted and not self.eval_inputs:
            raise ValueError(
                "Inverse probability weighting requires a persisted evaluation input."
            )
        conditions = (getattr(definition, "field_spec", None) or {}).get("conditions")
        self._conditions = (
            compile_conditions(conditions, self.inputs) if conditions else None
        )

    @staticmethod
    def _dimension(name: Any) -> Callable[[Span], str]:
        if name in SPAN_FIELDS:
            return lambda span: _tagged(getattr(span, name))
        if isinstance(name, str) and name.startswith("attribute:"):
            key = name.removeprefix("attribute:")
            return lambda span: _attribute_label(span, key)
        raise ValueError("Unsupported metric group dimension")

    @property
    def attributes(self) -> tuple[str, ...]:
        """Span attributes this recipe reads."""
        keys = [
            span_attribute_key(item) for item in self.inputs if item["source"] == "span"
        ]
        keys += [
            name.removeprefix("attribute:")
            for name in self.group_dims
            if name.startswith("attribute:")
        ]
        return tuple(dict.fromkeys(key for key in (*keys, self.cohort_key) if key))

    @property
    def config_ids(self) -> tuple[str, ...]:
        return tuple(dict.fromkeys(str(i["config_id"]) for i in self.eval_inputs))

    @property
    def needs_sampling_context(self) -> bool:
        """Whether two traces that share a span id make its sample ambiguous."""
        return self.unit == "span" and self.weighted

    def filter_sql(self, prefix: str = "filter") -> tuple[str, dict[str, str]]:
        """The saved filters as a predicate on ``spans``."""
        return (
            " AND ".join(
                f"{name} = %({prefix}_{index})s"
                for index, (name, _) in enumerate(self.filters)
            ),
            {f"{prefix}_{i}": value for i, (_, value) in enumerate(self.filters)},
        )

    def unit_of(self, span: Span) -> str:
        if self.unit == "span":
            return span.identity
        return known_id(span.session_id if self.unit == "session" else span.user_id)

    def members(self, spans: Iterable[Span]) -> dict[str, list[Span]]:
        """Member spans by selection unit; a span without one has no unit."""
        units: dict[str, list[Span]] = {}
        for span in spans:
            if any(getattr(span, name) != value for name, value in self.filters):
                continue
            if unit := self.unit_of(span):
                units.setdefault(unit, []).append(span)
        return units

    def units(
        self,
        spans: Iterable[Span],
        evaluations: Iterable[Evaluation] = (),
        *,
        ambiguous: frozenset[tuple[str, datetime]] | set = frozenset(),
    ) -> list[dict[str, Any]]:
        """One evidence row per unit, each input reduced independently.

        ``spans`` must hold every member of each unit. ``ambiguous`` are the
        ``(span id, quarter)`` pairs that name spans of more than one trace.
        """
        members = self.members(spans)
        targets = self._targets(members)
        by_unit: dict[str, list[Evaluation]] = {}
        for row in evaluations:
            target = (
                ("session", row.session_id)
                if row.for_session
                else ("span", row.trace_id, row.span_id)
            )
            if unit := targets.get(target):
                by_unit.setdefault(unit, []).append(row)
        return [
            self._unit(unit, members[unit], by_unit.get(unit, ()), ambiguous)
            for unit in sorted(members)
        ]

    def _targets(self, members: Mapping[str, list[Span]]) -> dict[tuple, str]:
        """The one unit an evaluation target belongs to.

        A session whose spans belong to several units is not guessed: its input
        is absent in those units and stays visible as missing.
        """
        if not self.eval_inputs:
            return {}
        targets: dict[tuple, str] = {}
        sessions: dict[str, set[str]] = {}
        for unit, spans in members.items():
            for span in spans:
                targets[("span", *span.key)] = unit
                if self.unit != "span" and span.session_id:
                    sessions.setdefault(span.session_id, set()).add(unit)
        targets.update(
            (("session", session), next(iter(units)))
            for session, units in sessions.items()
            if len(units) == 1
        )
        return targets

    def _unit(self, unit, spans, evaluations, ambiguous) -> dict[str, Any]:
        values: dict[str, Value] = {}
        for item, read in self._readers:
            read_values = ((span, read(span)) for span in spans)
            values[item["alias"]] = reduce_values(
                item,
                [
                    (span_order(item, span), value)
                    for span, value in read_values
                    if observes(item, value)
                ],
            )
        facts = []
        for item in self.eval_inputs:
            rows = [
                row
                for row in evaluations
                if row.config_id == str(item["config_id"])
                and row.config_hash == (item["config_hash"] or "")
            ]
            values[item["alias"]] = reduce_values(
                item, [((row.created_at, row.id), eval_value(item, row)) for row in rows]
            )
            if self.weighted and rows:
                facts.append(self._sample(unit, spans, rows, ambiguous))
        start_ns = min(span.start_ns for span in spans)
        start = from_ns(start_ns)
        design = self._design(facts)
        if not self.cohort_key and design["sampling_stratum"]:
            cohort = design["sampling_stratum"]
        elif self._labels:
            cohort = _only((self._group(span) for span in spans), MIXED)
        elif self.cohort_key:
            cohort = _only(
                (_attribute_label(span, self.cohort_key) for span in spans), MIXED
            )
        else:
            cohort = ""
        if len(cohort.encode("utf-8", "replace")) > MAX_COHORT_BYTES:
            raise MetricCohortTooLong("Metric cohort key exceeds 2048 bytes")
        arrivals = [span.arrival_ns for span in spans]
        arrivals += [to_ns(row.updated_at) for row in evaluations]
        return {
            "unit_id": unit,
            "session_id": _only(span.session_id for span in spans),
            "user_id": _only({span.user_id for span in spans} - {""}),
            "cohort": cohort,
            "day": start.date(),
            "unit_start": start,
            "bucket_start": quarter(start),
            "last_arrival_ns": max(arrivals),
            "span_ended": all(span.ended for span in spans),
            "source_rows": len(spans),
            **self._evidence(values),
            **design,
        }

    def _group(self, span: Span) -> str:
        return json.dumps(
            [label(span) for label in self._labels],
            ensure_ascii=False,
            separators=(",", ":"),
        )

    def _evidence(self, values: dict[str, Value]) -> dict[str, dict]:
        """Reduced inputs by type; the conditions join as ``field_condition``."""
        maps: dict[str, dict] = {"input_values": {}, "inputs_bool": {}, "inputs_text": {}}
        for item in self.inputs:
            value = values[item["alias"]]
            kind = reduced_type(item) if "value_type" in item else "number"
            if kind == "number":
                maps["input_values"][item["alias"]] = (
                    None if value is None else float(value)
                )
            elif kind == "boolean":
                maps["inputs_bool"][item["alias"]] = (
                    None if value is None else int(bool(value))
                )
            else:
                maps["inputs_text"][item["alias"]] = value
        if self._conditions is not None:
            maps["input_values"]["field_condition"] = self._conditions.evaluate(values)
        return maps

    def _sample(self, unit, spans, rows, ambiguous) -> dict[str, Any]:
        """Sampling facts of one evaluator's rows, and whether they conflict."""
        expected = f"{self.unit}:{spans[0].span_id if self.unit == 'span' else unit}"
        shared = self.unit == "span" and (
            (spans[0].span_id, quarter(spans[0].start)) in ambiguous
        )
        lineages = [sampling.sampling_lineage(row.output_metadata) for row in rows]
        probabilities = {sampling.probability(lineage) for lineage in lineages}
        scopes = {sampling.sampling_scope(lineage) for lineage in lineages}
        strata = {sampling.sampling_field(lineage, "stratum") for lineage in lineages}
        invalid = (
            shared
            or len(probabilities) > 1
            or len(scopes) > 1
            or len(strata) > 1
            or any(
                not sampling.usable_probability(sampling.probability(lineage))
                or sampling.sampling_field(lineage, "sampling_unit") != self.unit
                or sampling.sampling_field(lineage, "sampling_unit_id") != expected
                or not sampling.sampling_scope(lineage)
                or not sampling.lineage_valid(
                    lineage, start=self.start, end=self.end, as_of=self.as_of
                )
                for lineage in lineages
            )
        )
        return {
            "probability": min(
                (value for value in probabilities if value is not None), default=None
            ),
            "scope": min(scopes),
            "stratum": min(strata),
            "mode": min(
                sampling.sampling_field(lineage, "membership_mode")
                for lineage in lineages
            ),
            "populations": {
                size
                for lineage in lineages
                if (size := sampling.population_size(lineage)) is not None
            },
            "invalid": invalid,
        }

    def _design(self, facts: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
        """The unit's one sampling design over all its evaluators."""
        if not self.weighted:
            return {
                "probability": 1.0,
                "invalid_probability": 0,
                "sampling_scope": "",
                "sampling_stratum": "",
                "sampling_design": "unweighted",
                "population_size": None,
            }

        def named(name: str) -> list[str]:
            return [fact[name] for fact in facts if fact[name]]

        probabilities = {
            fact["probability"] for fact in facts if fact["probability"] is not None
        }
        scopes, strata, modes = named("scope"), named("stratum"), named("mode")
        sizes = set().union(*(fact["populations"] for fact in facts))
        size = sizes.pop() if len(sizes) == 1 else 0
        return {
            "probability": min(probabilities, default=None),
            "invalid_probability": int(
                any(fact["invalid"] for fact in facts)
                or any(len(set(v)) > 1 for v in (probabilities, scopes, strata))
            ),
            "sampling_scope": scopes[0] if scopes else "",
            "sampling_stratum": strata[0] if strata else "",
            "sampling_design": modes[0]
            if modes and modes[0] in {"closed", "live"}
            else "",
            "population_size": size if size > 0 else None,
        }


def reject_mixed_scopes(units: Iterable[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """A window that holds more than one sampling scope is not pooled.

    Every scoped unit of such a window reports ``invalid_probability``. Live
    buckets keep the scope as a key instead and are rejected when read.
    """
    units = [dict(unit) for unit in units]
    if len({unit["sampling_scope"] for unit in units} - {""}) > 1:
        for unit in units:
            if unit["sampling_scope"]:
                unit["invalid_probability"] = 1
    return units


def aggregate_units(
    units: Iterable[Mapping[str, Any]], formula: Formula, *, rollup: str
) -> list[dict[str, Any]]:
    """Result rows of a frozen run, whose scope guard already ran."""
    from tracer.services.derived_metrics.parts import (
        LEGACY_SCOPE,
        combine_parts,
        stratum_parts,
    )

    return combine_parts(
        stratum_parts(units, formula, rollup=rollup, scope_column=LEGACY_SCOPE),
        formula,
        rollup=rollup,
    )


def definition_formula(definition) -> Formula:
    return compile_formula(
        definition.formula, [item["alias"] for item in definition.inputs]
    )


def result_rows(definition, run, result_id: UUID, rollup: str, rows) -> list[dict]:
    """``derived_metric_results`` rows of one rollup."""
    metric = definition.metric
    return [
        {
            **row,
            "org_id": metric.organization_id,
            "workspace_id": metric.workspace_id,
            "project_id": metric.project_id,
            "metric_id": metric.id,
            "metric_version": definition.version,
            "run_id": run.id,
            "result_id": result_id,
            "rollup": rollup,
            "window_start": run.window_start,
            "window_end": run.window_end,
            "as_of": run.as_of,
            "source_run_id": run.source_run_id or "",
            "definition_hash": definition.definition_hash,
            "sampling_scope": (run.source_manifest or {}).get("sampling_scope", ""),
        }
        for row in rows
    ]
