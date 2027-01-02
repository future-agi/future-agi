import React, { useMemo } from "react";
import PropTypes from "prop-types";
import {
  Alert,
  Box,
  Button,
  Chip,
  Divider,
  IconButton,
  Skeleton,
  Stack,
  Typography,
} from "@mui/material";
import { useQueries } from "@tanstack/react-query";
import Iconify from "src/components/iconify";
import SideDrawer from "src/components/side-drawer";
import PartialTraceNotice from "src/components/traceDetail/PartialTraceNotice";
import axios, { endpoints } from "src/utils/axios";

const safeDecode = (value) => {
  try {
    return decodeURIComponent(value);
  } catch {
    return value;
  }
};

const parseCompareEntry = (item, fallbackProjectId = null) => {
  const fallback =
    typeof fallbackProjectId === "string" && fallbackProjectId.trim()
      ? fallbackProjectId.trim()
      : null;

  if (item && typeof item === "object") {
    const traceId = String(item.traceId ?? item.trace_id ?? "").trim();
    if (!traceId) return null;
    const rawProject = String(item.projectId ?? item.project_id ?? "").trim();
    return {
      traceId,
      projectId: rawProject || fallback,
    };
  }

  const trimmed = String(item || "").trim();
  if (!trimmed) return null;

  // Support AG Grid composite row IDs: JSON.stringify([projectId, traceId])
  if (trimmed.startsWith("[")) {
    try {
      const parsed = JSON.parse(trimmed);
      if (
        Array.isArray(parsed) &&
        parsed.length === 2 &&
        typeof parsed[0] === "string" &&
        typeof parsed[1] === "string" &&
        parsed[0].trim() &&
        parsed[1].trim()
      ) {
        return {
          projectId: parsed[0].trim(),
          traceId: parsed[1].trim(),
        };
      }
    } catch {
      // Fall through to string parsing.
    }
  }

  // Support project-scoped URL encoding: encodeURIComponent(projectId):encodeURIComponent(traceId)
  const sepIndex = trimmed.indexOf(":");
  if (sepIndex > 0 && sepIndex < trimmed.length - 1) {
    const projectId = safeDecode(trimmed.slice(0, sepIndex)).trim();
    const traceId = safeDecode(trimmed.slice(sepIndex + 1)).trim();
    if (projectId && traceId) {
      return { traceId, projectId };
    }
  }

  return {
    traceId: safeDecode(trimmed).trim(),
    projectId: fallback,
  };
};

export function parseCompareTraces(raw, fallbackProjectId = null) {
  if (!raw) return [];
  let list;
  if (Array.isArray(raw)) {
    list = raw;
  } else if (typeof raw === "string") {
    const trimmed = raw.trim();
    if (!trimmed) return [];
    if (trimmed.startsWith("[")) {
      try {
        const parsed = JSON.parse(trimmed);
        list = Array.isArray(parsed) ? parsed : trimmed.split(",");
      } catch {
        list = trimmed.split(",");
      }
    } else {
      list = trimmed.split(",");
    }
  } else {
    list = [raw];
  }

  const seen = new Set();
  const entries = [];
  for (const item of list) {
    const entry = parseCompareEntry(item, fallbackProjectId);
    if (!entry || !entry.traceId) continue;
    const dedupeKey = JSON.stringify([entry.projectId || "", entry.traceId]);
    if (seen.has(dedupeKey)) continue;
    seen.add(dedupeKey);
    entries.push(entry);
    if (entries.length === 2) break;
  }
  return entries;
}

export function serializeCompareTraces(entries = []) {
  return parseCompareTraces(entries)
    .map(({ traceId, projectId }) =>
      projectId
        ? `${encodeURIComponent(projectId)}:${encodeURIComponent(traceId)}`
        : encodeURIComponent(traceId),
    )
    .join(",");
}

export function parseCompareTraceIds(raw) {
  return parseCompareTraces(raw).map((entry) => entry.traceId);
}

const toFiniteNumber = (value) => {
  if (value === null || value === undefined || value === "") return null;
  const num = Number(value);
  return Number.isFinite(num) ? num : null;
};

const formatValue = (value) => {
  if (value === null || value === undefined || value === "") return "—";
  if (typeof value === "string") return value;
  try {
    return JSON.stringify(value, null, 2);
  } catch {
    return String(value);
  }
};

