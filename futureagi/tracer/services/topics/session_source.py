"""Keyset pages for the Topics live sweep's date-only session scope.

The Observe picker allows cost, message and attribute filters. For a plain
event-time window none of these can affect membership. Reuse the same
canonical session mapping and root-span predicates, without reconstructing
every trace's usage just to throw it away. Rich scopes keep the normal path.
``count_started`` counts either kind of scope by when its sessions began, as
Topics counts them.
"""

from datetime import timedelta

from tracer.services import instant_eval_rows as rows
from tracer.services.clickhouse.query_builders.base import (
    NIL_UUID,
    BaseQueryBuilder,
    _unix_microseconds,
)
from tracer.services.clickhouse.v2.id_remap_sql import remap_left_join, resolved_id_expr

# One prefix holds about 195k different sessions at a population of 100M.
# A short sweep goes straight to the full range. Broad requests take a
# prefix first, widening only if it cannot fill the page.
HASH_MAX = (1 << 64) - 1
PREFIX = 1 << 55
SHORT_WINDOW = timedelta(minutes=5)
# A count made while a page waits for it: past this it is not known.
COUNT_MS = 10_000


def date_window(unit, filters):
    """Recognize the exact wire shape produced by sweep.window_filter."""
    if unit != "sessions" or not filters or len(filters) != 1:
        return None
    item = filters[0]
    if not isinstance(item, dict) or set(item) != {"column_id", "filter_config"}:
        return None
    cfg = item["filter_config"]
    if (
        item["column_id"] != "created_at"
        or not isinstance(cfg, dict)
        or set(cfg) != {"filter_type", "filter_op", "filter_value"}
        or cfg["filter_type"] != "datetime"
        or cfg["filter_op"] != "between"
        or not isinstance(cfg["filter_value"], list)
        or len(cfg["filter_value"]) != 2
    ):
        return None
    try:
        start, end = BaseQueryBuilder.parse_time_range(filters, strict=True)
    except (TypeError, ValueError):
        return None
    if start is None or end is None or start >= end:
        return None
    return start, end


def _canonical_roots():
    resolved = resolved_id_expr("r.trace_session_id", "m")
    remap = remap_left_join("r.trace_session_id", "trace_session_id_remap", "m")
    return f"""
        SELECT {resolved} AS sid
        FROM (
            SELECT trace_session_id
            FROM spans FINAL
            WHERE project_id = %(project_id)s
              AND is_deleted = 0
              AND trace_session_id IS NOT NULL
              AND trace_session_id != toUUID('{NIL_UUID}')
              AND (parent_span_id IS NULL OR parent_span_id = '')
              AND start_time >= fromUnixTimestamp64Micro(%(start_date_us)s, 'UTC')
              AND start_time < fromUnixTimestamp64Micro(%(end_date_us)s, 'UTC')
        ) AS r
        {remap}
    """


def _params(project_id, start, end):
    return {
        "project_id": str(project_id),
        "start_date_us": _unix_microseconds(start),
        "end_date_us": _unix_microseconds(end),
    }


def _earlier_sessions():
    """The sessions with a root before ``%(began_us)s``, whichever version of
    the root says so: one deleted or moved since only leaves its session out."""
    resolved = resolved_id_expr("e.trace_session_id", "em")
    remap = remap_left_join("e.trace_session_id", "trace_session_id_remap", "em")
    return f"""
        SELECT {resolved} AS sid
        FROM (
            SELECT trace_session_id
            FROM spans
            WHERE project_id = %(began_project_id)s
              AND trace_session_id IS NOT NULL
              AND (parent_span_id IS NULL OR parent_span_id = '')
              AND start_time < fromUnixTimestamp64Micro(%(began_us)s, 'UTC')
        ) AS e
        {remap}
    """


def count_started(project_id, unit, filters, start):
    """How many units of the view began at ``start`` or later, for a view of the
    time from ``start`` on. Observe counts a session in every window it is
    active in; a count of the sessions that began in this one leaves out those
    with a turn before it. Raises when it takes longer than COUNT_MS."""
    if unit != "sessions":
        # A trace has the one root, and is in the view of the time it began in.
        return int(rows.count_population(project_id, unit, filters).count)
    window = date_window(unit, filters)
    if window:
        active, params = _canonical_roots(), _params(project_id, *window)
    else:
        builder, id_col = rows._builder(project_id, unit, filters)
        inner, params = builder.build_id_query()
        active = f"SELECT {id_col} AS sid FROM ({inner})"
    sql = f"""
        SELECT count() AS total
        FROM (SELECT DISTINCT sid FROM ({active}))
        WHERE sid NOT IN (
            SELECT sid FROM ({_earlier_sessions()})
            WHERE sid IN (SELECT sid FROM ({active}))
        )
    """
    began = {"began_project_id": str(project_id), "began_us": _unix_microseconds(start)}
    found = rows._ch(sql, {**params, **began}, cap_ms=COUNT_MS)
    return int(found[0]["total"]) if found else 0


def _pick(project_id, start, end, n, after, ceiling):
    params = {**_params(project_id, start, end), "page_size": n}
    conditions = []
    if after is not None:
        params["after_hash"] = after
        conditions.append("h > %(after_hash)s")
    if ceiling < HASH_MAX:
        params["ceiling"] = ceiling
        conditions.append("h <= %(ceiling)s")
    where = "WHERE " + " AND ".join(conditions) if conditions else ""
    # Hash only after a possible remap. Apply the range to canonical hashes,
    # before allocating one grouping state per unique session.
    sql = f"""
        SELECT rid, h FROM (
            SELECT toString(sid) AS rid, cityHash64(rid) AS h
            FROM ({_canonical_roots()})
        )
        {where}
        GROUP BY rid, h
        ORDER BY h, rid
        LIMIT %(page_size)s
        SETTINGS use_skip_indexes_if_final = 0, optimize_use_projections = 1,
                 max_bytes_before_external_group_by = 134217728
    """
    return [
        (str(row["rid"]), int(row["h"]))
        for row in rows._ch(sql, params)
        if row.get("rid")
    ]


def pick_rows(project_id, unit, filters, *, n, after):
    """Same row ordering and exclusive hash cursor as Instant eval."""
    if n <= 0:
        return []
    window = date_window(unit, filters)
    if not window:
        return rows.pick_rows(project_id, unit, filters, n=n, after=after)
    start, end = window
    ceiling = HASH_MAX
    if end - start > SHORT_WINDOW:
        ceiling = min(HASH_MAX, (after if after is not None else -1) + PREFIX)
    page = _pick(project_id, start, end, n, after, ceiling)
    if len(page) == n or ceiling == HASH_MAX:
        return page
    # The prefix is not a sampling approximation. If short, repeat against
    # all remaining keys so the answer still belongs to one query snapshot.
    return _pick(project_id, start, end, n, after, HASH_MAX)
