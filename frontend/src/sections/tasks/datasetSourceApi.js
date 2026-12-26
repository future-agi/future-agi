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
  `/tracer/eval-task/${encodeURIComponent(taskId)}/run-dataset/`;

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
  if (datasetVersionId)
    params.set("datasetVersionId", String(datasetVersionId));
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