const formatLatency = (ms) => {
  const num = toFiniteNumber(ms);
  if (num === null) return "—";
  if (num >= 1000) return `${(num / 1000).toFixed(2)}s`;
  return `${Math.round(num)}ms`;
};

const formatCost = (cost) => {
  const num = toFiniteNumber(cost);
  if (num === null) return "—";
  return `$${num.toFixed(6)}`;
};

const extractLatencyMs = (trace) =>
  toFiniteNumber(trace?.latency ?? trace?.latency_ms ?? trace?.duration_ms);

const extractCost = (trace) =>
  toFiniteNumber(trace?.cost ?? trace?.total_cost);

const extractTotalTokens = (trace) => {
  const direct = toFiniteNumber(
    trace?.total_tokens ?? trace?.totalTokens ?? trace?.tokens?.total,
  );
  if (direct !== null) return direct;
  const prompt = toFiniteNumber(trace?.prompt_tokens);
  const completion = toFiniteNumber(trace?.completion_tokens);
  if (prompt !== null && completion !== null) {
    return prompt + completion;
  }
  return null;
};

const formatTokens = (trace) => {
  const total = extractTotalTokens(trace);
  if (total === null) return "—";
  return total.toLocaleString();
};

const flattenObservationSpans = (nodes) => {
  if (!Array.isArray(nodes) || nodes.length === 0) return [];
  const spans = [];
  const stack = [...nodes].reverse();
  while (stack.length > 0) {
    const entry = stack.pop();
    if (!entry || typeof entry !== "object") continue;
    const span =
      entry.observation_span ||
      entry.observationSpan ||
      (entry.id ? entry : null);
    if (span && typeof span === "object") {
      spans.push(span);
    }
    if (Array.isArray(entry.children) && entry.children.length > 0) {
      for (let i = entry.children.length - 1; i >= 0; i -= 1) {
        stack.push(entry.children[i]);
      }
    }
  }
  return spans;
};

