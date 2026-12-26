"""Shaping applied to every dashboard query result as it leaves the backend."""

from typing import Any


def with_series_shown(result: Any) -> Any:
    """Return ``result`` with ``series_shown`` on each metric that has a series count.

    Runs on fresh and cached payloads alike, so snapshots written before the
    field existed are served with it. Never mutates ``result``: a cached
    snapshot may be the object passed in.
    """
    if not isinstance(result, dict) or not isinstance(result.get("metrics"), list):
        return result
    return {
        **result,
        "metrics": [
            (
                {**metric, "series_shown": len(metric["series"])}
                if isinstance(metric, dict) and "series_total" in metric
                else metric
            )
            for metric in result["metrics"]
        ],
    }
