"""Sizes and limits of each profile.

``ci``     about a minute on a laptop: the same gates on small data.
``scale``  a real load that a shared workstation can carry: one server at a
           time, 512 MB per query, 4 GB per server.
``full``   for a Linux VM of its own. ``--set`` takes any size to millions.
"""

from __future__ import annotations

from typing import Any, Dict

# What the server may use, and when the harness stops it to save the host.
LIMITS: Dict[str, Dict[str, float]] = {
    "ci": {"max_query_memory_mb": 512, "memory_limit_gb": 4, "min_disk_gb": 5, "min_free_memory_percent": 15},
    "scale": {"max_query_memory_mb": 512, "memory_limit_gb": 4, "min_disk_gb": 35, "min_free_memory_percent": 20},
    "full": {"max_query_memory_mb": 2048, "memory_limit_gb": 24, "min_disk_gb": 50, "min_free_memory_percent": 20},
}

PROFILES: Dict[str, Dict[str, Dict[str, Any]]] = {
    "ci": {
        "S-01": {"seed": 1, "spans": 2_500, "batch_spans": 250, "writers": 4, "projects": 4, "replay_fraction": 0.25,
                 "writer_sweep": [1], "sweep_spans": 500, "full_chunks": 1, "sketch_ab_spans": 0},
        "S-02": {"seed": 1, "spans": 2_500, "batch_spans": 500, "projects": 3, "flush": False, "workers": 8, "processes": 2,
                 "seconds": 2, "quiet_seconds": 0.5, "present_form_workers": [4], "present_form_seconds": 0.5,
                 "ingest_writers": 1, "ingest_rate": 500},
        "S-03": {"seed": 1, "elephant": [400, 200], "small_tenants": 3, "small_rows": 100, "batch_rows": 500, "latency_samples": 15,
                 "latency_seconds": 1, "recall_queries": 15, "leak_queries": 40, "leak_workers": 8, "single_deletes": 3,
                 "mixed_rows": 150, "mixed_queries": 3, "cache_rows": 200},
        "S-04": {"seed": 1, "rows": 2_000, "updated": 0.5, "deleted": 0.1, "writers": 4, "batch_rows": 250, "metric_rows": 500, "stale_seconds": 0},
        "S-05": {"seed": 1, "tenants": 4, "attempts": 130, "workers": 16, "traces_per_tenant": 2},
        "S-06": {"seed": 1, "traces": 40, "purge": 4, "cleanup": True},
        "S-07": {"seed": 1, "cycles": 1, "writers": 4, "batch_rows": 100, "min_acked": 12, "vector_rows": 20},
    },
    "scale": {
        "S-01": {"seed": 1, "spans": 75_000, "batch_spans": 500, "writers": 8, "projects": 10, "replay_fraction": 0.1,
                 "writer_sweep": [1, 4, 16], "sweep_spans": 5_000, "full_chunks": 4, "sketch_ab_spans": 50_000},
        "S-02": {"seed": 1, "spans": 50_000, "batch_spans": 1_000, "projects": 10, "flush": True, "workers": 12, "processes": 4,
                 "seconds": 90, "quiet_seconds": 10, "present_form_workers": [2, 4, 8, 12], "present_form_seconds": 15,
                 "ingest_writers": 2, "ingest_rate": 500},
        "S-03": {"seed": 1, "elephant": [10_000, 5_000], "small_tenants": 5, "small_rows": 1_000, "batch_rows": 800, "latency_samples": 300,
                 "latency_seconds": 60, "recall_queries": 100, "leak_queries": 500, "leak_workers": 12, "single_deletes": 50,
                 "mixed_rows": 3_000, "mixed_queries": 20, "cache_rows": 5_000},
        "S-04": {"seed": 1, "rows": 12_500, "updated": 0.5, "deleted": 0.1, "writers": 8, "batch_rows": 1_000, "metric_rows": 5_000, "stale_seconds": 90},
        "S-05": {"seed": 1, "tenants": 20, "attempts": 1_200, "workers": 12, "traces_per_tenant": 10},
        "S-06": {"seed": 1, "traces": 2_000, "purge": 150, "cleanup": True},
        "S-07": {"seed": 1, "cycles": 5, "writers": 12, "batch_rows": 300, "min_acked": 80, "vector_rows": 100},
    },
    "full": {
        "S-01": {"seed": 1, "spans": 250_000, "batch_spans": 500, "writers": 8, "projects": 10, "replay_fraction": 0.1,
                 "writer_sweep": [1, 4, 16, 32], "sweep_spans": 20_000, "full_chunks": 12, "sketch_ab_spans": 100_000},
        "S-02": {"seed": 1, "spans": 150_000, "batch_spans": 1_000, "projects": 10, "flush": True, "workers": 32, "processes": 8,
                 "seconds": 300, "quiet_seconds": 20, "present_form_workers": [4, 8, 16, 32], "present_form_seconds": 30,
                 "ingest_writers": 2, "ingest_rate": 2_000},
        "S-03": {"seed": 1, "elephant": [25_000, 10_000, 10_000, 5_000], "small_tenants": 10, "small_rows": 1_000, "batch_rows": 800,
                 "latency_samples": 300, "latency_seconds": 120, "recall_queries": 100, "leak_queries": 500, "leak_workers": 32,
                 "single_deletes": 50, "mixed_rows": 6_000, "mixed_queries": 20, "cache_rows": 50_000},
        "S-04": {"seed": 1, "rows": 100_000, "updated": 0.5, "deleted": 0.1, "writers": 8, "batch_rows": 2_000, "metric_rows": 20_000, "stale_seconds": 90},
        "S-05": {"seed": 1, "tenants": 20, "attempts": 10_000, "workers": 32, "traces_per_tenant": 20},
        "S-06": {"seed": 1, "traces": 20_000, "purge": 500, "cleanup": True},
        "S-07": {"seed": 1, "cycles": 20, "writers": 32, "batch_rows": 500, "min_acked": 300, "vector_rows": 200},
    },
}