export const normalizeTracePayload = (response) => {
  const payload = response?.data?.result ?? response?.data ?? response ?? null;
  if (!payload || typeof payload !== "object") return null;

  const isEnvelope =
    (payload.trace && typeof payload.trace === "object") ||
    Array.isArray(payload.observation_spans) ||
    (payload.summary && typeof payload.summary === "object");

  if (!isEnvelope) {
    return payload;
  }

  const trace =
    payload.trace && typeof payload.trace === "object" ? payload.trace : {};
  const summary =
    payload.summary && typeof payload.summary === "object"
      ? payload.summary
      : null;
  const spans = flattenObservationSpans(payload.observation_spans);
  const rootSpan = spans.find((span) => !span.parent_span_id) || spans[0] || null;
  const firstModelSpan =
    spans.find((span) => Boolean(span?.model || span?.llm_model_name)) || null;
  const firstErrorSpan =
    spans.find(
      (span) =>
        String(span?.status || "").toUpperCase() === "ERROR" &&
        Boolean(span?.status_message || span?.error),
    ) ||
    spans.find((span) => String(span?.status || "").toUpperCase() === "ERROR") ||
    null;

  const errorCount = Number(summary?.error_count) || 0;
  const hasError =
    errorCount > 0 ||
    Boolean(firstErrorSpan) ||
    trace.error === true ||
    (typeof trace.error === "string" && trace.error.trim().length > 0) ||
    (trace.error !== null &&
      typeof trace.error === "object" &&
      Object.keys(trace.error).length > 0);

  // The spans left out may hold an error, so a partial trace is never "OK".
  const isPartial = Boolean(payload.spans_truncated);
  const resolvedStatus =
    trace.status ||
    (hasError
      ? "ERROR"
      : isPartial
        ? null
        : rootSpan?.status || (summary ? "OK" : null));

  let resolvedError = null;
  if (typeof trace.error === "string" && trace.error.trim()) {
    resolvedError = trace.error;
  } else if (trace.error && typeof trace.error === "object") {
    resolvedError = trace.error;
  } else if (firstErrorSpan?.status_message) {
    resolvedError = firstErrorSpan.status_message;
  } else if (
    firstErrorSpan?.error &&
    typeof firstErrorSpan.error !== "boolean"
  ) {
    resolvedError = firstErrorSpan.error;
  } else if (hasError) {
    resolvedError =
      errorCount > 0
        ? `${errorCount} span ${errorCount === 1 ? "error" : "errors"}`
        : "Trace failed";
  }

  const resolvedLatency =
    summary &&
    summary.total_duration_ms !== undefined &&
    summary.total_duration_ms !== null
      ? summary.total_duration_ms
      : (trace.latency ??
        trace.latency_ms ??
        trace.duration_ms ??
        rootSpan?.latency_ms ??
        rootSpan?.latency ??
        rootSpan?.duration_ms ??
        null);

  const resolvedTotalTokens =
    summary && summary.total_tokens !== undefined && summary.total_tokens !== null
      ? summary.total_tokens
      : (trace.total_tokens ??
        trace.totalTokens ??
        trace.tokens?.total ??
        rootSpan?.total_tokens ??
        null);

  const resolvedPromptTokens =
    summary?.total_prompt_tokens ??
    trace.prompt_tokens ??
    rootSpan?.prompt_tokens ??
    null;

  const resolvedCompletionTokens =
    summary?.total_completion_tokens ??
    trace.completion_tokens ??
    rootSpan?.completion_tokens ??
    null;

  const resolvedCost =
    summary && "total_cost" in summary
      ? summary.total_cost
      : (trace.cost ?? trace.total_cost ?? rootSpan?.cost ?? null);

  const resolvedTags = Array.isArray(trace.tags)
    ? trace.tags
    : Array.isArray(rootSpan?.tags)
      ? rootSpan.tags
      : [];

  return {
    ...trace,
    id: trace.id ?? rootSpan?.trace ?? null,
    project: trace.project ?? rootSpan?.project ?? null,
    name: trace.name || rootSpan?.name || null,
    input:
      trace.input ??
      trace.input_value ??
      rootSpan?.input ??
      rootSpan?.input_value ??
      null,
    output:
      trace.output ??
      trace.output_value ??
      rootSpan?.output ??
      rootSpan?.output_value ??
      null,
    status: resolvedStatus,
    error: resolvedError,
    latency_ms: resolvedLatency,
    total_tokens: resolvedTotalTokens,
    prompt_tokens: resolvedPromptTokens,
    completion_tokens: resolvedCompletionTokens,
    total_cost: resolvedCost,
    model:
      trace.model ||
      trace.llm_model_name ||
      rootSpan?.model ||
      rootSpan?.llm_model_name ||
      firstModelSpan?.model ||
      firstModelSpan?.llm_model_name ||
      null,
    timestamp:
      trace.timestamp ||
      trace.created_at ||
      trace.start_time ||
      rootSpan?.start_time ||
      spans[0]?.start_time ||
      null,
    tags: resolvedTags,
    summary,
    observation_spans: payload.observation_spans,
    graph: payload.graph,
    spans_truncated: isPartial,
    trace_span_count: payload.trace_span_count,
  };
};

function MetricDeltaChip({ left, right, formatter }) {
  if (left === null || right === null) return null;
  const diff = right - left;
  if (!Number.isFinite(diff) || diff === 0) {
    return <Chip size="small" label="No change" variant="outlined" />;
  }
  const prefix = diff > 0 ? "+" : "-";
  return (
    <Chip
      size="small"
      variant="outlined"
      color={diff > 0 ? "warning" : "success"}
      label={`${prefix}${formatter(Math.abs(diff))}`}
    />
  );
}

MetricDeltaChip.propTypes = {
  left: PropTypes.number,
  right: PropTypes.number,
  formatter: PropTypes.func.isRequired,
};

