import { useCallback, useRef } from "react";
import { useQuery } from "@tanstack/react-query";
import axios, { endpoints } from "src/utils/axios";
import {
  LOG_KEPT_DAYS,
  logText,
  triggerTextDownload,
} from "src/sections/simulate/components/logs/sandboxLogUtils";

export const SANDBOX_LOG_POLL_MS = 2000;

export const TERMINAL_SANDBOX_OUTCOMES = new Set([
  "passed",
  "failed",
  "warning",
  "stopped",
]);

/**
 * Poll only while a sandbox log is genuinely live and non-terminal. Stops
 * immediately once the server marks `live === false`, returns a terminal
 * outcome, or the request errors.
 */
export function shouldPollSandboxLog(data, liveProp, status) {
  if (status === "error") return false;
  if (data) {
    if (data.live === false) return false;
    if (
      data.outcome &&
      TERMINAL_SANDBOX_OUTCOMES.has(String(data.outcome).toLowerCase())
    ) {
      return false;
    }
    return Boolean(data.live);
  }
  return Boolean(liveProp);
}

const SCOPE_TO_KIND = {
  connect: "check",
  epoch: "engine",
  run: "run",
  trial: "trial",
  build: "build",
  scan: "scan",
};

const LEVEL_NORMALIZE = {
  warning: "warn",
  warn: "warn",
  error: "error",
  debug: "debug",
  info: "info",
};

function parseTimestampMs(value) {
  if (value == null || value === "") return null;
  if (typeof value === "number") return Number.isFinite(value) ? value : null;
  const parsed = Date.parse(value);
  return Number.isFinite(parsed) ? parsed : null;
}

function normalizeLevel(value) {
  const key = String(value || "info")
    .trim()
    .toLowerCase();
  return LEVEL_NORMALIZE[key] || "info";
}

function mapLine(entry, stepId, index, startedAt) {
  const ts = entry.ts ?? null;
  let offsetMs = entry.ts_ms ?? entry.t ?? null;
  if (offsetMs == null && startedAt != null && ts != null) {
    const parsedTs = parseTimestampMs(ts);
    offsetMs = parsedTs != null ? Math.max(0, parsedTs - startedAt) : null;
  }
  return {
    id: entry.id || `${stepId || "step"}-${index + 1}`,
    t: offsetMs,
    ts,
    level: normalizeLevel(entry.level),
    source: entry.source || "system",
    text: entry.message ?? entry.text ?? "",
    world: entry.world ?? null,
    trialKey: entry.trial_key ?? entry.trialKey ?? null,
    turn: entry.turn_index ?? entry.turn ?? null,
  };
}

function mapStep(step, index, startedAt) {
  const stepId = step.id || `step-${index + 1}`;
  const rawEntries = Array.isArray(step.entries)
    ? step.entries
    : Array.isArray(step.lines)
      ? step.lines
      : [];
  return {
    id: stepId,
    label: step.name || step.label || stepId,
    status: step.status || "done",
    summary: step.summary ?? "",
    startMs: step.start_ms ?? null,
    ms: step.duration_ms ?? null,
    durationSharePct: step.duration_share_pct ?? null,
    errorCount: step.error_count ?? null,
    warningCount: step.warning_count ?? null,
    lines: rawEntries.map((entry, idx) =>
      mapLine(entry, stepId, idx, startedAt),
    ),
  };
}

function mapSandbox(raw) {
  if (!raw || typeof raw !== "object") return null;
  const src =
    raw.sandbox && typeof raw.sandbox === "object" ? raw.sandbox : raw;
  const startedAt = parseTimestampMs(src.started_at);
  const endedAt = parseTimestampMs(src.finished_at ?? src.ended_at);
  const cleanedAt = parseTimestampMs(src.cleaned_at);
  const id = src.sandbox_id ?? src.id ?? "";
  const cpu = src.cpu ?? null;
  const memoryGb = src.memory_gb ?? null;
  const diskGb = src.disk_gb ?? null;
  const exitCode = src.exit_code ?? null;
  const keptDays = src.kept_days ?? LOG_KEPT_DAYS;
  if (
    !id &&
    startedAt == null &&
    endedAt == null &&
    cleanedAt == null &&
    exitCode == null &&
    cpu == null &&
    memoryGb == null
  ) {
    return null;
  }
  return {
    id,
    cpu,
    memoryGb,
    diskGb,
    startedAt,
    endedAt,
    cleanedAt,
    exitCode,
    keptDays,
  };
}

