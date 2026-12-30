"""Mergeable, uncorrected sufficient statistics for the numeric metric compiler.

Parts are additive across disjoint unit batches and time buckets. Merge them by
(requested group, scope, stratum) BEFORE closed-sample corrections or support
checks. Overlapping reruns must first select the one committed row per unit (or
one replacement per bucket); these functions never sum revision history.

Everything here is a pure function of rows already read from TrajectDB. A *unit*
is a mapping with ``unit_id``, ``session_id``, ``user_id``, ``cohort``, ``day``,
``input_values``, ``probability``, ``invalid_probability``, ``sampling_scope``,
``sampling_stratum``, ``sampling_design`` and ``population_size``; a *part* is a
mapping with ``group_key``, ``scope_key``, ``stratum_key`` and the statistics of
``storage.BUCKET_STAT_SCHEMA``.
"""

from __future__ import annotations

import math
from collections.abc import Callable, Iterable, Mapping, Sequence
from typing import Any

from tracer.services.derived_metrics.formula import Formula
from tracer.services.derived_metrics.sketch_serialization import (
    merge_quantile,
    merge_unique,
    sketch_columns,
)
from tracer.services.derived_metrics.storage import BUCKET_STAT_SCHEMA, SKETCH_COLUMNS
from tracer.services.derived_metrics.support import (
    SUPPORT_REDUCERS,
    exact_sum,
    support_failure,
    support_statistics,
)
from tracer.services.derived_metrics.uncertainty import uncertainty

Part = dict[str, Any]

# Scalar readers deliberately do not carry sketch states (DCM4).
SCALAR_PART_COLUMNS = tuple(
    name for name, _ in BUCKET_STAT_SCHEMA if name not in SKETCH_COLUMNS
)
_KINDS = dict(BUCKET_STAT_SCHEMA)
# Frozen runs already folded a second sampling scope into invalid_probability
# (queries.reject_mixed_scopes), so their parts carry no scope key.
LEGACY_SCOPE = None

ROLLUP_GROUPS: dict[str, Callable[[Mapping[str, Any]], str]] = {
    "overall": lambda unit: "",
    "session": lambda unit: unit["session_id"],
    "user": lambda unit: unit["user_id"],
    "cohort": lambda unit: unit["cohort"],
    "day": lambda unit: str(unit["day"]),
}


def rollup_group(rollup: str) -> Callable[[Mapping[str, Any]], str]:
    """The group key of a unit. Session and user rollups skip an empty one."""
    return ROLLUP_GROUPS[rollup]


