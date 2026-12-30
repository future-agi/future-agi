"""Conversation and span fields, recomputed from telemetry or read as committed.

The writer supplies a finite candidate set. Unit membership is not a time
window: a conversation is every live span that carries one of its ids, whenever
it started. ``start``/``end`` below validate sampling coverage only.

Normalized field_spec consumed here: optional inputs (typed descriptors),
conditions (after-reduction comparisons), and value_alias. B05 owns wire parsing;
this module also accepts the legacy definition.inputs/formula recipe unchanged.
"""

from __future__ import annotations

import math
from collections.abc import Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any
from uuid import UUID

from tracer.services.derived_metrics.formula import (
    Formula,
    FormulaError,
    compile_formula,
)
from tracer.services.derived_metrics.queries import Scope, UnitCompiler
from tracer.services.derived_metrics.sources import (
    SESSION_REMAP,
    USER_REMAP,
    EvaluationSource,
    Span,
    aliases,
    canonical_ids,
    chunks,
    known_id,
    read_spans,
    resolve_spans,
    spans_in_window,
    spans_of_sessions,
)
from tracer.services.derived_metrics.storage import (
    FIELD_VALUES,
    from_ns,
    quarter,
    to_ns,
    utc,
)
from tracer.services.derived_metrics.typed_fields import reduced_type, value_column

if TYPE_CHECKING:
    from tracer.services.derived_metrics.publication import MetricStore

MAX_UNIT_IDS = 1000
# Spans one capture batch may hold. A longer conversation is a batch of its own.
CAPTURE_SPANS = 50_000
EPOCH = from_ns(0)
METRIC_KINDS = frozenset(
    {"share", "count", "average", "total", "unique_count", "percentile", "custom"}
)


def metric_value_type(kind: str, source_type: str) -> str:
    """The per-unit value type a metric kind stores, from its reduced source type.

    Share and Count store yes/no (counts / doesn't count); Average, Total and
    Percentile need a number; Custom formulas are numeric; Unique count keeps the
    source type, whose sketch math belongs to the bucket readers.
    """
    if kind not in METRIC_KINDS:
        raise FormulaError("Unsupported metric kind.")
    if kind in {"share", "count"}:
        return "boolean"
    if kind in {"average", "total", "percentile"}:
        if source_type != "number":
            raise FormulaError("This metric requires a numeric reduced source.")
        return "number"
    if kind == "unique_count":
        value_column(source_type)  # validates the source type
        return source_type
    return "number"


@dataclass(frozen=True)
class FieldRecipe:
    """One metric version's field: what snapshot_select reads and how it combines."""

    source: SimpleNamespace
    formula: Formula | None
    kind: str
    value_type: str
    value_alias: str

    @property
    def value_column(self) -> str:
        return value_column(self.value_type)

    @property
    def required_inputs(self) -> tuple[dict, ...]:
        """Source descriptors whose absence makes the unit's value No value."""
        if self.formula is None:
            names = {self.value_alias}
        else:
            names = set(self.formula.required)
            if "field_condition" in names:
                names.discard("field_condition")
                for condition in self.source.field_spec.get("conditions", []):
                    names.add(condition["alias"])
                    if condition.get("right_alias"):
                        names.add(condition["right_alias"])
        return tuple(item for item in self.source.inputs if item["alias"] in names)


