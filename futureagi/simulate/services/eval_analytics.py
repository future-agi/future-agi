"""Evaluation analytics graded exactly as run results grade each stored cell.

The eval summary, the KPI evaluation averages and the execution aggregate never
read a stored value to grade it. For each (call, binding) cell they ask the
run-results read model for its score, pass, fail and measured expressions, and
only count and average what those return.
"""

from __future__ import annotations

import json
from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

import structlog
from django.core.exceptions import EmptyResultSet
from django.db import connections
from django.db.models import (
    Avg,
    BooleanField,
    Count,
    DecimalField,
    ExpressionWrapper,
    F,
    Q,
    QuerySet,
    Sum,
    Value,
)
from django.db.models.fields.json import KeyTextTransform, KeyTransform
from django.db.models.functions import Cast, Round
from django.db.models.lookups import Exact, Regex

from simulate.models import CallExecution, SimulateEvalConfig
from simulate.services.run_results_v3_scoring import (
    LiveEval,
    live_eval_specs,
    resolve_eval_scoring_spec,
)
from simulate.utils.eval_summary import (
    INCONCLUSIVE_OUTPUT,
    NOT_APPLICABLE_OUTPUT,
    derive_kpi_output_type,
)

logger = structlog.get_logger(__name__)

PASS_FAIL = "Pass/Fail"
SCORE = "score"
CHOICES = "choices"
# The family each stored output_type spelling names, read trimmed and in any
# case. Only a key with no live config reads it; a live config's family comes
# from its template.
_OUTPUT_TYPES = {
    "pass/fail": PASS_FAIL,
    "pass_fail": PASS_FAIL,
    "score": SCORE,
    "percentage": SCORE,
    "choices": CHOICES,
    "deterministic": CHOICES,
}
# A KPI average is a mean times 100, so it never needs more than 3 whole digits.
KPI_DECIMAL: Any = DecimalField(max_digits=12, decimal_places=6)

# (stored key, live config or None, its scoring spec or None)
Binding = tuple[str, Any, Any]


def summary_family(template: Any) -> str:
    """The family a template's bindings report: Pass/Fail, score or choices.

    A set normalized output type decides it. Without one, the config output
    decides it the way the scoring spec reads that output: lowercased and not
    trimmed. Anything else is a score.
    """
    if getattr(template, "output_type_normalized", None):
        return str(derive_kpi_output_type(template))
    config = getattr(template, "config", None)
    output = str((config if isinstance(config, dict) else {}).get("output") or "")
    output = output.lower()
    if output == "pass/fail":
        return PASS_FAIL
    if output == "choices":
        return CHOICES
    return SCORE


def _normalize_output_type(value: Any) -> str | None:
    """The family a stored ``output_type`` names, or None when it names none."""
    if not isinstance(value, str):
        return None
    return _OUTPUT_TYPES.get(value.strip().lower())


def _label_text(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, str):
        return value
    if isinstance(value, bool):
        return "true" if value else "false"
    return json.dumps(value, ensure_ascii=False)


def selected_labels(output: Any) -> list[str]:
    """The labels a stored selection holds, for display only.

    A string is one label, trimmed of surrounding spaces and brackets. An array
    holds one label per element. An object holds its ``choices`` array, or its
    ``choice`` when it has no ``choices``. Labels keep their stored order and
    repeats; blank labels are left out, so an empty selection holds none.
    """
    if isinstance(output, str):
        values: list[Any] = [output.strip(" []")]
    elif isinstance(output, list):
        values = output
    elif isinstance(output, dict):
        if "choices" in output:
            choices = output["choices"]
            values = choices if isinstance(choices, list) else []
        else:
            values = [output.get("choice")]
    else:
        values = []
    labels = []
    for value in values:
        label = _label_text(value)
        if label is not None and label.strip():
            labels.append(label)
    return labels


