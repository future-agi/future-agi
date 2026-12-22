// The experiment row drawer's model: which columns are the row's inputs,
// which are the setups being compared (with the grid's letters), and which
// eval scores belong to each setup. Pure, so the drawer and tests share it.
import { toExcelLetters } from "./Common";

const isEvaluation = (col) =>
  (col?.origin_type ?? col?.originType) === "evaluation";
const isReason = (col) =>
  String(col?.name ?? "").includes("-reason") ||
  (col?.origin_type ?? col?.originType) === "evaluation_reason";
const groupOrigin = (col) => col?.group?.origin ?? "";
const isExperimentOrigin = (col) => {
  const o = String(col?.origin_type || groupOrigin(col)).toLowerCase();
  return o === "experiment";
};

/**
 * Split the drawer's columnConfig.
 * - inputs: the dataset's own columns (one column per group, not an
 *   experiment output, not an eval).
 * - setups: the base column (no letter) and each experiment output, lettered
 *   A, B, C… in the grid's order, with the grid's palette index.
 * - evalNames: every eval shown, in name order.
 */
export function buildExperimentRow(columnConfig = []) {
  const cols = Array.isArray(columnConfig) ? columnConfig : [];
  const groups = new Map();
  for (const col of cols) {
    if (isEvaluation(col) || isReason(col)) continue;
    const key = col?.group?.id ?? col?.id;
    if (!groups.has(key)) groups.set(key, []);
    groups.get(key).push(col);
  }

  const inputs = [];
  const setups = [];
  let letterIndex = 0;
  for (const members of groups.values()) {
    const first = members[0];
    const isBase = members.length === 1 && Boolean(first?.is_base_column);
    if (members.length === 1 && !isBase && !isExperimentOrigin(first)) {
      inputs.push(first);
      continue;
    }
    // Agent groups compare on their final output, carrying the whole flow.
    const isAgent = first?.is_agent || first?.isAgent;
    const shown = isAgent
      ? [
          {
            ...(members.find((c) => c?.is_final || c?.isFinal) ?? first),
            agentGroupedColumns: members,
          },
        ]
      : members;
    for (const col of shown) {
      if (isBase) {
        setups.push({ col, letter: "", paletteIndex: null, isBase: true });
      } else {
        setups.push({
          col,
          letter: toExcelLetters(letterIndex),
          paletteIndex: letterIndex,
          isBase: false,
        });
        letterIndex += 1;
      }
    }
  }

  const evalNames = [];
  for (const col of cols) {
    if (!isEvaluation(col) || isReason(col)) continue;
    const name = col?.group?.name ?? col?.name;
    if (name && !evalNames.includes(name)) evalNames.push(name);
  }
  evalNames.sort((a, b) => a.localeCompare(b));

  return { inputs, setups, evalNames };
}

/** The eval column scoring `setupCol` for `evalName`, or null. */
export function evalColumnFor(columnConfig = [], setupCol, evalName) {
  return (
    (columnConfig ?? []).find(
      (col) =>
        isEvaluation(col) &&
        !isReason(col) &&
        (col?.group?.name ?? col?.name) === evalName &&
        col?.dataset_id === setupCol?.dataset_id,
    ) ?? null
  );
}

/** A short text for a cell value: strings as is, objects as JSON. */
export function previewText(value) {
  const v = value?.cell_value ?? value?.cellValue;
  if (v == null || v === "") return "";
  if (Array.isArray(v) && v.every((x) => x && typeof x.text === "string")) {
    return v
      .filter((x) => x.status === "default" || x.status === "added")
      .map((x) => x.text)
      .join(" ");
  }
  if (typeof v === "string") return v;
  try {
    return JSON.stringify(v);
  } catch {
    return String(v);
  }
}

/** The reason column explaining `setupCol`'s `evalName` score, or null. */
export function reasonColumnFor(columnConfig = [], setupCol, evalName) {
  return (
    (columnConfig ?? []).find(
      (col) =>
        isEvaluation(col) &&
        isReason(col) &&
        (col?.group?.name ?? "") === evalName &&
        col?.dataset_id === setupCol?.dataset_id,
    ) ?? null
  );
}

/** Whether a setup's row preview already shows its whole output. */
export const previewIsComplete = (col) =>
  col?.data_type === "audio" && !(col?.is_agent || col?.isAgent);
