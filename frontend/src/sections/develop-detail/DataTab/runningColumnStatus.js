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
const EVALUATION_REASON_ORIGIN = "evaluation_reason";
const ACTIVE_STATUSES = new Set([...RefreshStatus, "Queued"]);

const getOriginType = (column) =>
  column?.origin_type !== undefined ? column.origin_type : column?.originType;

const isVisibleColumn = (column) =>
  column?.is_visible !== false && column?.isVisible !== false;

/**
 * Whether a dataset column represents a prompt or evaluation job whose
 * lifecycle status should be polled and synced into the page-0 header cache.
 */
export function isTrackedJobColumn(column) {
  const origin = getOriginType(column);
  return PROMPT_ORIGINS.has(origin) || EVAL_ORIGINS.has(origin);
}

const isSyncedJobColumn = (column) =>
  isTrackedJobColumn(column) ||
  getOriginType(column) === EVALUATION_REASON_ORIGIN;

/**
 * Whether a column is still actively running or queued and needs grid polling.
 */
export function needsColumnRefresh(column) {
  return (
    RefreshStatus.includes(column?.status) ||
    (column?.status === "Queued" && isTrackedJobColumn(column))
  );
}

/**
 * Copy updated prompt/eval job statuses from a fresh page response into the
 * cached page-0 header entry without overwriting its rows.
 */
export function syncColumnStatuses(page, columns) {
  const result = page?.data?.result;
  const cached = result?.column_config;
  if (!Array.isArray(cached) || !Array.isArray(columns)) return;
  const statuses = new Map(
    columns
      .filter((c) => isTrackedJobColumn(c))
      .map((c) => [c.id, c.status]),
  );
  const cachedIds = new Set(
    cached.map((c) => c?.id).filter((id) => id != null),
  );
  let changed = false;
  const next = cached.map((c) => {
    if (!statuses.has(c.id) || c.status === statuses.get(c.id)) return c;
    changed = true;
    return { ...c, status: statuses.get(c.id) };
  });
  for (const col of columns) {
    if (
      isSyncedJobColumn(col) &&
      col?.id != null &&
      !cachedIds.has(col.id)
    ) {
      cachedIds.add(col.id);
      next.push(col);
      changed = true;
    }
  }
  if (!changed) return;
  return {
    ...page,
    data: { ...page.data, result: { ...result, column_config: next } },
  };
}

/**
 * Sync prompt and eval column statuses (and newly created eval columns) into
 * the unfiltered page-0 cache entry so subscribers (grid columns, headers, and
 * DataTabStatusBar) update live while runs are in progress and when they finish,
 * and return whether any column still requires polling.
 */
export function syncAndCheckRefresh(
  client,
  key,
  before,
  columns,
  cached = false,
) {
  const current = client.getQueryState(key);
  const headers = current?.data?.data?.result?.column_config ?? [];
  const headerIds = new Set(
    headers.map((c) => c?.id).filter((id) => id != null),
  );
  const hasNewJobColumn =
    Array.isArray(columns) &&
    columns.some(
      (c) => isSyncedJobColumn(c) && c?.id != null && !headerIds.has(c.id),
    );
  if (
    !current?.data?.data?.result?.column_config ||
    (!headers.some(isTrackedJobColumn) && !hasNewJobColumn)
  ) {
    return Array.isArray(columns) && columns.some(needsColumnRefresh);
  }

  if (cached || current.dataUpdateCount !== before?.dataUpdateCount) {
    return (
      headers.some((c) => isTrackedJobColumn(c) && needsColumnRefresh(c)) ||
      columns.some((c) => !isTrackedJobColumn(c) && needsColumnRefresh(c))
    );
  }
  const updated = client.setQueryData(
    key,
    (page) => syncColumnStatuses(page, columns),
    {
      updatedAt: current.dataUpdatedAt,
    },
  );
  // setQueryData marks the page fresh, but we didn't refresh its rows.
  if (updated && current.isInvalidated) {
    client.invalidateQueries({
      queryKey: key,
      exact: true,
      refetchType: "none",
    });
  }
  return columns.some(needsColumnRefresh);
}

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
