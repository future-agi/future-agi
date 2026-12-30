"""The frozen rows of one run: typed units, copied sketches and their rollups.

A saved snapshot of a distinct count or a percentile copies the KPI's own bucket
states, with their folded cohorts, so both show the same estimate. A sketch
cannot be subtracted from: erasure deletes every frozen state and rebuilds them
from the surviving units. Neither path reads telemetry or a live manifest.

``derived_metric_snapshot_units`` is only ever deleted from. It repeated the
units of ``derived_metric_inputs`` in bucket order; here one ordered read of the
inputs serves the rebuild, and no second private copy has to be erased.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Iterator, Sequence
from functools import partial
from typing import Any

from tracer.services.derived_metrics.bounded_reads import (
    READ_PAGE_ROWS,
    committed_pages,
    keyset_after,
)
from tracer.services.derived_metrics.buckets import (
    KEYS,
    SKETCH_KINDS,
    STATS,
    combine_definition,
    definition_parts,
    fold_parts,
    merge_buckets,
)
from tracer.services.derived_metrics.key_slices import paged_slices, range_clause
from tracer.services.derived_metrics.parts import (
    LEGACY_SCOPE,
    combine_parts,
    merge_parts,
    stratum_parts,
)
from tracer.services.derived_metrics.queries import (
    SCOPE_SQL,
    Scope,
    definition_formula,
)
from tracer.services.derived_metrics.storage import (
    FIELD_VALUES,
    SNAPSHOT_BUCKETS,
    SNAPSHOT_INPUTS,
    SNAPSHOT_UNITS,
)

BUCKET_TABLE = SNAPSHOT_BUCKETS.name
UNIT_TABLE = SNAPSHOT_UNITS.name
NAMESPACE_SQL = f"{SCOPE_SQL} AND snapshot_id = %(snapshot_id)s"
# Rows of one frozen insert, so one submission receipt covers a useful amount.
FROZEN_WRITE_ROWS = 5000
_CELL = ("group_key", "scope_key", "stratum_key")
# The frozen column a grouped rollup is read by. These groups can be as many as
# the units, so they stream in group order instead of being held.
_GROUP_COLUMNS = {"session": "session_id", "user": "user_id"}
# Parts are merged once this many have gathered beyond the last merge.
_MERGE_PARTS = 10_000

Row = dict[str, Any]


def is_sketch(definition) -> bool:
    return definition.kind in SKETCH_KINDS


def scope_for(run) -> Scope:
    metric = run.definition.metric
    return Scope(metric.organization_id, metric.workspace_id, metric.project_id)


def namespace(run) -> dict[str, str]:
    return {**scope_for(run).parameters(), "snapshot_id": str(run.snapshot_id)}


def frozen_pages(
    store,
    table,
    run,
    *,
    keys: Sequence[str] = ("unit_id",),
    where: str = "1",
    params: dict[str, Any] | None = None,
    page_rows: int = READ_PAGE_ROWS,
) -> Iterator[list[Row]]:
    """A run's frozen rows in the order of ``keys``, which must identify a row.

    ``where`` is compiler-owned and names stored columns.
    """
    keys = tuple(keys)
    bound = {**namespace(run), **(params or {})}

    def read(after, bounds):
        clause, cursor = range_clause(keys[0], bounds, "frozen_slice")
        if after is not None:
            later, position = keyset_after(
                keys, tuple(after[key] for key in keys), "frozen_after"
            )
            clause, cursor = f"{clause} AND ({later})", {**cursor, **position}
        return store.rows(
            table,
            f"SELECT {', '.join(table.physical_columns)} FROM {table.name} "
            f"WHERE {NAMESPACE_SQL} AND ({where}) AND {clause} "
            f"ORDER BY {', '.join(keys)} LIMIT {int(page_rows)}",
            {**bound, **cursor},
        )

    yield from paged_slices(
        read, keys[0], keys, page_rows=page_rows, kind=table.types[keys[0]]
    )


def frozen_aggregate(store, table, run, select: str, tail: str = "") -> Iterator[tuple]:
    """Rows of an aggregate over a run's frozen rows, one set per slice."""
    for rows in store.sliced(
        table,
        f"SELECT {select} FROM {table.name} WHERE {NAMESPACE_SQL}",
        namespace(run),
        tail,
    ):
        yield from rows


# -- capture -----------------------------------------------------------------


