"""Checkpoints: one attempt that holds the complete state of a head.

A checkpoint is read alone, so it leaves out every tombstone: there is no older
row left to hide. A queue row (metric_unit_state) is the exception, because its
last arrival is still a floor for the unit. Ordinary compaction leaves out only obsolete versions. Retention
also drops what is past the cutoff, and a subject erasure drops the subject's
units. A bucket that loses a contributor is rebuilt from the field rows that
stay; every other bucket is copied. Rows are read in pages and frozen as they
arrive, so the size of a project does not decide how much memory this needs.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Iterator
from datetime import datetime, timedelta
from typing import Any

from tracer.services.derived_metrics.bounded_reads import (
    committed_pages,
    field_window_pages,
    read_keys,
)
from tracer.services.derived_metrics.buckets import (
    fold_parts,
    live_parts,
    merge_buckets,
    replacement_rows,
)
from tracer.services.derived_metrics.publication import MAX_COMPACTION_ROWS
from tracer.services.derived_metrics.storage import (
    BUCKET_TOTALS,
    FIELD_VALUES,
    SOURCE_DEPENDENCIES,
    UNIT_STATE,
    utc,
)

Row = dict[str, Any]
QUARTER = timedelta(minutes=15)
# Quarters whose parts are held in memory together.
QUARTERS_PER_FOLD = 96


class HeadCopy:
    """What one checkpoint keeps of ``head``.

    ``omit`` are ``(metric id, version)`` pairs. ``erased`` tells whether a field
    row belongs to an erased subject, ``erased_source`` the same of a dependency.
    """

    def __init__(
        self,
        writer,
        head,
        *,
        cutoff: datetime | None = None,
        omit: Iterable[tuple[Any, int]] = (),
        erased: Callable[[Row], bool] | None = None,
        erased_source: Callable[[Row], bool] | None = None,
    ):
        self.writer, self.head = writer, head
        self.cutoff = utc(cutoff) if cutoff is not None else None
        self.omit = {(str(metric), int(version)) for metric, version in omit}
        self.erased, self.erased_source = erased, erased_source
        self.touched: dict[tuple[str, int], set[datetime]] = {}
        self._starts: dict[str, datetime | None] = {}

    def _pages(self, table, **kwargs) -> Iterator[list[Row]]:
        return committed_pages(
            self.writer.store,
            table,
            self.head,
            org_id=self.writer.org_id,
            project_id=self.writer.lease.project_id,
            **kwargs,
        )

    def _committed_starts(self, unit_ids: Iterable[str]) -> dict[str, datetime]:
        """The committed start of each conversation that has one."""
        unit_ids = set(unit_ids) - {""}
        unknown = sorted(unit_ids - self._starts.keys())
        self._starts.update(dict.fromkeys(unknown))
        for row in read_keys(
            self.writer.store,
            FIELD_VALUES,
            self.head,
            org_id=self.writer.org_id,
            project_id=self.writer.lease.project_id,
            fixed={"level": ("conversation",)},
            columns="unit_id",
            values=unknown,
            projection=("unit_id", "unit_start"),
        ):
            unit, start = row["unit_id"], row["unit_start"]
            self._starts[unit] = min(self._starts[unit] or start, start)
        found = {unit: self._starts[unit] for unit in unit_ids}
        return {unit: start for unit, start in found.items() if start is not None}

    def committed_units(self, unit_ids: Iterable[str]) -> set[str]:
        return set(self._committed_starts(unit_ids))

    def expired_units(self, unit_ids: Iterable[str]) -> set[str]:
        """Conversations whose committed start is before the cutoff."""
        if self.cutoff is None:
            return set()
        starts = self._committed_starts(unit_ids)
        return {unit for unit, start in starts.items() if start < self.cutoff}

    def live_quarter(self, bucket_start: datetime) -> bool:
        return self.cutoff is None or bucket_start + QUARTER > self.cutoff

    def select_fields(self, page: Iterable[Row]) -> list[Row]:
        """The rows of a page that stay, without owners that have expired."""
        page = [
            row
            for row in page
            if not row["row_deleted"]
            and (str(row["field_id"]), row["field_version"]) not in self.omit
        ]
        expired = self.expired_units(
            row["session_id"] for row in page if row["level"] == "span"
        )
        kept = []
        for row in page:
            old = self.cutoff is not None and row["unit_start"] < self.cutoff
            if old or (self.erased is not None and self.erased(row)):
                if self.live_quarter(row["bucket_start"]):
                    key = (str(row["field_id"]), row["field_version"])
                    self.touched.setdefault(key, set()).add(row["bucket_start"])
                continue
            if row["level"] == "span" and row["session_id"] in expired:
                # A retained span may not keep its expired conversation's ids.
                row = {**row, "session_id": "", "user_id": ""}
            kept.append(row)
        return kept

    def fields(self) -> Iterator[Row]:
        for page in self._pages(FIELD_VALUES):
            yield from self.select_fields(page)

    def dependencies(self) -> Iterator[Row]:
        for page in self._pages(SOURCE_DEPENDENCIES):
            expired = self.expired_units(row["canonical_session_id"] for row in page)
            for row in page:
                old = self.cutoff is not None and row["unit_start"] < self.cutoff
                if (
                    row["row_deleted"]
                    or old
                    or row["canonical_session_id"] in expired
                    or (self.erased_source is not None and self.erased_source(row))
                ):
                    continue
                yield row

    def states(self) -> Iterator[Row]:
        for page in self._pages(UNIT_STATE):
            expired = self.expired_units(row["unit_id"] for row in page)
            for row in page:
                # A queue row has no owner of its own: its unit is the session.
                owner = {**row, "session_id": row["unit_id"], "user_id": None}
                if row["unit_id"] not in expired and not (
                    self.erased is not None and self.erased(owner)
                ):
                    yield row

    def totals(self) -> Iterator[Row]:
        """Untouched buckets as they are, then the touched ones rebuilt.

        Only valid once ``fields`` is exhausted: it finds the touched buckets.
        """
        for page in self._pages(BUCKET_TOTALS):
            for row in page:
                key = (str(row["metric_id"]), row["metric_version"])
                if (
                    not row["row_deleted"]
                    and key not in self.omit
                    and self.live_quarter(row["bucket_start"])
                    and row["bucket_start"] not in self.touched.get(key, ())
                ):
                    yield row
        definitions = self._definitions()
        for key in sorted(self.touched):
            definition = definitions[key]
            if definition.level == "user":
                continue
            quarters = sorted(self.touched[key])
            for offset in range(0, len(quarters), QUARTERS_PER_FOLD):
                parts: list[Row] = []
                for page in field_window_pages(
                    self.writer.store,
                    self.head,
                    org_id=self.writer.org_id,
                    project_id=self.writer.lease.project_id,
                    field_id=definition.metric_id,
                    field_version=definition.version,
                    bucket_starts=quarters[offset : offset + QUARTERS_PER_FOLD],
                ):
                    parts = merge_buckets(
                        [*parts, *live_parts(definition, self.select_fields(page))]
                    )
                for row in replacement_rows(fold_parts(parts), ()):
                    yield {
                        **row,
                        "metric_id": definition.metric_id,
                        "metric_version": definition.version,
                    }

    def _definitions(self) -> dict[tuple[str, int], Any]:
        from tracer.models.derived_metric import (
            DerivedMetricVersion,
            MetricStateConflict,
        )

        found = {
            (str(version.metric_id), version.version): version
            for version in DerivedMetricVersion.objects.filter(
                metric_id__in={metric for metric, _ in self.touched}
            )
        }
        if self.touched.keys() - found.keys():
            raise MetricStateConflict("retirement definition is unavailable")
        return found

    def freeze(self, attempt) -> None:
        """Freeze the whole checkpoint into ``attempt``."""
        for table, rows in (
            (FIELD_VALUES, self.fields()),
            (SOURCE_DEPENDENCIES, self.dependencies()),
            (UNIT_STATE, self.states()),
            (BUCKET_TOTALS, self.totals()),
        ):
            self.writer.freeze(attempt, table, rows, row_limit=MAX_COMPACTION_ROWS)
