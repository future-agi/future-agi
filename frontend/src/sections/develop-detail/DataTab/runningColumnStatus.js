import {
  OriginTypes,
  RefreshStatus,
} from "src/sections/common/DevelopCellRenderer/CellRenderers/cellRendererHelper";
import { runStatusOf } from "src/utils/runStatus";

const PROMPT_ORIGINS = new Set([OriginTypes.RUN_PROMPT]);
const EVAL_ORIGINS = new Set([
  OriginTypes.EVALUATION,
  OriginTypes.OPTIMISATION_EVALUATION,
]);
const ACTIVE_STATUSES = new Set([...RefreshStatus, "Queued"]);

const getOriginType = (column) =>
  column?.origin_type !== undefined ? column.origin_type : column?.originType;

const isVisibleColumn = (column) =>
  column?.is_visible !== false && column?.isVisible !== false;

/**
 * Whether a dataset column represents an active (running or queued) prompt or
 * evaluation execution. Companion `evaluation_reason` columns and hidden
 * columns are excluded so each logical run is counted once.
 */
export function isRunningPromptOrEvalColumn(column) {
  if (!column || !isVisibleColumn(column)) return false;
  const origin = getOriginType(column);
  if (!PROMPT_ORIGINS.has(origin) && !EVAL_ORIGINS.has(origin)) return false;
  return ACTIVE_STATUSES.has(column.status);
}

const formatCountLabel = (count, singular) =>
  `${count} ${count === 1 ? singular : `${singular}s`}`;

/**
 * Summarize actively running or queued prompt/eval columns for the dataset
 * grid status bar. Returns `null` when no prompt or eval column is active.
 */
export function summarizeRunningColumns(columns) {
  if (!Array.isArray(columns) || columns.length === 0) return null;

  const active = columns.filter(isRunningPromptOrEvalColumn);
  if (active.length === 0) return null;

  let prompts = 0;
  let evals = 0;
  let queued = 0;
  let running = 0;

  active.forEach((col) => {
    const origin = getOriginType(col);
    if (PROMPT_ORIGINS.has(origin)) {
      prompts += 1;
    } else if (EVAL_ORIGINS.has(origin)) {
      evals += 1;
    }
    if (col.status === "Queued") {
      queued += 1;
    } else {
      running += 1;
    }
  });

  const parts = [];
  if (prompts > 0) parts.push(formatCountLabel(prompts, "prompt"));
  if (evals > 0) parts.push(formatCountLabel(evals, "eval"));

  const isQueuedOnly = running === 0 && queued > 0;
  const prefix = isQueuedOnly ? "Queued:" : "Running";
  const label = `${prefix} ${parts.join(", ")}`;
  const statusInfo = runStatusOf(isQueuedOnly ? "queued" : "running");

  const tooltip = active
    .map((col) => {
      const name = col.name || col.id || "Column";
      const stateLabel = runStatusOf(col.status).label || col.status;
      return `${name} (${stateLabel})`;
    })
    .join(", ");

  return {
    total: active.length,
    prompts,
    evals,
    queued,
    running,
    isQueuedOnly,
    role: statusInfo.role,
    label,
    tooltip,
    columns: active,
  };
}
