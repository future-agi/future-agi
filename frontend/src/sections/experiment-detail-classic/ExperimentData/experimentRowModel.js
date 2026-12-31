// The experiment row drawer's model: which columns are the row's inputs,
// which are the setups being compared (with the grid's letters), and which
// eval scores belong to each setup. Pure, so the drawer and tests share it.
import { fmtCost, fmtMs, fmtTokens } from "src/sections/common/format/fmt";
import { toExcelLetters } from "./Common";

const originType = (col) =>
  String(col?.origin_type ?? col?.originType ?? "").toLowerCase();
const isEvaluation = (col) => originType(col) === "evaluation";

/**
 * Whether a column is an eval's reason column. The backend names them
 * `<eval>-reason`, so only an eval column ending in `-reason` counts: a setup
 * whose model is `deepseek-reasoner` is not a reason.
 */
export const isReasonColumn = (col) => {
  if (originType(col) === "evaluation_reason") return true;
  const evalTyped =
    isEvaluation(col) ||
    String(col?.group?.origin ?? "").toLowerCase() === "evaluation";
  return evalTyped && String(col?.name ?? "").endsWith("-reason");
};
const isReason = isReasonColumn;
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
  const runIndexes = new Map();
  for (const unsorted of groups.values()) {
    // The grid lists a group's columns by name and continues lettering runs
    // across groups. Agent steps keep the API's order: it is the flow's step
    // order.
    const groupIsAgent = Boolean(unsorted[0]?.is_agent || unsorted[0]?.isAgent);
    const members = groupIsAgent
      ? unsorted
      : [...unsorted].sort((a, b) =>
          String(a?.name ?? "").localeCompare(String(b?.name ?? "")),
        );
    const first = members[0];
    const isBase = members.length === 1 && Boolean(first?.is_base_column);
    if (members.length === 1 && !isBase && !isExperimentOrigin(first)) {
      inputs.push(first);
      continue;
    }
    // Agent groups compare on their final output, carrying the whole flow.
    const shown = groupIsAgent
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
        const runKey = col?.dataset_id ?? col?.id;
        if (!runIndexes.has(runKey)) {
          runIndexes.set(runKey, runIndexes.size);
        }
        const runIndex = runIndexes.get(runKey);
        setups.push({
          col,
          letter: toExcelLetters(runIndex),
          paletteIndex: runIndex,
          groupName: first?.group?.name ?? "",
          isBase: false,
        });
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

// The rows API sends 0 when nothing was recorded, so only a positive value
// is a measurement.
const recorded = (n) =>
  n !== null && n !== undefined && n !== "" && Number(n) > 0 ? Number(n) : null;

/** Latency (ms), tokens and cost the backend recorded for one cell. */
export function cellMetrics(cell) {
  const meta = cell?.metadata ?? {};
  const inner = meta.cell_metadata ?? {};
  return {
    ms: recorded(meta.response_time_ms ?? inner.response_time),
    tokens: recorded(meta.token_count ?? inner.usage?.total_tokens),
    promptTokens: recorded(inner.usage?.prompt_tokens),
    completionTokens: recorded(inner.usage?.completion_tokens),
    cost: recorded(meta.cost?.total_cost ?? inner.cost?.total_cost),
  };
}

const count = (n) => n.toLocaleString("en-US");

/** "1.5 s · 190 tok · $0.0022", leaving out what wasn't recorded. */
export function formatMetrics(metrics) {
  const { ms = null, tokens = null, cost = null } = metrics ?? {};
  return [
    ms !== null ? fmtMs(ms) : null,
    tokens !== null ? fmtTokens(tokens) : null,
    cost !== null ? fmtCost(cost) : null,
  ]
    .filter(Boolean)
    .join(" · ");
}

/** Hover text splitting tokens into input and output, when known. */
export function metricsTitle(metrics) {
  const { promptTokens = null, completionTokens = null } = metrics ?? {};
  if (promptTokens === null || completionTokens === null) return undefined;
  return `${count(promptTokens)} input · ${count(completionTokens)} output tokens`;
}
