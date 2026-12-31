import { useSyncExternalStore } from "react";
import { retryAfterSeconds } from "src/utils/retryAfter";

// Server rate limit on POST /model-hub/develops/{id}/update_cell_value/ is
// 100 req/min. Allow a short interactive burst (20 writes, max 2 in flight) so
// normal cell edits start immediately, then pace sustained writes to ~67/min
// (1 token per 900 ms) so bulk edits stay safely below the limit.
export const CELL_WRITE_DEFAULTS = Object.freeze({
  maxConcurrent: 2,
  burstCapacity: 20,
  refillIntervalMs: 900,
  maxRetries: 5,
  baseBackoffMs: 1500,
  maxBackoffMs: 30000,
  maxRetryAfterMs: 60000,
});

const RETRYABLE_HTTP_STATUSES = new Set([408, 429, 500, 502, 503, 504]);
const RETRYABLE_TRANSPORT_CODES = new Set([
  "ERR_NETWORK",
  "ECONNABORTED",
  "ETIMEDOUT",
]);

const EMPTY_STATUS = Object.freeze({
  pendingCount: 0,
  inFlightCount: 0,
  queuedCount: 0,
  retryingCount: 0,
  failedCount: 0,
  rateLimited: false,
  retryAt: null,
});

const MAX_RECENTLY_SAVED = 500;

export function cellWriteKey(datasetId, rowId, columnId) {
  return JSON.stringify([String(datasetId), String(rowId), String(columnId)]);
}

export function getCellWriteErrorStatus(error) {
  const status = error?.statusCode ?? error?.response?.status;
  return typeof status === "number" ? status : undefined;
}

export function isRateLimitCellWriteError(error) {
  return getCellWriteErrorStatus(error) === 429;
}

export function isRetryableCellWriteError(error) {
  const status = getCellWriteErrorStatus(error);
  if (status !== undefined) return RETRYABLE_HTTP_STATUSES.has(status);
  const transport = error?.transportCode ?? error?.code;
  return (
    typeof transport === "string" && RETRYABLE_TRANSPORT_CODES.has(transport)
  );
}

export function getRetryAfterMs(error) {
  if (
    typeof error?.retryAfterSeconds === "number" &&
    Number.isFinite(error.retryAfterSeconds) &&
    error.retryAfterSeconds >= 0
  ) {
    return error.retryAfterSeconds * 1000;
  }
  const headers = error?.response?.headers;
  const raw =
    headers?.get?.("retry-after") ??
    headers?.["retry-after"] ??
    headers?.["Retry-After"];
  const parsed = retryAfterSeconds(raw);
  return parsed !== undefined ? parsed * 1000 : undefined;
}

export function computeRetryDelayMs({
  error,
  attempt,
  random = Math.random,
  baseBackoffMs = CELL_WRITE_DEFAULTS.baseBackoffMs,
  maxBackoffMs = CELL_WRITE_DEFAULTS.maxBackoffMs,
  maxRetryAfterMs = CELL_WRITE_DEFAULTS.maxRetryAfterMs,
}) {
  const retryAfterMs = getRetryAfterMs(error);
  if (retryAfterMs !== undefined) {
    if (retryAfterMs === 0) return Math.round(random() * 250);
    const bounded = Math.min(maxRetryAfterMs, retryAfterMs);
    return bounded + Math.round(random() * 500);
  }
  const exponent = Math.max(0, (attempt || 1) - 1);
  const exp = Math.min(maxBackoffMs, baseBackoffMs * 2 ** exponent);
  return Math.round(exp * (0.75 + random() * 0.5));
}

