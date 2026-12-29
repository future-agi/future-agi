"""Whole-session detail reads over complete CH25 physical winners.

This is not the windowed session-list contract: detail metrics include every
live member span, including children, across the expanded canonical ID group.
Raw membership only discovers immutable keys. A replaced session ID, a cleared
ID, or a tombstone must still participate in FINAL before membership is tested.
"""

from typing import Any

from tracer.services.clickhouse.query_builders.trace_usage import (
    deterministic_sum_sql,
    source_summary_sql,
    usage_aggregate_sql,
    usage_coverage_sql,
)

_AGGREGATE_SPAN_COLUMNS = (
    "trace_id, id, start_time, end_time, parent_span_id, name, "
    "observation_type, service_name, cost, total_tokens, prompt_tokens, "
    "completion_tokens, end_user_id"
)

_TRACES_SPAN_COLUMNS = (
    "trace_id, id, start_time, parent_span_id, name, observation_type, "
    "service_name, status, latency_ms, cost, total_tokens, prompt_tokens, "
    "completion_tokens, input, output"
)

# So many names of a trace's failed tools go out with its row.
FAILED_TOOL_NAMES = 3

_TRACES_SPAN_COLUMNS_WITH_TRAJ = (
    _TRACES_SPAN_COLUMNS + ", input_item_hashes, output_item_hashes, tool_def_hashes, "
    "item_scope_id, payload_encoding, payload_envelope, created_at"
)

SESSION_OUTPUT_POINTER_COLUMNS: tuple[str, ...] = (
    "output_span_id",
    "output_item_scope_id",
    "output_payload_encoding",
    "output_payload_envelope",
    "output_created_at",
)


_USAGE_COVERAGE = usage_coverage_sql(
    attrs="spans.attrs_string", prefix="spans.", include_summary=True
)
_LIVE_SESSION_SPANS_TEMPLATE = """
    SELECT {columns}
    FROM spans FINAL
    PREWHERE project_id = %(project_id)s
      AND (observation_type, service_name, toStartOfHour(start_time), trace_id, id) IN (
          SELECT DISTINCT observation_type, service_name,
                          toStartOfHour(start_time), trace_id, id
          FROM spans
          PREWHERE project_id = %(project_id)s
            AND trace_session_id IN %(session_group_ids)s
      )
    WHERE trace_session_id IN %(session_group_ids)s AND is_deleted = 0
"""


_LIVE_SESSION_AGGREGATE_SPANS = _LIVE_SESSION_SPANS_TEMPLATE.format(
    columns=(
        f"{_AGGREGATE_SPAN_COLUMNS}, {_USAGE_COVERAGE} AS usage_coverage, "
        f"{source_summary_sql(attrs='spans.attrs_string')} AS source_summary_present"
    )
)
# Rank actual members, not raw candidates: a replacement may move a span
# between sessions, change its start time within the hour, or delete it.
_LIVE_SESSION_ORDER_SPANS = _LIVE_SESSION_SPANS_TEMPLATE.format(
    columns="trace_id, start_time, observation_type, service_name"
)

# A trace ID alone is not the table's leading sort key. Carry the prefixes
# from the selected traces so hydration can prune unrelated project granules.
# Recheck session membership after FINAL: another session can share a prefix.
_PAGE_TRACE_SPANS_TEMPLATE = f"""
    SELECT {{columns}},
        {_USAGE_COVERAGE} AS usage_coverage
    FROM spans FINAL
    PREWHERE project_id = %(project_id)s
      AND (observation_type, service_name, toStartOfHour(start_time), trace_id) IN (
          SELECT arrayJoin(trace_prefixes) FROM page_traces
      )
    WHERE trace_session_id IN %(session_group_ids)s AND is_deleted = 0
"""

# Do not let a profile or optimizer move mutable session membership ahead of
# replacement, or prune the newest version with a mutable-column skip index.
_FINAL_SETTINGS = """
    SETTINGS optimize_move_to_prewhere = 0,
             optimize_move_to_prewhere_if_final = 0,
             use_skip_indexes_if_final = 0,
             enable_optimize_predicate_expression_to_final_subquery = 0,
             query_plan_merge_expressions = 0
"""


