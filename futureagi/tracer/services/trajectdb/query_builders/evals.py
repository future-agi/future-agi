"""Eval and annotation rows as the Observe builders read them.

``trajectdb pg-mirror`` lands evals in ``pg_tracer_eval_logger`` and annotations
in ``pg_model_hub_score``. Nothing writes the built-in ``scores``: a read of it
answers 200 and is empty.

The eval table has no project column. So every read names its eval configs, and
the caller takes them from the project's own. A read whose configs come from a
request goes through ``project_evals_sql``, which also checks the target.
"""

from __future__ import annotations

from collections.abc import Iterable
from datetime import timedelta
from typing import Any, Final

from tracer.services.trajectdb.consistency import mirror_target
from tracer.services.trajectdb.query_builders.base import BaseQueryBuilder
from tracer.services.trajectdb.query_builders.expressions import (
    annotation_numeric_value_expr,
)
from tracer.services.trajectdb.query_builders.filters import span_filter_leaves
from tracer.services.trajectdb.query_builders.merged_ids import has_id_sql
from tracer.services.trajectdb.query_builders.why_events import (
    EVAL_LIVE_PREDICATE,
    EVAL_TABLE,
    _eval_time_sql,
)

ANNOTATION_TABLE: Final = mirror_target("model_hub_score")

# One eval row per row, under the names the list pages read.
EVAL_ROW_COLUMNS = f"""id AS score_id, custom_eval_config_id AS name,
            output_float AS value_num, output_bool AS value_bool,
            output_str AS value_cat, output_str_list AS value_list,
            output_bool AS pass, eval_explanation AS rationale, status,
            {_eval_time_sql("created_at")} AS created_ns"""
ANNOTATION_ROW_COLUMNS = f"""id AS score_id, label_id AS name, value,
            {annotation_numeric_value_expr(nullable=True)} AS value_num,
            JSONExtractString(ifNull(value, ''), 'value') AS value_cat,
            annotator_id, notes AS rationale,
            {_eval_time_sql("created_at")} AS created_ns"""


def id_list(values: Iterable[Any] | None) -> list[str]:
    return list(dict.fromkeys(str(value) for value in values or () if value))


def evals_of_configs_sql(config_ids: Iterable[Any] | None, params: dict[str, Any]) -> str:
    """Live eval rows of these configs. No config selects nothing."""
    params["eval_config_ids"] = id_list(config_ids)
    return (
        f"{EVAL_LIVE_PREDICATE} AND "
        "custom_eval_config_id IN {eval_config_ids:Array(String)}"
    )


def matching_targets_sql(builder: BaseQueryBuilder, params: dict[str, Any], *, spans: bool, trace: str, span: str, session: str) -> str:
    """The condition that an eval's or annotation's target meets the builder's
    filters. Its time filters choose the rows, not the targets.

    A trace meets each filter with any of its spans, and so does a session. A
    target's spans can start a day before the window. ``trace``, ``span`` and
    ``session`` name the target's columns; ``spans`` asks for the span itself.
    """
    filters = [item for item in builder.filters if not builder.is_datetime_filter(item)]
    if not filters:
        return "1 = 1"
    window = builder.ns_bounds(params, builder.start_date - timedelta(days=1), builder.end_date, "target")
    scope = f"{builder.project_where()} AND {window}"
    values: dict[str, Any] = {}
    leaves = span_filter_leaves(filters, values, project=builder.project_predicate())

    def met(target: str, key: str) -> str:
        # ``''`` is no target: a span without a session is in no session.
        found = " AND ".join(
            f"{target} IN (SELECT {key} FROM spans WHERE {scope} AND {has_id_sql(key)} AND ({leaf}) GROUP BY {key})"
            for leaf in leaves
        )
        return f"ifNull({target}, '') != '' AND {found}"

    if spans:
        met_sql = met(span, "span_id")
    else:
        of_span = f"{span} IN (SELECT span_id FROM spans WHERE {scope} AND {met('trace_id', 'trace_id')} GROUP BY span_id)"
        met_sql = f"({met(trace, 'trace_id')}) OR ({of_span}) OR ({met(session, 'session_id')})"
    # The caller has parameters of its own, and the compiler starts from 1.
    for name in sorted(values, key=len, reverse=True):
        met_sql = met_sql.replace(f"{{{name}:", f"{{target_{name}:")
    params.update({f"target_{name}": value for name, value in values.items()})
    return f"({met_sql})"


def project_evals_sql(relation: str, project: str) -> str:
    """The rows of ``relation`` (``why_events.eval_rows_sql``) whose trace or
    session is of the project that ``project`` selects.

    A config id that came from a request may be another customer's. ``spans``
    is grouped first, so the join reads one row per trace.
    """
    return f"""(
        SELECT e.log_id AS log_id, e.config_id AS config_id,
            e.eval_trace AS eval_trace, e.eval_span AS eval_span,
            e.eval_session AS eval_session, e.target_type AS target_type,
            e.created_ns AS created_ns, e.output_bool AS output_bool,
            e.output_float AS output_float, e.output_str AS output_str,
            e.output_str_list AS output_str_list,
            e.row_completed AS row_completed
        FROM {relation} AS e
        LEFT JOIN (
            SELECT trace_id AS own_trace FROM spans
            WHERE {project} AND is_deleted = 0 GROUP BY own_trace
        ) AS own_traces ON own_traces.own_trace = e.eval_trace
        LEFT JOIN (
            SELECT trace_session_id AS own_session FROM curated_trace_sessions
            WHERE {project} GROUP BY own_session
        ) AS own_sessions ON own_sessions.own_session = e.eval_session
        WHERE own_traces.own_trace IS NOT NULL
           OR own_sessions.own_session IS NOT NULL
    )"""  # noqa: S608 - fragments built in code; values are bound


__all__ = [
    "ANNOTATION_ROW_COLUMNS",
    "ANNOTATION_TABLE",
    "EVAL_LIVE_PREDICATE",
    "EVAL_ROW_COLUMNS",
    "EVAL_TABLE",
    "evals_of_configs_sql",
    "id_list",
    "matching_targets_sql",
    "project_evals_sql",
]
