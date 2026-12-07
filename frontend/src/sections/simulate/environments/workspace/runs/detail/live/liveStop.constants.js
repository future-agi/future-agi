import PropTypes from "prop-types";
import {
  LIVE_RUN_STATUS,
  isTerminalLiveRunStatus,
} from "src/api/simulate-environments/liveRun.constants";
import {
  stopChipOf,
  stopLiveLineOf,
  stopNoteOf,
  stopTipOf,
} from "../../runStop";

export const RUN_STOP_STATUS = Object.freeze({
  REQUESTED: "requested",
  CONFIRMED: "confirmed",
  UNCONFIRMED: "unconfirmed",
  CLEANUP_FAILED: "cleanup_failed",
});

export const RUN_STOP_KIND = Object.freeze({
  SANDBOX: "sandbox",
  PROVIDER: "provider",
  ENDPOINT: "endpoint",
});

export const RUN_STOP_CONFIRMED_BY = Object.freeze({
  SANDBOX_ABSENT: "sandbox_absent",
  PROVIDER_CALL_ENDED: "provider_call_ended",
  CLEANUP_FAILED: "cleanup_failed",
  PROVIDER_CALL_OPEN: "provider_call_open",
  PROVIDER_UNCHECKED: "provider_unchecked",
  UNCHECKED_NO_KEY: "unchecked_no_key",
  UNCHECKED_KEY_REJECTED: "unchecked_key_rejected",
  UNCHECKED_NO_TARGET: "unchecked_no_target",
  UNCHECKED_NO_CALLS: "unchecked_no_calls",
  UNCHECKED_TOO_MANY_CALLS: "unchecked_too_many_calls",
});

export const LIVE_STOP_BANNER_VARIANT = Object.freeze({
  LIVE: "live",
  RESULTS: "results",
});

export const LIVE_STOP_BANNER_SEVERITY = Object.freeze({
  INFO: "info",
  WARNING: "warning",
});

export const STOP_WARNING_STATUSES = new Set([
  RUN_STOP_STATUS.UNCONFIRMED,
  RUN_STOP_STATUS.CLEANUP_FAILED,
]);

export const STOPPABLE_LIVE_RUN_STATUSES = new Set([
  LIVE_RUN_STATUS.QUEUED,
  LIVE_RUN_STATUS.RUNNING,
]);

const NON_STOP_LIVE_RUN_STATUSES = new Set([
  LIVE_RUN_STATUS.QUEUED,
  LIVE_RUN_STATUS.RUNNING,
  LIVE_RUN_STATUS.COMPLETED,
  LIVE_RUN_STATUS.FAILED,
]);

export const DEFAULT_VISIBLE_STOP_HISTORY = 3;

export const cancellingRunToastKey = (executionId) =>
  executionId ? `simulate-cancelling-run:${executionId}` : null;

export const LIVE_STOP_COPY = Object.freeze({
  stopButtonAriaLabel: "Stop simulation",
  stoppingLabel: "Stopping…",
  stopRequestedLabel: "Stop requested",
  stopFallbackError: "Couldn't stop the run. Try again",
  confirmTitle: "Stop this run?",
  confirmBody:
    "No new calls start. Calls in progress end; finished ones are kept. You can retry the unfinished ones after.",
  confirmAction: "Stop run",
  retriedAfterStop: (count) => `${count} retried after the stop`,
  defaultProvider: "the provider",
  historyAriaLabel: "Stop history",
  historySinglePrefix: "Stop history",
  historyMultiplePrefix: (count) => `Stop history (${count} · newest first)`,
  historyShowEarlier: (count) => `Show ${count} earlier`,
  historyShowFewer: "Show fewer",
  historyStoppedLabel: "Stopped",
  historyStopRequestedLabel: "Stop requested",
  historyStopNotConfirmedLabel: "Stop not confirmed",
  historyCleanupFailedLabel: "Cleanup failed",
  historyCantBeConfirmed: "can't be confirmed",
  historyWaitingForConfirmation: "waiting for confirmation",
  historySandboxVerifiedGone: "sandbox verified gone",
  historyProviderConfirmed: (provider) => `${provider} confirmed`,
  historyRoomVerifiedGone: (provider) => `${provider} room verified gone`,
  historyProviderDidNotConfirm: (provider) => `${provider} didn't confirm`,
});

export const isStopWarningStatus = (status) =>
  STOP_WARNING_STATUSES.has(status);

export const formatStopClock = (isoTimestamp) => {
  if (!isoTimestamp) return "";
  const parsed = new Date(isoTimestamp);
  if (Number.isNaN(parsed.getTime())) return "";
  return parsed.toLocaleTimeString([], {
    hour: "numeric",
    minute: "2-digit",
  });
};