def _params(project_id, session_group_ids):
    if not project_id or not isinstance(session_group_ids, (tuple, list)):
        raise ValueError("Session detail requires explicit project and group scope")
    if not session_group_ids or any(not value for value in session_group_ids):
        raise ValueError("Session detail requires a nonempty session group")
    return {
        "project_id": str(project_id),
        "session_group_ids": tuple(dict.fromkeys(map(str, session_group_ids))),
    }


def build_session_detail_aggregate_query(project_id, session_group_ids):
    return (
        f"""
        SELECT
            min(trace_start) AS session_start,
            max(trace_end) AS session_end,
            if(countIf(isNull(usage_cost)) > 0,
               CAST(NULL, 'Nullable(Float64)'), {deterministic_sum_sql("usage_cost")}) AS total_cost,
            sum(usage_total_tokens) AS total_tokens,
            count() AS total_traces,
            toString(argMaxIfMerge(user_state)) AS end_user_id,
            max(usage_source_summary_present) AS source_summary_present,
            sum(usage_request_count) AS observed_request_count
        FROM (
            SELECT
                trace_id,
                trace_start,
                trace_end,
                user_state,
                usage_metrics.2 AS usage_cost,
                usage_metrics.3 AS usage_total_tokens,
                usage_metrics.6 AS usage_source_summary_present,
                usage_metrics.7 AS usage_request_count
            FROM (
                SELECT trace_id, min(start_time) AS trace_start, max(end_time) AS trace_end,
                    {usage_aggregate_sql(prefix="live_session_spans.", coverage="live_session_spans.usage_coverage", source_summary="live_session_spans.source_summary_present", materialized=True)},
                    argMaxIfState(end_user_id,
                        tuple(start_time, trace_id, id, observation_type, service_name),
                        isNotNull(end_user_id)
                            AND end_user_id != toUUID('00000000-0000-0000-0000-000000000000')
                    ) AS user_state
                FROM ({_LIVE_SESSION_AGGREGATE_SPANS}) AS live_session_spans
                GROUP BY trace_id
            ) AS session_trace_usage_raw
            ARRAY JOIN trace_usage_metrics AS usage_metrics
        ) AS session_trace_usage
        {_FINAL_SETTINGS}
    """,
        _params(project_id, session_group_ids),
    )


# For sessions up to this size, the page selector can reread many of the
# same granules as hydration without skipping enough payload to pay for it.
_SINGLE_PASS_TRACE_LIMIT = 64


