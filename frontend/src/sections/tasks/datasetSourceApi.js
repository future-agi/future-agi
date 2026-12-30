/**
 * Helpers & endpoint builders for dataset-sourced Eval Tasks (E729-5).
 *
 * Kept self-contained so task and DataTab surfaces stay decoupled from
 * shared axios endpoint tables.
 */

export const EVAL_TASK_DATASET_SOURCE_URL = "/tracer/eval-task/dataset-source/";

export const evalTaskDatasetProgressUrl = (taskId) =>
  `/tracer/eval-task/${encodeURIComponent(taskId)}/dataset-progress/`;

export const evalTaskRunDatasetUrl = (taskId) =>
  `/tracer/eval-task/${encodeURIComponent(taskId)}/dataset-run/`;

/**
 * Build a 1-click URL that opens TaskCreatePage pre-filled for a dataset.
 */
export function buildDatasetTaskCreateUrl({
  datasetId,
  datasetName = "",
  datasetVersionId = "",
  rowIds = null,
  returnTo = "",
} = {}) {
  const params = new URLSearchParams();
  params.set("source", "dataset");
  if (datasetId) params.set("datasetId", String(datasetId));
  if (datasetName) params.set("datasetName", String(datasetName));
  if (datasetVersionId) params.set("datasetVersionId", String(datasetVersionId));
  if (Array.isArray(rowIds) && rowIds.length > 0) {
    params.set("rowIds", rowIds.map((id) => String(id)).join(","));
  }
  if (returnTo && returnTo.startsWith("/") && !returnTo.startsWith("//")) {
    params.set("returnTo", returnTo);
  }
  return `/dashboard/tasks/create?${params.toString()}`;
}

/**
 * Parse `?source=dataset&datasetId=...&datasetName=...` URL query parameters.
 */
export function parseDatasetSourceParams(searchParams) {
  if (!searchParams) {
    return {
      sourceType: "trace",
      datasetId: "",
      datasetName: "",
      datasetVersionId: "",
      rowIds: null,
    };
  }
  const rawSource = (searchParams.get("source") || "").toLowerCase();
  const datasetId = (searchParams.get("datasetId") || "").trim();
  const datasetName = (searchParams.get("datasetName") || "").trim();
  const datasetVersionId = (searchParams.get("datasetVersionId") || "").trim();
  const rawRowIds = (searchParams.get("rowIds") || "").trim();
  const rowIds = rawRowIds
    ? rawRowIds
        .split(",")
        .map((item) => item.trim())
        .filter(Boolean)
    : null;
  const sourceType =
    rawSource === "dataset" || Boolean(datasetId) ? "dataset" : "trace";

  return {
    sourceType,
    datasetId,
    datasetName,
    datasetVersionId,
    rowIds: rowIds && rowIds.length > 0 ? rowIds : null,
  };
}

/**
 * Keys a dataset-source task stores in `filters_applied` next to the trace
 * filters (backend DATASET_FILTER_KEYS). They describe the source, never a
 * trace filter, so they must not become filter chips.
 */
export const DATASET_SOURCE_FILTER_KEYS = Object.freeze([
  "source_type",
  "dataset_id",
  "dataset_name",
  "dataset_version_id",
  "row_ids",
  "column_mapping",
  "dataset_progress",
]);

/**
 * Extract normalized dataset-source metadata from an EvalTask detail object,
 * or return null for live trace tasks.
 */
export function extractTaskDatasetSource(taskDetails) {
  if (!taskDetails || typeof taskDetails !== "object") return null;
  const explicit = taskDetails.dataset_source;
  const filters = taskDetails.filters_applied || taskDetails.filters || {};

  const sourceType =
    taskDetails.source_type ||
    explicit?.source_type ||
    filters?.source_type ||
    "trace";
  const datasetId = explicit?.dataset_id || filters?.dataset_id || "";

  if (sourceType !== "dataset" || !datasetId) return null;

  return {
    sourceType: "dataset",
    datasetId: String(datasetId),
    datasetName: String(explicit?.dataset_name || filters?.dataset_name || ""),
    datasetVersionId: String(
      explicit?.dataset_version_id || filters?.dataset_version_id || "",
    ),
    rowIds: Array.isArray(explicit?.row_ids)
      ? explicit.row_ids
      : Array.isArray(filters?.row_ids)
        ? filters.row_ids
        : null,
    columnMapping:
      explicit?.column_mapping && typeof explicit.column_mapping === "object"
        ? explicit.column_mapping
        : filters?.column_mapping && typeof filters.column_mapping === "object"
          ? filters.column_mapping
          : {},
  };
}

