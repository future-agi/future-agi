import { isEqual } from "lodash";
import { getDatasetQueryOptions } from "src/api/develop/develop-detail";
import logger from "src/utils/logger";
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
const ACTIVE_COLUMN_REFRESH_STATUSES = new Set([
  ...RefreshStatus,
  "Uploading",
  "Processing",
]);
const ACTIVE_STATUSES = new Set([...ACTIVE_COLUMN_REFRESH_STATUSES, "Queued"]);

export const POLL_BASE_INTERVAL_MS = 5000;
const POLL_BACKOFF_MEDIUM_MS = 15000;
const POLL_BACKOFF_MAX_MS = 30000;
// Keep the 5s cadence past the 30s count-cache window before stepping back.
const UNCHANGED_TICKS_MEDIUM = 8;
const UNCHANGED_TICKS_MAX = 16;

/**
 * Progressive polling interval for active dataset columns: stays at 5s while
 * progress changes (and through the 30s count-cache window), then backs off to
 * 15s and 30s when consecutive polls show identical state.
 */
export function getPollIntervalMs(unchangedTicks) {
  if (unchangedTicks >= UNCHANGED_TICKS_MAX) return POLL_BACKOFF_MAX_MS;
  if (unchangedTicks >= UNCHANGED_TICKS_MEDIUM) return POLL_BACKOFF_MEDIUM_MS;
  return POLL_BASE_INTERVAL_MS;
}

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
    ACTIVE_COLUMN_REFRESH_STATUSES.has(column?.status) ||
    (column?.status === "Queued" && isTrackedJobColumn(column))
  );
}

/**
 * Copy updated column statuses from a fresh page response into the cached
 * page-0 header entry without overwriting its rows. Newly created prompt/eval
 * columns (and companion reason columns) are appended as they appear.
 */