def build_session_detail_traces_query(
    project_id,
    session_group_ids,
    *,
    limit,
    offset,
    total_traces=None,
    include_trace_name=False,
):
    """One page of a session's traces, with each trace's message pair.

    A trace's messages come from its root (or, with no member root, its
    earliest member span), exactly as before, whenever that span carries any
    content. When it carries none, the earliest LLM span with input supplies
    the input and the latest LLM span with output supplies the output:
    single-LLM senders like OpenRouter Broadcast read both from that one
    generation span, while multi-step tool-calling agents like Google ADK pair
    the initial user prompt with the final assistant reply instead of an
    intermediate tool call.

    Each row also says how many tools the trace called, how many of those
    failed and the first names of them in the alphabet, and whether its root
    failed. They are counted over the spans this query reads anyway.
    """
    if type(limit) is not int or limit <= 0 or type(offset) is not int or offset < 0:
        raise ValueError(
            "Session detail pagination must be positive limit/nonnegative offset"
        )
    from tracer.services.clickhouse.v2.trajectory_hydration import (
        trajectory_read_state,
    )

    include_traj = trajectory_read_state().projects_pointers
    if include_traj:
        select_messages = """trace_input.1 AS input,
            trace_output.1 AS output,
            trace_input.2 AS id,
            trace_input.3 AS input_item_hashes,
            trace_output.3 AS output_item_hashes,
            trace_input.4 AS tool_def_hashes,
            trace_input.5 AS item_scope_id,
            trace_input.6 AS payload_encoding,
            trace_input.7 AS payload_envelope,
            trace_input.8 AS created_at,
            trace_output.2 AS output_span_id,
            trace_output.4 AS output_item_scope_id,
            trace_output.5 AS output_payload_encoding,
            trace_output.6 AS output_payload_envelope,
            trace_output.7 AS output_created_at"""
        root_tuple = (
            "tuple(input, output, id, input_item_hashes, output_item_hashes, "
            "tool_def_hashes, item_scope_id, payload_encoding, "
            "payload_envelope, created_at)"
        )
        first_input_expr = (
            "tuple(input, id, input_item_hashes, tool_def_hashes, "
            "item_scope_id, payload_encoding, payload_envelope, created_at)"
        )
        last_output_expr = (
            "tuple(output, id, output_item_hashes, item_scope_id, "
            "payload_encoding, payload_envelope, created_at)"
        )
        root_input_expr = (
            "tuple(root_messages.1, root_messages.3, root_messages.4, "
            "root_messages.6, root_messages.7, root_messages.8, "
            "root_messages.9, root_messages.10)"
        )
        root_output_expr = (
            "tuple(root_messages.2, root_messages.3, root_messages.5, "
            "root_messages.7, root_messages.8, root_messages.9, "
            "root_messages.10)"
        )
    else:
        select_messages = """trace_input AS input,
            trace_output AS output"""
        root_tuple = "tuple(input, output)"
        first_input_expr = "input"
        last_output_expr = "output"
        root_input_expr = "root_messages.1"
        root_output_expr = "root_messages.2"
    columns = _TRACES_SPAN_COLUMNS_WITH_TRAJ if include_traj else _TRACES_SPAN_COLUMNS
    trace_name_outer = "\n            trace_name," if include_trace_name else ""
    trace_name_inner = (
        """
            argMin(
                name,
                tuple(if(parent_span_id IS NULL OR parent_span_id = '', 0, 1),
                      start_time, id, observation_type, service_name)
            ) AS trace_name,"""
        if include_trace_name
        else ""
    )
    pagination = "LIMIT %(limit)s OFFSET %(offset)s"
    # The earlier aggregate is only a planning hint. Both plans apply LIMIT
    # and OFFSET in SQL even if membership changes after the aggregate.
    if total_traces is not None and total_traces <= max(
        limit, _SINGLE_PASS_TRACE_LIMIT
    ):
        live_trace_spans = _LIVE_SESSION_SPANS_TEMPLATE.format(
            columns=f"{columns}, {_USAGE_COVERAGE} AS usage_coverage"
        )
        selector = ""
        final_pagination = pagination
    else:
        live_trace_spans = _PAGE_TRACE_SPANS_TEMPLATE.format(columns=columns)
        selector = f"""
        WITH page_traces AS (
            SELECT trace_id, groupUniqArray(tuple(
                observation_type, service_name, toStartOfHour(start_time), trace_id
            )) AS trace_prefixes
            FROM ({_LIVE_SESSION_ORDER_SPANS}) AS session_members
            GROUP BY trace_id
            ORDER BY min(start_time) ASC, trace_id ASC
            {pagination}
        )
        """
        final_pagination = ""
    return (
        f"""
        {selector}
        SELECT
            trace_id,{trace_name_outer}
            {select_messages},
            root_latency_ms,
            tool_count,
            failed_tool_count,
            failed_tools,
            run_failed,
            usage_metrics.2 AS total_cost,
            trace_min_start_time,
            usage_metrics.3 AS total_tokens,
            usage_metrics.4 AS input_tokens,
            usage_metrics.5 AS output_tokens
        FROM (
        SELECT
            toString(trace_id) AS trace_id,{trace_name_inner}
            argMin(
                {root_tuple},
                tuple(if(parent_span_id IS NULL OR parent_span_id = '', 0, 1),
                      start_time, id, observation_type, service_name)
            ) AS root_messages,
            argMinIf(
                {first_input_expr},
                tuple(start_time, id, observation_type, service_name),
                observation_type = 'llm' AND input != ''
            ) AS first_llm_input,
            argMaxIf(
                {last_output_expr},
                tuple(start_time, id, observation_type, service_name),
                observation_type = 'llm' AND output != ''
            ) AS last_llm_output,
            if(
                root_messages.1 != '' OR root_messages.2 != ''
                    OR countIf(observation_type = 'llm' AND input != '') = 0,
                {root_input_expr},
                first_llm_input
            ) AS trace_input,
            if(
                root_messages.1 != '' OR root_messages.2 != ''
                    OR countIf(observation_type = 'llm' AND output != '') = 0,
                {root_output_expr},
                last_llm_output
            ) AS trace_output,
            min(CASE WHEN parent_span_id IS NULL OR parent_span_id = ''
                     THEN latency_ms ELSE NULL END) AS root_latency_ms,
            countIf(observation_type = 'tool') AS tool_count,
            countIf(observation_type = 'tool' AND status = 'ERROR')
                AS failed_tool_count,
            arraySlice(
                arraySort(groupUniqArrayIf(
                    name,
                    observation_type = 'tool' AND status = 'ERROR' AND name != ''
                )), 1, {FAILED_TOOL_NAMES}
            ) AS failed_tools,
            countIf(
                (parent_span_id IS NULL OR parent_span_id = '') AND status = 'ERROR'
            ) > 0 AS run_failed,
            {usage_aggregate_sql(prefix="live_session_spans.", coverage="live_session_spans.usage_coverage", materialized=True)},
            min(start_time) AS trace_min_start_time
        FROM ({live_trace_spans}) AS live_session_spans
        GROUP BY trace_id
        ) AS session_traces
        ARRAY JOIN trace_usage_metrics AS usage_metrics
        ORDER BY trace_min_start_time ASC, trace_id ASC
        {final_pagination}
        {_FINAL_SETTINGS}
    """,
        {
            **_params(project_id, session_group_ids),
            "limit": limit,
            "offset": offset,
        },
    )


