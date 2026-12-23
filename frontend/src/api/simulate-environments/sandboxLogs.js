import {
  useCallback,
  useContext,
  useEffect,
  useMemo,
  useRef,
  useState,
} from "react";
import {
  QueryClient,
  QueryClientContext,
  useQuery,
} from "@tanstack/react-query";
import axios, { endpoints } from "src/utils/axios";
import {
  LOG_KEPT_DAYS,
  logText,
  triggerTextDownload,
} from "src/api/simulate-environments/sandboxLogText";
import {
  ENVIRONMENT_UPDATE_RESOURCE,
  MIN_FALLBACK_POLL_MS,
  createBackoffTracker,
  isDocumentHidden,
  useEnvironmentStatusSocket,
} from "src/hooks/useEnvironmentStatusSocket";

export const SANDBOX_LOG_POLL_MS = 5000;
export const SANDBOX_LOG_ERROR_BACKOFF_MS = [10_000, 15_000];

const INERT_QUERY_CLIENT = new QueryClient({
  defaultOptions: { queries: { retry: false, staleTime: Infinity } },
});

export const TERMINAL_SANDBOX_OUTCOMES = new Set([
  "passed",
  "failed",
  "warning",
  "stopped",
]);

function errorBackoffMs(failureCount = 0) {
  return failureCount >= 2
    ? SANDBOX_LOG_ERROR_BACKOFF_MS[1]
    : SANDBOX_LOG_ERROR_BACKOFF_MS[0];
}

/**
 * Poll while a sandbox log is live and non-terminal. Returns the poll interval
 * in ms (5s base, backing off to 10s / 15s on transient errors so a brief
 * network blip never permanently stops live polling), or `false` once the
 * server marks `live === false` or returns a terminal outcome.
 */