export function createCellWriteQueue(options = {}) {
  const maxConcurrent =
    options.maxConcurrent ?? CELL_WRITE_DEFAULTS.maxConcurrent;
  const burstCapacity =
    options.burstCapacity ?? CELL_WRITE_DEFAULTS.burstCapacity;
  const refillIntervalMs =
    options.refillIntervalMs ?? CELL_WRITE_DEFAULTS.refillIntervalMs;
  const maxRetries = options.maxRetries ?? CELL_WRITE_DEFAULTS.maxRetries;
  const baseBackoffMs =
    options.baseBackoffMs ?? CELL_WRITE_DEFAULTS.baseBackoffMs;
  const maxBackoffMs =
    options.maxBackoffMs ?? CELL_WRITE_DEFAULTS.maxBackoffMs;
  const maxRetryAfterMs =
    options.maxRetryAfterMs ?? CELL_WRITE_DEFAULTS.maxRetryAfterMs;
  const now = options.now ?? (() => Date.now());
  const random = options.random ?? Math.random;
  const scheduleTimer =
    options.setTimeout ?? ((fn, ms) => globalThis.setTimeout(fn, ms));
  const cancelTimer =
    options.clearTimeout ?? ((id) => globalThis.clearTimeout(id));

  const inFlightByKey = new Map();
  const queuedByKey = new Map();
  const failedByKey = new Map();
  const hadRecoveryNotice = new Map();
  const episodeByDataset = new Map();
  const writeVersionByDataset = new Map();
  const recentlySavedByKey = new Map();
  const snapshotCache = new Map();
  const listeners = new Set();

  let tokens = burstCapacity;
  let lastRefillAt = now();
  let cooldownUntil = 0;
  let pumpTimer = null;
  let pumpScheduledAt = null;
  // Monotonic across reset() so notice dedup maps never collide with an old
  // episode id after a reset or non-recovered sequence.
  let nextEpisode = 1;

  const getEpisode = (datasetId) => {
    let episode = episodeByDataset.get(datasetId);
    if (episode === undefined) {
      episode = nextEpisode;
      nextEpisode += 1;
      episodeByDataset.set(datasetId, episode);
    }
    return episode;
  };
  const bumpEpisode = (datasetId) => {
    const episode = nextEpisode;
    nextEpisode += 1;
    episodeByDataset.set(datasetId, episode);
  };

  const getWriteVersion = (datasetId) => {
    if (datasetId == null) return 0;
    return writeVersionByDataset.get(String(datasetId)) ?? 0;
  };

  const bumpWriteVersion = (datasetId) => {
    const ds = String(datasetId);
    const next = (writeVersionByDataset.get(ds) ?? 0) + 1;
    writeVersionByDataset.set(ds, next);
    return next;
  };

  const recordRecentlySaved = (entry, savedVersion) => {
    recentlySavedByKey.delete(entry.key);
    if (!entry.hasDisplayValue) return;
    recentlySavedByKey.set(entry.key, {
      datasetId: entry.datasetId,
      rowId: entry.rowId,
      columnId: entry.columnId,
      displayValue: entry.displayValue,
      savedVersion,
    });
    if (recentlySavedByKey.size > MAX_RECENTLY_SAVED) {
      const oldestKey = recentlySavedByKey.keys().next().value;
      if (oldestKey !== undefined) recentlySavedByKey.delete(oldestKey);
    }
  };

  const clearPumpTimer = () => {
    if (pumpTimer !== null) {
      cancelTimer(pumpTimer);
      pumpTimer = null;
      pumpScheduledAt = null;
    }
  };

  const emit = () => {
    snapshotCache.clear();
    for (const listener of listeners) {
      listener();
    }
  };

  const hasPendingOrFailed = (datasetId) => {
    for (const entry of inFlightByKey.values()) {
      if (entry.datasetId === datasetId) return true;
    }
    for (const entry of queuedByKey.values()) {
      if (entry.datasetId === datasetId) return true;
    }
    for (const entry of failedByKey.values()) {
      if (entry.datasetId === datasetId) return true;
    }
    return false;
  };

  const refillTokens = (currentNow) => {
    if (currentNow < lastRefillAt) return;
    if (tokens >= burstCapacity) {
      lastRefillAt = currentNow;
      return;
    }
    if (refillIntervalMs <= 0) {
      tokens = burstCapacity;
      lastRefillAt = currentNow;
      return;
    }
    const elapsed = currentNow - lastRefillAt;
    if (elapsed < refillIntervalMs) return;
    const gained = Math.floor(elapsed / refillIntervalMs);
    tokens = Math.min(burstCapacity, tokens + gained);
    lastRefillAt =
      tokens >= burstCapacity
        ? currentNow
        : lastRefillAt + gained * refillIntervalMs;
  };

  const schedulePump = (targetAt) => {
    const currentNow = now();
    const wakeAt = Math.max(currentNow, targetAt);
    if (pumpTimer !== null && pumpScheduledAt !== null) {
      if (pumpScheduledAt <= wakeAt) return;
      clearPumpTimer();
    }
    pumpScheduledAt = wakeAt;
    pumpTimer = scheduleTimer(() => {
      pumpTimer = null;
      pumpScheduledAt = null;
      pump();
    }, Math.max(0, wakeAt - currentNow));
  };

  const dispatch = (entry) => {
    inFlightByKey.set(entry.key, entry);
    emit();

    let requestPromise;
    try {
      requestPromise = Promise.resolve(entry.write());
    } catch (syncError) {
      requestPromise = Promise.reject(syncError);
    }

    requestPromise.then(
      (response) => {
        if (inFlightByKey.get(entry.key) === entry) {
          inFlightByKey.delete(entry.key);
        }
        const savedVersion = bumpWriteVersion(entry.datasetId);
        recordRecentlySaved(entry, savedVersion);
        entry.onSaved?.(response);
        entry.resolve?.(response);
        entry.resolve = null;
        entry.reject = null;

        if (!hasPendingOrFailed(entry.datasetId)) {
          const recovered = Boolean(hadRecoveryNotice.get(entry.datasetId));
          hadRecoveryNotice.delete(entry.datasetId);
          if (recovered) {
            bumpEpisode(entry.datasetId);
            entry.onDatasetRecovered?.(entry.datasetId);
          }
        }
        emit();
        pump();
      },
      (error) => {
        if (inFlightByKey.get(entry.key) === entry) {
          inFlightByKey.delete(entry.key);
        }

        if (!isRetryableCellWriteError(error)) {
          bumpWriteVersion(entry.datasetId);
          recentlySavedByKey.delete(entry.key);
          entry.onPermanentError?.(error);
          entry.reject?.(error);
          entry.resolve = null;
          entry.reject = null;
          if (!hasPendingOrFailed(entry.datasetId)) {
            hadRecoveryNotice.delete(entry.datasetId);
            bumpEpisode(entry.datasetId);
          }
          emit();
          pump();
          return;
        }

        const rateLimited = isRateLimitCellWriteError(error);
        const nextAttempt = entry.attempts + 1;
        const delayMs = computeRetryDelayMs({
          error,
          attempt: nextAttempt,
          random,
          baseBackoffMs,
          maxBackoffMs,
          maxRetryAfterMs,
        });

        if (rateLimited) {
          const until = now() + delayMs;
          if (until > cooldownUntil) cooldownUntil = until;
          // Drain burst tokens so recovery resumes at the paced rate (1 probe
          // right after Retry-After, then 1 per refillIntervalMs).
          tokens = 1;
          lastRefillAt = cooldownUntil;
        }

        // A newer edit for the same cell is already waiting: drop the stale
        // retry and let the newer edit save after backoff.
        if (queuedByKey.has(entry.key)) {
          entry.onSuperseded?.();
          entry.resolve?.({ coalesced: true });
          entry.resolve = null;
          entry.reject = null;
          emit();
          pump();
          return;
        }

        entry.attempts = nextAttempt;
        entry.lastError = error;
        entry.rateLimited = rateLimited;

        if (entry.attempts <= maxRetries) {
          entry.retrying = true;
          entry.nextAttemptAt = now() + delayMs;
          queuedByKey.set(entry.key, entry);
          hadRecoveryNotice.set(entry.datasetId, true);
          entry.onRetryScheduled?.({
            error,
            attempt: entry.attempts,
            maxRetries,
            delayMs,
            rateLimited,
            episode: getEpisode(entry.datasetId),
          });
          emit();
          pump();
          return;
        }

        entry.retrying = false;
        const episode = getEpisode(entry.datasetId);
        if (entry.retainOnExhaust) {
          failedByKey.set(entry.key, entry);
          hadRecoveryNotice.set(entry.datasetId, true);
        } else {
          bumpWriteVersion(entry.datasetId);
          recentlySavedByKey.delete(entry.key);
        }
        entry.onExhausted?.(error, {
          rateLimited,
          attempts: entry.attempts,
          episode,
        });
        entry.reject?.(error);
        entry.resolve = null;
        entry.reject = null;
        if (!hasPendingOrFailed(entry.datasetId)) {
          hadRecoveryNotice.delete(entry.datasetId);
          bumpEpisode(entry.datasetId);
        }
        emit();
        pump();
      },
    );
  };

  function pump() {
    if (queuedByKey.size === 0) {
      clearPumpTimer();
      return;
    }

    const currentNow = now();
    if (cooldownUntil > currentNow) {
      schedulePump(cooldownUntil);
      return;
    }

    refillTokens(currentNow);

    let earliestWaitAt = Infinity;
    for (const [key, entry] of queuedByKey) {
      if (inFlightByKey.size >= maxConcurrent) break;
      if (inFlightByKey.has(key)) continue;
      if (entry.nextAttemptAt > currentNow) {
        if (entry.nextAttemptAt < earliestWaitAt) {
          earliestWaitAt = entry.nextAttemptAt;
        }
        continue;
      }
      if (tokens < 1) {
        const refillAt = lastRefillAt + refillIntervalMs;
        if (refillAt < earliestWaitAt) earliestWaitAt = refillAt;
        break;
      }
      if (tokens >= burstCapacity) {
        lastRefillAt = currentNow;
      }
      tokens -= 1;
      queuedByKey.delete(key);
      dispatch(entry);
    }

    if (
      queuedByKey.size > 0 &&
      inFlightByKey.size < maxConcurrent &&
      earliestWaitAt !== Infinity
    ) {
      schedulePump(earliestWaitAt);
    }
  }

  const enqueue = ({
    datasetId,
    rowId,
    columnId,
    displayValue,
    write,
    onSaved,
    onSuperseded,
    onRetryScheduled,
    onExhausted,
    onPermanentError,
    onDatasetRecovered,
    retainOnExhaust = true,
  }) => {
    const ds = String(datasetId);
    const key = cellWriteKey(datasetId, rowId, columnId);
    const hasDisplayValue = displayValue !== undefined;
    if (!hasDisplayValue) {
      recentlySavedByKey.delete(key);
    }

    const prevFailed = failedByKey.get(key);
    if (prevFailed) {
      failedByKey.delete(key);
      prevFailed.onSuperseded?.();
    }

    const prevQueued = queuedByKey.get(key);
    if (prevQueued) {
      queuedByKey.delete(key);
      prevQueued.onSuperseded?.();
      prevQueued.resolve?.({ coalesced: true });
      prevQueued.resolve = null;
      prevQueued.reject = null;
    }

    let resolvePromise;
    let rejectPromise;
    const promise = new Promise((resolve, reject) => {
      resolvePromise = resolve;
      rejectPromise = reject;
    });

    const entry = {
      key,
      datasetId: ds,
      rowId: String(rowId),
      columnId: String(columnId),
      hasDisplayValue,
      displayValue,
      write,
      onSaved,
      onSuperseded,
      onRetryScheduled,
      onExhausted,
      onPermanentError,
      onDatasetRecovered,
      retainOnExhaust,
      attempts: 0,
      nextAttemptAt: 0,
      retrying: false,
      rateLimited: false,
      lastError: null,
      resolve: resolvePromise,
      reject: rejectPromise,
    };

    queuedByKey.set(key, entry);
    emit();
    pump();
    return promise;
  };

  const retryFailed = (datasetId) => {
    const targetDs = datasetId == null ? null : String(datasetId);
    const touchedDatasets = new Set();
    let count = 0;

    for (const [key, entry] of failedByKey) {
      if (targetDs !== null && entry.datasetId !== targetDs) continue;
      failedByKey.delete(key);
      touchedDatasets.add(entry.datasetId);
      if (queuedByKey.has(key)) {
        entry.onSuperseded?.();
        continue;
      }
      entry.attempts = 0;
      entry.nextAttemptAt = 0;
      entry.retrying = false;
      entry.rateLimited = false;
      entry.lastError = null;
      entry.resolve = null;
      entry.reject = null;
      queuedByKey.set(key, entry);
      count += 1;
    }

    if (count === 0) return 0;

    for (const ds of touchedDatasets) {
      bumpEpisode(ds);
    }

    const currentNow = now();
    // User-initiated retry probes immediately; if still rate-limited,
    // the probe re-establishes cooldownUntil while pacing the rest.
    cooldownUntil = 0;
    tokens = Math.min(burstCapacity, Math.max(tokens, 1));
    lastRefillAt = currentNow;

    emit();
    pump();
    return count;
  };

  const buildStatus = (datasetId) => {
    if (datasetId == null) return EMPTY_STATUS;
    const ds = String(datasetId);
    let inFlightCount = 0;
    let queuedCount = 0;
    let retryingCount = 0;
    let failedCount = 0;
    let rateLimited = false;
    let retryAt = null;

    for (const entry of inFlightByKey.values()) {
      if (entry.datasetId !== ds) continue;
      inFlightCount += 1;
      if (entry.retrying) retryingCount += 1;
      if (entry.rateLimited) rateLimited = true;
    }
    for (const entry of queuedByKey.values()) {
      if (entry.datasetId !== ds) continue;
      queuedCount += 1;
      if (entry.retrying) retryingCount += 1;
      if (entry.rateLimited) rateLimited = true;
      if (entry.nextAttemptAt > 0) {
        retryAt =
          retryAt === null
            ? entry.nextAttemptAt
            : Math.min(retryAt, entry.nextAttemptAt);
      }
    }
    for (const entry of failedByKey.values()) {
      if (entry.datasetId !== ds) continue;
      failedCount += 1;
    }

    const pendingCount = inFlightCount + queuedCount;
    if (pendingCount > 0 && cooldownUntil > now()) {
      rateLimited = true;
      retryAt =
        retryAt === null ? cooldownUntil : Math.min(retryAt, cooldownUntil);
    }
    if (pendingCount === 0 && failedCount === 0) return EMPTY_STATUS;

    return Object.freeze({
      pendingCount,
      inFlightCount,
      queuedCount,
      retryingCount,
      failedCount,
      rateLimited,
      retryAt,
    });
  };

  const getStatus = (datasetId) => {
    if (datasetId == null) return EMPTY_STATUS;
    const ds = String(datasetId);
    if (!snapshotCache.has(ds)) {
      snapshotCache.set(ds, buildStatus(ds));
    }
    return snapshotCache.get(ds);
  };

  const subscribe = (listener) => {
    listeners.add(listener);
    return () => {
      listeners.delete(listener);
    };
  };

  const applyPendingValues = (
    datasetId,
    rows,
    { sinceVersion = Infinity } = {},
  ) => {
    if (datasetId == null || !Array.isArray(rows) || rows.length === 0) {
      return rows;
    }
    const ds = String(datasetId);
    const byRow = new Map();
    const put = (rowId, columnId, displayValue) => {
      let cols = byRow.get(rowId);
      if (!cols) {
        cols = new Map();
        byRow.set(rowId, cols);
      }
      cols.set(columnId, displayValue);
    };

    if (Number.isFinite(sinceVersion)) {
      for (const entry of recentlySavedByKey.values()) {
        if (entry.datasetId === ds && entry.savedVersion > sinceVersion) {
          put(entry.rowId, entry.columnId, entry.displayValue);
        }
      }
    }
    for (const entry of inFlightByKey.values()) {
      if (entry.datasetId === ds && entry.hasDisplayValue) {
        put(entry.rowId, entry.columnId, entry.displayValue);
      }
    }
    for (const entry of failedByKey.values()) {
      if (entry.datasetId === ds && entry.hasDisplayValue) {
        put(entry.rowId, entry.columnId, entry.displayValue);
      }
    }
    for (const entry of queuedByKey.values()) {
      if (entry.datasetId === ds && entry.hasDisplayValue) {
        put(entry.rowId, entry.columnId, entry.displayValue);
      }
    }

    if (byRow.size === 0) return rows;

    let changed = false;
    const overlaid = rows.map((row) => {
      const rowId = row?.row_id ?? row?.rowId;
      if (rowId == null) return row;
      const pendingCols = byRow.get(String(rowId));
      if (!pendingCols) return row;
      let nextRow = null;
      for (const [colId, value] of pendingCols) {
        const cell = row[colId];
        if (!cell || typeof cell !== "object") continue;
        const valueKey = "cell_value" in cell ? "cell_value" : "cellValue";
        if (cell[valueKey] === value) continue;
        if (!nextRow) nextRow = { ...row };
        nextRow[colId] = { ...cell, [valueKey]: value };
      }
      if (!nextRow) return row;
      changed = true;
      return nextRow;
    });

    return changed ? overlaid : rows;
  };

  const reset = () => {
    clearPumpTimer();
    inFlightByKey.clear();
    queuedByKey.clear();
    failedByKey.clear();
    hadRecoveryNotice.clear();
    episodeByDataset.clear();
    writeVersionByDataset.clear();
    recentlySavedByKey.clear();
    tokens = burstCapacity;
    lastRefillAt = now();
    cooldownUntil = 0;
    emit();
  };

  return {
    enqueue,
    retryFailed,
    getStatus,
    getWriteVersion,
    applyPendingValues,
    subscribe,
    reset,
  };
}

const defaultQueue = createCellWriteQueue();

export const enqueueCellWrite = (item) => defaultQueue.enqueue(item);
export const retryFailedCellWrites = (datasetId) =>
  defaultQueue.retryFailed(datasetId);
export const getCellWriteQueueStatus = (datasetId) =>
  defaultQueue.getStatus(datasetId);
export const getCellWriteDatasetVersion = (datasetId) =>
  defaultQueue.getWriteVersion(datasetId);
export const applyPendingCellWrites = (datasetId, rows, options) =>
  defaultQueue.applyPendingValues(datasetId, rows, options);
export const subscribeCellWriteQueue = (listener) =>
  defaultQueue.subscribe(listener);
export const resetCellWriteQueueForTests = () => defaultQueue.reset();

export function useCellWriteQueueStatus(datasetId) {
  return useSyncExternalStore(
    subscribeCellWriteQueue,
    () => getCellWriteQueueStatus(datasetId),
    () => EMPTY_STATUS,
  );
}
