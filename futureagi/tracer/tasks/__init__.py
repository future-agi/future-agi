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
    SpansUnavailableForExport,
    process_spans_chunk_task,
    write_spans_to_dataset,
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
    sweep_eval_clustering,
)

# Exact aggregation refreshes
from tracer.tasks.exact_aggregation import refresh_exact_aggregation_snapshot

# External Eval Tasks
from tracer.tasks.external_eval import (
    process_external_evals,
)

# Trajectory store canary report (hourly schedule; read-only)
from tracer.tasks.trajectory_canary import trajectory_canary_report

__all__ = [
    # Error Analysis
    "analyze_single_trace",
    "cluster_project_errors",
    "run_deep_analysis_on_demand",
    # Eval Clustering
    "cluster_eval_results_task",
    "sweep_eval_clustering",
    # External Eval
    "process_external_evals",
    # Dataset
    "process_spans_chunk_task",
    "SpansUnavailableForExport",
    "write_spans_to_dataset",
    "CHUNK_SIZE",
    "refresh_exact_aggregation_snapshot",
    "capture_derived_metric_snapshot",
    "cleanup_derived_metric_snapshots",
    "compute_derived_metric",
    "dispatch_derived_metrics",
    "refresh_derived_metric_project",
    "trajectory_canary_report",
]