function TraceColumn({
  sideLabel,
  traceId,
  projectId,
  showProjectScope,
  query,
}) {
  const trace = query?.data || null;
  const resolvedProjectId = projectId || trace?.project || null;

  return (
    <Box
      data-testid={`trace-compare-column-${sideLabel.toLowerCase().replace(/\s+/g, "-")}`}
      sx={{
        flex: 1,
        minWidth: 0,
        border: 1,
        borderColor: "divider",
        borderRadius: 1.5,
        p: 2,
        bgcolor: "background.paper",
        display: "flex",
        flexDirection: "column",
        gap: 1.5,
      }}
    >
      <Stack
        direction="row"
        alignItems="center"
        justifyContent="space-between"
        gap={1}
      >
        <Box sx={{ minWidth: 0 }}>
          <Typography
            variant="caption"
            color="text.secondary"
            sx={{ display: "block" }}
          >
            {sideLabel}
          </Typography>
          <Typography
            variant="subtitle2"
            noWrap
            title={trace?.name || traceId}
            sx={{ fontWeight: 600 }}
          >
            {trace?.name || traceId}
          </Typography>
          <Typography
            variant="caption"
            color="text.secondary"
            sx={{ fontFamily: "monospace", wordBreak: "break-all", display: "block" }}
          >
            {traceId}
          </Typography>
          {showProjectScope && resolvedProjectId && (
            <Typography
              variant="caption"
              color="text.secondary"
              sx={{ fontFamily: "monospace", wordBreak: "break-all", display: "block" }}
            >
              Project: {resolvedProjectId}
            </Typography>
          )}
        </Box>
        {trace?.status && (
          <Chip
            size="small"
            label={String(trace.status)}
            color={
              String(trace.status).toLowerCase() === "error"
                ? "error"
                : "default"
            }
            variant="outlined"
          />
        )}
      </Stack>

      <Divider />

      {query?.isLoading && (
        <Stack spacing={1.25} data-testid={`trace-compare-loading-${traceId}`}>
          <Skeleton variant="rounded" height={24} />
          <Skeleton variant="rounded" height={64} />
          <Skeleton variant="rounded" height={96} />
          <Skeleton variant="rounded" height={96} />
        </Stack>
      )}

      {!query?.isLoading && query?.isError && (
        <Alert
          severity="error"
          data-testid={`trace-compare-error-${traceId}`}
          action={
            <Button
              size="small"
              color="inherit"
              onClick={() => query.refetch?.()}
            >
              Retry
            </Button>
          }
        >
          Failed to load trace {traceId}.
        </Alert>
      )}

      {!query?.isLoading && !query?.isError && trace && (
        <Stack spacing={1.5}>
          <PartialTraceNotice trace={trace} traceId={traceId} />
          <Box
            sx={{
              display: "grid",
              gridTemplateColumns: "repeat(2, minmax(0, 1fr))",
              gap: 1,
            }}
          >
            <Box>
              <Typography variant="caption" color="text.secondary">
                Latency
              </Typography>
              <Typography variant="body2" fontWeight={500}>
                {formatLatency(extractLatencyMs(trace))}
              </Typography>
            </Box>
            <Box>
              <Typography variant="caption" color="text.secondary">
                Tokens
              </Typography>
              <Typography variant="body2" fontWeight={500}>
                {formatTokens(trace)}
              </Typography>
            </Box>
            <Box>
              <Typography variant="caption" color="text.secondary">
                Cost
              </Typography>
              <Typography variant="body2" fontWeight={500}>
                {formatCost(extractCost(trace))}
              </Typography>
            </Box>
            <Box>
              <Typography variant="caption" color="text.secondary">
                Model
              </Typography>
              <Typography variant="body2" fontWeight={500} noWrap>
                {trace?.model || trace?.llm_model_name || "—"}
              </Typography>
            </Box>
            <Box sx={{ gridColumn: "1 / -1" }}>
              <Typography variant="caption" color="text.secondary">
                Timestamp
              </Typography>
              <Typography variant="body2">
                {trace?.timestamp || trace?.created_at || "—"}
              </Typography>
            </Box>
          </Box>

          <Divider />

          <Box>
            <Typography
              variant="caption"
              color="text.secondary"
              sx={{ mb: 0.5, display: "block" }}
            >
              Input
            </Typography>
            <Box
              component="pre"
              sx={{
                m: 0,
                p: 1.25,
                borderRadius: 1,
                bgcolor: "action.hover",
                fontSize: 12,
                fontFamily: "monospace",
                whiteSpace: "pre-wrap",
                wordBreak: "break-word",
                maxHeight: 220,
                overflow: "auto",
              }}
            >
              {formatValue(trace?.input ?? trace?.input_value)}
            </Box>
          </Box>

          <Box>
            <Typography
              variant="caption"
              color="text.secondary"
              sx={{ mb: 0.5, display: "block" }}
            >
              Output
            </Typography>
            <Box
              component="pre"
              sx={{
                m: 0,
                p: 1.25,
                borderRadius: 1,
                bgcolor: "action.hover",
                fontSize: 12,
                fontFamily: "monospace",
                whiteSpace: "pre-wrap",
                wordBreak: "break-word",
                maxHeight: 220,
                overflow: "auto",
              }}
            >
              {formatValue(trace?.output ?? trace?.output_value)}
            </Box>
          </Box>

          {trace?.error && (
            <Alert severity="error" sx={{ py: 0.5 }}>
              {formatValue(trace.error)}
            </Alert>
          )}

          <Box>
            <Typography
              variant="caption"
              color="text.secondary"
              sx={{ mb: 0.5, display: "block" }}
            >
              Tags
            </Typography>
            <Stack direction="row" flexWrap="wrap" gap={0.5}>
              {Array.isArray(trace?.tags) && trace.tags.length > 0 ? (
                trace.tags.map((tag) => (
                  <Chip
                    key={
                      typeof tag === "string"
                        ? tag
                        : tag?.name || JSON.stringify(tag)
                    }
                    size="small"
                    variant="outlined"
                    label={
                      typeof tag === "string" ? tag : tag?.name || String(tag)
                    }
                  />
                ))
              ) : (
                <Typography variant="body2" color="text.secondary">
                  —
                </Typography>
              )}
            </Stack>
          </Box>
        </Stack>
      )}
    </Box>
  );
}