function mapSpanObject(rawSpan) {
  if (!rawSpan || typeof rawSpan !== "object" || Array.isArray(rawSpan)) {
    return null;
  }
  return {
    startMs: rawSpan.start_ms ?? 0,
    endMs: rawSpan.end_ms ?? 0,
    world: rawSpan.world ?? null,
    errTurn: rawSpan.err_turn ?? null,
    callExecutionId: rawSpan.call_execution_id ?? null,
    title: rawSpan.title ?? rawSpan.scenario_title ?? null,
  };
}

function mapTrialSpans(rawTrialSpans) {
  if (!rawTrialSpans || typeof rawTrialSpans !== "object") return null;
  const mapped = {};
  Object.entries(rawTrialSpans).forEach(([key, val]) => {
    const spanObj = mapSpanObject(val);
    if (spanObj) mapped[key] = spanObj;
  });
  return Object.keys(mapped).length > 0 ? mapped : null;
}

/**
 * Normalize backend snake_case sandbox log JSON into the LogViewer view model.
 */
export function mapSandboxLog(raw) {
  if (!raw || typeof raw !== "object") return null;

  const sandbox = mapSandbox(raw);
  const startedAt = sandbox?.startedAt ?? null;
  const rawSteps = Array.isArray(raw.steps) ? raw.steps : [];
  const scope = raw.scope ?? null;
  const kind = SCOPE_TO_KIND[scope] || scope || "sandbox";

  const span = mapSpanObject(raw.span);
  const totalDurationMs =
    raw.total_duration_ms ??
    (sandbox?.startedAt != null && sandbox?.endedAt != null
      ? Math.max(0, sandbox.endedAt - sandbox.startedAt)
      : null);

  return {
    kind,
    scope,
    title: raw.title ?? "",
    available: raw.available !== false,
    unavailableReason: raw.unavailable_reason ?? null,
    live: Boolean(raw.live),
    outcome: raw.outcome ?? null,
    statusLine: raw.status_line ?? null,
    sandbox,
    host: raw.host ?? null,
    span,
    totalDurationMs,
    trialSpans: mapTrialSpans(raw.trial_spans),
    turnErrorMarkers: raw.turn_error_markers ?? null,
    slowestStepId: raw.slowest_step_id ?? null,
    truncated: Boolean(raw.truncated),
    totalEntries: raw.total_entries ?? null,
    returnedEntries: raw.returned_entries ?? null,
    nextCursor: raw.next_cursor ?? null,
    steps: rawSteps.map((step, index) => mapStep(step, index, startedAt)),
  };
}

export const sandboxLogsKeys = {
  all: ["sandbox-logs"],
  run: (executionId, params) => ["sandbox-logs", "run", executionId, params],
  trial: (callExecutionId, params) => [
    "sandbox-logs",
    "trial",
    callExecutionId,
    params,
  ],
  environment: (envId, params) => [
    "sandbox-logs",
    "environment",
    envId,
    params,
  ],
  scan: (scanId, params) => ["sandbox-logs", "scan", scanId, params],
  agentVersion: (agentId, versionId, params) => [
    "sandbox-logs",
    "agent-version",
    agentId,
    versionId,
    params,
  ],
  fixRun: (fixId, params) => ["sandbox-logs", "fix-run", fixId, params],
};

