import React, { useCallback, useEffect, useMemo, useRef, useState } from "react";
import {
  Box,
  Button,
  Drawer,
  IconButton,
  Stack,
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableRow,
  Tooltip,
  Typography,
} from "@mui/material";
import PropTypes from "prop-types";
import { format } from "date-fns";
import ContentSkeleton from "src/components/content-skeleton";
import EmptyState from "src/components/empty-state";
import ErrorState from "src/components/error-state";
import FormSearchField from "src/components/FormSearchField/FormSearchField";
import Iconify from "src/components/iconify";
import MetricStrip from "src/components/metric-strip";
import { useErrorFeedTraces } from "src/api/errorFeed/error-feed";
import { useEndErrorFeedTabTimer } from "../errorFeedActionTimers";
import { useSharedIssue } from "../sharedIssueContext";
import { useGetProjectDetails } from "src/api/project/project-detail";
import { useVoiceCallDetail } from "src/sections/agents/helper";
import { formatLatency } from "src/sections/projects/LLMTracing/formatters";
import { PROJECT_SOURCE } from "src/utils/constants";
import TraceDetailDrawerV2 from "src/components/traceDetail/TraceDetailDrawerV2";
import VoiceDetailDrawerV2 from "src/components/VoiceDetailDrawerV2/VoiceDetailDrawerV2";
import { ROW_HEIGHT, TABLE_HEADER_HEIGHT } from "src/theme/sizes";
import { coveredDrawerSx, useDrawerCovered } from "src/hooks/use-drawer-stack";
import { copyToClipboard } from "src/utils/utils";
import DataTablePagination from "src/components/data-table/DataTablePagination";
import { useDebounce } from "src/hooks/use-debounce";
import {
  tracerFeedIssuesTracesListQueryLimitDefault,
  tracerFeedIssuesTracesListQuerySearchMax,
} from "src/generated/api-contracts/api.zod";

const PAGE_SIZE = tracerFeedIssuesTracesListQueryLimitDefault;

const MONO_FONT = "ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace";

const EMPTY_AGG = {
  total_traces: 0,
  avg_score: null,
  avg_turns: null,
  p50_latency: 0,
  p95_latency: 0,
};

function formatDuration(ms) {
  if (ms == null) return "—";
  return formatLatency(ms);
}

function scoreColor(pct) {
  if (pct >= 70) return "status.success.fg";
  if (pct >= 50) return "status.warning.fg";
  return "status.danger.fg";
}

function formatStarted(iso) {
  if (!iso) return "—";
  try {
    return format(new Date(iso), "MMM d, HH:mm");
  } catch {
    return "—";
  }
}

