import { apiPath } from "src/api/contracts/api-surface";
import axiosInstance from "src/utils/axios";

function externalExperimentRunsCreate(body, config) {
  return axiosInstance.post(apiPath("/model-hub/experiment-runs/"), body, config);
}

function externalExperimentRunResultsIngest(runId, body, config) {
  return axiosInstance.post(apiPath("/model-hub/experiment-runs/{run_id}/results/", { run_id: runId }), body, config);
}
import {
  buildExternalRunCreateBody,
  buildExternalRunResultBatches,
} from "src/sections/develop-detail/Experiment/uploadResultsModel";

function newRunUuid() {
  if (typeof crypto !== "undefined" && typeof crypto.randomUUID === "function")
    return crypto.randomUUID();
  return "xxxxxxxx-xxxx-4xxx-yxxx-xxxxxxxxxxxx".replace(/[xy]/g, (c) => {
    const r = Math.floor(Math.random() * 16);
    const v = c === "x" ? r : (r & 0x3) | 0x8;
    return v.toString(16);
  });
}

function unwrap(response, fallbackMessage) {
  if (response?.data?.status !== true || !response?.data?.result) {
    const msg =
      response?.data?.message ??
      response?.data?.detail ??
      (typeof response?.data?.result === "string"
        ? response.data.result
        : null) ??
      fallbackMessage;
    throw new Error(msg);
  }
  return response.data.result;
}

/**
 * Create a pinned external run and ingest all uploaded results in <=100-item
 * batches through the contracted /model-hub/experiment-runs/ endpoints.
 */
export async function createUploadedResultsRun({
  runId = newRunUuid(),
  datasetVersionId,
  experimentId = null,
  runName = "",
  evaluatorMetricIds = [],
  items = [],
  options = undefined,
}) {
  const createBody = buildExternalRunCreateBody({
    runId,
    datasetVersionId,
    experimentId,
    runName,
    evaluatorMetricIds,
    items,
  });
  const created = unwrap(
    await externalExperimentRunsCreate(createBody, options),
    "Could not create the upload run.",
  );
  const batches = buildExternalRunResultBatches(created.id, items);
  let finalRun = created;
  for (const batch of batches) {
    const ingested = unwrap(
      await externalExperimentRunResultsIngest(created.id, batch, options),
      "Could not upload the run results.",
    );
    if (ingested?.run) finalRun = { ...finalRun, ...ingested.run };
  }
  return {
    run: finalRun,
    uploadedCount: items.length,
    batchCount: batches.length,
  };
}
