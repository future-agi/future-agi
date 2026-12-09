"""Shared SQL expression helpers for ClickHouse query builders."""

from typing import Optional

from tracer.services.clickhouse.v2.id_remap_sql import NIL_UUID


def nullable_score_project_expr(stamp: str) -> str:
    """For fallback readers only: normalize UUID's missing stamp to Nullable(UUID)'s NULL."""
    return f"nullIf({stamp}, toUUID('{NIL_UUID}'))"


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


# Annotation label types whose scores reduce to one number per score row, as the
# annotation chart reads them: the average of a numeric or star score, and the
# share (0 to 100) of thumbs or categorical scores matching one value.
ANNOTATION_VALUE_OUTPUT_TYPES = ("float", "bool", "str_list")


def annotation_score_value_expr(
    output_type: str, alias: Optional[str] = None, match_param: str = "match"
) -> Optional[str]:
    """Return one score row's value for an annotation label's output type.

    - ``float``: the numeric value (``rating`` or ``value``), NULL when absent,
      so ``avg()`` skips it.
    - ``bool``: 100.0 when the thumbs value equals ``%(match_param)s``
      (``'up'`` or ``'down'``), else 0.0; ``avg()`` is the percentage.
    - ``str_list``: 100.0 when the selected options hold ``%(match_param)s``,
      else 0.0; ``avg()`` is the percentage.

    Returns None for any other output type (a text label has no value).
    """
    prefix = f"{alias}." if alias else ""
    if output_type == "float":
        return annotation_numeric_value_expr(alias, nullable=True)
    if output_type == "bool":
        return (
            f"CASE WHEN JSONExtractString({prefix}value, 'value') = "
            f"%({match_param})s THEN 100.0 ELSE 0.0 END"
        )
    if output_type == "str_list":
        return (
            f"CASE WHEN has(JSONExtract({prefix}value, 'selected', "
            f"'Array(String)'), %({match_param})s) THEN 100.0 ELSE 0.0 END"
        )
    return None