TraceColumn.propTypes = {
  sideLabel: PropTypes.string.isRequired,
  traceId: PropTypes.string.isRequired,
  projectId: PropTypes.string,
  showProjectScope: PropTypes.bool,
  query: PropTypes.object,
};

export default function TraceCompareDrawer({
  open,
  traces,
  traceIds,
  projectId,
  onClose,
  onSwap,
}) {
  const entries = useMemo(
    () => parseCompareTraces(traces ?? traceIds, projectId),
    [traces, traceIds, projectId],
  );
  const hasTwoTraces = entries.length === 2;
  const showProjectScope = Boolean(
    hasTwoTraces &&
      (entries[0].projectId !== entries[1].projectId ||
        (!projectId && (entries[0].projectId || entries[1].projectId))),
  );

  const queries = useQueries({
    queries: (open && hasTwoTraces ? entries : []).map((entry) => ({
      queryKey: ["trace-compare-detail", entry.projectId || "", entry.traceId],
      queryFn: async ({ signal }) => {
        const response = await axios.get(
          endpoints.project.getTrace(entry.traceId),
          {
            params: entry.projectId
              ? { project_id: entry.projectId }
              : undefined,
            signal,
          },
        );
        return normalizeTracePayload(response);
      },
      enabled: Boolean(open && hasTwoTraces && entry.traceId),
      retry: false,
    })),
  });

  const leftTrace = queries[0]?.data || null;
  const rightTrace = queries[1]?.data || null;
  const hasPartialTrace = Boolean(
    leftTrace?.spans_truncated || rightTrace?.spans_truncated,
  );

  return (
    <SideDrawer
      open={Boolean(open)}
      onClose={onClose}
      size="lg"
      PaperProps={{
        sx: {
          display: "flex",
          flexDirection: "column",
        },
      }}
    >
      <Box
        data-testid="trace-compare-drawer"
        sx={{
          display: "flex",
          flexDirection: "column",
          height: "100%",
          p: 2.5,
          gap: 2,
          overflow: "auto",
        }}
      >
        <Stack
          direction="row"
          alignItems="center"
          justifyContent="space-between"
          gap={1}
        >
          <Box>
            <Typography variant="h6" fontWeight={600}>
              Compare Traces
            </Typography>
            <Typography variant="body2" color="text.secondary">
              Side-by-side latency, tokens, cost, input/output, and tags for two
              selected LLM traces.
            </Typography>
          </Box>
          <Stack direction="row" alignItems="center" gap={1}>
            {hasTwoTraces && onSwap && (
              <Button
                size="small"
                variant="outlined"
                onClick={onSwap}
                data-testid="trace-compare-swap"
                startIcon={
                  <Iconify icon="solar:transfer-horizontal-linear" width={16} />
                }
              >
                Swap sides
              </Button>
            )}
            <IconButton
              aria-label="Close trace comparison"
              onClick={onClose}
              size="small"
            >
              <Iconify icon="solar:close-linear" width={18} />
            </IconButton>
          </Stack>
        </Stack>

        <Divider />

        {!hasTwoTraces ? (
          <Box
            data-testid="trace-compare-empty"
            sx={{
              p: 4,
              textAlign: "center",
              border: 1,
              borderStyle: "dashed",
              borderColor: "divider",
              borderRadius: 1.5,
            }}
          >
            <Typography variant="subtitle1" fontWeight={600} gutterBottom>
              Select two traces to compare
            </Typography>
            <Typography variant="body2" color="text.secondary" sx={{ mb: 2 }}>
              Choose exactly two LLM traces from the list to inspect their
              inputs, outputs, latency, tokens, cost, and tags side by side.
            </Typography>
            <Button variant="outlined" size="small" onClick={onClose}>
              Back to traces
            </Button>
          </Box>
        ) : (
          <>
            {leftTrace && rightTrace && hasPartialTrace && (
              <Typography
                variant="body2"
                color="text.secondary"
                data-testid="trace-compare-no-differences"
              >
                No differences are shown, because not every span of these traces
                is counted here.
              </Typography>
            )}
            {leftTrace && rightTrace && !hasPartialTrace && (
              <Stack
                direction="row"
                flexWrap="wrap"
                alignItems="center"
                gap={1.5}
                data-testid="trace-compare-summary"
                sx={{
                  p: 1.5,
                  borderRadius: 1,
                  bgcolor: "action.hover",
                }}
              >
                <Stack direction="row" alignItems="center" gap={0.75}>
                  <Typography variant="caption" color="text.secondary">
                    Latency Δ:
                  </Typography>
                  <MetricDeltaChip
                    left={extractLatencyMs(leftTrace)}
                    right={extractLatencyMs(rightTrace)}
                    formatter={formatLatency}
                  />
                </Stack>
                <Stack direction="row" alignItems="center" gap={0.75}>
                  <Typography variant="caption" color="text.secondary">
                    Tokens Δ:
                  </Typography>
                  <MetricDeltaChip
                    left={extractTotalTokens(leftTrace)}
                    right={extractTotalTokens(rightTrace)}
                    formatter={(v) => Math.round(v).toLocaleString()}
                  />
                </Stack>
                <Stack direction="row" alignItems="center" gap={0.75}>
                  <Typography variant="caption" color="text.secondary">
                    Cost Δ:
                  </Typography>
                  <MetricDeltaChip
                    left={extractCost(leftTrace)}
                    right={extractCost(rightTrace)}
                    formatter={formatCost}
                  />
                </Stack>
              </Stack>
            )}

            <Stack
              direction={{ xs: "column", md: "row" }}
              spacing={2}
              alignItems="stretch"
              sx={{ flex: 1, minHeight: 0 }}
            >
              <TraceColumn
                sideLabel="Trace A"
                traceId={entries[0].traceId}
                projectId={entries[0].projectId}
                showProjectScope={showProjectScope}
                query={queries[0]}
              />
              <TraceColumn
                sideLabel="Trace B"
                traceId={entries[1].traceId}
                projectId={entries[1].projectId}
                showProjectScope={showProjectScope}
                query={queries[1]}
              />
            </Stack>
          </>
        )}
      </Box>
    </SideDrawer>
  );
}

const traceEntryShape = PropTypes.shape({
  traceId: PropTypes.string.isRequired,
  projectId: PropTypes.string,
});

TraceCompareDrawer.propTypes = {
  open: PropTypes.bool.isRequired,
  traces: PropTypes.oneOfType([
    PropTypes.arrayOf(
      PropTypes.oneOfType([PropTypes.string, traceEntryShape]),
    ),
    PropTypes.string,
  ]),
  traceIds: PropTypes.oneOfType([
    PropTypes.arrayOf(
      PropTypes.oneOfType([PropTypes.string, traceEntryShape]),
    ),
    PropTypes.string,
  ]),
  projectId: PropTypes.string,
  onClose: PropTypes.func.isRequired,
  onSwap: PropTypes.func,
};