@dataclass
class BindingFigures:
    """One binding's figures over a call set, as the read model grades them.

    ``present`` is reported only; it is never a denominator or a weight.
    ``graded`` counts the cells with a score, ``mean`` is their unrounded
    average and ``kpi_mean`` is that average times 100, rounded to 1 in SQL.
    For a binding with no live config, ``stored_families`` counts its measured
    cells by the family their stored ``output_type`` names, and
    ``unknown_types`` counts its cells whose stored ``output_type`` names none.
    """

    present: int = 0
    passed: int = 0
    failed: int = 0
    graded: int = 0
    score_sum: float | None = None
    mean: float | None = None
    kpi_mean: float | None = None
    not_applicable: int = 0
    inconclusive: int = 0
    stored_families: Counter[str] = field(default_factory=Counter)
    unknown_types: int = 0
    scores: list[float] = field(default_factory=list)
    labelled: int = 0
    label_cells: Counter[str] = field(default_factory=Counter)
    label_selections: Counter[str] = field(default_factory=Counter)


def _plain(calls: QuerySet) -> QuerySet:
    """The same calls with no ordering, related loading or prefetching."""
    return calls.prefetch_related(None).select_related(None).order_by()


def _cell_text(eval_id: str, key: str) -> KeyTextTransform:
    return KeyTextTransform(key, KeyTransform(eval_id, F("eval_outputs")))


def _live_binding(config: Any, spec: Any) -> LiveEval | None:
    if config is None:
        return None
    if spec is None:
        spec = resolve_eval_scoring_spec(config)
    return LiveEval(config, spec)


def binding_figures(
    calls: QuerySet,
    bindings: Sequence[Binding],
    *,
    scores: bool = False,
    labels: bool = False,
    stored_types: bool = False,
) -> list[BindingFigures]:
    """Each binding's figures over ``calls``, in one aggregate read.

    With ``scores`` the graded cells' scores are read once, for percentiles.
    With ``labels`` the outputs of measured cells are read once and passed
    through ``selected_labels``: ``label_cells`` counts the cells holding a
    label at least once, ``label_selections`` counts every occurrence. With
    ``stored_types`` the stored ``output_type`` of each binding with no live
    config is read in the same pass and named through ``_OUTPUT_TYPES``.
    """
    from simulate.services.run_results_v3_queries import cell_expressions

    figures = [BindingFigures() for _ in bindings]
    if not bindings:
        return figures
    calls = _plain(calls)
    aggregates: dict[str, Any] = {}
    reads: dict[str, Any] = {}
    for index, (eval_id, config, spec) in enumerate(bindings):
        score, passed_q, failed_q, measured_q = cell_expressions(
            eval_id, _live_binding(config, spec)
        )
        output_text = _cell_text(eval_id, "output")
        prefix = f"binding_{index}_"
        aggregates[prefix + "present"] = Count(
            "id", filter=Q(eval_outputs__has_key=eval_id)
        )
        aggregates[prefix + "passed"] = Count("id", filter=passed_q)
        aggregates[prefix + "failed"] = Count("id", filter=failed_q)
        aggregates[prefix + "graded"] = Count(score)
        aggregates[prefix + "sum"] = Sum(score)
        aggregates[prefix + "mean"] = Avg(score)
        # PostgreSQL rounds to a number of places only on numeric.
        aggregates[prefix + "kpi_mean"] = Round(
            Cast(Avg(score) * Value(100.0), KPI_DECIMAL), 1
        )
        aggregates[prefix + "not_applicable"] = Count(
            "id",
            filter=measured_q & Q(Exact(output_text, Value(NOT_APPLICABLE_OUTPUT))),
        )
        aggregates[prefix + "inconclusive"] = Count(
            "id",
            filter=measured_q & Q(Exact(output_text, Value(INCONCLUSIVE_OUTPUT))),
        )
        typed = stored_types and config is None
        if scores:
            reads[prefix + "score"] = score
        if labels or typed:
            reads[prefix + "measured"] = ExpressionWrapper(
                measured_q, output_field=BooleanField()
            )
        if labels:
            reads[prefix + "output"] = KeyTransform(
                "output", KeyTransform(eval_id, F("eval_outputs"))
            )
        if typed:
            reads[prefix + "output_type"] = _cell_text(eval_id, "output_type")

    values = calls.aggregate(**aggregates)
    for index, figure in enumerate(figures):
        prefix = f"binding_{index}_"
        figure.present = values[prefix + "present"] or 0
        figure.passed = values[prefix + "passed"] or 0
        figure.failed = values[prefix + "failed"] or 0
        figure.graded = values[prefix + "graded"] or 0
        figure.score_sum = values[prefix + "sum"]
        figure.mean = values[prefix + "mean"]
        figure.kpi_mean = values[prefix + "kpi_mean"]
        figure.not_applicable = values[prefix + "not_applicable"] or 0
        figure.inconclusive = values[prefix + "inconclusive"] or 0

    if not reads:
        return figures
    names = list(reads)
    rows = calls.order_by("created_at", "id").annotate(**reads).values_list(*names)
    for row in rows.iterator():
        read = dict(zip(names, row, strict=True))
        for index, figure in enumerate(figures):
            prefix = f"binding_{index}_"
            if scores and read[prefix + "score"] is not None:
                figure.scores.append(read[prefix + "score"])
            measured = read.get(prefix + "measured")
            # Absent or null: the cell stores no type, so nothing is named.
            stored = read.get(prefix + "output_type")
            if stored is not None:
                family = _normalize_output_type(stored)
                if family is None:
                    figure.unknown_types += 1
                elif measured:
                    figure.stored_families[family] += 1
            if not labels or not measured:
                continue
            selection = selected_labels(read[prefix + "output"])
            if selection:
                figure.labelled += 1
                figure.label_selections.update(selection)
                figure.label_cells.update(list(dict.fromkeys(selection)))
    return figures