def field_recipe(definition) -> FieldRecipe:
    """Normalize a version (sentence kinds or legacy custom) into a FieldRecipe.

    Typed text and yes/no conditions compile to the numeric 0/1 indicator
    ``field_condition`` before the existing numeric formula compiler runs; text is
    never coerced to numbers and legacy custom formulas compile unchanged.
    """
    spec = dict(getattr(definition, "field_spec", {}) or {})
    inputs = spec.get("inputs") or definition.inputs
    kind = getattr(definition, "kind", "custom")
    if kind not in METRIC_KINDS:
        raise FormulaError("Unsupported metric kind.")
    alias = spec.get("value_alias", inputs[0]["alias"])
    types = {item["alias"]: reduced_type(item) for item in inputs}
    if alias not in types:
        raise FormulaError("Unknown field value alias.")
    value_type = metric_value_type(kind, types[alias])
    if kind in {"share", "count"}:
        if not spec.get("conditions"):
            if types[alias] != "boolean":
                raise FormulaError(
                    "Share/Count requires a boolean field or typed conditions."
                )
            spec["conditions"] = [{"alias": alias, "operator": "eq", "value": True}]
        formula_text = (
            "mean(field_condition > 0)"
            if kind == "share"
            else "count_if(field_condition > 0)"
        )
    elif kind in {"average", "total", "percentile"}:
        formula_text = f"{'sum' if kind == 'total' else 'mean'}({alias})"
    elif kind == "unique_count":
        formula_text = None
    else:
        formula_text = definition.formula
    numeric_aliases = [
        item["alias"]
        for item in inputs
        if reduced_type(item) == "number" or "value_type" not in item
    ]
    if spec.get("conditions"):
        numeric_aliases.append("field_condition")
    formula = compile_formula(formula_text, numeric_aliases) if formula_text else None
    source = SimpleNamespace(
        inputs=inputs,
        formula=formula_text,
        selection_unit="span"
        if getattr(definition, "level", "conversation") == "span"
        else "session",
        weighting=getattr(definition, "weighting", "none"),
        cohort_key=getattr(definition, "cohort_key", ""),
        group_dims=getattr(definition, "group_dims", ()),
        field_spec=spec,
    )
    return FieldRecipe(source, formula, kind, value_type, alias)


def _ids(unit_ids) -> tuple[str, ...]:
    ids = tuple(dict.fromkeys(str(UUID(str(value))) for value in unit_ids))
    if not ids or len(ids) > MAX_UNIT_IDS:
        raise ValueError(f"Use 1–{MAX_UNIT_IDS} conversation ids per source statement.")
    return ids


def committed_unit_values(
    store: MetricStore,
    scope: Scope,
    field_id: UUID,
    field_version: int,
    unit_ids,
    manifest,
    *,
    include_deleted: bool = True,
) -> list[dict[str, Any]]:
    """Current conversation rows through one checkpoint plus exact allowed deltas.

    The caller proves visibility, pins/revocation and retention. This never reads
    a project head or infers a commit from a number.
    """
    from tracer.services.derived_metrics.bounded_reads import read_committed

    if manifest is None:
        raise ValueError("A pinned committed manifest is required for stored reads.")
    return read_committed(
        store,
        FIELD_VALUES,
        manifest,
        org_id=scope.organization,
        project_id=scope.project,
        key_in={
            "field_id": (field_id,),
            "field_version": (int(field_version),),
            "level": ("conversation",),
            "unit_id": _ids(unit_ids)[: MAX_UNIT_IDS - 3],
        },
        where="workspace_id = %(field_workspace)s"
        + ("" if include_deleted else " AND row_deleted = 0"),
        params={"field_workspace": str(scope.workspace)},
    )


# -- one field row -----------------------------------------------------------

_VALUE_COLUMNS = ("value_bool", "value_number", "value_text")
_EVIDENCE = {"number": "input_values", "boolean": "inputs_bool", "text": "inputs_text"}
_NO_DESIGN = {
    "probability": None,
    "invalid_probability": 0,
    "sampling_scope": "",
    "sampling_stratum": "",
    "sampling_design": "",
    "population_size": None,
}


def _finite(value: float | None) -> float | None:
    return value if value is not None and math.isfinite(value) else None


def _outcome(
    recipe: FieldRecipe, evidence: Mapping[str, Any]
) -> tuple[Any, float | None, float | None, str]:
    """``(value, n, d, reason)`` of a settled unit; no reason means ``ok``."""
    inputs = evidence["input_values"]
    formula = recipe.formula
    if formula is None:
        n = d = None
        value = evidence[_EVIDENCE[recipe.value_type]].get(recipe.value_alias)
        missing, complete, zero = value is None, value is not None, False
    else:
        missing = formula.missing(inputs)
        n, d, complete = formula.parts(inputs)
        ratio = formula.kind in {"mean", "ratio"}
        zero = ratio and d == 0
        value = None
        if n is not None and not (ratio and not d):
            value = n / d if ratio else n
        if recipe.value_type == "boolean" and n is not None:
            value = int(n != 0)
    if evidence["invalid_probability"]:
        return None, n, d, "invalid_probability"
    if missing:
        # The reason names the input that is actually required: an absent span
        # attribute is attribute_absent, an absent evaluation not_evaluated.
        unevaluated = any(
            item["source"] == "eval"
            and evidence[_EVIDENCE[reduced_type(item)]].get(item["alias"]) is None
            for item in recipe.required_inputs
        )
        return None, n, d, "not_evaluated" if unevaluated else "attribute_absent"
    if zero:
        return None, n, d, "zero_denominator"
    if not complete or (recipe.value_type == "number" and _finite(value) is None):
        return None, n, d, "non_finite"
    return value, n, d, ""