def captured_units(store, run, manifest) -> Iterator[list[Row]]:
    """Frozen inputs of the window's settled units, from the pinned manifest."""
    scope = scope_for(run)
    for page in committed_pages(
        store,
        FIELD_VALUES,
        manifest,
        org_id=scope.organization,
        project_id=scope.project,
        key_in={
            "field_id": (run.definition.metric_id,),
            "field_version": (run.definition.version,),
            "level": (run.supported_grain,),
        },
        where="row_deleted = 0 AND status != 'open' "
        "AND workspace_id = %(capture_workspace)s "
        "AND unit_start >= %(capture_start)s AND unit_start < %(capture_end)s",
        params={
            "capture_workspace": str(scope.workspace),
            "capture_start": run.window_start,
            "capture_end": run.window_end,
        },
        page_rows=FROZEN_WRITE_ROWS,
    ):
        yield [
            {
                **namespace(run),
                "unit_id": row["unit_id"],
                "session_id": row["session_id"],
                "user_id": row["user_id"],
                "cohort": row["group_key"],
                "day": row["unit_start"].date(),
                "unit_start": row["unit_start"],
                "bucket_start": row["bucket_start"],
                "input_values": row["inputs"],
                "probability": row["sample_probability"],
                "invalid_probability": row["invalid_probability"],
                "source_rows": 1,
                "sampling_scope": row["sampling_scope"],
                "sampling_stratum": row["sampling_stratum"],
                "sampling_design": row["sampling_design"],
                "population_size": row["population_size"],
                "status": row["status"],
                "value_bool": row["value_bool"],
                "value_number": row["value_number"],
                "value_text": row["value_text"],
            }
            for row in page
        ]


def _bucket_rows(run, parts) -> list[Row]:
    return [
        {**namespace(run), **{name: part[name] for name in (*KEYS, *STATS)}}
        for part in parts
    ]


def captured_buckets(store, run, manifest) -> Iterator[list[Row]]:
    """The KPI's own bucket states of the window, unchanged."""
    from tracer.services.derived_metrics.reads import bucket_pages

    for page in bucket_pages(
        store,
        run.definition.metric,
        run.definition,
        manifest,
        {"window_start": run.window_start, "window_end": run.window_end},
    ):
        yield _bucket_rows(run, page)


def assert_complete_capture(store, run) -> None:
    """Do not save a KPI whose contributing units can no longer be erased.

    Retired anonymous parts are rejected upstream. A temporarily absent bucket
    checkpoint (for example after live erasure) must also fail closed instead of
    capturing an empty KPI that later turns nonempty on snapshot recomputation.
    """
    from tracer.models.derived_metric import MetricStateConflict

    units, buckets = Counter(), Counter()
    for table, count, found in (
        (SNAPSHOT_INPUTS, "count()", units),
        (SNAPSHOT_BUCKETS, "sum(unit_count)", buckets),
    ):
        for bucket, held in frozen_aggregate(
            store,
            table,
            run,
            f"toString(bucket_start) AS bucket, {count} AS units",
            "GROUP BY bucket_start",
        ):
            found[bucket] += int(held)
    if units != +buckets:
        raise MetricStateConflict("snapshot sketch contributions are incomplete")


def rebuild_buckets(store, run) -> None:
    """Rebuild every frozen state from the units an erasure left.

    The caller drains submissions and deletes ALL old states before each try, so
    an interrupted rebuild can neither keep erased data nor count twice. Units
    arrive in bucket order and a bucket is folded only once it is complete.
    """
    from tracer.services.derived_metrics.snapshots import _write

    def write(rows):
        for first in range(0, len(rows), FROZEN_WRITE_ROWS):
            batch = rows[first : first + FROZEN_WRITE_ROWS]
            _write(store, run, partial(store.insert_logical, SNAPSHOT_BUCKETS, batch))

    held: list[Row] = []
    done: list[Row] = []
    for page in frozen_pages(
        store, SNAPSHOT_INPUTS, run, keys=("bucket_start", "unit_id")
    ):
        held = merge_buckets(
            [
                *held,
                *definition_parts(
                    run.definition, page, rollup="cohort", bucketed=True
                ),
            ]
        )
        current = page[-1]["bucket_start"]
        done.extend(
            _bucket_rows(
                run, fold_parts(part for part in held if part["bucket_start"] != current)
            )
        )
        held = [part for part in held if part["bucket_start"] == current]
        if len(done) >= FROZEN_WRITE_ROWS:
            write(done)
            done = []
    done.extend(_bucket_rows(run, fold_parts(held)))
    write(done)