def eval_keys(calls: QuerySet, live_evals: Mapping[str, Any]) -> list[str]:
    """The stored keys of ``calls`` that the KPI and the aggregate list.

    Keys are enumerated only from an object ``eval_outputs``, and a cell counts
    only when its value has an ``output`` key. A live config's key needs nothing
    more: its family comes from its template and its numbers from its binding.
    Any other key also needs a cell with an ``output_type`` key and must not be
    the id of a soft-deleted config. The keys only decide what is listed; every
    cell under a listed key is graded.
    """
    connection = connections[calls.db]
    quote = connection.ops.quote_name
    try:
        ids_sql, ids_params = _plain(calls).values("pk").query.sql_with_params()
    except EmptyResultSet:
        return []
    sql = (
        "SELECT entry.key, bool_or(entry.value ? 'output_type') "
        f"FROM {quote(CallExecution._meta.db_table)} call_row "
        "CROSS JOIN LATERAL jsonb_each("
        "CASE WHEN jsonb_typeof(call_row.eval_outputs) = 'object' "
        "THEN call_row.eval_outputs ELSE '{}'::jsonb END) AS entry(key, value) "
        f"WHERE call_row.id IN ({ids_sql}) "
        "AND entry.value ? 'output' "
        "AND NOT EXISTS ("
        f"SELECT 1 FROM {quote(SimulateEvalConfig._meta.db_table)} config_row "
        "WHERE config_row.id::text = entry.key AND config_row.deleted = true) "
        "GROUP BY entry.key ORDER BY entry.key"
    )  # noqa: S608 - table names from model meta; ids are bound
    with connection.cursor() as cursor:
        cursor.execute(sql, ids_params)
        rows = cursor.fetchall()
    return [key for key, typed in rows if key in live_evals or typed]