def unit_result(recipe: FieldRecipe, evidence: Mapping[str, Any]) -> dict[str, Any]:
    """The stored value columns and status of a settled unit."""
    value, _, _, reason = _outcome(recipe, evidence)
    result: dict[str, Any] = {
        "status": "no_value" if reason else "ok",
        "no_value_reason": reason,
        **dict.fromkeys(_VALUE_COLUMNS),
    }
    if not reason:
        result[recipe.value_column] = value
    return result


def field_row(
    recipe: FieldRecipe,
    evidence: Mapping[str, Any] | None,
    *,
    level: str,
    unit_id: str,
    unit_start: datetime,
    last_arrival_ns: int,
    due_at: datetime,
    as_of: datetime,
    user_id: str = "",
) -> dict[str, Any]:
    """A ``metric_field_values`` row without its publication stamp.

    Without evidence the unit has no member under this definition: the row is a
    tombstone that keeps the unit's anchor, so its former bucket is replaced.
    An open unit carries its evidence but no value.
    """
    row: dict[str, Any] = {
        "level": level,
        "unit_id": unit_id,
        "session_id": unit_id,
        "user_id": user_id,
        "unit_start": unit_start,
        "bucket_start": quarter(unit_start),
        "last_arrival_ns": last_arrival_ns,
        "settled_at": None,
        "status": "no_value",
        "no_value_reason": "",
        **dict.fromkeys(_VALUE_COLUMNS),
        "part_n": None,
        "part_d": None,
        "group_key": "",
        "row_deleted": int(evidence is None),
        "source_rows": 0,
    }
    evidence = evidence or {**_NO_DESIGN, "session_id": "", "cohort": ""}
    row.update(
        inputs=evidence.get("input_values", {}),
        inputs_bool=evidence.get("inputs_bool", {}),
        inputs_text=evidence.get("inputs_text", {}),
        sample_probability=evidence["probability"],
        **{name: evidence[name] for name in _NO_DESIGN if name != "probability"},
    )
    if row["row_deleted"]:
        return row
    value, n, d, reason = _outcome(recipe, evidence)
    row.update(
        session_id=evidence["session_id"] or unit_id,
        group_key=evidence["cohort"],
        source_rows=evidence["source_rows"],
        part_n=_finite(n),
        part_d=_finite(d),
    )
    if utc(due_at) > utc(as_of):
        row["status"] = "open"
        return row
    row.update(
        status="no_value" if reason else "ok",
        no_value_reason=reason,
        settled_at=due_at,
    )
    if not reason:
        row[recipe.value_column] = value
    return row


# -- conversations -----------------------------------------------------------


@dataclass(frozen=True)
class SourceMember:
    """The membership of one live span, as a dependency row stores it."""

    trace_id: str
    span_id: str
    raw_session_id: str
    canonical_session_id: str
    raw_user_id: str
    canonical_user_id: str
    unit_start: datetime

    @classmethod
    def of(cls, span: Span) -> SourceMember:
        return cls(
            span.trace_id,
            span.span_id,
            span.raw_session_id,
            span.session_id,
            span.raw_user_id,
            span.user_id,
            span.start,
        )


@dataclass(frozen=True)
class _Conversation:
    """Facts of a conversation's live spans, whatever a definition filters."""

    anchor: datetime
    arrival_ns: int
    user_id: str