def field_rows_as_units(rows: Iterable[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """Committed metric_field_values rows in the unit shape stratum_parts reads.

    ``rows`` must already be ONE logical current row per unit from a pinned
    manifest or the writer's staged overlay. Only settled, live units count: open
    units are not "Doesn't count" and tombstones contribute nothing. Unit
    evidence, not the stored value, feeds the estimator, so custom formulas
    combine parts and never average values.
    """
    return [
        {
            "unit_id": row["unit_id"],
            "session_id": row["session_id"],
            "user_id": row["user_id"],
            "cohort": row["group_key"],
            "day": row["unit_start"].date(),
            "bucket_start": row["bucket_start"],
            "input_values": row["inputs"],
            "probability": row["sample_probability"],
            "invalid_probability": row["invalid_probability"],
            "sampling_scope": row["sampling_scope"],
            "sampling_stratum": row["sampling_stratum"],
            "sampling_design": row["sampling_design"],
            "population_size": row["population_size"],
            "status": row["status"],
            "value_bool": row["value_bool"],
            "value_number": row["value_number"],
            "value_text": row["value_text"],
        }
        for row in rows
        if not row["row_deleted"] and row["status"] != "open"
    ]


def _extrema(prefix: str, values: Sequence[Any], default: Any) -> dict[str, Any]:
    return {
        f"{prefix}_min": min(values, default=default),
        f"{prefix}_max": max(values, default=default),
    }


def _statistics(
    units: Sequence[Mapping[str, Any]], formula: Formula, scope: str
) -> Part:
    """The uncorrected moments of one (group, scope, stratum) cell."""
    ratio_kind = formula.kind not in {"sum", "count_if"}
    counted: list[tuple[float, float, float | None, float, Mapping[str, Any]]] = []
    supporting: list[tuple[float, float]] = []
    sampled_probabilities: list[float] = []
    missing = invalid = disqualified = support_invalid = 0
    for unit in units:
        p = unit["probability"]
        design = unit["sampling_design"]
        bad = unit["invalid_probability"] != 0
        n, d, complete = formula.parts(unit["input_values"])
        missing += not complete
        invalid += bad
        usable = p is not None and math.isfinite(p) and 0 < p <= 1
        disqualified += bad or p != 1 or design not in {"closed", "live"}
        support_invalid += (
            bad or not usable or design not in {"closed", "live", "unweighted"}
        )
        known_sampled = (
            not bad and design in {"closed", "live"} and usable and p < 1
        )
        if known_sampled:
            sampled_probabilities.append(p)
        if not complete or bad:
            continue
        # A zero probability has no finite weight; support_invalid reports it.
        weight = 0.0 if p is None else (1 / p if p else math.inf)
        counted.append((n, d, p, weight, unit))
        if known_sampled or design == "unweighted":
            supporting.append((n, d))
    part: Part = {
        "unit_count": len(units),
        "valid_count": len(counted),
        "missing_count": missing,
        "invalid_count": invalid,
        "population_missing": sum(
            1 for *_, unit in counted if unit["population_size"] is None
        ),
        "non_binary": sum(
            1
            for n, d, *_ in counted
            if not (n in (0, 1) and d in (0, 1) and n <= d)
        ),
        "sampled": sum(1 for _, _, p, *_ in counted if p is not None and p < 1),
        "known_sampled": len(sampled_probabilities),
        "census_disqualifiers": disqualified,
        "support_invalid": support_invalid,
        "nonempty_scope_count": len(units) if scope else 0,
        "weighted_n": exact_sum(n * w for n, _, p, w, _ in counted if p),
        "weighted_d": exact_sum(d * w for _, d, p, w, _ in counted if p)
        if ratio_kind
        else 0.0,
        "sum_w": exact_sum(w for *_, w, _ in counted),
        "sum_w2": exact_sum(w * w for *_, w, _ in counted),
        "scope_min": scope,
        "scope_max": scope,
        **_extrema("p", [p for _, _, p, *_ in counted if p is not None], 0.0),
        **_extrema(
            "population",
            [
                float(unit["population_size"])
                for *_, unit in counted
                if unit["population_size"] is not None
            ],
            0.0,
        ),
        **_extrema("support_p", sampled_probabilities, 0.0),
        **_extrema("design", [unit["sampling_design"] for *_, unit in counted], ""),
        **_extrema("raw_design", [unit["sampling_design"] for unit in units], ""),
        **support_statistics(supporting),
    }
    for name, left, right in (("yy", 0, 0), ("xy", 0, 1), ("xx", 1, 1)):
        products = [
            (row[2], row[3] * row[3] * row[left] * row[right]) for row in counted
        ]
        part[f"b_{name}"] = exact_sum(value for _, value in products)
        part[f"c_{name}"] = exact_sum(
            (1 - (1 if p is None else p)) * value for p, value in products
        )
    return part


def stratum_parts(
    units: Iterable[Mapping[str, Any]],
    formula: Formula,
    *,
    rollup: str = "overall",
    scope_column: str | None = "sampling_scope",
    bucketed: bool = False,
    sketch_value: str | None = None,
    sketch_kind: str | None = None,
) -> list[Part]:
    """One uncorrected part per [bucket,] group, scope and stratum.

    ``scope_column`` keys the closed moments by sampling scope as well as
    stratum, so two independent scopes that share a stratum label are never
    pooled and a later read window can reject them (live buckets).
    ``LEGACY_SCOPE`` is only for units whose window guard already ran upstream.
    ``bucketed`` adds the ``bucket_start`` key for per-15-minute parts.
    """
    if scope_column not in {"sampling_scope", LEGACY_SCOPE}:
        raise ValueError("Unsupported sampling scope column.")
    if sketch_value not in {None, "value_number", "value_text", "value_bool"}:
        raise ValueError("Unsupported sketch value column.")
    if sketch_kind not in {None, "unique_count", "percentile"}:
        raise ValueError("Unsupported sketch kind.")
    group = rollup_group(rollup)
    cells: dict[tuple, list[Mapping[str, Any]]] = {}
    for unit in units:
        scope = unit[scope_column] if scope_column else ""
        key = (group(unit), scope, unit["sampling_stratum"])
        cells.setdefault(
            (unit["bucket_start"], *key) if bucketed else key, []
        ).append(unit)
    parts = []
    for key in sorted(cells):
        members = cells[key]
        part: Part = {"bucket_start": key[0]} if bucketed else {}
        part.update(zip(("group_key", "scope_key", "stratum_key"), key[-3:], strict=True))
        part.update(_statistics(members, formula, part["scope_key"]))
        if sketch_value is not None:
            part.update(sketch_columns(sketch_kind, sketch_value, members))
        parts.append(part)
    return parts


# Which parts an extremum may read: a part without a counted unit holds a
# placeholder, not an observation.
_BOUNDS: dict[str, Callable[[Part], bool]] = {
    **dict.fromkeys(
        ("p_min", "p_max", "design_min", "design_max"),
        lambda part: part["valid_count"] > 0,
    ),
    **dict.fromkeys(
        ("population_min", "population_max"),
        lambda part: part["valid_count"] > part["population_missing"],
    ),
    **dict.fromkeys(
        ("support_p_min", "support_p_max"), lambda part: part["known_sampled"] > 0
    ),
    **dict.fromkeys(
        ("scope_min", "scope_max"), lambda part: part["nonempty_scope_count"] > 0
    ),
    **dict.fromkeys(
        (
            f"support_{name}"
            for name, reducer in SUPPORT_REDUCERS.items()
            if reducer != "sum"
        ),
        lambda part: part["support_m"] > 0,
    ),
}


def _merged(parts: Sequence[Part], names: Iterable[str]) -> Part:
    """Statistics of the union of disjoint parts."""
    if len(parts) == 1:
        return {name: parts[0][name] for name in names}
    result: Part = {}
    for name in names:
        kind = _KINDS[name]
        if name == "uniq_state":
            result[name] = merge_unique(part[name] for part in parts)
        elif name == "quantile_state":
            result[name] = merge_quantile(part[name] for part in parts)
        elif name.endswith(("_min", "_max")):
            allowed = _BOUNDS.get(name, lambda part: True)
            values = [part[name] for part in parts if allowed(part)]
            reduce = min if name.endswith("_min") else max
            result[name] = reduce(values, default="" if kind == "String" else 0.0)
        elif kind == "Float64":
            result[name] = exact_sum(part[name] for part in parts)
        else:
            result[name] = sum(part[name] for part in parts)
    return result


def merge_parts(
    parts: Iterable[Part], keys: Sequence[str], *, sketches: bool = True
) -> list[Part]:
    """Merge disjoint parts by ``keys``, without scope rejection or corrections."""
    names = tuple(_KINDS) if sketches else SCALAR_PART_COLUMNS
    groups: dict[tuple, list[Part]] = {}
    for part in parts:
        groups.setdefault(tuple(part[key] for key in keys), []).append(part)
    return [
        {**dict(zip(keys, key, strict=True)), **_merged(groups[key], names)}
        for key in sorted(groups)
    ]


# Kept when a mixed window rejects a scoped cell: they say what was rejected.
_PRESERVED = frozenset(
    {
        "unit_count",
        "missing_count",
        "nonempty_scope_count",
        "scope_min",
        "scope_max",
        "raw_design_min",
        "raw_design_max",
    }
)


def _reject_scope(cell: Part) -> Part:
    """A cell of a window that mixes sampling scopes: every unit is invalid."""
    rejected = {}
    for name in SCALAR_PART_COLUMNS:
        if name in _PRESERVED:
            continue
        if name in {"invalid_count", "census_disqualifiers", "support_invalid"}:
            rejected[name] = cell["unit_count"]
        else:
            rejected[name] = "" if _KINDS[name] == "String" else 0
    return {**cell, **rejected}


def _closed_factors(cell: Part) -> Part:
    """Closed-design facts of one stratum: its size and correction factor."""
    valid = cell["valid_count"]
    raw = cell["p_min"] * cell["population_min"]
    size = float(round(raw)) if math.isfinite(raw) else raw
    inconsistent = (
        valid > 0
        and cell["population_missing"] == 0
        and (
            cell["p_min"] != cell["p_max"]
            or cell["population_min"] != cell["population_max"]
            or valid > size
            or not abs(raw - size) <= 1e-6 * max(1, size)
        )
    )
    corrected = valid > 0 and not inconsistent and cell["p_min"] < 1 and size >= 2
    return {
        **cell,
        "stratum_n": size,
        "inconsistent": inconsistent,
        "singleton": valid > 0 and cell["p_max"] < 1 and size < 2,
        "fpc": (1 - cell["p_min"]) * size / (size - 1) if corrected else 0.0,
    }


def _guarded_cells(parts: Iterable[Part], *, grouped: bool) -> list[Part]:
    """Merge requested domains, guard WINDOW scopes, then derive closed factors.

    Missing and locally invalid rows carry scope evidence too. Reject scoped
    rows before pooling their points/moments even if two closed scopes share a
    stratum label or occur in different batches. Scope remains a merge key, so
    merging domains cannot hide a scope conflict.

    The caller must collapse replacements by persisted cohort first. Thereafter
    overall reads merge cohorts within each scope/stratum BEFORE squaring totals
    or testing support: dimensions are not independent sampling strata.
    """
    keys = ("scope_key", "stratum_key", *(("group_key",) if grouped else ()))
    cells = merge_parts(parts, keys, sketches=False)
    scoped = [cell for cell in cells if cell["nonempty_scope_count"] > 0]
    mixed = bool(scoped) and min(cell["scope_min"] for cell in scoped) != max(
        cell["scope_max"] for cell in scoped
    )
    return [
        _closed_factors(_reject_scope(cell) if mixed and cell["scope_key"] else cell)
        for cell in cells
    ]


def _point(group: Part, *, ratio_kind: bool) -> Part:
    n, d = group["weighted_n"], group["weighted_d"]
    value = (n / d if d else None) if ratio_kind else n
    if group["unit_count"] == 0:
        status = "no_data"
    elif group["invalid_probability_count"] > 0:
        status = "invalid_probability"
    elif group["valid_count"] == 0:
        status = "missing_inputs"
    elif ratio_kind and d == 0:
        status = "zero_denominator"
    elif not all(math.isfinite(item) for item in (n, d, value)):
        status = "non_finite"
    else:
        status = "ok"
    seen = group["valid_count"] > 0
    return {
        **group,
        "value": value if status == "ok" else None,
        "numerator": n if seen and math.isfinite(n) else None,
        "denominator": d if ratio_kind and seen and math.isfinite(d) else None,
        "status": status,
    }


def _totals(cells: Sequence[Part], formula: Formula) -> Part:
    """Second level: one group's totals over its (scope, stratum) cells."""
    valid = [cell for cell in cells if cell["valid_count"] > 0]
    sampled = [cell for cell in cells if cell["known_sampled"] > 0]

    def total(name: str) -> int:
        return sum(cell[name] for cell in cells)

    def moment(values: Iterable[float]) -> float:
        return exact_sum(values)

    mixed_design = bool(cells) and min(cell["raw_design_min"] for cell in cells) != max(
        cell["raw_design_max"] for cell in cells
    )
    design_low = min((cell["design_min"] for cell in valid), default="")
    pooled = _merged(cells, [f"support_{name}" for name in SUPPORT_REDUCERS]) if cells else {}
    if design_low == "unweighted":
        bad, tail = support_failure(formula, pooled)
    else:
        failures = [
            (cell["support_p_min"] != cell["support_p_max"], support_failure(formula, cell))
            for cell in sampled
        ]
        bad = any(uneven or failed for uneven, (failed, _) in failures)
        tail = any(missing for _, (_, missing) in failures)
    group: Part = {
        "unit_count": total("unit_count"),
        "valid_count": total("valid_count"),
        "missing_count": total("missing_count"),
        "invalid_probability_count": total("invalid_count"),
        "weighted_n": moment(cell["weighted_n"] for cell in cells),
        "weighted_d": moment(cell["weighted_d"] for cell in cells),
        "sum_w": moment(cell["sum_w"] for cell in cells),
        "sum_w2": moment(cell["sum_w2"] for cell in cells),
        # For closed designs use the smallest observed non-certainty stratum's
        # (m_h - 1), a conservative lower bound on the effective df. Pooling
        # would let a large/census stratum manufacture precision for an
        # unrelated small one. Domain-zero padding never manufactures df.
        "sampled_stratum_df": min(
            (cell["sampled"] - 1 for cell in cells if cell["sampled"] > 0), default=0
        ),
        "strata": len(valid),
        "probability_low": min((cell["p_min"] for cell in valid), default=0.0),
        "probability_high": max((cell["p_max"] for cell in valid), default=0.0),
        "design_low": design_low,
        "design_high": max((cell["design_max"] for cell in valid), default=""),
        "population_missing": total("population_missing"),
        "inconsistent_strata": total("inconsistent"),
        "singleton_strata": total("singleton"),
        "non_binary": total("non_binary"),
        "sampled": total("sampled"),
        "census_disqualifiers": total("census_disqualifiers") + int(mixed_design),
        "support_bad": total("support_invalid") > 0 or mixed_design or bad,
        "support_missing_tail": tail,
    }
    for name, left, right in (
        ("yy", "weighted_n", "weighted_n"),
        ("xy", "weighted_n", "weighted_d"),
        ("xx", "weighted_d", "weighted_d"),
    ):
        group[f"b_{name}"] = moment(cell[f"b_{name}"] for cell in cells)
        group[f"c_{name}"] = moment(cell[f"c_{name}"] for cell in cells)
        # Closed strata: fpc = (1 - p) N/(N - 1) scales the second moments (d_*),
        # and fpc/N the squared stratum totals of w*u (e_*), so R factors out.
        group[f"d_{name}"] = moment(cell["fpc"] * cell[f"b_{name}"] for cell in cells)
        group[f"e_{name}"] = moment(
            cell["fpc"] / cell["stratum_n"] * cell[left] * cell[right]
            for cell in cells
            if cell["fpc"]
        )
    return group


RESULT_COLUMNS = (
    "group_key",
    "value",
    "numerator",
    "denominator",
    "status",
    "unit_count",
    "valid_count",
    "missing_count",
    "invalid_probability_count",
)


def combine_parts(
    parts: Iterable[Part], formula: Formula, *, rollup: str = "overall"
) -> list[Part]:
    """Result rows: ratios of weighted sums, never averages of subgroup ratios.

    One pass over the parts gives the point estimate and its design-based
    uncertainty (see ``uncertainty.py``): units were summed per (group, sampling
    stratum), and are summed here per group. The stratum sums carry the second
    moments of the linearized variable in expanded form, so the variance needs
    no second read of the source.

    The overall rollup always has its one row, ``no_data`` for an empty window.
    """
    rollup_group(rollup)  # validates the rollup name
    ratio_kind = formula.kind not in {"sum", "count_if"}
    grouped = rollup != "overall"
    groups: dict[str, list[Part]] = {} if grouped else {"": []}
    for cell in _guarded_cells(parts, grouped=grouped):
        key = cell["group_key"] if grouped else ""
        if rollup in {"session", "user"} and not key:
            continue
        groups.setdefault(key, []).append(cell)
    rows = []
    for key in sorted(groups):
        group = _point(_totals(groups[key], formula), ratio_kind=ratio_kind)
        interval = uncertainty(
            group, ratio_kind=ratio_kind, rate_eligible=formula.rate_eligible
        )
        group["group_key"] = key
        rows.append({**{name: group[name] for name in RESULT_COLUMNS}, **interval})
    return rows
