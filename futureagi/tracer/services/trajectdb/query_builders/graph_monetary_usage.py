"""Native monetary and token expressions used by graph builders."""
from __future__ import annotations

from .trace_usage import usage_aggregate_sql, usage_rows_sql


def graph_monetary_rows_sql(*, where: str) -> str:
    """Per trace of the spans that ``where`` selects, the usage that counts."""
    return f"""SELECT trace_id,
       {usage_aggregate_sql()}
FROM {usage_rows_sql(where)} AS used
GROUP BY trace_id"""


def field(name: str, alias: str = "") -> str:
    p = f"{alias}." if alias else ""
    return {"cost": f"ifNull({p}cost_usd, 0)", "total_tokens": f"ifNull({p}total_tokens, 0)", "input_tokens": f"ifNull({p}input_tokens, 0)", "output_tokens": f"ifNull({p}output_tokens, 0)"}.get(name, f"ifNull({p}{name}, 0)")


__all__ = ["field", "graph_monetary_rows_sql"]
