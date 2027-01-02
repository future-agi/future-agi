import React, { useMemo, useState } from "react";
import PropTypes from "prop-types";
import { useNavigate, useParams } from "react-router-dom";
import Box from "@mui/material/Box";
import Button from "@mui/material/Button";
import ButtonBase from "@mui/material/ButtonBase";
import Skeleton from "@mui/material/Skeleton";
import Stack from "@mui/material/Stack";
import Typography from "@mui/material/Typography";

import MetricStrip from "src/components/metric-strip";
import { TablePaginationCustom } from "src/components/table";
import { RouterLink } from "src/routes/components";
import { paths } from "src/routes/paths";

import {
  GatewayEmptyState,
  GatewayGrid,
  GatewayPageFrame,
  GatewayStatusChip,
} from "../components/frame";
import StackedRowCards from "../components/StackedRowCards";
import useCardLayout from "../components/useCardLayout";
import { GatewayIcon } from "../shell/gateway-icons";
import RequestDetailDrawer from "../logs/RequestDetailDrawer";
import RunLink from "../logs/RunLink";
import RunAgentReference from "./RunAgentReference";
import CopyReference from "../logs/CopyReference";
import EventTime from "../components/EventTime";
import { statusOf } from "../logs/logStatus";
import { deniedToolOf } from "../logs/enforcement";
import CostTotal from "../components/CostTotal";
import { useGatewayAdmin } from "../hooks/useGatewayAdmin";
import RunGuardControl from "../mcp/calls/RunGuardControl";
import { isRunId } from "../mcp/calls/runGuard";
import {
  EMPTY,
  formatCost,
  formatDuration,
  unknownCostText,
} from "../utils/formatters";
import { CALLS_PAGE_SIZE, useRunCalls, useRunSummary } from "./hooks/useRuns";
import { cleanCost } from "../utils/costNoise";
import RunsLoggingNotice from "./RunsLoggingNotice";
import { runAgentLabel, runCost, timelineCalls } from "./runModel";

// One agent run: its totals and its step and model breakdowns over every
// request, added up by the server, and its calls in pages on the run's own
// time axis (each at its offset from the run's start, sized by its latency).
// A call opens the request drawer.

const TONE_COLOR = {
  healthy: "status.success.fg",
  warning: "status.warning.fg",
  error: "status.danger.fg",
  neutral: "text.disabled",
};

// A run can be stopped as long as the backend finds a call of it: the last 7
// days of the request logs (views/mcp_run_guard.py).
const STOPPABLE_MS = 7 * 24 * 60 * 60 * 1000;
const isStoppable = (run) =>
  isRunId(run?.runId) && Date.now() - Date.parse(run.lastAt) < STOPPABLE_MS;

const pct = (value, total) =>
  `${Math.min(100, Math.max(0, (value / total) * 100)).toFixed(2)}%`;

function Heading({ children }) {
  return (
    <Typography component="h2" typography="m3" sx={{ mb: 0.75 }}>
      {children}
    </Typography>
  );
}

Heading.propTypes = { children: PropTypes.node };

