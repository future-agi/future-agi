import { palette } from "src/theme/palette";
import { MODEL_TYPES } from "../../develop-detail/RunPrompt/common";
import {
  normalizeEvalCellValue,
  extractChoiceLabel,
} from "src/sections/develop-detail/DataTab/common";

const statusColor = {
  Passed: "success",
  pass: "success",
  error: "error",
  Failed: "error",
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

export const getChipColor = (data) => {
  if (data?.dataType === "boolean" || data?.cellValue === "error") {
    return statusColor[data?.cellValue] || "default";
  }
  if (data?.dataType === "array" || data?.dataType === "float")
    return "success";
  return "error";
};

const mod = (n, m) => ((n % m) + m) % m;

export const getColorByIndex = (index) => {
  const colors = [
    { bg: "status.discovery.bg", text: "status.discovery.fg" },
    { bg: "status.warning.bg", text: "status.warning.fg" },
    { bg: "status.success.bg", text: "status.success.fg" },
    { bg: "status.info.bg", text: "status.info.fg" },
    { bg: "status.danger.bg", text: "status.danger.fg" },
    { bg: "status.neutral.bg", text: "status.neutral.fg" },
  ];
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

/**
 * The letter of each run (0 = A) over the grid's column groups, by the
 * `dataset_id` the server gives every column of a run: a run keeps one
 * letter in its own column and in each evaluator's. Runs count in the order
 * their columns stand, whatever group they are in.
 */
export function runLetterIndexes(groups) {
  const indexes = new Map();
  const count = (belongs) =>
    (groups ?? []).forEach((group) =>
      (group?.children ?? []).forEach(({ col }) => {
        if (col?.dataset_id && belongs(col) && !indexes.has(col.dataset_id))
          indexes.set(col.dataset_id, indexes.size);
      }),
    );
  count((col) => col.group?.origin === "Experiment");
  // A run whose own column is not shown. The evaluator column of the
  // expected answers names no run (no `source_id`).
  count((col) => col.group?.origin === "Evaluation" && col.source_id);
  return indexes;
}

export const shouldShowDiffModeButton = (experimentData) => {
  // Defensive: validate input
  if (!experimentData) return false;
  if (!experimentData?.column_id) return false;

  const isLLMType =
    experimentData.experiment_type?.toLowerCase() === MODEL_TYPES.LLM;
  if (!isLLMType) return false;

  // Check for valid configurations
  const hasAgentConfigs =
    Array.isArray(experimentData?.agent_configs) &&
    experimentData?.agent_configs?.length > 0;

  const hasValidPromptConfigs =
    Array.isArray(experimentData?.prompt_configs) &&
    experimentData?.prompt_configs?.length > 0 &&
    experimentData?.prompt_configs[0]?.output_format === "string";

  return hasAgentConfigs || hasValidPromptConfigs;
};
