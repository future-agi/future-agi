import { INTERACTIVE_REQUEST_TIMEOUT_MS } from "src/config/runtime_limits";

export const MONITOR_GRAPH_CLIENT_TIMEOUT_MS = INTERACTIVE_REQUEST_TIMEOUT_MS;

export const MONITOR_GRAPH_ERROR_MESSAGE =
  "Monitor graph data is temporarily unavailable. Please retry.";

export const MONITOR_GRAPH_MAX_BUCKETS = 96;

export const MONITOR_GRAPH_BUCKET_STEPS = [
  5 * 60, // 5m
  15 * 60, // 15m
  30 * 60, // 30m
  60 * 60, // 1h
  2 * 60 * 60, // 2h
  4 * 60 * 60, // 4h
  6 * 60 * 60, // 6h
  12 * 60 * 60, // 12h
  24 * 60 * 60, // 1d
  7 * 24 * 60 * 60, // 7d
];

const SPACE_DATE_TIME = /^(\d{4}-\d{2}-\d{2}) (\d{2}:\d{2})/;

const parseDateMs = (value) => {
  if (value == null || value === "") return null;
  const normalized =
    typeof value === "string"
      ? value.trim().replace(SPACE_DATE_TIME, "$1T$2")
      : value;
  const ms =
    normalized instanceof Date
      ? normalized.getTime()
      : new Date(String(normalized)).getTime();
  return Number.isFinite(ms) ? ms : null;
};

export function selectMonitorGraphBucketSeconds(startDate, endDate) {
  const startMs = parseDateMs(startDate);
  const endMs = parseDateMs(endDate);
  if (startMs === null || endMs === null || endMs <= startMs) return undefined;

  const spanSeconds = Math.ceil((endMs - startMs) / 1000);
  const minBucket = Math.ceil(spanSeconds / MONITOR_GRAPH_MAX_BUCKETS);
  const step = MONITOR_GRAPH_BUCKET_STEPS.find((s) => s >= minBucket);
  if (step !== undefined) return step;

  const day = 24 * 60 * 60;
  return Math.ceil(minBucket / day) * day;
}

export const toUtcIso = (value) => {
  const ms = parseDateMs(value);
  return ms === null ? undefined : new Date(ms).toISOString();
};

export function monitorGraphRequestConfig({ signal, dateFilter } = {}) {
  const startDate = toUtcIso(dateFilter?.dateFilter?.[0]);
  const endDate = toUtcIso(dateFilter?.dateFilter?.[1]);
  const bucketSeconds = selectMonitorGraphBucketSeconds(startDate, endDate);

  return {
    signal,
    timeout: MONITOR_GRAPH_CLIENT_TIMEOUT_MS,
    params: {
      start_date: startDate,
      end_date: endDate,
      ...(bucketSeconds !== undefined ? { bucket_seconds: bucketSeconds } : {}),
    },
  };
}

export function keepPreviousMonitorGraphData(previousData) {
  return previousData;
}

export function keepPreviousGraphDataForMonitor(monitorId) {
  return (previousData, previousQuery) =>
    monitorId != null && previousQuery?.queryKey?.[1] === monitorId
      ? previousData
      : undefined;
}

export function monitorGraphDisplayState({
  latestData,
  retainedData,
  isError,
}) {
  const data = latestData !== undefined ? latestData : retainedData;

  return {
    data,
    showError: Boolean(isError),
    showGraph: !isError || data !== undefined,
  };
}