function CallRow({ call, axis, onOpen, first }) {
  const status = statusOf(call);
  const color = TONE_COLOR[status.tone];
  return (
    <Box
      component="li"
      sx={{ borderTop: first ? 0 : "1px solid", borderColor: "divider" }}
    >
      <ButtonBase
        onClick={() => onOpen(call.id)}
        aria-label={`Open request ${call.request_id || call.id}`}
        sx={{
          width: "100%",
          textAlign: "left",
          display: "grid",
          gridTemplateColumns: {
            xs: "88px minmax(0, 1fr)",
            sm: "88px minmax(0, 1.2fr) minmax(140px, 1fr)",
          },
          columnGap: 1.5,
          rowGap: 0.5,
          alignItems: "center",
          px: 1,
          py: 0.75,
          borderRadius: 0.5,
          "&:hover": { bgcolor: "action.hover" },
        }}
      >
        <Typography
          typography="s3"
          color="text.secondary"
          sx={{
            textAlign: "right",
            fontVariantNumeric: "tabular-nums",
            whiteSpace: "nowrap",
          }}
        >
          {call.offsetMs != null ? `+${formatDuration(call.offsetMs)}` : "—"}
        </Typography>
        <Box
          sx={{ minWidth: 0, display: "flex", alignItems: "center", gap: 1 }}
        >
          <GatewayStatusChip
            tone={status.tone}
            label={status.label}
            showIcon={false}
          />
          <Box sx={{ minWidth: 0 }}>
            <Typography typography="s2" noWrap>
              {call.agent_step || "No step"}
              <Box component="span" sx={{ color: "text.secondary" }}>
                {/* A denied tool call has no model: the MCP tool refused. */}
                {` · ${call.model || deniedToolOf(call) || EMPTY}`}
              </Box>
            </Typography>
            <Typography typography="s3" color="text.secondary" noWrap>
              {`${formatDuration(call.latency_ms)} · `}
              {/* An unknown cost reads as Logs does, never $0.00. */}
              {unknownCostText(call) ? (
                <Box component="span" title={unknownCostText(call)}>
                  {EMPTY}
                </Box>
              ) : (
                formatCost(cleanCost(call.cost))
              )}
            </Typography>
          </Box>
        </Box>
        <Box
          aria-hidden
          sx={{
            gridColumn: { xs: "2", sm: "3" },
            position: "relative",
            height: 8,
            borderRadius: 0.5,
            bgcolor: "action.hover",
          }}
        >
          {call.offsetMs != null && (
            <Box
              style={{
                left: pct(call.offsetMs, axis),
                width: pct(Math.max(call.durationMs ?? 0, axis * 0.006), axis),
              }}
              sx={{
                position: "absolute",
                top: 0,
                bottom: 0,
                borderRadius: 0.5,
                bgcolor: color,
              }}
            />
          )}
        </Box>
      </ButtonBase>
    </Box>
  );
}

CallRow.propTypes = {
  call: PropTypes.object.isRequired,
  axis: PropTypes.number.isRequired,
  onOpen: PropTypes.func.isRequired,
  first: PropTypes.bool,
};

// Each minimum holds its header: the label, 32 px of padding, the 24 px menu
// button and the 24 px sort arrow (runs/__tests__/RunsPages.test.jsx).
const breakdownColumns = (keyHeader) => [
  {
    field: "key",
    headerName: keyHeader,
    minWidth: 140,
    flex: 1.4,
  },
  { field: "requests", headerName: "Requests", minWidth: 144, flex: 0.7 },
  {
    field: "errors",
    headerName: "Errors",
    minWidth: 122,
    flex: 0.6,
    cellRenderer: ({ value }) => (
      <Box
        component="span"
        sx={{ color: value > 0 ? "error.main" : "text.secondary" }}
      >
        {value}
      </Box>
    ),
  },
  {
    field: "latencyMs",
    headerName: "Time in calls",
    minWidth: 168,
    flex: 0.8,
    valueFormatter: ({ value }) => formatDuration(value),
  },
  {
    field: "tokens",
    headerName: "Tokens",
    minWidth: 130,
    flex: 0.7,
    valueFormatter: ({ value }) => Number(value).toLocaleString(),
  },
  {
    field: "cost",
    headerName: "Cost",
    minWidth: 120,
    flex: 0.7,
    // Unknown (no call priced) sorts as missing; some unpriced: a floor.
    valueGetter: ({ data }) =>
      runCost(data, { cell: true }).unknown ? null : data.cost,
    valueFormatter: ({ data }) => runCost(data, { cell: true }).text,
    tooltipValueGetter: ({ data }) => runCost(data, { cell: true }).title,
  },
];

const STEP_COLUMNS = breakdownColumns("Step");
const MODEL_COLUMNS = breakdownColumns("Model");
// One table shows every column from this width on. Steps and Models stand side
// by side only where the page has room for two of them.
const BREAKDOWN_MIN_WIDTH = STEP_COLUMNS.reduce(
  (sum, { minWidth }) => sum + minWidth,
  0,
);

// Steps and Models: a grid, or below 640px one card per row carrying every
// column (the grid would scroll sideways inside the page).
function Breakdown({ title, rows, columns, stateKey, stacked }) {
  if (stacked && rows?.length > 0) {
    return (
      <StackedRowCards
        aria-label={title}
        rows={rows}
        getId={(row) => row.key}
        renderTitle={(row) => row.key}
        renderMeta={(row) => {
          const cost = runCost(row, { cell: true });
          return [
            `Requests ${row.requests} · Errors ${row.errors}`,
            `Time in calls ${formatDuration(row.latencyMs)}`,
            `Tokens ${Number(row.tokens).toLocaleString()} · Cost ${cost.text}`,
          ];
        }}
      />
    );
  }
  return (
    <GatewayGrid
      rowData={rows}
      columnDefs={columns}
      stateKey={stateKey}
      getRowId={(params) => params.data.key}
      domLayout="autoHeight"
      height="auto"
      rowHeight={36}
      headerHeight={36}
    />
  );
}