export default function TracesTab({ error }) {
  const clusterId = error?.cluster_id;
  const projectId = error?.project_id;
  const shared = useSharedIssue();
  const [query, setQuery] = useState("");
  const [page, setPage] = useState(0);
  const search = useDebounce(query.trim(), 400);
  const fetched = useErrorFeedTraces(shared ? null : clusterId, {
    limit: PAGE_SIZE,
    offset: page * PAGE_SIZE,
    ...(search ? { search } : {}),
  });
  const data = shared ? shared.traces : fetched.data;
  const isLoading = shared ? false : fetched.isLoading;
  const isError = shared ? false : fetched.isError;
  useEndErrorFeedTabTimer(isLoading, fetched.isError);
  const copyTimerRef = useRef(null);

  const [drawerTraceId, setDrawerTraceId] = useState(null);
  const [showUsageCols, setShowUsageCols] = useState(false);
  const [copiedId, setCopiedId] = useState(null);
  const shownQuery = shared ? query.trim() : search;
  const pageLoading = !shared && !!fetched.isPlaceholderData;

  const changeQuery = (value) => {
    setQuery(value);
    setPage(0);
  };

  useEffect(
    () => () => {
      if (copyTimerRef.current) clearTimeout(copyTimerRef.current);
    },
    [],
  );

  const { data: projectDetail } = useGetProjectDetails(
    projectId,
    !!projectId && !shared,
  );
  const isVoiceProject = projectDetail?.source === PROJECT_SOURCE.SIMULATOR;
  const { data: voiceCallData, isFetching: voiceLoading } = useVoiceCallDetail(
    drawerTraceId,
    { enabled: isVoiceProject && !!drawerTraceId, projectId },
  );
  const voiceCovered = useDrawerCovered(isVoiceProject && !!drawerTraceId);

  const agg = data?.aggregates ?? EMPTY_AGG;
  const allRows = useMemo(() => data?.traces ?? [], [data]);
  const rows = useMemo(() => {
    const q = query.trim().toLowerCase();
    if (!shared || !q) return allRows;
    return allRows.filter((r) => {
      const hay = `${r.id || ""} ${r.input || ""}`.toLowerCase();
      return hay.includes(q);
    });
  }, [allRows, query, shared]);
  const total = data?.total ?? allRows.length;
  // A broad search stops one match past the page: total is a lower bound.
  const totalIsLowerBound = data?.total_exact === false;

  const openRow = useCallback((row) => {
    setDrawerTraceId(row.id);
  }, []);

  const traceIndex = rows.findIndex((r) => r.id === drawerTraceId);
  const handlePrev = useCallback(() => {
    if (traceIndex > 0) openRow(rows[traceIndex - 1]);
  }, [traceIndex, rows, openRow]);
  const handleNext = useCallback(() => {
    if (traceIndex < rows.length - 1) openRow(rows[traceIndex + 1]);
  }, [traceIndex, rows, openRow]);

  const handleCopyTraceId = async (e, id) => {
    e.stopPropagation();
    await copyToClipboard(id);
    setCopiedId(id);
    if (copyTimerRef.current) clearTimeout(copyTimerRef.current);
    copyTimerRef.current = setTimeout(
      () => setCopiedId((cur) => (cur === id ? null : cur)),
      1400,
    );
  };

  if (isLoading && !data) {
    return <ContentSkeleton variant="rows" rows={5} label="Loading linked traces" />;
  }

  if (isError && !data) {
    return (
      <ErrorState
        title="Couldn't load linked traces"
        detail="Check your connection and retry."
        onRetry={() => fetched.refetch?.()}
        sx={{ py: 4 }}
      />
    );
  }

  const metricItems = [
    { label: "Total traces", value: (agg.total_traces ?? total).toLocaleString() },
    {
      label: "Avg score",
      value: agg.avg_score != null ? Number(agg.avg_score).toFixed(2) : "—",
    },
    ...(isVoiceProject && agg.avg_turns != null
      ? [{ label: "Avg turns", value: Number(agg.avg_turns).toFixed(1) }]
      : []),
    // The server sends 0 when no linked trace has a duration.
    { label: "P50 duration", value: formatDuration(agg.p50_latency || null) },
    { label: "P95 duration", value: formatDuration(agg.p95_latency || null) },
  ];

  return (
    <Stack gap={2.5}>
      <MetricStrip items={metricItems} />

      <Stack gap={1.5}>
        <Stack
          direction={{ xs: "column", sm: "row" }}
          alignItems={{ xs: "stretch", sm: "center" }}
          justifyContent="space-between"
          gap={1.25}
        >
          <Stack direction="row" alignItems="center" gap={1}>
            <Typography typography="s1" fontWeight={600} color="text.primary">
              {total.toLocaleString()}
              {totalIsLowerBound ? "+" : ""}{" "}
              {!shared && search ? "matching" : "linked"}{" "}
              {total === 1 ? "trace" : "traces"}
            </Typography>
            {shared && query.trim() && (
              <Typography typography="s3" color="text.secondary">
                · {rows.length} matching
              </Typography>
            )}
          </Stack>
          <Stack direction="row" alignItems="center" gap={1}>
            <FormSearchField
              searchQuery={query}
              onChange={(e) => changeQuery(e.target.value)}
              placeholder="Search traces or conversations"
              inputProps={{
                maxLength: tracerFeedIssuesTracesListQuerySearchMax,
              }}
              sx={{ minWidth: { xs: 180, sm: 250 } }}
            />
            <Button
              size="small"
              variant="outlined"
              onClick={() => setShowUsageCols((v) => !v)}
              sx={{
                borderColor: "divider",
                color: "text.secondary",
                whiteSpace: "nowrap",
              }}
            >
              {showUsageCols ? "Hide tokens & cost" : "Tokens & cost"}
            </Button>
          </Stack>
        </Stack>

        {rows.length === 0 ? (
          <EmptyState
            icon="solar:file-search-linear"
            title={
              shownQuery
                ? `No linked traces match "${shownQuery}"`
                : "No linked traces yet"
            }
            description={
              shownQuery
                ? "Clear your search to see all linked traces."
                : "Traces matching this issue will appear here."
            }
            action={
              shownQuery ? (
                <Button size="small" variant="outlined" onClick={() => changeQuery("")}>
                  Clear search
                </Button>
              ) : null
            }
            sx={{ py: 4 }}
          />
        ) : (
          <Box sx={{ overflowX: "auto" }}>
            <Table size="small" sx={{ minWidth: 640 }}>
              <TableHead>
                <TableRow sx={{ height: TABLE_HEADER_HEIGHT.default }}>
                  <TableCell sx={{ minWidth: 240 }}>User request</TableCell>
                  <TableCell align="right" sx={{ width: 80, whiteSpace: "nowrap" }}>
                    Score
                  </TableCell>
                  {isVoiceProject && (
                    <TableCell align="right" sx={{ width: 72, whiteSpace: "nowrap" }}>
                      Turns
                    </TableCell>
                  )}
                  <TableCell sx={{ width: 112, whiteSpace: "nowrap" }}>Started</TableCell>
                  <TableCell align="right" sx={{ width: 88, whiteSpace: "nowrap" }}>
                    Duration
                  </TableCell>
                  {showUsageCols && (
                    <>
                      <TableCell align="right" sx={{ width: 84, whiteSpace: "nowrap" }}>
                        Tokens
                      </TableCell>
                      <TableCell align="right" sx={{ width: 76, whiteSpace: "nowrap" }}>
                        Cost
                      </TableCell>
                    </>
                  )}
                  <TableCell sx={{ width: 108, whiteSpace: "nowrap" }}>Trace ID</TableCell>
                </TableRow>
              </TableHead>
              <TableBody>
                {rows.map((row) => {
                  const scorePct =
                    row.score != null ? Math.round(Number(row.score) * 100) : null;
                  return (
                  <TableRow
                    key={row.id}
                    hover
                    onClick={() => openRow(row)}
                    sx={{ cursor: "pointer", height: ROW_HEIGHT.twoLine }}
                  >
                    <TableCell sx={{ maxWidth: 420, py: 1 }}>
                      <Tooltip title={row.input || ""} arrow placement="top-start">
                        <Typography
                          typography="s1"
                          fontWeight={500}
                          color="text.primary"
                          sx={{
                            display: "-webkit-box",
                            WebkitLineClamp: 2,
                            WebkitBoxOrient: "vertical",
                            overflow: "hidden",
                            lineHeight: 1.45,
                          }}
                        >
                          {row.input || "—"}
                        </Typography>
                      </Tooltip>
                    </TableCell>
                    <TableCell align="right" sx={{ whiteSpace: "nowrap" }}>
                      <Typography
                        typography="s1"
                        fontWeight={scorePct != null ? 500 : 400}
                        color={scorePct != null ? scoreColor(scorePct) : "text.secondary"}
                        sx={{ fontFamily: MONO_FONT, fontVariantNumeric: "tabular-nums" }}
                      >
                        {scorePct != null ? `${scorePct}%` : "—"}
                      </Typography>
                    </TableCell>
                    {isVoiceProject && (
                      <TableCell align="right" sx={{ whiteSpace: "nowrap" }}>
                        <Typography
                          typography="s1"
                          color="text.secondary"
                          sx={{ fontFamily: MONO_FONT, fontVariantNumeric: "tabular-nums" }}
                        >
                          {row.turns != null ? row.turns : "—"}
                        </Typography>
                      </TableCell>
                    )}
                    <TableCell sx={{ whiteSpace: "nowrap" }}>
                      <Typography
                        typography="s1"
                        color="text.secondary"
                        sx={{ fontVariantNumeric: "tabular-nums" }}
                      >
                        {formatStarted(row.timestamp)}
                      </Typography>
                    </TableCell>
                    <TableCell
                      align="right"
                      data-testid="cell-latency_ms"
                      sx={{ whiteSpace: "nowrap" }}
                    >
                      <Typography
                        typography="s1"
                        color="text.primary"
                        sx={{ fontFamily: MONO_FONT, fontVariantNumeric: "tabular-nums" }}
                      >
                        {formatDuration(row.latency_ms)}
                      </Typography>
                    </TableCell>
                    {showUsageCols && (
                      <>
                        <TableCell align="right" sx={{ whiteSpace: "nowrap" }}>
                          <Typography
                            typography="s1"
                            color="text.secondary"
                            sx={{ fontFamily: MONO_FONT, fontVariantNumeric: "tabular-nums" }}
                          >
                            {row.tokens != null ? row.tokens.toLocaleString() : "—"}
                          </Typography>
                        </TableCell>
                        <TableCell align="right" sx={{ whiteSpace: "nowrap" }}>
                          <Typography
                            typography="s1"
                            color="text.secondary"
                            sx={{ fontFamily: MONO_FONT, fontVariantNumeric: "tabular-nums" }}
                          >
                            {row.cost != null ? `$${Number(row.cost).toFixed(4)}` : "—"}
                          </Typography>
                        </TableCell>
                      </>
                    )}
                    <TableCell sx={{ whiteSpace: "nowrap" }}>
                      <Stack direction="row" alignItems="center" gap={0.25}>
                        <Typography typography="s1" color="text.secondary" sx={{ fontFamily: MONO_FONT }}>
                          {String(row.id || "").slice(0, 8)}
                        </Typography>
                        <Tooltip title={copiedId === row.id ? "Copied" : "Copy trace ID"} arrow>
                          <IconButton
                            size="small"
                            aria-label="Copy trace ID"
                            onClick={(e) => handleCopyTraceId(e, row.id)}
                            sx={{ p: 0.35, color: "text.secondary" }}
                          >
                            <Iconify
                              icon={copiedId === row.id ? "solar:check-linear" : "solar:copy-linear"}
                              width={13}
                            />
                          </IconButton>
                        </Tooltip>
                      </Stack>
                    </TableCell>
                  </TableRow>
                  );
                })}
              </TableBody>
            </Table>
          </Box>
        )}
        {!shared && (
          <DataTablePagination
            page={page}
            pageSize={PAGE_SIZE}
            total={total}
            totalIsLowerBound={totalIsLowerBound}
            onPageChange={setPage}
            pageSizeOptions={[PAGE_SIZE]}
            loading={pageLoading}
            disabled={pageLoading}
          />
        )}
      </Stack>

      {isVoiceProject ? (
        <Drawer
          anchor="right"
          variant="persistent"
          open={!!drawerTraceId}
          onClose={() => setDrawerTraceId(null)}
          sx={coveredDrawerSx(voiceCovered)}
          PaperProps={{
            sx: {
              width: "auto",
              height: "100vh",
              position: "fixed",
              right: 0,
              borderRadius: 0,
              bgcolor: "background.paper",
              display: "flex",
              flexDirection: "column",
              borderLeft: "1px solid",
              borderColor: "divider",
              transition: "none",
            },
          }}
          ModalProps={{
            BackdropProps: { style: { backgroundColor: "transparent" } },
          }}
        >
          {drawerTraceId && (
            <VoiceDetailDrawerV2
              data={
                voiceCallData
                  ? { ...voiceCallData, project_id: projectId, module: "project" }
                  : { trace_id: drawerTraceId, project_id: projectId }
              }
              onClose={() => setDrawerTraceId(null)}
              onPrev={handlePrev}
              onNext={handleNext}
              hasPrev={traceIndex > 0}
              hasNext={traceIndex < rows.length - 1}
              isLoading={voiceLoading}
            />
          )}
        </Drawer>
      ) : (
        <TraceDetailDrawerV2
          traceId={drawerTraceId}
          open={!!drawerTraceId}
          onClose={() => setDrawerTraceId(null)}
          projectId={projectId}
          clusterId={clusterId}
          defaultCompressed={false}
          onPrev={handlePrev}
          onNext={handleNext}
          hasPrev={traceIndex > 0}
          hasNext={traceIndex < rows.length - 1}
          readOnly={!!shared}
          sharedToken={shared?.token ?? null}
        />
      )}
    </Stack>
  );
}

TracesTab.propTypes = {
  error: PropTypes.object,
};