function useSandboxLogQuery(
  queryKey,
  resolveUrl,
  { enabled = true, live = false, params = {} } = {},
) {
  const resolveUrlRef = useRef(resolveUrl);
  resolveUrlRef.current = resolveUrl;

  const query = useQuery({
    queryKey,
    queryFn: async () => {
      const url = resolveUrlRef.current?.();
      const res = await axios.get(url, { params });
      return mapSandboxLog(res.data);
    },
    enabled: Boolean(enabled && resolveUrl),
    refetchInterval: (q) =>
      shouldPollSandboxLog(q.state.data, live, q.state.status)
        ? SANDBOX_LOG_POLL_MS
        : false,
    meta: { errorHandled: true },
  });

  const download = useCallback(
    async (logOverride) => {
      const targetLog = logOverride ?? query.data;
      if (!targetLog) return;
      const endpointUrl = resolveUrlRef.current?.() ?? null;
      await downloadSandboxLog(endpointUrl, targetLog);
    },
    [query.data],
  );

  return { ...query, download };
}

export function useRunSandboxLogs(executionId, options = {}) {
  const { enabled = true, live = false, params = {} } = options;
  return useSandboxLogQuery(
    sandboxLogsKeys.run(executionId, params),
    executionId ? () => endpoints.sandboxLogs.run(executionId) : null,
    { enabled: Boolean(enabled && executionId), live, params },
  );
}

export function useTrialSandboxLogs(callExecutionId, options = {}) {
  const { enabled = true, live = false, params = {} } = options;
  return useSandboxLogQuery(
    sandboxLogsKeys.trial(callExecutionId, params),
    callExecutionId ? () => endpoints.sandboxLogs.trial(callExecutionId) : null,
    { enabled: Boolean(enabled && callExecutionId), live, params },
  );
}

export function useEnvironmentBuildLogs(envId, options = {}) {
  const { enabled = true, live = false, params = {} } = options;
  return useSandboxLogQuery(
    sandboxLogsKeys.environment(envId, params),
    envId ? () => endpoints.sandboxLogs.environment(envId) : null,
    { enabled: Boolean(enabled && envId), live, params },
  );
}

export function useAgentScanLogs(scanId, options = {}) {
  const { enabled = true, live = false, params = {} } = options;
  return useSandboxLogQuery(
    sandboxLogsKeys.scan(scanId, params),
    scanId ? () => endpoints.sandboxLogs.scan(scanId) : null,
    { enabled: Boolean(enabled && scanId), live, params },
  );
}

export function useAgentVersionPreflightLogs(
  agentId,
  versionId,
  options = {},
) {
  const { enabled = true, live = false, params = {} } = options;
  return useSandboxLogQuery(
    sandboxLogsKeys.agentVersion(agentId, versionId, params),
    agentId && versionId
      ? () => endpoints.sandboxLogs.agentVersion(agentId, versionId)
      : null,
    { enabled: Boolean(enabled && agentId && versionId), live, params },
  );
}

export function useFixRunSandboxLogs(fixId, options = {}) {
  const { enabled = true, live = false, params = {} } = options;
  return useSandboxLogQuery(
    sandboxLogsKeys.fixRun(fixId, params),
    fixId ? () => endpoints.sandboxLogs.fixRun(fixId) : null,
    { enabled: Boolean(enabled && fixId), live, params },
  );
}

/**
 * Download the full plain-text sandbox log. When the in-memory response was
 * truncated and an endpoint URL is provided, fetches `?download=text` from the
 * backend; otherwise exports the client-side normalized log directly.
 */
export async function downloadSandboxLog(endpointUrl, log) {
  const filename = `${log?.sandbox?.id || "sandbox"}-${log?.kind || "sandbox"}.log`;
  if (log?.truncated && endpointUrl) {
    const res = await axios.get(endpointUrl, {
      params: { download: "text" },
      responseType: "text",
    });
    const text = typeof res.data === "string" ? res.data : logText(log);
    triggerTextDownload(text, filename);
    return;
  }
  triggerTextDownload(logText(log), filename);
}