export function shouldPollSandboxLog(data, liveProp, status, failureCount = 0) {
  if (data) {
    if (data.live === false) return false;
    if (
      data.outcome &&
      TERMINAL_SANDBOX_OUTCOMES.has(String(data.outcome).toLowerCase())
    ) {
      return false;
    }
    if (!data.live) return false;
    return status === "error"
      ? errorBackoffMs(failureCount)
      : SANDBOX_LOG_POLL_MS;
  }
  if (!liveProp) return false;
  return status === "error"
    ? errorBackoffMs(failureCount)
    : SANDBOX_LOG_POLL_MS;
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

/**
 * Merge cursor-paginated sandbox log pages into a single LogViewer model.
 * Continuation entries for an existing step ID are appended in order (with
 * line-ID deduplication); new step IDs are appended after existing steps.
 */
export function mergeSandboxLogPages(baseLog, extraPages) {
  if (!baseLog || !Array.isArray(extraPages) || extraPages.length === 0) {
    return baseLog;
  }

  const mergedSteps = [];
  const stepById = new Map();
  const seenLineIds = new Set();

  (baseLog.steps || []).forEach((step) => {
    const lines = [];
    (step.lines || []).forEach((line) => {
      if (line?.id) seenLineIds.add(line.id);
      lines.push(line);
    });
    const cloned = { ...step, lines };
    mergedSteps.push(cloned);
    stepById.set(step.id, cloned);
  });

  let returnedEntries =
    baseLog.returnedEntries ??
    mergedSteps.reduce((acc, s) => acc + (s.lines?.length || 0), 0);
  let totalEntries = baseLog.totalEntries ?? null;
  let nextCursor = baseLog.nextCursor ?? null;
  let turnErrorMarkers = baseLog.turnErrorMarkers
    ? { ...baseLog.turnErrorMarkers }
    : null;
  let trialSpans = baseLog.trialSpans ? { ...baseLog.trialSpans } : null;

  extraPages.forEach((page) => {
    if (!page) return;
    let pageLineCount = 0;
    let addedLineCount = 0;

    (page.steps || []).forEach((step) => {
      const rawLines = step.lines || [];
      pageLineCount += rawLines.length;
      const freshLines = rawLines.filter((line) => {
        if (!line?.id) return true;
        if (seenLineIds.has(line.id)) return false;
        seenLineIds.add(line.id);
        return true;
      });
      addedLineCount += freshLines.length;

      const existing = stepById.get(step.id);
      if (existing) {
        existing.lines.push(...freshLines);
        if (step.status) existing.status = step.status;
        if (step.summary) existing.summary = step.summary;
        if (step.ms != null) existing.ms = step.ms;
        if (step.durationSharePct != null) {
          existing.durationSharePct = step.durationSharePct;
        }
        if (step.errorCount != null) existing.errorCount = step.errorCount;
        if (step.warningCount != null) {
          existing.warningCount = step.warningCount;
        }
      } else {
        const cloned = { ...step, lines: freshLines };
        mergedSteps.push(cloned);
        stepById.set(step.id, cloned);
      }
    });

    if (page.returnedEntries != null && addedLineCount === pageLineCount) {
      returnedEntries += page.returnedEntries;
    } else {
      returnedEntries += addedLineCount;
    }
    if (page.totalEntries != null) {
      totalEntries =
        totalEntries != null
          ? Math.max(totalEntries, page.totalEntries)
          : page.totalEntries;
    }
    nextCursor = page.nextCursor ?? null;

    if (page.turnErrorMarkers) {
      turnErrorMarkers = {
        ...(turnErrorMarkers || {}),
        ...page.turnErrorMarkers,
      };
    }
    if (page.trialSpans) {
      trialSpans = {
        ...(trialSpans || {}),
        ...page.trialSpans,
      };
    }
  });

  if (baseLog.totalEntries != null) {
    totalEntries =
      totalEntries != null
        ? Math.max(totalEntries, baseLog.totalEntries)
        : baseLog.totalEntries;
  }
  if (
    nextCursor == null &&
    totalEntries != null &&
    totalEntries > returnedEntries
  ) {
    nextCursor = returnedEntries;
  }

  return {
    ...baseLog,
    steps: mergedSteps,
    returnedEntries,
    totalEntries,
    nextCursor,
    truncated: nextCursor != null,
    turnErrorMarkers,
    trialSpans,
  };
}

/**
 * Build request query params for a sandbox log fetch.
 *
 * While a run is live, opt into the backend's tail window (`tail: 1`) so runs
 * that grow past the page limit keep showing their newest events on every
 * refresh. Explicit cursor, sequence, or tail overrides from the caller win.
 */
export function resolveSandboxLogParams(params = {}, live = false) {
  const base = params && typeof params === "object" ? params : {};
  if (
    live &&
    base.tail == null &&
    base.cursor == null &&
    base.after_sequence == null &&
    base.before_sequence == null
  ) {
    return { ...base, tail: 1 };
  }
  return base;
}

function useSandboxLogQuery(
  queryKey,
  resolveUrl,
  { enabled = true, live = false, params = {}, matchesSocketEvent } = {},
) {
  const queryClient = useContext(QueryClientContext);
  const hasQueryClient = Boolean(queryClient);

  const effectiveParams = useMemo(
    () => resolveSandboxLogParams(params, live),
    [params, live],
  );
  const effectiveQueryKey = useMemo(
    () =>
      effectiveParams === params
        ? queryKey
        : [...queryKey, { tail: effectiveParams.tail ?? null }],
    [queryKey, effectiveParams, params],
  );

  const resolveUrlRef = useRef(resolveUrl);
  resolveUrlRef.current = resolveUrl;
  const paramsRef = useRef(effectiveParams);
  paramsRef.current = effectiveParams;

  const [extraPages, setExtraPages] = useState([]);
  const [loadingMore, setLoadingMore] = useState(false);
  const [loadMoreError, setLoadMoreError] = useState(null);

  const queryKeyStr = JSON.stringify(effectiveQueryKey);
  const queryKeyRef = useRef(queryKeyStr);
  queryKeyRef.current = queryKeyStr;
  const loadingMoreRef = useRef(false);
  const backoffRef = useRef(createBackoffTracker());

  useEffect(() => {
    setExtraPages([]);
    setLoadMoreError(null);
    setLoadingMore(false);
    loadingMoreRef.current = false;
    backoffRef.current.reset();
  }, [queryKeyStr]);

  const queryEnabled = Boolean(enabled && resolveUrl && hasQueryClient);
  const { pageVisible } = useEnvironmentStatusSocket({
    enabled: queryEnabled && Boolean(matchesSocketEvent),
    matches: matchesSocketEvent,
    onInvalidate: () => {
      backoffRef.current.reset();
      if (queryClient) {
        queryClient.invalidateQueries({ queryKey: effectiveQueryKey });
      }
    },
  });

  const query = useQuery(
    {
      queryKey: effectiveQueryKey,
      queryFn: async ({ signal }) => {
        const url = resolveUrlRef.current?.();
        const res = await axios.get(url, {
          params: paramsRef.current,
          signal,
        });
        return mapSandboxLog(res.data);
      },
      enabled: queryEnabled,
      refetchOnWindowFocus: false,
      refetchIntervalInBackground: false,
      refetchInterval: (q) => {
        const baseMs = shouldPollSandboxLog(
          q.state.data,
          live,
          q.state.status,
          q?.state?.fetchFailureCount || 0,
        );
        if (baseMs === false) {
          backoffRef.current.reset();
          return false;
        }
        if (!pageVisible || isDocumentHidden()) return false;
        const data = q.state.data;
        return backoffRef.current.nextDelay(q, {
          baseMs: Math.max(baseMs, MIN_FALLBACK_POLL_MS),
          signature: `${data?.live ?? ""}|${data?.outcome ?? ""}|${data?.returnedEntries ?? ""}|${data?.totalEntries ?? ""}`,
        });
      },
      meta: { errorHandled: true },
    },
    hasQueryClient ? undefined : INERT_QUERY_CLIENT,
  );

  const mergedData = useMemo(
    () => mergeSandboxLogPages(query.data, extraPages),
    [query.data, extraPages],
  );
  const nextCursor = mergedData?.nextCursor ?? null;

  const loadMore = useCallback(async () => {
    if (nextCursor == null || loadingMoreRef.current) return;
    const url = resolveUrlRef.current?.();
    if (!url) return;
    const requestKey = queryKeyRef.current;
    loadingMoreRef.current = true;
    setLoadingMore(true);
    setLoadMoreError(null);
    try {
      const { tail: _tail, ...forwardParams } = paramsRef.current || {};
      const res = await axios.get(url, {
        params: { ...forwardParams, cursor: nextCursor },
      });
      if (queryKeyRef.current !== requestKey) return;
      const page = mapSandboxLog(res.data);
      if (page) {
        setExtraPages((prev) => [...prev, page]);
      }
    } catch (err) {
      if (queryKeyRef.current === requestKey) {
        setLoadMoreError(err);
      }
    } finally {
      if (queryKeyRef.current === requestKey) {
        loadingMoreRef.current = false;
        setLoadingMore(false);
      }
    }
  }, [nextCursor]);

  const download = useCallback(
    async (logOverride) => {
      const targetLog = logOverride ?? mergedData;
      if (!targetLog) return;
      const endpointUrl = resolveUrlRef.current?.() ?? null;
      await downloadSandboxLog(endpointUrl, targetLog);
    },
    [mergedData],
  );

  return {
    ...query,
    data: mergedData,
    download,
    loadMore,
    loadingMore,
    hasMore: nextCursor != null,
    loadMoreError,
  };
}

export function useRunSandboxLogs(executionId, options = {}) {
  const { enabled = true, live = false, params = {} } = options;
  return useSandboxLogQuery(
    sandboxLogsKeys.run(executionId, params),
    executionId ? () => endpoints.sandboxLogs.run(executionId) : null,
    {
      enabled: Boolean(enabled && executionId),
      live,
      params,
      matchesSocketEvent: (event) =>
        event.resource === ENVIRONMENT_UPDATE_RESOURCE.SIMULATION_RUN &&
        event.test_execution_id === String(executionId),
    },
  );
}

export function useTrialSandboxLogs(callExecutionId, options = {}) {
  const { enabled = true, live = false, params = {} } = options;
  return useSandboxLogQuery(
    sandboxLogsKeys.trial(callExecutionId, params),
    callExecutionId ? () => endpoints.sandboxLogs.trial(callExecutionId) : null,
    {
      enabled: Boolean(enabled && callExecutionId),
      live,
      params,
      matchesSocketEvent: (event) =>
        event.resource === ENVIRONMENT_UPDATE_RESOURCE.SIMULATION_RUN &&
        event.call_execution_id === String(callExecutionId),
    },
  );
}

export function useEnvironmentBuildLogs(envId, options = {}) {
  const { enabled = true, live = false, params = {} } = options;
  return useSandboxLogQuery(
    sandboxLogsKeys.environment(envId, params),
    envId ? () => endpoints.sandboxLogs.environment(envId) : null,
    {
      enabled: Boolean(enabled && envId),
      live,
      params,
      matchesSocketEvent: (event) =>
        (event.resource === ENVIRONMENT_UPDATE_RESOURCE.HARNESS_JOB ||
          event.resource === ENVIRONMENT_UPDATE_RESOURCE.CONVERSATION) &&
        (event.job_id === String(envId) ||
          event.environment_id === String(envId)),
    },
  );
}

export function useAgentScanLogs(scanId, options = {}) {
  const { enabled = true, live = false, params = {} } = options;
  return useSandboxLogQuery(
    sandboxLogsKeys.scan(scanId, params),
    scanId ? () => endpoints.sandboxLogs.scan(scanId) : null,
    {
      enabled: Boolean(enabled && scanId),
      live,
      params,
      matchesSocketEvent: (event) =>
        event.resource === ENVIRONMENT_UPDATE_RESOURCE.HARNESS_JOB &&
        event.job_id === String(scanId),
    },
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
    {
      enabled: Boolean(enabled && agentId && versionId),
      live,
      params,
      matchesSocketEvent: (event) =>
        event.resource === ENVIRONMENT_UPDATE_RESOURCE.VERSIONING &&
        event.agent_version_id === String(versionId),
    },
  );
}

export function useFixRunSandboxLogs(fixId, options = {}) {
  const { enabled = true, live = false, params = {} } = options;
  return useSandboxLogQuery(
    sandboxLogsKeys.fixRun(fixId, params),
    fixId ? () => endpoints.sandboxLogs.fixRun(fixId) : null,
    {
      enabled: Boolean(enabled && fixId),
      live,
      params,
      matchesSocketEvent: (event) =>
        event.resource === ENVIRONMENT_UPDATE_RESOURCE.HARNESS_JOB &&
        event.job_id === String(fixId),
    },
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