class ConversationCapture:
    """One batch of conversations, read once for every definition.

    ``requested`` may hold ids a remap has retired: each is computed under its
    canonical id, and gets a tombstone of its own if it still has a live row.
    """

    def __init__(
        self,
        store: MetricStore,
        scope: Scope,
        requested: Iterable[str],
        definitions: Sequence[Any],
        *,
        start: datetime,
        end: datetime,
        as_of: datetime,
        settle_minutes: int,
    ):
        if type(settle_minutes) is not int or not 0 <= settle_minutes <= 10080:
            raise ValueError("Invalid settle interval.")
        self.store, self.scope, self.as_of = store, scope, utc(as_of)
        self.settle = timedelta(minutes=settle_minutes)
        self.requested = tuple(dict.fromkeys(requested))
        self.canonical = canonical_ids(store, SESSION_REMAP, self.requested)
        self.units = tuple(sorted(set(self.canonical.values())))
        self.recipes = {d.id: _conversation_recipe(d) for d in definitions}
        self.compilers = {
            d.id: UnitCompiler(
                self.recipes[d.id].source,
                scope,
                start=start,
                end=end,
                as_of=as_of,
                filters=getattr(d, "filters", ()) or (),
            )
            for d in definitions
        }
        compilers = self.compilers.values()
        attributes = {key for c in compilers for key in c.attributes}
        self.spans: dict[tuple[str, str], Span] = {}
        for page in spans_of_sessions(
            store, scope, self.units, attributes=sorted(attributes)
        ):
            self.spans.update((span.key, span) for span in page)
        self.conversations = self._authority()
        configs = {config for c in compilers for config in c.config_ids}
        self.evaluations = (
            EvaluationSource(store, config_ids=configs, as_of=as_of).of(
                self.spans, self.conversations
            )
            if configs and self.spans
            else []
        )

    def _authority(self) -> dict[str, _Conversation]:
        members: dict[str, list[Span]] = {}
        for span in self.spans.values():
            members.setdefault(span.session_id, []).append(span)
        result = {}
        for unit, spans in members.items():
            users = {span.user_id for span in spans} - {""}
            result[unit] = _Conversation(
                from_ns(min(span.start_ns for span in spans)),
                max(span.arrival_ns for span in spans),
                users.pop() if len(users) == 1 else "",
            )
        return result

    @property
    def members(self) -> tuple[SourceMember, ...]:
        return tuple(SourceMember.of(span) for span in self.spans.values())

    def rows(
        self,
        definition,
        *,
        previous: Mapping[str, Mapping[str, Any]],
        arrival_floor: Mapping[str, int],
    ) -> list[dict[str, Any]]:
        """This definition's row of every conversation.

        ``previous`` are the committed rows by unit id; their anchor dates a
        conversation that has no span left. ``arrival_floor`` is the last
        arrival already committed: a deleted latest span can lower what the live
        spans show, and a unit must never settle early because of it.
        """
        recipe = self.recipes[definition.id]
        evidence = {
            unit["unit_id"]: unit
            for unit in self.compilers[definition.id].units(
                self.spans.values(), self.evaluations
            )
        }
        retired = [
            raw
            for raw, unit in self.canonical.items()
            if raw != unit and raw in previous and not previous[raw]["row_deleted"]
        ]
        rows = []
        for unit in (*self.units, *retired):
            live = self.conversations.get(unit)
            old = previous.get(unit)
            arrival = max(live.arrival_ns if live else 0, arrival_floor.get(unit, 0))
            found = evidence.get(unit)
            if found is not None:
                arrival = max(arrival, found["last_arrival_ns"])
            rows.append(
                field_row(
                    recipe,
                    found,
                    level="conversation",
                    unit_id=unit,
                    unit_start=live.anchor
                    if live
                    else (old["unit_start"] if old else EPOCH),
                    last_arrival_ns=arrival,
                    due_at=from_ns(arrival) + self.settle,
                    as_of=self.as_of,
                    user_id=live.user_id if live else "",
                )
            )
        return rows


def _conversation_recipe(definition) -> FieldRecipe:
    from tracer.services.derived_metrics.spec import require_computable

    if getattr(definition, "level", "conversation") not in {"conversation", "user"}:
        raise FormulaError("Only conversation-backed metric fields are enabled.")
    require_computable(
        SimpleNamespace(
            selection_unit=getattr(definition, "selection_unit", "session"),
            level=getattr(definition, "level", "conversation"),
            kind=getattr(definition, "kind", "custom"),
            user_rule=getattr(definition, "user_rule", ""),
        )
    )
    return field_recipe(definition)


