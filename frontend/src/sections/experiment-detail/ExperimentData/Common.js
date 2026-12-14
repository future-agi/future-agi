import { palette } from "src/theme/palette";
import { MODEL_TYPES } from "../../develop-detail/RunPrompt/common";
import {
  normalizeEvalCellValue,
  extractChoiceLabel,
} from "src/sections/develop-detail/DataTab/common";

// Boolean eval results and their role in the one status map.
const statusRole = {
  Passed: "success",
  pass: "success",
  error: "danger",
  Failed: "danger",
};

const TERMINAL_EXPERIMENT_STATUSES = new Set([
  "completed",
  "failed",
  "error",
  "cancelled",
  "canceled",
]);

const FAILED_EXPERIMENT_STATUSES = new Set([
  "failed",
  "error",
  "cancelled",
  "canceled",
]);

export const isTerminalExperimentStatus = (status) =>
  typeof status === "string" &&
  TERMINAL_EXPERIMENT_STATUSES.has(status.trim().toLowerCase());

export const isFailedExperimentStatus = (status) =>
  typeof status === "string" &&
  FAILED_EXPERIMENT_STATUSES.has(status.trim().toLowerCase());

export const hasErroredExperimentOutput = (rowData, outputColumnIds = []) => {
  if (!rowData || !Array.isArray(outputColumnIds) || outputColumnIds.length === 0) {
    return false;
  }
  return outputColumnIds.some((colId) => {
    const cellStatus = rowData?.[colId]?.status;
    if (typeof cellStatus !== "string") return false;
    const normalized = cellStatus.trim().toLowerCase();
    return normalized === "error" || normalized === "failed";
  });
};

export const parseArrayString = (value) => {
  const normalized = normalizeEvalCellValue(value);
  if (Array.isArray(normalized)) return normalized;
  if (typeof value === "string") {
    try {
      return JSON.parse(value.replace(/'/g, '"'));
    } catch {
      return [value];
    }
  }
  return [value];
};

export function interpolateColorforExperiment(
  score,
  maxScore = 10,
  reverse = false,
) {
  if (score < 0) score = 0;
  if (score > maxScore) score = maxScore;

  const factor = (score / maxScore) * 100;

  if (reverse) {
    if (factor <= 49) {
      return palette("light").green.o10;
    } else if (factor <= 79) {
      return palette("light").orange.o10;
    } else {
      return palette("light").red.o10;
    }
  } else {
    if (factor <= 49) {
      return palette("light").red.o10;
    } else if (factor <= 79) {
      return palette("light").orange.o10;
    } else {
      return palette("light").green.o10;
    }
  }
}

export function getChipTextColor(score, maxScore = 10, reverse = false) {
  if (score < 0) score = 0;
  if (score > maxScore) score = maxScore;

  const factor = (score / maxScore) * 100;

  if (reverse) {
    if (factor <= 49) return palette("light").green[500];
    if (factor <= 79) return palette("light").orange[500];
    return palette("light").red[500];
  } else {
    if (factor <= 49) return palette("light").red[500];
    if (factor <= 79) return palette("light").orange[500];
    return palette("light").green[500];
  }
}

export const getChipLabel = (data) => {
  const cellValue = data?.cellValue;

  if (!cellValue || cellValue === "error") return "error";

  if (data?.dataType === "boolean") {
    if (cellValue === "Failed") return "Failed";
    if (cellValue === "Passed") return "Passed";
    return cellValue;
  }

  // LLM evals may pass {score, choice} (object or Python-repr string) — unwrap.
  const normalized = normalizeEvalCellValue(cellValue);

  if (data?.dataType === "float") {
    const rawScore =
      normalized && typeof normalized === "object" && !Array.isArray(normalized)
        ? typeof normalized.score === "number"
          ? normalized.score
          : NaN
        : parseFloat(normalized);
    return isNaN(rawScore) ? "Error" : `${(rawScore * 100).toFixed(0)}%`;
  }

  if (
    normalized &&
    typeof normalized === "object" &&
    !Array.isArray(normalized)
  ) {
    const choiceLabel = extractChoiceLabel(normalized);
    if (choiceLabel != null) return choiceLabel;
    if (typeof normalized.score === "number") {
      return `${(normalized.score * 100).toFixed(0)}%`;
    }
    return JSON.stringify(normalized);
  }

  return normalized;
};

export const getChipRole = (data) => {
  if (data?.dataType === "boolean" || data?.cellValue === "error") {
    return statusRole[data?.cellValue] || "neutral";
  }
  if (data?.dataType === "array" || data?.dataType === "float")
    return "success";
  return "danger";
};

const mod = (n, m) => ((n % m) + m) % m;

export const getColorByIndex = (index) => {
  /* eslint-disable no-restricted-syntax -- ds: data colour (category encoding by index) */
  const colors = [
    { bg: "primary.lighter", text: "primary.light" },
    { bg: "primary.lighter", text: "primary.dark" },
    { bg: "orange.100", text: "orange.400" },
    { bg: "orange.200", text: "orange.700" },
    { bg: "green.100", text: "green.400" },
    { bg: "green.200", text: "green.700" },
    { bg: "blue.100", text: "blue.400" },
    { bg: "blue.200", text: "blue.700" },
    { bg: "pink.100", text: "pink.400" },
    { bg: "pink.200", text: "pink.700" },
  ];
  /* eslint-enable no-restricted-syntax */
  return colors[mod(index, colors.length)];
};

export const commonBorder = {
  border: "1px solid",
  borderColor: "background.neutral",
  borderRadius: "8px",
};

export function toExcelLetters(num) {
  let s = "";
  while (num >= 0) {
    s = String.fromCharCode((num % 26) + 65) + s;
    num = Math.floor(num / 26) - 1;
  }
  return s;
}

export const shouldShowDiffModeButton = (experimentData) => {
  // Defensive: validate input. The detail API (ExperimentDetailV2Serializer)
  // is snake_case; camelCase stays as a fallback for older callers.
  if (!experimentData) return false;
  if (!(experimentData?.column_id ?? experimentData?.columnId)) return false;

  const experimentType =
    experimentData.experiment_type ?? experimentData.experimentType;
  const isLLMType = experimentType?.toLowerCase() === MODEL_TYPES.LLM;
  if (!isLLMType) return false;

  // Check for valid configurations
  const agentConfigs =
    experimentData?.agent_configs ?? experimentData?.agentConfigs;
  const promptConfigs =
    experimentData?.prompt_configs ?? experimentData?.promptConfigs;
  const hasAgentConfigs =
    Array.isArray(agentConfigs) && agentConfigs.length > 0;

  const hasValidPromptConfigs =
    Array.isArray(promptConfigs) &&
    promptConfigs.length > 0 &&
    (promptConfigs[0]?.output_format ?? promptConfigs[0]?.outputFormat) ===
      "string";

  return hasAgentConfigs || hasValidPromptConfigs;
};

// Experiment statuses after which the grid stops polling for updates.
const TERMINAL_EXPERIMENT_STATUSES = new Set([
  "Completed",
  "PartialCompleted",
  "Cancelled",
  "Failed",
  "Error",
]);
export const isTerminalExperimentStatus = (status) =>
  TERMINAL_EXPERIMENT_STATUSES.has(status);
