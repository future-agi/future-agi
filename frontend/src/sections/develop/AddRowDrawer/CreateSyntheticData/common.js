import { isCancel } from "axios";
import { getSafeActionErrorMessage } from "src/utils/errorUtils";

export const getSyntheticDefaultValues = (editData) => {
  return {
    name: editData?.dataset?.name ?? "",
    description: editData?.dataset?.description ?? "",
    kb_id: editData?.kb_id ?? editData?.kbId ?? "",
    useCase: editData?.dataset?.objective ?? "",
    pattern: editData?.dataset?.patterns ?? "",
    rowNumber: editData?.num_rows ?? editData?.numRows ?? "",
    columns:
      Array.isArray(editData?.columns) && editData?.columns?.length > 0
        ? transformColumnPayload(editData?.columns)
        : [
            {
              name: "",
              data_type: "",
              property: [],
              description: "",
            },
          ],
  };
};

export const transformColumnPayload = (columns = []) => {
  if (columns.length === 0) return columns;
  return columns.map((col) => ({
    name: col?.name ?? "",
    data_type: col?.data_type ?? col?.dataType ?? "",
    description: col?.description ?? "",
    property: col?.property
      ? Object.entries(col.property).map(([type, value]) => ({
          type,
          value,
        }))
      : [],
  }));
};

export const sanitizeSyntheticColumn = (col, overrides = {}) => {
  const sanitized = {
    name: col?.name ?? "",
    data_type: col?.data_type ?? col?.dataType ?? "",
    description: overrides.description ?? col?.description ?? "",
    property: overrides.property ?? col?.property ?? {},
  };
  if (overrides.is_new !== undefined) {
    sanitized.is_new = Boolean(overrides.is_new);
  }
  if (overrides.skip !== undefined) {
    sanitized.skip = Boolean(overrides.skip);
  }
  return sanitized;
};

export const sanitizeSyntheticConfigPayload = (
  config,
  { regenerate = false, datasetName } = {},
) => {
  const dataset = config?.dataset || {};
  const payload = {
    dataset: {
      name: datasetName ?? dataset.name ?? "",
      description: dataset.description ?? "",
      objective: dataset.objective ?? "",
      patterns: dataset.patterns ?? "",
    },
    num_rows: Number(config?.num_rows ?? config?.numRows ?? 0),
    columns: Array.isArray(config?.columns)
      ? config.columns.map((col) => sanitizeSyntheticColumn(col))
      : [],
  };
  const hasKbId =
    config && (Object.hasOwn(config, "kb_id") || Object.hasOwn(config, "kbId"));
  const kbId = hasKbId
    ? config.kb_id !== undefined
      ? config.kb_id
      : config.kbId
    : undefined;
  if (kbId !== undefined) {
    payload.kb_id = kbId;
  }
  if (regenerate) {
    payload.regenerate = true;
  }
  return payload;
};

export const getSyntheticActionErrorMessage = (error, fallback) => {
  const message = getSafeActionErrorMessage(error, fallback);
  if (/\bUnknown field\b/i.test(message)) {
    return fallback;
  }
  return message;
};

export const SYNTHETIC_REQUEST_CANCELED_MESSAGE =
  "Request cancelled. If the dataset was already created, generation may still be running; check the datasets list.";

export const SYNTHETIC_APPEND_CANCELED_MESSAGE =
  "Request cancelled. If the rows were already added, they may still be generated; check the dataset.";

export const isSyntheticGenerationCanceled = (error) =>
  Boolean(
    error &&
      (isCancel(error) ||
        error.code === "ERR_CANCELED" ||
        error.transportCode === "ERR_CANCELED" ||
        error.name === "CanceledError" ||
        error.name === "AbortError"),
  );