def capture_batches(
    store: MetricStore, scope: Scope, unit_ids: Iterable[str], *, max_units: int = 500
) -> Iterator[tuple[str, ...]]:
    """Split conversations so that one batch holds a bounded number of spans."""
    ids = sorted(set(unit_ids))
    for part in chunks(ids, max_units):
        groups = aliases(store, SESSION_REMAP, part)
        owner = {alias: unit for unit, group in groups.items() for alias in group}
        names = sorted(set(part) | set(owner))
        sizes: dict[str, int] = {}
        for session, count in store.execute(
            "SELECT trace_session_id, count() FROM spans "
            "WHERE project_id = %(batch_project)s AND trace_session_id IN %(batch_ids)s "
            "GROUP BY trace_session_id",
            {"batch_project": str(scope.project), "batch_ids": tuple(names)},
        ):
            unit = owner.get(session, session)
            sizes[unit] = sizes.get(unit, 0) + int(count)
        batch: list[str] = []
        held = 0
        for unit in part:
            size = sizes.get(owner.get(unit, unit), 0)
            if batch and held + size > CAPTURE_SPANS:
                yield tuple(batch)
                batch, held = [], 0
            batch.append(unit)
            held += size
        if batch:
            yield tuple(batch)


# -- one window, outside the refresh engine ----------------------------------

# The span column that names each grouped selection unit, and its id remap.
_UNIT_SOURCES = {
    "session": ("trace_session_id", SESSION_REMAP),
    "user": ("end_user_id", USER_REMAP),
}


def _window_batches(store, compiler) -> Iterator[tuple[str, ...]]:
    """Units with a matching span in the window, by canonical id.

    A batch's window spans stay within CAPTURE_SPANS; a larger unit is alone.
    """
    column, remap = _UNIT_SOURCES[compiler.unit]
    where, params = compiler.filter_sql("window_filter")
    counts = store.execute(
        f"SELECT {column}, count() FROM spans WHERE project_id = %(window_project)s "
        "AND org_id IN %(window_orgs)s "
        "AND start_ns >= %(window_from)s AND start_ns < %(window_until)s "
        + (f"AND {where} " if where else "")
        + f"GROUP BY {column}",
        {
            **params,
            "window_project": str(compiler.scope.project),
            "window_orgs": (str(compiler.scope.organization), ""),
            "window_from": to_ns(compiler.start),
            "window_until": to_ns(compiler.end),
        },
    )
    canonical = canonical_ids(store, remap, (raw for raw, _ in counts))
    sizes: dict[str, int] = {}
    for raw, count in counts:
        if unit := canonical.get(known_id(raw)):
            sizes[unit] = sizes.get(unit, 0) + int(count)
    batch: list[str] = []
    held = 0
    for unit in sorted(sizes):
        if batch and (held + sizes[unit] > CAPTURE_SPANS or len(batch) == MAX_UNIT_IDS):
            yield tuple(batch)
            batch, held = [], 0
        batch.append(unit)
        held += sizes[unit]
    if batch:
        yield tuple(batch)


def window_units(
    store: MetricStore,
    compiler: UnitCompiler,
    *,
    whole_units: bool,
    source_run_id: str = "",
) -> Iterator[list[dict[str, Any]]]:
    """Evidence of the units of the compiler's window, in complete batches.

    A unit is made of its matching spans that start in the window, or, with
    ``whole_units``, of all of them whenever they started.
    """
    evaluations = (
        EvaluationSource(
            store,
            config_ids=compiler.config_ids,
            as_of=compiler.as_of,
            source_run_id=source_run_id,
        )
        if compiler.config_ids
        else None
    )
    start, end = compiler.start, compiler.end
    if compiler.unit == "span":
        where, params = compiler.filter_sql("window_filter")
        ambiguous = (
            ambiguous_span_ids(store, compiler, start, end, whole_window=True)
            if compiler.needs_sampling_context
            else frozenset()
        )
        for page in spans_in_window(
            store,
            compiler.scope,
            start,
            end,
            attributes=compiler.attributes,
            where=where,
            params=params,
        ):
            scores = evaluations.of([s.key for s in page], ()) if evaluations else ()
            yield compiler.units(page, scores, ambiguous=ambiguous)
        return
    column, remap = _UNIT_SOURCES[compiler.unit]
    for batch in _window_batches(store, compiler):
        names = {name for group in aliases(store, remap, batch).values() for name in group}
        spans: list[Span] = []
        for part in chunks(sorted(names.union(batch))):
            for page in read_spans(
                store,
                compiler.scope,
                f"{column} IN %(window_units)s"
                + (
                    ""
                    if whole_units
                    else " AND start_ns >= %(window_from)s AND start_ns < %(window_until)s"
                ),
                {
                    "window_units": part,
                    "window_from": to_ns(start),
                    "window_until": to_ns(end),
                },
                attributes=compiler.attributes,
            ):
                spans.extend(resolve_spans(store, page))
        scores = (
            evaluations.of([s.key for s in spans], {s.session_id for s in spans})
            if evaluations
            else ()
        )
        yield compiler.units(spans, scores)


