"""
Tracer Tasks Module

Re-exports all tasks from submodules for backward compatibility.
Tasks are organized by domain:

- error_analysis: Trace error analysis and clustering
- external_eval: External evaluation processing
- dataset: Dataset creation from spans
"""

# Dataset Tasks
from tracer.tasks.dataset import (
    CHUNK_SIZE,
    process_spans_chunk_task,
)

# Derived metric jobs
from tracer.tasks.derived_metric import (
    capture_derived_metric_snapshot,
    cleanup_derived_metric_snapshots,
    compute_derived_metric,
    dispatch_derived_metrics,
    refresh_derived_metric_project,
)

# Error Analysis Tasks
from tracer.tasks.error_analysis import (
    analyze_single_trace,
    cluster_project_errors,
    run_deep_analysis_on_demand,
)

# Eval Clustering Tasks
from tracer.tasks.eval_clustering import (
    cluster_eval_results_task,
)

# Exact aggregation refreshes
from tracer.tasks.exact_aggregation import refresh_exact_aggregation_snapshot

# External Eval Tasks
from tracer.tasks.external_eval import (
    process_external_evals,
)

# Trajectory store lifecycle (GC schedule and erasure workflow steps)
from tracer.tasks.trajectory_lifecycle import (
    trajectory_canary_report,
    trajectory_erasure_clear_seen,
    trajectory_erasure_delete_items,
    trajectory_erasure_gate,
    trajectory_erasure_invalidate,
    trajectory_erasure_stalled,
    trajectory_erasure_verify,
    trajectory_items_gc,
)

__all__ = [
    # Error Analysis
    "analyze_single_trace",
    "cluster_project_errors",
    "run_deep_analysis_on_demand",
    # Eval Clustering
    "cluster_eval_results_task",
    # External Eval
    "process_external_evals",
    # Dataset
    "process_spans_chunk_task",
    "CHUNK_SIZE",
    "refresh_exact_aggregation_snapshot",
    "capture_derived_metric_snapshot",
    "cleanup_derived_metric_snapshots",
    "compute_derived_metric",
    "dispatch_derived_metrics",
    "refresh_derived_metric_project",
    "trajectory_canary_report",
    "trajectory_erasure_clear_seen",
    "trajectory_erasure_delete_items",
    "trajectory_erasure_gate",
    "trajectory_erasure_invalidate",
    "trajectory_erasure_stalled",
    "trajectory_erasure_verify",
    "trajectory_items_gc",
]