export function syncColumnStatuses(page, columns) {
  const result = page?.data?.result;
  const cached = result?.column_config;
  if (!Array.isArray(cached) || !Array.isArray(columns)) return;
  const statuses = new Map(
    columns
      .filter((c) => c?.id != null && c.status !== undefined)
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

const columnsOf = (state) => state?.data?.data?.result?.column_config;

const isActiveColumn = (column) => ACTIVE_STATUSES.has(column?.status);

/**
 * Whether a run ended between two reads of a dataset's columns: a column is no
 * longer running or queued, or a prompt/eval column arrived already finished.
 */
function hasFinishedRun(before, after) {
  if (!Array.isArray(before) || !Array.isArray(after)) return false;
  const previous = new Map(before.map((c) => [c?.id, c]));
  return after.some((c) => {
    if (c?.id == null || isActiveColumn(c)) return false;
    return previous.has(c.id)
      ? isActiveColumn(previous.get(c.id))
      : isSyncedJobColumn(c);
  });
}

// A metadata update must not make old rows fresh or extend their lifetime.
function updatePage(client, key, state, update) {
  const updated = client.setQueryData(key, update, {
    updatedAt: state.dataUpdatedAt,
  });
  if (updated && state.isInvalidated) {
    client.invalidateQueries({
      queryKey: key,
      exact: true,
      refetchType: "none",
    });
  }
}

function livePages(key) {
  const [root, datasetId] = key;
  return {
    queryKey: [root, datasetId],
    predicate: ({ queryKey }) =>
      queryKey.length === key.length &&
      Number.isInteger(queryKey[2]) &&
      queryKey[2] >= 0,
  };
}

// The server can reuse a normal page's counts for 30s. Scope protection to
// the actual first-page query so it expires with the cache entry.
const freshCountsUntil = new WeakMap();
const COUNT_CACHE_MS = 30_000;

function mergeCounts(client, key, counts, pollStartedAt) {
  const query = client.getQueryCache().find({ queryKey: key, exact: true });
  const result = query?.state.data?.data?.result;
  if (!result) return;
  const oneRow = pollStartedAt == null;
  // Use request time: a poll sent inside the window can arrive after it.
  // Unchanged counts must not advance the header's dataUpdateCount.
  if (
    !oneRow &&
    (pollStartedAt < (freshCountsUntil.get(query) ?? 0) ||
      isEqual(result.metadata?.counts, counts))
  ) {
    return;
  }

  updatePage(client, key, query.state, (page) => ({
    ...page,
    data: {
      ...page.data,
      result: { ...result, metadata: { ...result.metadata, counts } },
    },
  }));
  if (oneRow) freshCountsUntil.set(query, Date.now() + COUNT_CACHE_MS);
}

async function refreshRunPages(client, key, pages, previousColumns) {
  client.invalidateQueries({ ...pages, refetchType: "none" });
  await client.refetchQueries({ queryKey: key, exact: true, type: "active" });

  // While another run is active the server may reuse counts for 30s. Wait
  // for the normal page first so its cached counts cannot win the race.
  const before = client.getQueryState(key);
  const columns = columnsOf(before);
  if (
    !columns?.some(needsColumnRefresh) ||
    !hasFinishedRun(previousColumns, columns)
  ) {
    return;
  }
  // Page size is absent from the key. Never cache the one-row response.
  const response = await getDatasetQueryOptions(key[1], 0, [], [], "", {
    pageSize: 1,
  }).queryFn();
  const counts = response?.data?.result?.metadata?.counts;
  const current = client.getQueryState(key);
  if (
    !counts ||
    current?.data !== before.data ||
    current.dataUpdateCount !== before.dataUpdateCount ||
    current.fetchStatus === "fetching"
  ) {
    return;
  }

  mergeCounts(client, key, counts);
}

const syncPageColumns = (client, key, before, columns, cached) => {
  const current = client.getQueryState(key);
  const headers = current?.data?.data?.result?.column_config ?? [];
  const headerById = new Map(
    headers.filter((c) => c?.id != null).map((c) => [c.id, c]),
  );
  const hasNewJobColumn =
    Array.isArray(columns) &&
    columns.some(
      (c) => isSyncedJobColumn(c) && c?.id != null && !headerById.has(c.id),
    );
  const hasStatusChange =
    Array.isArray(columns) &&
    columns.some((c) => {
      if (c?.id == null || c.status === undefined) return false;
      const prev = headerById.get(c.id);
      return prev != null && prev.status !== c.status;
    });
  if (
    !current?.data?.data?.result?.column_config ||
    (!headers.some(isTrackedJobColumn) && !hasNewJobColumn && !hasStatusChange)
  ) {
    return Array.isArray(columns) && columns.some(needsColumnRefresh);
  }

  if (cached || current.dataUpdateCount !== before?.dataUpdateCount) {
    return (
      headers.some(needsColumnRefresh) ||
      (Array.isArray(columns) &&
        columns.some(
          (c) =>
            c?.id != null && !headerById.has(c.id) && needsColumnRefresh(c),
        ))
    );
  }
  updatePage(client, key, current, (page) => syncColumnStatuses(page, columns));
  return columns.some(needsColumnRefresh);
};

/**
 * Sync prompt and eval column statuses (and newly created eval columns) into
 * the unfiltered page-0 cache entry so subscribers (grid columns, headers, and
 * DataTabStatusBar) update live while runs are in progress and when they finish,
 * and return whether any column still requires polling.
 *
 * When a run ends every live page may lack its results. Re-read the
 * observed first page for the failed count and leave other pages stale
 * until the grid asks for those rows again.
 *
 * - `before`        the unfiltered first page's state before `columns` was read
 * - `cached`        `columns` may be older than that page's own columns
 * - `wasRefreshing` the grid was polling a run until this read
 * - `poll`          counts and request time of an unfiltered page-zero poll
 */
export function syncAndCheckRefresh(
  client,
  key,
  before,
  columns,
  cached = false,
  wasRefreshing = false,
  poll = null,
) {
  const current = client.getQueryState(key);
  const refetched = current?.dataUpdateCount !== before?.dataUpdateCount;
  // A first page read in the meantime knows better than this response, which
  // may be from before a rerun.
  // A cached block can stop the timer based on those headers too. Its own
  // old statuses must never be evidence that a run ended.
  const latest = refetched || cached ? columnsOf(current) : columns;
  const finished =
    ((refetched || !cached) && hasFinishedRun(columnsOf(before), latest)) ||
    (wasRefreshing &&
      Array.isArray(latest) &&
      !latest.some(needsColumnRefresh));
  const pages = finished && livePages(key);
  // Cancellation reverts the query to its pre-fetch state. Do it before
  // writing statuses, including for a cold first page and idle prefetches.
  // Cancelled grid reads retry against the new read started below.
  if (pages) client.cancelQueries(pages);
  const refreshing = syncPageColumns(client, key, before, columns, cached);
  if (pages) {
    refreshRunPages(client, key, pages, columnsOf(before)).catch((error) => {
      logger.warn("Failed to refresh dataset counts", {
        message: error?.message,
      });
    });
  } else if (
    wasRefreshing &&
    refreshing &&
    !cached &&
    !refetched &&
    poll?.counts
  ) {
    mergeCounts(client, key, poll.counts, poll.startedAt);
  }
  return refreshing;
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
