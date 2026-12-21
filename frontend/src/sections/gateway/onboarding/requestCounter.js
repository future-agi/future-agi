/**
 * Pure helpers reconciling gateway request logs with live gateway counters
 * (analytics overview totals, provider request counts, and API key last_used_at)
 * so the UI can distinguish logging-off state and display active gateway
 * traffic without issuing extra network requests.
 */

const nonNegativeInt = (value) => {
  const n = Number(value);
  return Number.isSafeInteger(n) && n >= 0 ? n : null;
};

const nonNegativeNumber = (value) => {
  if (value === null || value === undefined || value === "") return null;
  const n = Number(value);
  return Number.isFinite(n) && n >= 0 ? n : null;
};

function estimateErrorCount(total, errorCount, errorRate) {
  if (total <= 0) return 0;
  const explicit = nonNegativeInt(errorCount);
  if (explicit != null) {
    return Math.min(total, explicit);
  }
  const rate = nonNegativeNumber(errorRate);
  if (rate != null) {
    if (rate >= 100) return total;
    if (rate <= 0) return 0;
    return Math.min(total, Math.round((total * rate) / 100));
  }
  return 0;
}

export function isRequestLoggingOff(logging, storageMode) {
  return (
    logging?.request_logging === false ||
    logging?.storage_mode === "off" ||
    storageMode === "off"
  );
}

export function isRequestLoggingExplicitlyOn(logging, storageMode) {
  if (isRequestLoggingOff(logging, storageMode)) return false;
  if (logging?.request_logging === true) return true;
  if (
    typeof logging?.storage_mode === "string" &&
    logging.storage_mode.length > 0
  ) {
    return logging.storage_mode !== "off";
  }
  if (typeof storageMode === "string" && storageMode.length > 0) {
    return storageMode !== "off";
  }
  return false;
}

export function summarizeProviderRequests(providerData) {
  const raw = providerData?.providers ?? providerData;
  const list = Array.isArray(raw)
    ? raw
    : raw && typeof raw === "object"
      ? Object.values(raw)
      : [];
  let totalCount = 0;
  let errorCount = 0;
  let successfulCount = 0;
  for (const provider of list) {
    if (!provider || typeof provider !== "object") continue;
    const count = nonNegativeInt(provider.request_count ?? provider.requests);
    if (count == null) continue;
    const errs = estimateErrorCount(
      count,
      provider.error_count,
      provider.error_rate,
    );
    totalCount += count;
    errorCount += errs;
    successfulCount += Math.max(0, count - errs);
  }
  return { totalCount, errorCount, successfulCount };
}

export function countProviderRequests(providerData) {
  return summarizeProviderRequests(providerData).totalCount;
}

export function hasRecentKeyActivity(apiKeys) {
  if (!Array.isArray(apiKeys)) return false;
  return apiKeys.some((key) => Boolean(key?.lastUsedAt || key?.last_used_at));
}

export function resolveGatewayRequestCounter({
  logCount,
  totalLogCount,
  overviewTotalRequests,
  overviewErrorCount,
  overviewErrorRate,
  providerData,
  apiKeys,
  logging,
  storageMode,
} = {}) {
  const loggingOff = isRequestLoggingOff(logging, storageMode);
  const loggingOn = isRequestLoggingExplicitlyOn(logging, storageMode);
  const storedLogCount = nonNegativeInt(logCount);
  const storedTotalLogCount = nonNegativeInt(totalLogCount);

  const overviewCount = nonNegativeInt(overviewTotalRequests) ?? 0;
  const overviewErrors = estimateErrorCount(
    overviewCount,
    overviewErrorCount,
    overviewErrorRate,
  );
  const overviewSuccessfulCount = Math.max(0, overviewCount - overviewErrors);

  const providerSummary = summarizeProviderRequests(providerData);
  const observedRequestCount = Math.max(
    overviewCount,
    providerSummary.totalCount,
  );
  const observedErrorCount = Math.max(
    overviewErrors,
    providerSummary.errorCount,
  );
  const observedSuccessfulCount = Math.max(
    overviewSuccessfulCount,
    providerSummary.successfulCount,
  );
  const hasKeyActivity = hasRecentKeyActivity(apiKeys);

  const effectiveRequestCount =
    storedTotalLogCount != null
      ? Math.max(storedTotalLogCount, observedRequestCount)
      : storedLogCount != null
        ? Math.max(storedLogCount, observedRequestCount)
        : observedRequestCount;

  return {
    loggingOff,
    loggingOn,
    logCount: storedLogCount,
    totalLogCount: storedTotalLogCount,
    observedRequestCount,
    observedErrorCount,
    observedSuccessfulCount,
    effectiveRequestCount,
    hasKeyActivity,
  };
}