def binding_name(key: str, live_config: Any, calls: QuerySet) -> str:
    """The name a KPI or aggregate binding is listed under, never null or blank.

    The live config's name comes first, then the stored name of the latest call
    (by ``created_at``, then ``id``) whose cell under the key carries a
    non-blank one, then ``metric_<key>``.
    """
    configured = getattr(live_config, "name", None)
    if isinstance(configured, str) and configured.strip():
        return configured
    stored = _cell_text(key, "name")
    names = (
        _plain(calls)
        .annotate(stored_name=stored)
        .filter(Q(Regex(stored, Value(r"\S"))))
        .order_by("-created_at", "-id")
        .values_list("stored_name", flat=True)
    )
    for name in names.iterator():
        if isinstance(name, str) and name.strip():
            return name
    return f"metric_{key}"


def admitted_bindings(calls: QuerySet, live_evals: Mapping[str, Any]) -> list[Binding]:
    """The KPI and aggregate bindings: listed live configs, then config-less keys."""
    keys = eval_keys(calls, live_evals)
    listed = set(keys)
    bindings: list[Binding] = [
        (eval_id, live.config, live.spec)
        for eval_id, live in live_evals.items()
        if eval_id in listed
    ]
    bindings += [(key, None, None) for key in keys if key not in live_evals]
    return bindings


def _config_less_family(figure: BindingFigures) -> str:
    """The family of a key with no live config.

    Such a key has no template, so the stored types of its measured cells,
    named through ``_OUTPUT_TYPES``, are the only types it declares: choices
    when one names choices, else Pass/Fail when one names Pass/Fail, else score.
    """
    if figure.stored_families[CHOICES]:
        return CHOICES
    if figure.stored_families[PASS_FAIL]:
        return PASS_FAIL
    return SCORE


def kpi_eval_rows(execution: Any, calls: QuerySet) -> list[tuple[Any, ...]]:
    """The KPI evaluation rows both KPI views parse, one binding at a time.

    Each row is (key, name, family, average, label, count). A Pass/Fail or
    score binding has one row whose average is the mean times 100. A choices
    binding has an average row when a cell is graded and one row per label
    counting every selection, or one empty row when it has neither, so its
    chart stays listed.

    Only calls of the execution's own organization and workspace are read,
    whatever ``calls`` holds. Which of those count, soft-deleted calls
    included, is the caller's choice of manager.
    """
    run_test = execution.run_test
    calls = calls.filter(
        test_execution__run_test__organization_id=run_test.organization_id,
        test_execution__run_test__workspace_id=run_test.workspace_id,
    )
    live_evals = live_eval_specs(execution.run_test_id)
    bindings = admitted_bindings(calls, live_evals)
    figures = binding_figures(calls, bindings, labels=True, stored_types=True)
    rows: list[tuple[Any, ...]] = []
    for (key, config, _spec), figure in zip(bindings, figures, strict=True):
        name = binding_name(key, config, calls)
        if config is not None:
            family = summary_family(config.eval_template)
        else:
            family = _config_less_family(figure)
            if figure.unknown_types:
                # A stored type the table does not name decides nothing.
                logger.warning(
                    "unknown_eval_output_type",
                    eval_key=key,
                    unknown_cells=figure.unknown_types,
                )
        if family != CHOICES:
            rows.append((key, name, family, figure.kpi_mean, None, 0))
            continue
        if figure.graded:
            rows.append((key, name, CHOICES, figure.kpi_mean, None, 0))
        for label, count in figure.label_selections.items():
            rows.append((key, name, CHOICES, None, label, count))
        if not figure.graded and not figure.label_selections:
            rows.append((key, name, CHOICES, None, None, 0))
    return rows


def aggregate_eval_scores(
    calls: QuerySet, live_evals: Mapping[str, Any]
) -> dict[tuple[str, str], list[float]]:
    """Each graded binding's unrounded mean times 100, keyed by (key, name).

    A binding with no graded cell is left out, so it never adds a field.
    """
    bindings = admitted_bindings(calls, live_evals)
    figures = binding_figures(calls, bindings)
    return {
        (key, binding_name(key, config, calls)): [figure.mean * 100]
        for (key, config, _spec), figure in zip(bindings, figures, strict=True)
        if figure.graded and figure.mean is not None
    }
