"""Whole dirty-bucket replacements from logical fields and anonymous parts.

No subtraction of old revisions and no averaging of subgroup averages. Raw
extrema/moments are preserved before any read-window scope/support correction.
User-level metrics have conversation fields but deliberately no bucket rows.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from typing import Any

from tracer.services.derived_metrics.formula import compile_formula
from tracer.services.derived_metrics.parts import (
    Part,
    combine_parts,
    field_rows_as_units,
    merge_parts,
    stratum_parts,
)
from tracer.services.derived_metrics.sketch_serialization import (
    merge_quantile,
    merge_unique,
    quantile,
    unique_count,
)
from tracer.services.derived_metrics.storage import BUCKET_STATS

KEYS = ("bucket_start", "group_key", "scope_key", "stratum_key")
STATS = BUCKET_STATS
OTHER_GROUP = '["other"]'
GROUPS_PER_BUCKET = 50


class ReservedGroupKey(ValueError):
    """A stored group key equals the structural marker of the folded group."""


def part_key(part: Mapping[str, Any]) -> tuple:
    return tuple(part[name] for name in KEYS)


SKETCH_KINDS = frozenset({"unique_count", "percentile"})


def live_parts(definition, field_rows: Iterable[Mapping[str, Any]]) -> list[Part]:
    """Bucket parts of current field rows, with the metric's own sketch."""
    return definition_parts(
        definition, field_rows_as_units(field_rows), rollup="cohort", bucketed=True
    )


def definition_parts(
    definition,
    units: Iterable[Mapping[str, Any]],
    *,
    rollup: str = "overall",
    bucketed: bool = False,
) -> list[Part]:
    """Parts of settled units under a definition, for ``combine_definition``."""
    from tracer.services.derived_metrics.unit_reads import field_recipe

    recipe = field_recipe(definition)
    formula = recipe.formula
    if formula is None:
        # Sketch-only metrics still need missing/sampling/support evidence.
        formula = compile_formula("mean(sketch_present)", ["sketch_present"])
        units = [
            {
                **unit,
                "input_values": {
                    "sketch_present": 1.0 if unit["status"] == "ok" else None
                },
            }
            for unit in units
        ]
    return stratum_parts(
        units,
        formula,
        rollup=rollup,
        bucketed=bucketed,
        sketch_value=recipe.value_column,
        sketch_kind=recipe.kind if recipe.kind in SKETCH_KINDS else None,
    )


# No design-based interval exists for a distinct count or a percentile.
_NO_INTERVAL = {
    "std_error": None,
    "ci_low": None,
    "ci_high": None,
    "effective_n": None,
    "ci_df": None,
    "ci_method": "",
    "ci_status": "not_estimable",
    "ci_reason": "not_computed",
    "ci_interval": "",
}


def combine_definition(
    definition, parts: Iterable[Part], *, rollup: str = "overall"
) -> list[Part]:
    """Result rows of a definition's parts: one per group, sorted by it.

    ``overall`` always has its one row, ``no_data`` for an empty window.
    """
    from tracer.services.derived_metrics.unit_reads import field_recipe

    recipe = field_recipe(definition)
    if recipe.kind in SKETCH_KINDS:
        return _combine_sketches(recipe, list(parts), rollup)
    assert recipe.formula is not None  # only unique_count has none
    return combine_parts(parts, recipe.formula, rollup=rollup)


