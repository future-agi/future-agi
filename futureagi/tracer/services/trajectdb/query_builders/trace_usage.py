"""Usage and capture-coverage expressions for native TrajectDB spans."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any, Literal, TypedDict

from .why_decompose import SUMMARY_NAME, usage_ctes
from .why_decompose import USAGE_COLUMNS as LIVE_USAGE_COLUMNS

USAGE_COLUMNS = ("cost_usd", "total_tokens", "input_tokens", "output_tokens")


class CaptureCoverage(TypedDict):
    scope: Literal["observed_requests"]
    source_summary_present: bool
    request_count: int
    coverage_unknown: bool
    known_cost: int
    unknown_cost: int
    total: int


def is_usage_summary_candidate(span: Mapping[str, Any]) -> bool:
    return span.get("name") == SUMMARY_NAME


def repeated_usage_summary_ids(spans: Sequence[Mapping[str, Any]]) -> set[str]:
    counts: dict[str, int] = {}
    for span in spans:
        if is_usage_summary_candidate(span):
            ident = str(span.get("span_id") or span.get("id") or "")
            counts[ident] = counts.get(ident, 0) + 1
    return {ident for ident, count in counts.items() if count > 1}


def usage_coverage_sql(*, alias: str = "s", include_summary: bool = True, **_: Any) -> str:
    known = f"({alias}.cost_unknown = 0 AND ({alias}.cost_usd != 0 OR {alias}.input_tokens > 0 OR {alias}.output_tokens > 0 OR {alias}.total_tokens > 0))"
    if include_summary:
        known = f"({known} OR {alias}.name = '{SUMMARY_NAME}')"
    return f"if({known}, 1, 0)"


def ordered_float_sum_sql(values: str) -> str:
    """TrajectDB has a scalar ``sumKahan`` aggregate, no arrayReduce variant."""
    return f"sumKahan({values})"


def deterministic_sum_sql(expr: str) -> str:
    return f"sumKahan({expr})"


def usage_rows_sql(where: str) -> str:
    """One row per trace of the spans that ``where`` selects, with the usage that
    counts: ``trace_id``, ``cost_usd``, ``input_tokens``, ``output_tokens`` and
    ``cost_unknown``.

    An agent span repeats what the model calls under it used. The rule that
    leaves it out is ``why_decompose.usage_ctes``, the one the change
    explanations use. A trace of which no span counts has no row.
    """
    return f"""(
        WITH live AS (
            SELECT {LIVE_USAGE_COLUMNS} FROM spans WHERE {where} AND trace_id != ''
        ), {usage_ctes()}
        SELECT used_trace AS trace_id, used_cost AS cost_usd,
            used_input AS input_tokens, used_output AS output_tokens, cost_unknown
        FROM trace_usage
    )"""  # noqa: S608 - fragments built in code; values are bound


def usage_aggregate_sql(*, alias: str = "", prefix: str = "", **_: Any) -> str:
    """Totals over ``usage_rows_sql``, never over ``spans``: there an agent span
    and the calls it wraps would both count."""
    p = prefix or alias
    p = f"{p}." if p and not p.endswith(".") else p
    return ",\n".join(
        (
            f"round(sum({p}cost_usd), 12) AS total_cost",
            f"sum({p}cost_unknown) AS unknown_cost_count",
            f"sum({p}input_tokens) + sum({p}output_tokens) AS total_tokens",
            f"sum({p}input_tokens) AS input_tokens",
            f"sum({p}output_tokens) AS output_tokens",
        )
    )


def capture_coverage_from_counts(
    known_cost: int = 0,
    unknown_cost: int = 0,
    total: int = 0,
    *,
    source_summary_present: bool = False,
    request_count: int = 0,
) -> CaptureCoverage | None:
    """Build the public coverage witness without inferring completeness."""
    if source_summary_present is False and request_count == 0 and known_cost == 0 and unknown_cost == 0 and total == 0:
        return None
    if source_summary_present:
        return {
            "scope": "observed_requests",
            "source_summary_present": True,
            "request_count": int(request_count),
            "coverage_unknown": True,
            "known_cost": int(known_cost),
            "unknown_cost": int(unknown_cost),
            "total": int(total),
        }
    return {
        "scope": "observed_requests",
        "source_summary_present": False,
        "request_count": int(request_count),
        "coverage_unknown": bool(unknown_cost),
        "known_cost": int(known_cost),
        "unknown_cost": int(unknown_cost),
        "total": int(total),
    }


def source_summary_sql(*, attrs: str = "attributes") -> str:
    return f"ifNull(JSONExtractString({attrs}, 'fi.usage.scope'), '')"


def repeated_usage_ids_sql(*, child_condition: str = "1") -> str:
    return f"SELECT span_id FROM spans WHERE ({child_condition}) GROUP BY span_id HAVING count() > 1"


__all__ = ["CaptureCoverage", "SUMMARY_NAME", "USAGE_COLUMNS", "capture_coverage_from_counts", "deterministic_sum_sql", "is_usage_summary_candidate", "ordered_float_sum_sql", "repeated_usage_ids_sql", "repeated_usage_summary_ids", "source_summary_sql", "usage_aggregate_sql", "usage_coverage_sql", "usage_rows_sql"]
