/**
 * URL and sessionStorage helpers for preserving Dataset preview selection and
 * completed preview results across route transitions, Browser Back, and deep
 * link reloads.
 */
export const PREVIEW_SOURCE_PARAM = "source";
export const PREVIEW_DATASET_ID_PARAM = "datasetId";
export const PREVIEW_DATASET_NAME_PARAM = "datasetName";

const STORAGE_PREFIX = "fi:eval-dataset-preview:v1:";

function storageKey(templateId, datasetId) {
  if (!templateId || !datasetId) return null;
  return `${STORAGE_PREFIX}${templateId}:${datasetId}`;
}

export function readDatasetPreviewParams(searchParams) {
  if (!searchParams) {
    return { isDatasetSource: false, datasetId: "", datasetName: "" };
  }
  const source = (searchParams.get(PREVIEW_SOURCE_PARAM) || "").toLowerCase();
  const datasetId = (searchParams.get(PREVIEW_DATASET_ID_PARAM) || "").trim();
  const datasetName = (
    searchParams.get(PREVIEW_DATASET_NAME_PARAM) || ""
  ).trim();
  return {
    isDatasetSource: source === "dataset" || Boolean(datasetId),
    datasetId,
    datasetName,
  };
}

export function saveDatasetPreviewSnapshot(
  templateId,
  datasetId,
  { datasetName = "", result = null } = {},
) {
  const key = storageKey(templateId, datasetId);
  if (!key || typeof window === "undefined" || !window.sessionStorage) return;
  try {
    window.sessionStorage.setItem(
      key,
      JSON.stringify({
        templateId,
        datasetId,
        datasetName,
        result,
        savedAt: Date.now(),
      }),
    );
  } catch {
    // Ignore quota / private-browsing storage errors.
  }
}

export function loadDatasetPreviewSnapshot(templateId, datasetId) {
  const key = storageKey(templateId, datasetId);
  if (!key || typeof window === "undefined" || !window.sessionStorage) {
    return null;
  }
  try {
    const raw = window.sessionStorage.getItem(key);
    if (!raw) return null;
    const parsed = JSON.parse(raw);
    if (!parsed || typeof parsed !== "object") return null;
    return {
      datasetId: parsed.datasetId || datasetId,
      datasetName: parsed.datasetName || "",
      result: parsed.result ?? null,
      savedAt: parsed.savedAt ?? null,
    };
  } catch {
    return null;
  }
}

export function clearDatasetPreviewSnapshot(templateId, datasetId) {
  const key = storageKey(templateId, datasetId);
  if (!key || typeof window === "undefined" || !window.sessionStorage) return;
  try {
    window.sessionStorage.removeItem(key);
  } catch {
    // Ignore storage errors.
  }
}