Breakdown.propTypes = {
  title: PropTypes.string,
  rows: PropTypes.array,
  columns: PropTypes.array,
  stateKey: PropTypes.string,
  stacked: PropTypes.bool,
};

function LoadingRows({ label }) {
  return (
    <Stack spacing={1.5} aria-busy="true" aria-label={label}>
      {[0, 1, 2, 3].map((i) => (
        <Skeleton key={i} variant="rounded" height={36} />
      ))}
    </Stack>
  );
}

LoadingRows.propTypes = { label: PropTypes.string.isRequired };

// The run's calls, a page at a time.
function Timeline({ run, onOpen }) {
  const [page, setPage] = useState(1);
  const { data, isLoading, error, refetch } = useRunCalls(run.runId, page);
  const calls = useMemo(
    () => timelineCalls(data?.calls ?? [], run.startedAt),
    [data, run.startedAt],
  );
  const count = data?.count ?? 0;
  const axis = Math.max(run.durationMs, 1);

  if (error) {
    return (
      <GatewayEmptyState
        variant="error"
        icon="alertCircle"
        title="The run's requests could not be loaded"
        description={error.message || "The gateway API did not answer."}
        actionLabel="Try again"
        onAction={() => refetch()}
      />
    );
  }
  if (isLoading) return <LoadingRows label="Loading timeline" />;
  return (
    <>
      <Box
        component="ol"
        aria-label="Run timeline"
        sx={{
          listStyle: "none",
          m: 0,
          p: 0,
          border: "1px solid",
          borderColor: "divider",
          borderRadius: 1,
        }}
      >
        {calls.map((call, i) => (
          <CallRow
            key={call.id}
            call={call}
            axis={axis}
            onOpen={onOpen}
            first={i === 0}
          />
        ))}
      </Box>
      {count > CALLS_PAGE_SIZE && (
        <TablePaginationCustom
          count={count}
          page={page - 1}
          rowsPerPage={CALLS_PAGE_SIZE}
          rowsPerPageOptions={[CALLS_PAGE_SIZE]}
          onPageChange={(_event, next) => setPage(next + 1)}
        />
      )}
    </>
  );
}

Timeline.propTypes = {
  run: PropTypes.object.isRequired,
  onOpen: PropTypes.func.isRequired,
};

