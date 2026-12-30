"""Background merge of the metric tables' segments.

Every frozen batch is one insert, so a busy project leaves many small segments
behind, and history GC (RefreshWriter.collect_unreachable_rows) rewrites a table
each time it deletes. This scheduled pass, outside every refresh pass, merges at
most a few tables per run: those with the most segments. It frees no deleted
rows, because a TrajectDB DELETE already removed them from disk.

A merge holds the table's live rows in memory, so the number per run is small.
"""

from django.conf import settings
from django.core.exceptions import ImproperlyConfigured

from tracer.services.derived_metrics.storage import TABLES

DEFAULT_TABLES_PER_RUN = 4
# Below this a merge costs more than the reads it saves.
MIN_SEGMENTS = 8
MERGE_SECONDS = 300


def tables_per_run():
    """Tables one cleanup run merges; 0 turns it off.

    METRICS_GC_MASK_PARTITIONS_PER_RUN keeps its name, so a deployment that set
    it to 0 stays without background merges.
    """
    value = getattr(
        settings, "METRICS_GC_MASK_PARTITIONS_PER_RUN", DEFAULT_TABLES_PER_RUN
    )
    if type(value) is not int or not 0 <= value <= 64:
        raise ImproperlyConfigured(
            "METRICS_GC_MASK_PARTITIONS_PER_RUN must be an integer from 0 to 64"
        )
    return value


def fragmented_tables(store, *, limit):
    """(table, segments, rows) with the most segments first."""
    if limit <= 0:
        return []
    rows = store.catalog(
        "SELECT table, count() AS segments, sum(rows) AS stored FROM system.parts "
        "WHERE table IN %(gc_tables)s GROUP BY table",
        {"gc_tables": tuple(TABLES)},
    )
    found = [
        (str(table), int(segments), int(stored or 0))
        for table, segments, stored in rows
        if int(segments) >= MIN_SEGMENTS
    ]
    return sorted(found, key=lambda row: (-row[1], row[0]))[:limit]


def merge_segments(store, *, limit=None):
    """Merge up to ``limit`` tables, one at a time; return what was done."""
    limit = tables_per_run() if limit is None else limit
    done = []
    for table, segments, stored in fragmented_tables(store, limit=limit):
        store.optimize(TABLES[table])
        done.append((table, segments, stored))
    return done


def run_scheduled():
    """The scheduled metric cleanup's merge step."""
    from tracer.services.derived_metrics.publication import MetricStore

    if not tables_per_run():
        return []
    return merge_segments(MetricStore(statement_seconds=MERGE_SECONDS))