const withTimeSuffix = (label, timeText) =>
  timeText ? `${label} at ${timeText}` : label;

/**
 * Resolves the run status chip key while guaranteeing that "stopped" is only
 * shown after explicit confirmation and never for unconfirmed, cleanup_failed,
 * pending, or unconfirmable endpoint stops.
 */
export function resolveLiveStopChipStatus(runStatus, stop) {
  if (NON_STOP_LIVE_RUN_STATUSES.has(runStatus)) {
    return runStatus;
  }

  if (
    runStatus === LIVE_RUN_STATUS.STOP_UNCONFIRMED ||
    stop?.status === RUN_STOP_STATUS.UNCONFIRMED
  ) {
    return LIVE_RUN_STATUS.STOP_UNCONFIRMED;
  }

  if (
    runStatus === LIVE_RUN_STATUS.CLEANUP_FAILED ||
    stop?.status === RUN_STOP_STATUS.CLEANUP_FAILED
  ) {
    return LIVE_RUN_STATUS.CLEANUP_FAILED;
  }

  if (stop?.kind === RUN_STOP_KIND.ENDPOINT) {
    return LIVE_RUN_STATUS.STOP_REQUESTED;
  }

  if (
    stop?.status === RUN_STOP_STATUS.REQUESTED ||
    runStatus === LIVE_RUN_STATUS.STOP_REQUESTED
  ) {
    return LIVE_RUN_STATUS.STOP_REQUESTED;
  }

  if (stop?.status === RUN_STOP_STATUS.CONFIRMED) {
    return stopChipOf(stop);
  }

  return runStatus || stopChipOf(stop) || null;
}

export function resolveStopBannerVariant(runStatus, stop, variant) {
  if (
    variant === LIVE_STOP_BANNER_VARIANT.LIVE ||
    variant === LIVE_STOP_BANNER_VARIANT.RESULTS
  ) {
    return variant;
  }
  if (runStatus) {
    return isTerminalLiveRunStatus(runStatus)
      ? LIVE_STOP_BANNER_VARIANT.RESULTS
      : LIVE_STOP_BANNER_VARIANT.LIVE;
  }
  return isStopWarningStatus(stop?.status)
    ? LIVE_STOP_BANNER_VARIANT.RESULTS
    : LIVE_STOP_BANNER_VARIANT.LIVE;
}

export function resolveStopBannerModel(
  stop,
  { runStatus = null, voice = false, variant = null } = {},
) {
  if (!stop) return null;

  const resolvedVariant = resolveStopBannerVariant(runStatus, stop, variant);
  const isWarning = isStopWarningStatus(stop.status);

  if (
    resolvedVariant === LIVE_STOP_BANNER_VARIANT.RESULTS ||
    stop.status === RUN_STOP_STATUS.CLEANUP_FAILED
  ) {
    const note = stopNoteOf(stop, { voice });
    if (!note) return null;
    return {
      variant: resolvedVariant,
      useAlert: true,
      severity: isWarning
        ? LIVE_STOP_BANNER_SEVERITY.WARNING
        : LIVE_STOP_BANNER_SEVERITY.INFO,
      isWarning,
      title: note.title,
      body: note.body,
    };
  }

  const liveLine = stopLiveLineOf(stop, { voice });
  if (!liveLine) return null;

  // Include sandbox verification detail from stopNoteOf while cleanup runs live.
  const sandboxWaitingDetail =
    stop.status === RUN_STOP_STATUS.REQUESTED &&
    stop.kind === RUN_STOP_KIND.SANDBOX
      ? stopNoteOf(stop, { voice })?.body
      : null;

  const body =
    sandboxWaitingDetail && !liveLine.includes(sandboxWaitingDetail)
      ? `${liveLine} ${sandboxWaitingDetail}`
      : liveLine;

  return {
    variant: resolvedVariant,
    useAlert: isWarning,
    severity: isWarning
      ? LIVE_STOP_BANNER_SEVERITY.WARNING
      : LIVE_STOP_BANNER_SEVERITY.INFO,
    isWarning,
    title: null,
    body,
  };
}

