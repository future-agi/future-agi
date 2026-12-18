import React, { useMemo } from "react";
import PropTypes from "prop-types";
import {
  Alert,
  Box,
  Button,
  Chip,
  Divider,
  Drawer,
  IconButton,
  Skeleton,
  Stack,
  Typography,
} from "@mui/material";
import { useQueries } from "@tanstack/react-query";
import Iconify from "src/components/iconify";
import axios, { endpoints } from "src/utils/axios";

export function parseCompareTraceIds(raw) {
  if (!raw) return [];
  const list = Array.isArray(raw) ? raw : String(raw).split(",");
  const seen = new Set();
  const ids = [];
  for (const item of list) {
    const trimmed = String(item || "").trim();
    if (!trimmed || seen.has(trimmed)) continue;
    seen.add(trimmed);
    ids.push(trimmed);
    if (ids.length === 2) break;
  }
  return ids;
}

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
  const num = Number(ms);
  if (!Number.isFinite(num)) return "—";
  if (num >= 1000) return `${(num / 1000).toFixed(2)}s`;
  return `${Math.round(num)}ms`;
};

const formatCost = (cost) => {
  const num = Number(cost);
  if (!Number.isFinite(num)) return "—";
  return `$${num.toFixed(6)}`;
};

const formatTokens = (trace) => {
  const total =
    trace?.total_tokens ??
    trace?.totalTokens ??
    trace?.tokens?.total ??
    (Number.isFinite(Number(trace?.prompt_tokens)) &&
    Number.isFinite(Number(trace?.completion_tokens))
      ? Number(trace.prompt_tokens) + Number(trace.completion_tokens)
      : null);
  if (total === null || total === undefined || !Number.isFinite(Number(total))) {
    return "—";
  }
  return Number(total).toLocaleString();
};

const extractLatencyMs = (trace) => {
  const raw = trace?.latency ?? trace?.latency_ms ?? trace?.duration_ms;
  const num = Number(raw);
  return Number.isFinite(num) ? num : null;
};

const extractCost = (trace) => {
  const raw = trace?.cost ?? trace?.total_cost;
  const num = Number(raw);
  return Number.isFinite(num) ? num : null;
};

const extractTotalTokens = (trace) => {
  const raw =
    trace?.total_tokens ??
    trace?.totalTokens ??
    trace?.tokens?.total ??
    (Number.isFinite(Number(trace?.prompt_tokens)) &&
    Number.isFinite(Number(trace?.completion_tokens))
      ? Number(trace.prompt_tokens) + Number(trace.completion_tokens)
      : null);
  const num = Number(raw);
  return raw !== null && raw !== undefined && Number.isFinite(num) ? num : null;
};

const normalizeTracePayload = (response) =>
  response?.data?.result ?? response?.data ?? null;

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

function TraceColumn({ sideLabel, traceId, query }) {
  const trace = query?.data || null;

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
      <Stack direction="row" alignItems="center" justifyContent="space-between" gap={1}>
        <Box sx={{ minWidth: 0 }}>
          <Typography variant="caption" color="text.secondary" sx={{ display: "block" }}>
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
            sx={{ fontFamily: "monospace", wordBreak: "break-all" }}
          >
            {traceId}
          </Typography>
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
            <Typography variant="caption" color="text.secondary" sx={{ mb: 0.5, display: "block" }}>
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
            <Typography variant="caption" color="text.secondary" sx={{ mb: 0.5, display: "block" }}>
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
            <Typography variant="caption" color="text.secondary" sx={{ mb: 0.5, display: "block" }}>
              Tags
            </Typography>
            <Stack direction="row" flexWrap="wrap" gap={0.5}>
              {Array.isArray(trace?.tags) && trace.tags.length > 0 ? (
                trace.tags.map((tag) => (
                  <Chip
                    key={typeof tag === "string" ? tag : tag?.name || JSON.stringify(tag)}
                    size="small"
                    variant="outlined"
                    label={typeof tag === "string" ? tag : tag?.name || String(tag)}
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
  query: PropTypes.object,
};

export default function TraceCompareDrawer({
  open,
  traceIds,
  projectId,
  onClose,
  onSwap,
}) {
  const normalizedIds = useMemo(
    () => parseCompareTraceIds(traceIds),
    [traceIds],
  );
  const hasTwoTraces = normalizedIds.length === 2;

  const queries = useQueries({
    queries: (open && hasTwoTraces ? normalizedIds : []).map((traceId) => ({
      queryKey: ["trace-compare-detail", projectId || "", traceId],
      queryFn: async ({ signal }) => {
        const response = await axios.get(endpoints.project.getTrace(traceId), {
          params: projectId ? { project_id: projectId } : undefined,
          signal,
        });
        return normalizeTracePayload(response);
      },
      enabled: Boolean(open && hasTwoTraces && traceId),
      retry: false,
    })),
  });

  const leftTrace = queries[0]?.data || null;
  const rightTrace = queries[1]?.data || null;

  return (
    <Drawer
      anchor="right"
      open={Boolean(open)}
      onClose={onClose}
      PaperProps={{
        sx: {
          width: { xs: "100vw", md: "min(1160px, 92vw)" },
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
              Compare traces
            </Typography>
            <Typography variant="body2" color="text.secondary">
              Side-by-side comparison of two selected LLM traces.
            </Typography>
          </Box>
          <Stack direction="row" alignItems="center" gap={1}>
            {hasTwoTraces && onSwap && (
              <Button
                size="small"
                variant="outlined"
                onClick={onSwap}
                data-testid="trace-compare-swap"
                startIcon={<Iconify icon="solar:transfer-horizontal-linear" width={16} />}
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
            {leftTrace && rightTrace && (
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
                traceId={normalizedIds[0]}
                query={queries[0]}
              />
              <TraceColumn
                sideLabel="Trace B"
                traceId={normalizedIds[1]}
                query={queries[1]}
              />
            </Stack>
          </>
        )}
      </Box>
    </Drawer>
  );
}

TraceCompareDrawer.propTypes = {
  open: PropTypes.bool.isRequired,
  traceIds: PropTypes.oneOfType([
    PropTypes.arrayOf(PropTypes.string),
    PropTypes.string,
  ]),
  projectId: PropTypes.string,
  onClose: PropTypes.func.isRequired,
  onSwap: PropTypes.func,
};