export default function RunDetailSection() {
  const { runId } = useParams();
  const navigate = useNavigate();
  const { data: run, isLoading, error, refetch } = useRunSummary(runId);
  const [openLog, setOpenLog] = useState(null);
  const stacked = useCardLayout();
  const { canEdit } = useGatewayAdmin();

  const isMissing = !isLoading && !error && !run;
  const logsHref = `${paths.dashboard.gateway.logs}?${new URLSearchParams({ run_id: runId }).toString()}`;

  const agent = run ? runAgentLabel(run) : "";
  const description = [agent, run?.workflow, run?.env, run?.framework]
    .filter(Boolean)
    .join(" · ");

  return (
    <GatewayPageFrame
      title={isMissing ? "Run not found" : "Run details"}
      description={
        !isMissing && (description || "Every request that carried this run id.")
      }
      back={{ href: paths.dashboard.gateway.runs, label: "Runs" }}
      actions={
        <Stack
          direction="row"
          gap={1}
          flexWrap="wrap"
          sx={
            stacked ? { "& > .MuiButton-root": { minHeight: 44 } } : undefined
          }
        >
          <CopyReference value={runId} noun="run" />
          <Button
            component={RouterLink}
            href={logsHref}
            variant="outlined"
            startIcon={<GatewayIcon name="logs" size={16} />}
          >
            Open in Logs
          </Button>
        </Stack>
      }
    >
      <RunsLoggingNotice />

      {error && (
        <GatewayEmptyState
          variant="error"
          icon="alertCircle"
          title="This run could not be loaded"
          description={error.message || "The gateway API did not answer."}
          actionLabel="Try again"
          onAction={() => refetch()}
        />
      )}

      {isLoading && (
        <Stack spacing={1.5}>
          <Skeleton variant="rounded" height={64} />
          <LoadingRows label="Loading run" />
        </Stack>
      )}

      {isMissing && (
        <GatewayEmptyState
          icon="runs"
          title="No requests carry this run id"
          description="Check the id, or the time it ran: the gateway keeps request logs for this organization's retention period, and requests stored before run ids were recorded belong to no run. A run that only called tools has its calls in MCP > Tool calls."
          actionLabel="All runs"
          onAction={() => navigate(paths.dashboard.gateway.runs)}
        />
      )}

      {run && !error && (
        <Stack spacing={2.5} sx={{ minWidth: 0 }}>
          <Box role="group" aria-label="Summary">
            <MetricStrip
              wrap
              items={[
                {
                  key: "agent",
                  label: "Agent",
                  value: agent || EMPTY,
                  hint:
                    run.agentId && agent !== run.agentId ? (
                      <RunAgentReference value={run.agentId} />
                    ) : undefined,
                },
                {
                  key: "requests",
                  label: "Requests",
                  value: run.requests.toLocaleString(),
                },
                {
                  key: "errors",
                  label: "Errors",
                  value: run.errors.toLocaleString(),
                },
                {
                  key: "cost",
                  label: "Cost",
                  value: (
                    <CostTotal
                      value={run.cost}
                      unpriced={run.unpriced}
                      requests={run.requests}
                    />
                  ),
                },
                {
                  key: "duration",
                  label: "Duration",
                  value: formatDuration(run.durationMs),
                },
                {
                  key: "started",
                  label: "Started",
                  value: <EventTime value={run.startedAt} />,
                },
              ]}
            />
          </Box>

          {canEdit && isStoppable(run) && (
            <RunGuardControl key={run.runId} runId={run.runId} />
          )}

          {(run.parentRunId || run.rootRunId) && (
            <Stack direction="row" spacing={3} flexWrap="wrap" useFlexGap>
              {run.parentRunId && (
                <Stack direction="row" spacing={1} alignItems="center">
                  <Typography typography="s2" color="text.secondary">
                    Parent run
                  </Typography>
                  <RunLink
                    runId={run.parentRunId}
                    label="Open parent run"
                    sx={{ fontFamily: "inherit", typography: "s2" }}
                  />
                  <CopyReference value={run.parentRunId} noun="parent run" />
                </Stack>
              )}
              {run.rootRunId && run.rootRunId !== run.parentRunId && (
                <Stack direction="row" spacing={1} alignItems="center">
                  <Typography typography="s2" color="text.secondary">
                    Root run
                  </Typography>
                  <RunLink
                    runId={run.rootRunId}
                    label="Open root run"
                    sx={{ fontFamily: "inherit", typography: "s2" }}
                  />
                  <CopyReference value={run.rootRunId} noun="root run" />
                </Stack>
              )}
            </Stack>
          )}

          <Box>
            <Heading>Timeline</Heading>
            <Timeline key={run.runId} run={run} onOpen={setOpenLog} />
          </Box>

          <Box
            sx={{
              display: "grid",
              gap: 2.5,
              alignItems: "start",
              gridTemplateColumns: `repeat(auto-fit, minmax(min(100%, ${BREAKDOWN_MIN_WIDTH}px), 1fr))`,
            }}
          >
            <Box sx={{ minWidth: 0 }}>
              <Heading>Steps</Heading>
              <Breakdown
                title="Steps"
                rows={run.bySteps}
                columns={STEP_COLUMNS}
                stateKey="gateway-run-steps"
                stacked={stacked}
              />
            </Box>
            <Box sx={{ minWidth: 0 }}>
              <Heading>Models</Heading>
              <Breakdown
                title="Models"
                rows={run.byModels}
                columns={MODEL_COLUMNS}
                stateKey="gateway-run-models"
                stacked={stacked}
              />
            </Box>
          </Box>
        </Stack>
      )}

      <RequestDetailDrawer
        logId={openLog}
        open={Boolean(openLog)}
        onClose={() => setOpenLog(null)}
      />
    </GatewayPageFrame>
  );
}