def hydrate_session_detail_rows(
    rows: list[dict[str, Any]],
    query_fn: Any,
    *,
    project_id_fallback: str | None = None,
    state: Any,
    surface: str = "session_detail",
) -> list[dict[str, Any]]:
    """Hydrate session detail trace rows in place in one batched items read.

    When input and output come from the same span, the row is hydrated
    directly. When fallback splits input (first LLM) and output (last LLM)
    across two spans, each side is hydrated against its own span's pointers
    and envelopes, and their content states are merged. Output-span helper
    columns are stripped before returning.
    """
    from tracer.services.clickhouse.v2.trajectory_hydration import (
        CONTENT_INLINE,
        CONTENT_STATE_KEY,
        ENCODING_ITEMS_V1,
        hydrate_span_dicts,
    )
    from tracer.services.clickhouse.v2.trajectory_refs import _one_side_envelope

    direct_rows: list[dict[str, Any]] = []
    split_rows: list[dict[str, Any]] = []
    bindings: list[tuple[dict[str, Any], str, dict[str, Any]]] = []
    for row in rows:
        output_pointers = {
            column: row.pop(column, None) for column in SESSION_OUTPUT_POINTER_COLUMNS
        }
        output_span_id = output_pointers["output_span_id"]
        if output_span_id is None or output_span_id == row.get("id"):
            direct_rows.append(row)
            continue
        project_id = str(row.get("project_id") or project_id_fallback or "")
        if row.get("payload_encoding") == ENCODING_ITEMS_V1:
            input_span = {
                "id": row.get("id"),
                "project_id": project_id,
                "payload_encoding": ENCODING_ITEMS_V1,
                "payload_envelope": _one_side_envelope(
                    row.get("payload_envelope"), "in"
                ),
                "item_scope_id": row.get("item_scope_id"),
                "input_item_hashes": row.get("input_item_hashes"),
                "output_item_hashes": [],
                "tool_def_hashes": row.get("tool_def_hashes"),
                "created_at": row.get("created_at"),
                "input": row.get("input"),
                "output": "",
            }
            split_rows.append(input_span)
            bindings.append((row, "input", input_span))
        if output_pointers["output_payload_encoding"] == ENCODING_ITEMS_V1:
            output_span = {
                "id": output_span_id,
                "project_id": project_id,
                "payload_encoding": ENCODING_ITEMS_V1,
                "payload_envelope": _one_side_envelope(
                    output_pointers["output_payload_envelope"], "out"
                ),
                "item_scope_id": output_pointers["output_item_scope_id"],
                "input_item_hashes": [],
                "output_item_hashes": row.get("output_item_hashes"),
                "tool_def_hashes": [],
                "created_at": output_pointers["output_created_at"],
                "input": "",
                "output": row.get("output"),
            }
            split_rows.append(output_span)
            bindings.append((row, "output", output_span))
    hydrate_span_dicts(
        [*direct_rows, *split_rows],
        query_fn,
        project_id_fallback=project_id_fallback,
        state=state,
        surface=surface,
    )
    for row, side_field, synthetic in bindings:
        row[side_field] = synthetic.get(side_field)
        if CONTENT_STATE_KEY in synthetic:
            states = row.setdefault(
                CONTENT_STATE_KEY,
                {"input": CONTENT_INLINE, "output": CONTENT_INLINE},
            )
            states[side_field] = synthetic[CONTENT_STATE_KEY][side_field]
    return rows