def _combine_sketches(recipe, parts: list[Part], rollup: str) -> list[Part]:
    """Sketches describe a census only; a sampled input is never extrapolated."""
    mixed = len({part["scope_key"] for part in parts} - {""}) > 1
    groups: dict[str, list[Part]] = {} if rollup != "overall" else {"": []}
    for part in parts:
        key = part["group_key"] if rollup != "overall" else ""
        if key or rollup not in {"session", "user"}:
            groups.setdefault(key, []).append(part)
    rows = []
    for key in sorted(groups):
        members = groups[key]
        units, valid, missing = (
            sum(part[name] for part in members)
            for name in ("unit_count", "valid_count", "missing_count")
        )
        invalid = sum(
            part["unit_count" if mixed and part["scope_key"] else "invalid_count"]
            for part in members
        )
        if recipe.kind == "unique_count":
            value: float | None = float(
                unique_count(merge_unique(part["uniq_state"] for part in members))
            )
        else:
            value = quantile(
                merge_quantile(part["quantile_state"] for part in members),
                recipe.source.field_spec.get("percentile", 0.95),
            )
        if units == 0:
            status = "no_data"
        elif invalid:
            status = "invalid_probability"
        elif any(part["known_sampled"] for part in members):
            status = "sampled_inputs_not_supported"
        elif valid == 0 or value is None:
            status = "missing_inputs"
        else:
            status = "ok"
        rows.append(
            {
                "group_key": key,
                "value": value if status == "ok" else None,
                "numerator": value if status == "ok" else None,
                "denominator": None,
                "status": status,
                "unit_count": units,
                "valid_count": valid,
                "missing_count": missing,
                "invalid_probability_count": invalid,
                **_NO_INTERVAL,
            }
        )
    return rows


def merge_buckets(parts: Iterable[Part]) -> list[Part]:
    """Merge disjoint parts, without premature mixed-window scope rejection."""
    return merge_parts(parts, KEYS)


def rebuilt_parts(
    definition,
    field_rows: Iterable[Mapping[str, Any]],
    retired: Iterable[Part],
    *,
    fold: bool = True,
) -> list[Part]:
    """Retired parts are PRE-FOLD, so top groups can be ranked again safely."""
    if getattr(definition, "level", "conversation") == "user":
        raise ValueError("user-level metrics have no buckets")
    raw = merge_buckets(
        [
            *live_parts(definition, field_rows),
            *(part for part in retired if not part.get("row_deleted")),
        ]
    )
    return fold_parts(raw) if fold else raw


def fold_parts(parts: Iterable[Part]) -> list[Part]:
    """Rank/fold already merged anonymous parts, including direct span parts.

    A literal group value is tagged ``["value", ...]``, so a real label named
    Other is distinct from the structural marker. A raw sampling-stratum key
    that collides with the marker fails instead of merging silently.
    """
    parts = list(parts)
    sizes: dict[Any, dict[str, int]] = {}
    for part in parts:
        if part["group_key"] == OTHER_GROUP:
            raise ReservedGroupKey("metric_group_key_reserved")
        groups = sizes.setdefault(part["bucket_start"], {})
        groups[part["group_key"]] = (
            groups.get(part["group_key"], 0) + part["unit_count"]
        )
    kept = {
        bucket: set(
            sorted(groups, key=lambda key: (-groups[key], key))[:GROUPS_PER_BUCKET]
        )
        for bucket, groups in sizes.items()
    }
    if all(len(groups) <= GROUPS_PER_BUCKET for groups in sizes.values()):
        return merge_buckets(parts)
    return merge_buckets(
        part
        if part["group_key"] in kept[part["bucket_start"]]
        else {**part, "group_key": OTHER_GROUP}
        for part in parts
    )


def replacement_rows(
    parts: Iterable[Part], old_buckets: Iterable[Mapping[str, Any]]
) -> list[Part]:
    """Write explicit empty/tombstone rows for every old key that vanished.

    Copying the old statistics into a tombstone is safe: logical readers drop it
    AFTER collapse; compaction must retain it while old values exist.
    """
    rows = [
        {name: part[name] for name in (*KEYS, *STATS)} | {"row_deleted": 0}
        for part in parts
    ]
    present = {part_key(row) for row in rows}
    rows.extend(
        {name: old[name] for name in (*KEYS, *STATS)} | {"row_deleted": 1}
        for old in old_buckets
        if part_key(old) not in present
    )
    return sorted(rows, key=part_key)
