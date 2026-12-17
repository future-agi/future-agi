import { useQuery } from "@tanstack/react-query";

import { isContractedApiPath } from "src/api/contracts/api-surface";
import { serializeFilterListForApi } from "src/api/contracts/filter-contract";
import { deploymentObserveFilters } from "src/sections/omega/shared/observeLinks";
import axios, { endpoints, readQuery } from "src/utils/axios";

import { useScope } from "./queries";

export const OBSERVE_TRACES_ROUTE = "/tracer/trace/list_traces_of_session/";
export const OBSERVE_TRACES_ATTRIBUTE_KEYS = Object.freeze([
  "omega.deployment.id",
  "omega.deployment.revision",
]);

const FIRST_LINE_CHARS = 80;

export const observeTracesKey = (scope, deploymentId, projectId) => [
  "omega-deployment-observe-traces",
  scope,
  deploymentId,
  projectId,
];

/** True when the Observe trace list endpoint is exposed and contracted. */
export const isObserveTracesSupported = () =>
  typeof endpoints?.project?.getTracesForObserveProject === "function" &&
  isContractedApiPath(OBSERVE_TRACES_ROUTE);

function nonEmptyText(value) {
  if (value === null || value === undefined) return null;
  if (Array.isArray(value)) {
    for (const item of value) {
      const candidate = nonEmptyText(item);
      if (candidate) return candidate;
    }
    return null;
  }
  const text = String(value).trim();
  return text || null;
}

function readTraceRevision(row) {
  if (!row || typeof row !== "object") return null;
  return nonEmptyText(
    row["omega.deployment.revision"] ??
      row["custom_attribute:omega.deployment.revision"] ??
      row.custom_attributes?.["omega.deployment.revision"] ??
      row.attributes?.["omega.deployment.revision"] ??
      row.span_attributes?.["omega.deployment.revision"] ??
      row.revision,
  );
}

/**
 * Format an Observe trace status without synthesizing HTTP 200 when absent.
 */
export function describeTraceStatus(status, isError = false) {
  const raw = nonEmptyText(status);
  if (!raw) {
    if (isError === true) {
      return { label: "ERROR", color: "error" };
    }
    return { label: "Unknown", color: "default" };
  }
  if (/^\d{3}$/.test(raw)) {
    const code = Number(raw);
    return {
      label: `HTTP ${code}`,
      color: code < 400 ? "success" : "error",
    };
  }
  const upper = raw.toUpperCase();
  if (upper === "OK" || upper === "SUCCESS" || upper === "COMPLETED") {
    return { label: raw, color: "success" };
  }
  if (
    isError === true ||
    upper === "ERROR" ||
    upper === "FAILED" ||
    upper === "FAIL"
  ) {
    return { label: raw, color: "error" };
  }
  return { label: raw, color: "default" };
}

function readLatencyMs(row) {
  const raw = row?.latency ?? row?.latency_ms ?? row?.duration_ms ?? null;
  if (raw === null || raw === undefined || raw === "") return null;
  const num = Number(raw);
  return Number.isFinite(num) && num >= 0 ? num : null;
}

export function formatTraceLatency(latencyMs) {
  if (latencyMs === null || latencyMs === undefined || !Number.isFinite(latencyMs)) {
    return "—";
  }
  return `${Math.round(latencyMs)} ms`;
}

export function formatTraceTimestamp(value) {
  const raw = nonEmptyText(value);
  if (!raw) return "—";
  const parsed = new Date(raw);
  return Number.isNaN(parsed.getTime()) ? raw : parsed.toLocaleTimeString();
}

export function normalizeObserveTraceRow(row) {
  const traceId = nonEmptyText(row?.trace_id ?? row?.traceId ?? row?.id);
  const statusInfo = describeTraceStatus(row?.status, row?.is_error === true);
  const revision = readTraceRevision(row);
  const latencyMs = readLatencyMs(row);
  const timestamp = row?.start_time ?? row?.created_at ?? row?.ts ?? row?.timestamp ?? null;
  const rawLabel = nonEmptyText(
    row?.trace_name ??
      row?.name ??
      row?.span_name ??
      row?.operation_name ??
      row?.input ??
      traceId,
  );
  const label =
    rawLabel && rawLabel.length > FIRST_LINE_CHARS
      ? `${rawLabel.slice(0, FIRST_LINE_CHARS)}…`
      : rawLabel || "Trace";

  return {
    traceId,
    timestamp,
    statusLabel: statusInfo.label,
    statusColor: statusInfo.color,
    revision,
    latencyMs,
    label,
  };
}

/**
 * Query Observe traces filtered strictly to `deploymentId` within `projectId`.
 * Degrades cleanly to `{ supported: false, traces: [] }` if the Observe route
 * is not enabled in the current environment contract or returns 404/405/501.
 */
export async function fetchDeploymentObserveTraces({
  projectId,
  deploymentId,
  signal,
  pageSize = 25,
} = {}) {
  if (!isObserveTracesSupported()) {
    return { supported: false, traces: [] };
  }
  if (!projectId || !deploymentId) {
    return { supported: true, traces: [] };
  }

  const url = endpoints.project.getTracesForObserveProject();
  const canonicalFilters = serializeFilterListForApi(
    deploymentObserveFilters({ deploymentId }),
  );
  const params = {
    project_id: projectId,
    page_number: 0,
    page_size: pageSize,
    cursor_mode: true,
    filters: JSON.stringify(canonicalFilters),
    attribute_keys: JSON.stringify(OBSERVE_TRACES_ATTRIBUTE_KEYS),
  };

  let response;
  try {
    response =
      typeof readQuery === "function"
        ? await readQuery(url, { params, signal })
        : await axios.get(url, { params, signal });
  } catch (err) {
    const statusCode = err?.statusCode ?? err?.response?.status ?? err?.status;
    if (statusCode === 404 || statusCode === 405 || statusCode === 501) {
      return { supported: false, traces: [] };
    }
    throw err;
  }

  const result = response?.data?.result ?? response?.data ?? {};
  const rawRows =
    (Array.isArray(result.table) && result.table) ||
    (Array.isArray(result.traces) && result.traces) ||
    [];

  return {
    supported: true,
    traces: rawRows.map(normalizeObserveTraceRow),
  };
}

export function useDeploymentObserveTraces({
  projectId,
  deploymentId,
  enabled = true,
} = {}) {
  const scope = useScope();
  const supported = isObserveTracesSupported();
  return useQuery({
    queryKey: observeTracesKey(scope, deploymentId, projectId),
    queryFn: ({ signal }) =>
      fetchDeploymentObserveTraces({ projectId, deploymentId, signal }),
    enabled: Boolean(enabled && supported && projectId && deploymentId),
    retry: false,
  });
}