export function formatStopHistoryEntry(stop, index = 0) {
  const requestedTime = formatStopClock(stop?.requested_at);
  const confirmedTime = formatStopClock(stop?.confirmed_at);
  const providerName = stop?.provider || LIVE_STOP_COPY.defaultProvider;
  const chipStatus = resolveLiveStopChipStatus(null, stop);
  const isWarning = isStopWarningStatus(stop?.status);

  let headline = "";
  let detail = "";

  if (
    stop?.status === RUN_STOP_STATUS.CONFIRMED &&
    stop?.kind !== RUN_STOP_KIND.ENDPOINT
  ) {
    headline = withTimeSuffix(
      LIVE_STOP_COPY.historyStoppedLabel,
      requestedTime,
    );
    if (stop.confirmed_by === RUN_STOP_CONFIRMED_BY.PROVIDER_CALL_ENDED) {
      const confirmationText =
        stop.kind === RUN_STOP_KIND.PROVIDER
          ? LIVE_STOP_COPY.historyProviderConfirmed(providerName)
          : LIVE_STOP_COPY.historyRoomVerifiedGone(providerName);
      detail = withTimeSuffix(confirmationText, confirmedTime);
    } else {
      detail = withTimeSuffix(
        LIVE_STOP_COPY.historySandboxVerifiedGone,
        confirmedTime,
      );
    }
  } else if (
    stop?.status === RUN_STOP_STATUS.REQUESTED &&
    stop?.kind === RUN_STOP_KIND.ENDPOINT
  ) {
    headline = withTimeSuffix(
      LIVE_STOP_COPY.historyStopRequestedLabel,
      requestedTime,
    );
    detail = LIVE_STOP_COPY.historyCantBeConfirmed;
  } else if (stop?.status === RUN_STOP_STATUS.REQUESTED) {
    headline = withTimeSuffix(
      LIVE_STOP_COPY.historyStopRequestedLabel,
      requestedTime,
    );
    detail = LIVE_STOP_COPY.historyWaitingForConfirmation;
  } else if (stop?.status === RUN_STOP_STATUS.UNCONFIRMED) {
    headline = withTimeSuffix(
      LIVE_STOP_COPY.historyStopNotConfirmedLabel,
      requestedTime,
    );
    detail = LIVE_STOP_COPY.historyProviderDidNotConfirm(providerName);
  } else if (stop?.status === RUN_STOP_STATUS.CLEANUP_FAILED) {
    headline = withTimeSuffix(
      LIVE_STOP_COPY.historyCleanupFailedLabel,
      requestedTime,
    );
  } else {
    headline = withTimeSuffix(
      LIVE_STOP_COPY.historyStopRequestedLabel,
      requestedTime,
    );
  }

  return {
    key: `${stop?.requested_at || "stop"}-${stop?.status || "unknown"}-${index}`,
    status: stop?.status || null,
    chipStatus,
    text: detail ? `${headline} (${detail})` : headline,
    tip: stopTipOf(stop),
    isWarning,
  };
}

const parseStopTimestamp = (stop) => {
  const iso = stop?.requested_at || stop?.confirmed_at || "";
  if (!iso) return Number.NEGATIVE_INFINITY;
  const parsed = Date.parse(iso);
  return Number.isNaN(parsed) ? Number.NEGATIVE_INFINITY : parsed;
};

export function normalizeStopsNewestFirst(stop = null, stops = null) {
  const rawStops =
    Array.isArray(stops) && stops.length > 0
      ? stops.filter(Boolean)
      : stop
        ? [stop]
        : [];
  if (rawStops.length <= 1) return rawStops;
  return rawStops
    .map((item, index) => ({
      item,
      index,
      timestamp: parseStopTimestamp(item),
    }))
    .sort((left, right) => {
      if (right.timestamp !== left.timestamp) {
        return right.timestamp - left.timestamp;
      }
      return left.index - right.index;
    })
    .map((entry) => entry.item);
}

export function formatRunStatusTooltip(run) {
  if (!run) return "";
  const rawRetried = run.resume?.retried_count;
  const retriedCount =
    typeof rawRetried === "number" &&
    Number.isFinite(rawRetried) &&
    rawRetried > 0
      ? Math.floor(rawRetried)
      : 0;
  const orderedStops = normalizeStopsNewestFirst(run.stop, run.stops);
  const stopTexts = orderedStops
    .map((stopItem, index) => formatStopHistoryEntry(stopItem, index).text)
    .filter(Boolean);

  if (retriedCount === 0 && stopTexts.length === 0) {
    return "";
  }

  const primaryParts = [
    retriedCount > 0 ? LIVE_STOP_COPY.retriedAfterStop(retriedCount) : null,
    stopTexts[0] ?? null,
  ].filter(Boolean);

  if (stopTexts.length <= 1) {
    return primaryParts.join(" · ");
  }

  return [primaryParts.join(" · "), ...stopTexts.slice(1)].join("\n");
}

export const RUN_STOP_PROP_TYPE = PropTypes.shape({
  status: PropTypes.string,
  kind: PropTypes.string,
  provider: PropTypes.string,
  requested_at: PropTypes.string,
  confirmed_at: PropTypes.string,
  confirmed_by: PropTypes.string,
  reason: PropTypes.string,
  check_window_minutes: PropTypes.number,
  cleanup_grace_minutes: PropTypes.number,
});
