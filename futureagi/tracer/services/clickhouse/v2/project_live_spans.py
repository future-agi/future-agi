"""Whether a project still has a live span, decided from one bounded sample."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from typing import Any

# Rows with ``is_deleted = 0`` one answer looks at.
SAMPLE_ROWS = 1000

# Runs one statement under the caller's own limits and returns its rows.
ReadRows = Callable[[str, dict[str, Any]], Sequence[dict[str, Any]]]


def project_has_live_span(read: ReadRows, project_id: str) -> bool | None:
    """Whether the project has a live span; ``None`` when the sample can't tell.

    The insert-time rollups never take a deleted trace back, and a deleted
    span's own row stays beside its tombstone until ClickHouse merges the two.
    So up to ``SAMPLE_ROWS`` rows that look live are taken, then every version
    of their traces is read inside the sample's own types, services and time
    range. Those columns lead the sort key and the partitions, so the second
    read stays small in a project of any size.

    ``False`` only when the sample held every row that looks live and none of
    them is. A sample of deleted spans that filled up, or one a lagging
    replica answers in part, is ``None``.
    """
    (sample,) = read(
        """
        SELECT
            count() AS sampled,
            uniqExact(observation_type, service_name, start_time, trace_id, id)
                AS identities,
            toUnixTimestamp64Micro(min(start_time)) AS first_us,
            toUnixTimestamp64Micro(max(start_time)) AS last_us,
            groupUniqArray(observation_type) AS kinds,
            groupUniqArray(service_name) AS services,
            groupUniqArray(trace_id) AS traces
        FROM (
            SELECT observation_type, service_name, start_time, trace_id, id
            FROM spans
            PREWHERE project_id = %(pid)s
            WHERE is_deleted = 0
            LIMIT %(sample_rows)s
        )
        """,
        {"pid": project_id, "sample_rows": SAMPLE_ROWS},
    )
    if not int(sample["sampled"]):
        return False
    (latest,) = read(
        """
        SELECT countIf(latest_is_deleted = 0) AS live, count() AS identities
        FROM (
            SELECT argMax(is_deleted, _version) AS latest_is_deleted
            FROM spans
            PREWHERE project_id = %(pid)s
                 AND observation_type IN %(kinds)s
                 AND service_name IN %(services)s
                 AND start_time >= fromUnixTimestamp64Micro(%(first_us)s, 'UTC')
                 AND start_time <= fromUnixTimestamp64Micro(%(last_us)s, 'UTC')
            WHERE trace_id IN %(traces)s
            GROUP BY project_id, observation_type, service_name, start_time,
                     trace_id, id
        )
        """,
        {
            "pid": project_id,
            "kinds": tuple(sample["kinds"]),
            "services": tuple(sample["services"]),
            "first_us": int(sample["first_us"]),
            "last_us": int(sample["last_us"]),
            "traces": tuple(sample["traces"]),
        },
    )
    if int(latest["live"]):
        return True
    if int(sample["sampled"]) >= SAMPLE_ROWS:
        return None
    if int(latest["identities"]) < int(sample["identities"]):
        return None
    return False