/**
 * Normalize progress metrics into safe numbers and status labels.
 */
export function normalizeDatasetProgress(raw) {
  if (!raw || typeof raw !== "object") {
    return {
      totalRows: 0,
      scoredRows: 0,
      failedRows: 0,
      pendingRows: 0,
      percentComplete: 0,
      status: "pending",
      datasetName: "",
    };
  }
  const totalRows = Math.max(0, Number(raw.total_rows ?? 0) || 0);
  const scoredRows = Math.max(0, Number(raw.scored_rows ?? 0) || 0);
  const failedRows = Math.max(0, Number(raw.failed_rows ?? 0) || 0);
  const pendingRows = Math.max(
    0,
    raw.pending_rows != null
      ? Number(raw.pending_rows) || 0
      : totalRows - scoredRows - failedRows,
  );
  const percentComplete =
    raw.percent_complete != null
      ? Math.min(100, Math.max(0, Number(raw.percent_complete) || 0))
      : totalRows > 0
        ? Math.round((100 * (scoredRows + failedRows)) / totalRows)
        : 0;

  return {
    totalRows,
    scoredRows,
    failedRows,
    pendingRows,
    percentComplete,
    status: raw.status || "pending",
    datasetName: raw.dataset_name || "",
  };
}

const toNonNegativeCount = (value) => Math.max(0, Number(value ?? 0) || 0);

/**
 * Derive honest user-facing toast/alert feedback from a
 * `POST /tracer/eval-task/{id}/dataset-run/` response so zero-row runs never
 * claim a green completion.
 */
export function describeDatasetRunOutcome(raw, { forceRescore = false } = {}) {
  if (!raw || typeof raw !== "object") {
    return {
      variant: "warning",
      message:
        "No rows were scored. Dataset scoring did not return progress for this eval task.",
    };
  }

  const normalized = normalizeDatasetProgress(raw);
  const newlyScoredRows = toNonNegativeCount(raw.newly_scored_rows);
  const newlyFailedRows = toNonNegativeCount(raw.newly_failed_rows);
  const skippedExistingRows = toNonNegativeCount(raw.skipped_existing_rows);
  const dispatchedRows = toNonNegativeCount(raw.dispatched_rows);
  const alreadyScoredRows =
    raw.already_scored_rows != null
      ? toNonNegativeCount(raw.already_scored_rows)
      : Math.max(normalized.scoredRows, skippedExistingRows);

  if (newlyScoredRows > 0) {
    if (newlyFailedRows > 0) {
      return {
        variant: "warning",
        message: forceRescore
          ? `Dataset re-scoring completed with errors (${newlyScoredRows} scored, ${newlyFailedRows} failed).`
          : `Dataset scoring completed with errors (${newlyScoredRows} scored, ${newlyFailedRows} failed).`,
      };
    }
    return {
      variant: "success",
      message: forceRescore
        ? "Dataset re-scoring completed"
        : "Dataset scoring run completed",
    };
  }

  if (newlyFailedRows > 0) {
    const rowLabel = newlyFailedRows === 1 ? "row" : "rows";
    return {
      variant: "error",
      message: forceRescore
        ? `Dataset re-scoring failed for ${newlyFailedRows} ${rowLabel} (0 scored).`
        : `Dataset scoring failed for ${newlyFailedRows} ${rowLabel} (0 scored).`,
    };
  }

  if (dispatchedRows > 0) {
    return {
      variant: "success",
      message: forceRescore
        ? "Dataset re-scoring started"
        : "Dataset scoring run started",
    };
  }

  if (normalized.totalRows === 0) {
    return {
      variant: "warning",
      message: "No rows were scored because this dataset has no rows.",
    };
  }

  if (!forceRescore && alreadyScoredRows >= normalized.totalRows) {
    return {
      variant: "info",
      message: "All rows are already scored; no new rows needed scoring.",
    };
  }

  if (forceRescore) {
    const rowLabel = normalized.totalRows === 1 ? "row" : "rows";
    return {
      variant: "warning",
      message: `No rows were re-scored (0 of ${normalized.totalRows} ${rowLabel} processed). Dataset scoring is not yet enabled for this eval task.`,
    };
  }

  const unscoredRows = Math.max(0, normalized.totalRows - alreadyScoredRows);
  const rowLabel = unscoredRows === 1 ? "row" : "rows";
  return {
    variant: "warning",
    message: `No rows were scored (0 of ${unscoredRows} unscored ${rowLabel} processed). Dataset scoring is not yet enabled for this eval task.`,
  };
}
