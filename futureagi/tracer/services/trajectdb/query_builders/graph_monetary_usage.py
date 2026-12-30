"""Native monetary and token expressions used by graph builders."""
from __future__ import annotations


def graph_monetary_rows_sql(*, source: str = "spans", columns: tuple[str, ...] = (), child_condition: str = "1") -> str:
    del columns, child_condition
    return f"""SELECT trace_id, sumKahan(ifNull(cost_usd, 0)) AS total_cost,
       sum(ifNull(cost_unknown, 0)) AS unknown_cost_count,
       sum(ifNull(input_tokens, 0) + ifNull(output_tokens, 0)) AS total_tokens,
       sum(ifNull(input_tokens, 0)) AS input_tokens,
       sum(ifNull(output_tokens, 0)) AS output_tokens
FROM {source}
GROUP BY trace_id"""


def field(name: str, alias: str = "s") -> str:
    return {"cost": f"ifNull({alias}.cost_usd, 0)", "total_tokens": f"ifNull({alias}.total_tokens, 0)", "input_tokens": f"ifNull({alias}.input_tokens, 0)", "output_tokens": f"ifNull({alias}.output_tokens, 0)"}.get(name, f"ifNull({alias}.{name}, 0)")


__all__ = ["field", "graph_monetary_rows_sql"]
