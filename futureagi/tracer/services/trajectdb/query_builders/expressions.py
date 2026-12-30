"""Safe reusable SQL expressions for dashboard and graph queries."""
from __future__ import annotations


def period_aggregate_select(enabled: bool) -> str:
    return ",\n       0 AS is_period_aggregate" if enabled else ""


def period_aggregate_group_by(columns: list[str], enabled: bool) -> str:
    # Period totals are a separate UNION branch in callers. This function only
    # renders the ordinary grouping list and never relies on grouping metadata.
    return ", ".join(columns)


def nullable_score_project_expr(stamp: str) -> str:
    return f"ifNull({stamp}, 0.0)"


def prompt_version_label_expr(prompt_version_id: str) -> str:
    # Prompt labels are mirrored as a normal table. A caller can join it when
    # labels are needed. The fallback is stable and does not query dictionaries.
    return f"ifNull({prompt_version_id}, '')"


def annotation_numeric_value_expr(alias: str | None = None, nullable: bool = False) -> str:
    """The number of a mirrored annotation: its ``rating`` (stars) or ``value``.

    ``nullable`` leaves NULL where there is none, so that an average skips it."""
    column = f"ifNull({alias}.value, '')" if alias else "ifNull(value, '')"
    expression = (
        f"if(JSONHas({column}, 'rating'), "
        f"JSONExtract({column}, 'rating', 'Nullable(Float64)'), "
        f"JSONExtract({column}, 'value', 'Nullable(Float64)'))"
    )
    return expression if nullable else f"ifNull({expression}, 0.0)"


def utc_timestamp_expr(column: str) -> str:
    return f"toDateTime({column} / 1000000000, 'UTC')"


__all__ = ["annotation_numeric_value_expr", "nullable_score_project_expr", "period_aggregate_group_by", "period_aggregate_select", "prompt_version_label_expr", "utc_timestamp_expr"]
