import {
  LIVE_RUN_STATUS,
  LIVE_TRIAL_STATE,
} from "src/api/simulate-environments/liveRun.constants";
import { STALLED_HEARTBEAT_THRESHOLD_SECONDS } from "./liveRunView.constants";

/**
 * Parse an RFC3339 / ISO timestamp into epoch milliseconds, or null when invalid.
 *
 * @param {string | null | undefined} timestamp
 * @returns {number | null}
 */
export function parseIsoMs(timestamp) {
  if (typeof timestamp !== "string" || timestamp.trim().length === 0) {
    return null;
  }
  const parsed = Date.parse(timestamp);
  return Number.isFinite(parsed) ? parsed : null;
}

function toNonNegativeInteger(value) {
  const numeric = Number(value);
  if (!Number.isFinite(numeric) || numeric <= 0) return 0;
  return Math.floor(numeric);
}

/**
 * Normalizes snapshot counts so displayed values always satisfy:
 * `done === passed + failed + not_scored` and `total >= done`.
 *
 * @param {object | null | undefined} counts
 */
export function normalizeLiveCounts(counts) {
  const passed = toNonNegativeInteger(counts?.passed);
  const failed = toNonNegativeInteger(counts?.failed);
  const notScored = toNonNegativeInteger(counts?.not_scored);
  const done = passed + failed + notScored;
  const queued = toNonNegativeInteger(counts?.queued);
  const running = toNonNegativeInteger(counts?.running);
  const grading = toNonNegativeInteger(counts?.grading);
  const interrupted = toNonNegativeInteger(counts?.interrupted);
  const notStarted = toNonNegativeInteger(counts?.not_started);
  const summedTotal =
    queued + running + grading + done + interrupted + notStarted;
  const reportedTotal = toNonNegativeInteger(counts?.total);
  const total = Math.max(reportedTotal, summedTotal);
  const remaining = Math.max(0, total - done);

  return {
    total,
    queued,
    running,
    grading,
    done,
    passed,
    failed,
    not_scored: notScored,
    interrupted,
    not_started: notStarted,
    remaining,
  };
}

/**
 * Format elapsed seconds as `m:ss` (clamped at 0:00).
 *
 * @param {number} totalSeconds
 * @returns {string}
 */
export function formatElapsedSeconds(totalSeconds) {
  const safeSeconds =
    Number.isFinite(totalSeconds) && totalSeconds > 0
      ? Math.floor(totalSeconds)
      : 0;
  const minutes = Math.floor(safeSeconds / 60);
  const seconds = safeSeconds % 60;
  return `${minutes}:${String(seconds).padStart(2, "0")}`;
}

/**
 * Estimate current server time in epoch milliseconds using the captured
 * server-to-client clock offset so client 1s ticks are immune to clock skew.
 */
export function computeEstimatedServerNowMs({
  serverNow,
  anchorServerMs,
  anchorClientMs,
  clientNowMs,
}) {
  if (anchorServerMs != null && anchorClientMs != null) {
    const elapsedClientMs = Math.max(0, clientNowMs - anchorClientMs);
    return anchorServerMs + elapsedClientMs;
  }
  const parsedServerNow = parseIsoMs(serverNow);
  if (parsedServerNow != null) return parsedServerNow;
  return clientNowMs;
}

/**
 * Compute run elapsed time in whole seconds.
 */
export function computeElapsedSeconds({
  startedAt,
  endedAt,
  estimatedServerNowMs,
}) {
  const startedMs = parseIsoMs(startedAt);
  if (startedMs == null) return 0;
  const endedMs = parseIsoMs(endedAt) ?? estimatedServerNowMs;
  if (endedMs == null) return 0;
  return Math.max(0, Math.floor((endedMs - startedMs) / 1000));
}

/**
 * Evaluate whether a running run has exceeded the guest heartbeat threshold.
 */
export function computeStalledState({
  status,
  lastEventAt,
  estimatedServerNowMs,
  thresholdSeconds = STALLED_HEARTBEAT_THRESHOLD_SECONDS,
}) {
  if (status !== LIVE_RUN_STATUS.RUNNING) {
    return { isStalled: false, silenceSeconds: 0 };
  }
  const lastEventMs = parseIsoMs(lastEventAt);
  if (lastEventMs == null || estimatedServerNowMs == null) {
    return { isStalled: false, silenceSeconds: 0 };
  }
  const silenceMs = Math.max(0, estimatedServerNowMs - lastEventMs);
  const isStalled = silenceMs > thresholdSeconds * 1000;
  return {
    isStalled,
    silenceSeconds: Math.floor(silenceMs / 1000),
  };
}

/**
 * Compute the remaining retry countdown in whole seconds for an active provider pause.
 */
export function computePauseCountdownSeconds({
  pause,
  estimatedServerNowMs,
  fallbackElapsedSeconds = 0,
}) {
  if (!pause) return null;
  const retryAfterSeconds = Math.max(0, Number(pause.retry_after_s ?? 0));
  if (!Number.isFinite(retryAfterSeconds)) return 0;

  const pauseSinceMs = parseIsoMs(pause.since);
  if (pauseSinceMs != null && estimatedServerNowMs != null) {
    const elapsedSincePauseSeconds = Math.max(
      0,
      Math.floor((estimatedServerNowMs - pauseSinceMs) / 1000),
    );
    return Math.max(0, Math.ceil(retryAfterSeconds - elapsedSincePauseSeconds));
  }
  const fallbackElapsed = Math.max(0, Math.floor(fallbackElapsedSeconds));
  return Math.max(0, Math.ceil(retryAfterSeconds - fallbackElapsed));
}

/**
 * Choose the default trial to display when no trial has been pinned by the user:
 * prefer running, then grading, then most recently finished, then first trial.
 *
 * @param {Array<object>} trials
 * @returns {object | null}
 */
export function pickDefaultTrial(trials) {
  if (!Array.isArray(trials) || trials.length === 0) return null;
  const runningTrial = trials.find(
    (trial) => trial.state === LIVE_TRIAL_STATE.RUNNING,
  );
  if (runningTrial) return runningTrial;
  const gradingTrial = trials.find(
    (trial) => trial.state === LIVE_TRIAL_STATE.GRADING,
  );
  if (gradingTrial) return gradingTrial;
  for (let index = trials.length - 1; index >= 0; index -= 1) {
    if (trials[index].state === LIVE_TRIAL_STATE.DONE) {
      return trials[index];
    }
  }
  return trials[0];
}
