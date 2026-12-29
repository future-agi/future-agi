"""Shared SQL expression helpers for ClickHouse query builders."""

from tracer.services.clickhouse.v2.id_remap_sql import NIL_UUID


def period_aggregate_select(enabled: bool) -> str:
    """Select-list suffix that flags the whole-window grouping-set row."""
    return ", GROUPING(time_bucket) AS is_period_aggregate" if enabled else ""


def period_aggregate_group_by(columns: list[str], enabled: bool) -> str:
    """GROUP BY over ``columns``, plus a whole-window set without time_bucket.

    Both sets aggregate the same filtered rows, so uniqExact and quantileExact
    never aggregate bucket values.
    """
    bucket_group = ", ".join(columns)
    if not enabled:
        return f"GROUP BY {bucket_group}"
    period_group = ", ".join(c for c in columns if c != "time_bucket")
    return f"GROUP BY GROUPING SETS (({bucket_group}), ({period_group}))"


def nullable_score_project_expr(stamp: str) -> str:
    """For fallback readers only: normalize UUID's missing stamp to Nullable(UUID)'s NULL."""
    return f"nullIf({stamp}, toUUID('{NIL_UUID}'))"


def prompt_version_label_expr(prompt_version_id: str) -> str:
    """'<prompt name> <template version>' for a known version id; '' otherwise."""
    key = f"ifNull({prompt_version_id}, toUUID('{NIL_UUID}'))"
    return (
        f"if(dictHas('prompt_dict', {key}), concat("
        f"dictGet('prompt_dict', 'prompt_name', {key}), ' ', "
        f"dictGet('prompt_dict', 'template_version', {key})), '')"
    )


def annotation_numeric_value_expr(
    alias: str | None = None, nullable: bool = False
) -> str:
    """Return the ClickHouse expression for a numeric annotation value.

    Annotations may store the numeric value under either ``rating`` (star
    ratings) or ``value`` (legacy/numeric). This helper returns the
    ``if(JSONHas(...), ...)`` expression that picks whichever is present.

    Args:
        alias: Optional table alias. When provided, the column is
            referenced as ``{alias}.value``; otherwise it's a bare
            ``value`` reference.
        nullable: When True, returns ``Nullable(Float64)`` so missing /
            non-numeric values become SQL NULL instead of 0.0. Use this
            for aggregations (avg, sum, …) so absent values are skipped
            rather than dragging the result toward zero.
    """
    prefix = f"{alias}." if alias else ""
    if nullable:
        return (
            f"if(JSONHas({prefix}value, 'rating'), "
            f"JSONExtract({prefix}value, 'rating', 'Nullable(Float64)'), "
            f"JSONExtract({prefix}value, 'value', 'Nullable(Float64)'))"
        )
    return (
        f"if(JSONHas({prefix}value, 'rating'), "
        f"JSONExtractFloat({prefix}value, 'rating'), "
        f"JSONExtractFloat({prefix}value, 'value'))"
    )