# -- rollups -----------------------------------------------------------------


def window_scope(store, run) -> tuple[str, bool]:
    """The run's one sampling scope or ``""``, and whether it has several."""
    scopes = {
        str(scope)
        for ends in frozen_aggregate(
            store,
            SNAPSHOT_INPUTS,
            run,
            "minIf(sampling_scope, sampling_scope != ''), "
            "maxIf(sampling_scope, sampling_scope != '')",
        )
        for scope in ends
        if scope
    }
    return (scopes.pop(), False) if len(scopes) == 1 else ("", bool(scopes))


def reject_scoped(units: list[Row]) -> list[Row]:
    """The units of a window that mixes sampling scopes: no scoped one counts."""
    return [
        {**unit, "invalid_probability": 1} if unit["sampling_scope"] else unit
        for unit in units
    ]


class FrozenRollups:
    """Result rows of a run's frozen units, one bounded page of groups at a time.

    A raw run and a snapshot use the same estimator. They differ in the window's
    scope guard: a raw run has no scope key in its parts, a snapshot keeps it,
    as the live buckets do.
    """

    def __init__(self, store, run):
        self.store, self.run, self.definition = store, run, run.definition
        self.snapshot = getattr(run, "kind", "run") == "snapshot"
        self.sketch = self.snapshot and is_sketch(self.definition)
        self.formula = None if self.snapshot else definition_formula(self.definition)
        # Scope validation is WINDOW-wide, not page-local. Otherwise paging
        # groups could turn a mixed-scope run into valid estimates.
        self.scope, self.mixed = window_scope(store, run)

    def of(self, rollup: str) -> Iterator[list[Row]]:
        if self.sketch and rollup not in _GROUP_COLUMNS:
            parts = self._merged(self._bucket_parts(rollup))
        elif rollup in _GROUP_COLUMNS:
            yield from self._grouped(rollup)
            return
        else:
            parts = self._merged(
                self._parts(page, rollup)
                for page in frozen_pages(self.store, SNAPSHOT_INPUTS, self.run)
            )
        rows = self._combine(parts, rollup)
        for first in range(0, len(rows), FROZEN_WRITE_ROWS):
            yield rows[first : first + FROZEN_WRITE_ROWS]

    def _merged(self, pages) -> list[Row]:
        gathered: list[Row] = []
        merged = 0
        for parts in pages:
            gathered.extend(parts)
            if len(gathered) > max(_MERGE_PARTS, 2 * merged):
                gathered = merge_parts(gathered, _CELL, sketches=self.sketch)
                merged = len(gathered)
        return merge_parts(gathered, _CELL, sketches=self.sketch)

    def _bucket_parts(self, rollup: str) -> Iterator[list[Row]]:
        for page in frozen_pages(self.store, SNAPSHOT_BUCKETS, self.run, keys=KEYS):
            if rollup != "cohort":
                page = [
                    {
                        **part,
                        "group_key": part["bucket_start"].date().isoformat()
                        if rollup == "day"
                        else "",
                    }
                    for part in page
                ]
            yield page

    def _parts(self, units: list[Row], rollup: str) -> list[Row]:
        if self.mixed:
            units = reject_scoped(units)
        if self.formula is None:
            return definition_parts(self.definition, units, rollup=rollup)
        return stratum_parts(
            units, self.formula, rollup=rollup, scope_column=LEGACY_SCOPE
        )

    def _combine(self, parts: list[Row], rollup: str) -> list[Row]:
        if self.formula is None:
            return combine_definition(self.definition, parts, rollup=rollup)
        return combine_parts(parts, self.formula, rollup=rollup)

    def _grouped(self, rollup: str) -> Iterator[list[Row]]:
        """Complete groups only: the last group of a page waits for the next."""
        column = _GROUP_COLUMNS[rollup]
        held: list[Row] = []
        for page in frozen_pages(
            self.store,
            SNAPSHOT_INPUTS,
            self.run,
            keys=(column, "unit_id"),
            where=f"{column} != ''",
        ):
            held = self._merged([held, self._parts(page, rollup)])
            current = page[-1][column]
            rows = self._combine(
                [part for part in held if part["group_key"] != current], rollup
            )
            held = [part for part in held if part["group_key"] == current]
            if rows:
                yield rows
        if held:
            yield self._combine(held, rollup)