# -- spans -------------------------------------------------------------------


def ambiguous_span_ids(
    store: MetricStore,
    compiler: UnitCompiler,
    start: datetime,
    end: datetime,
    *,
    whole_window: bool = False,
) -> set[tuple[str, datetime]]:
    """``(span id, quarter)`` pairs that name spans of more than one trace.

    A sampled span is identified by its span id alone, so its sample cannot be
    attributed when two traces use that id in one quarter, or, with
    ``whole_window``, anywhere in the window.
    """
    where, params = compiler.filter_sql("ambiguous")
    rows = store.execute(
        "SELECT span_id, start_ns, trace_id FROM spans "
        "WHERE project_id = %(ambiguous_project)s "
        "AND start_ns >= %(ambiguous_from)s AND start_ns < %(ambiguous_until)s "
        + (f"AND {where} " if where else "")
        + "AND span_id IN (SELECT span_id FROM spans "
        "WHERE project_id = %(ambiguous_project)s "
        "AND start_ns >= %(ambiguous_from)s AND start_ns < %(ambiguous_until)s "
        "GROUP BY span_id HAVING min(trace_id) != max(trace_id))",
        {
            **params,
            "ambiguous_project": str(compiler.scope.project),
            "ambiguous_from": to_ns(start),
            "ambiguous_until": to_ns(end),
        },
    )
    # The subquery only narrows the read; the saved filters decide what counts.
    traces: dict[Any, set[str]] = {}
    keys = set()
    for span_id, start_ns, trace_id in rows:
        key = (span_id, quarter(from_ns(start_ns)))
        keys.add(key)
        traces.setdefault(span_id if whole_window else key, set()).add(trace_id)
    return {
        key for key in keys if len(traces[key[0] if whole_window else key]) > 1
    }


def span_compiler(definition, scope: Scope, *, start, end, as_of) -> UnitCompiler:
    from tracer.services.derived_metrics.spec import require_computable

    require_computable(definition)
    if definition.level != "span":
        raise ValueError("span totals require a span definition")
    return UnitCompiler(
        field_recipe(definition).source,
        scope,
        start=start,
        end=end,
        as_of=as_of,
        filters=definition.filters or (),
    )


def span_field_pages(
    store: MetricStore, definition, scope: Scope, *, start, end, as_of
) -> Iterator[list[dict[str, Any]]]:
    """Field rows of every live span that starts in ``[start, end)``.

    A span settles only once it has ended.
    """
    compiler = span_compiler(definition, scope, start=start, end=end, as_of=as_of)
    recipe = field_recipe(definition)
    ambiguous = (
        ambiguous_span_ids(store, compiler, start, end)
        if compiler.needs_sampling_context
        else set()
    )
    evaluations = (
        EvaluationSource(store, config_ids=compiler.config_ids, as_of=as_of)
        if compiler.config_ids
        else None
    )
    where, params = compiler.filter_sql("span_filter")
    for page in spans_in_window(
        store,
        scope,
        start,
        end,
        attributes=compiler.attributes,
        where=where,
        params=params,
    ):
        scores = evaluations.of([span.key for span in page], ()) if evaluations else ()
        yield [
            field_row(
                recipe,
                unit,
                level="span",
                unit_id=unit["unit_id"],
                unit_start=unit["unit_start"],
                last_arrival_ns=unit["last_arrival_ns"],
                due_at=from_ns(unit["last_arrival_ns"])
                if unit["span_ended"]
                else utc(as_of) + timedelta(seconds=1),
                as_of=as_of,
                user_id=unit["user_id"],
            )
            for unit in compiler.units(page, scores, ambiguous=ambiguous)
        ]
