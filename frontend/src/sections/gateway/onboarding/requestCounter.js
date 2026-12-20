/**
 * Pure helpers reconciling gateway request logs with live gateway counters
 * (analytics overview totals, provider request counts, and API key last_used_at)
 * so the UI can distinguish "logging off", "logs not arriving", and active
 * gateway traffic without issuing extra network requests.
 */

const nonNegativeInt = (value) => {
  const n = Number(value);
  return Number.isSafeInteger(n) && n >= 0 ? n : null;
};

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
  if (typeof logging?.storage_mode === "string" && logging.storage_mode.length > 0) {
    return logging.storage_mode !== "off";
  }
  if (typeof storageMode === "string" && storageMode.length > 0) {
    return storageMode !== "off";
  }
  return false;
}

export function countProviderRequests(providerData) {
  const raw = providerData?.providers ?? providerData;
  const list = Array.isArray(raw)
    ? raw
    : raw && typeof raw === "object"
      ? Object.values(raw)
      : [];
  let sum = 0;
  for (const provider of list) {
    if (!provider || typeof provider !== "object") continue;
    const count = nonNegativeInt(provider.request_count ?? provider.requests);
    if (count != null) sum += count;
  }
  return sum;
}

export function hasRecentKeyActivity(apiKeys) {
  if (!Array.isArray(apiKeys)) return false;
  return apiKeys.some((key) => Boolean(key?.lastUsedAt || key?.last_used_at));
}

export function resolveGatewayRequestCounter({
  logCount,
  overviewTotalRequests,
  providerData,
  apiKeys,
  logging,
  storageMode,
} = {}) {
  const loggingOff = isRequestLoggingOff(logging, storageMode);
  const loggingOn = isRequestLoggingExplicitlyOn(logging, storageMode);
  const storedLogCount = nonNegativeInt(logCount);
  const overviewCount = nonNegativeInt(overviewTotalRequests) ?? 0;
  const providerCount = countProviderRequests(providerData);
  const observedRequestCount = Math.max(overviewCount, providerCount);
  const hasKeyActivity = hasRecentKeyActivity(apiKeys);

  const effectiveRequestCount =
    storedLogCount != null
      ? Math.max(storedLogCount, observedRequestCount)
      : observedRequestCount;

  const logsNotArriving =
    loggingOn &&
    storedLogCount === 0 &&
    (observedRequestCount > 0 || hasKeyActivity);

  return {
    loggingOff,
    loggingOn,
    logCount: storedLogCount,
    observedRequestCount,
    effectiveRequestCount,
    hasKeyActivity,
    logsNotArriving,
  };
}
