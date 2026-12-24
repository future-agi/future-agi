import React, { useMemo, useState } from "react";
import PropTypes from "prop-types";
import { useNavigate, useParams } from "react-router-dom";
import Box from "@mui/material/Box";
import Button from "@mui/material/Button";
import ButtonBase from "@mui/material/ButtonBase";
import Skeleton from "@mui/material/Skeleton";
import Stack from "@mui/material/Stack";
import Typography from "@mui/material/Typography";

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
import { NO_AGENT_IN_LOG } from "../logs/explorerLabels";
import { deniedToolOf } from "../logs/enforcement";
import CostTotal from "../components/CostTotal";
import {
  EMPTY,
  NO_PRICE,
  formatCost,
  formatDuration,
  isUnpriced,
} from "../utils/formatters";
import { useRunRequests } from "./hooks/useRunRequests";
import { cleanCost } from "../utils/costNoise";
import { runAgentLabel, runCost, summarizeRun } from "./runModel";

// One agent run's loaded requests, on an observed time axis (each call at
// its offset from the earliest loaded call, sized by its latency), broken
// down by step and by model. A call opens the request drawer.

const TONE_COLOR = {
  healthy: "success.main",
  warning: "warning.main",
  error: "error.main",
  neutral: "text.disabled",
};

const pct = (value, total) =>
  `${Math.min(100, Math.max(0, (value / total) * 100)).toFixed(2)}%`;

function Heading({ children }) {
  return (
    <Typography
      component="h2"
      typography="s1"
      fontWeight="fontWeightMedium"
      sx={{ mb: 0.75 }}
    >
      {children}
    </Typography>
  );
}

Heading.propTypes = { children: PropTypes.node };

function SummaryItem({ label, children }) {
  return (
    <Box component="li" sx={{ minWidth: 0 }}>
      <Typography
        typography="s3"
        color="text.secondary"
        sx={{ display: "block" }}
      >
        {label}
      </Typography>
      <Typography
        typography="s1"
        sx={{ fontVariantNumeric: "tabular-nums", overflowWrap: "anywhere" }}
      >
        {children}
      </Typography>
    </Box>
  );
}

SummaryItem.propTypes = { label: PropTypes.string, children: PropTypes.node };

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
              {/* A call with no price reads as Logs does, never $0.00. */}
              {isUnpriced(call) ? (
                <Box component="span" title={NO_PRICE}>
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

export default function RunDetailSection() {
  const { runId } = useParams();
  const navigate = useNavigate();
  const { data, isLoading, error, refetch } = useRunRequests(runId);
  const [openLog, setOpenLog] = useState(null);
  const stacked = useCardLayout();

  const run = useMemo(() => summarizeRun(data?.results), [data]);
  const total = data?.count ?? 0;
  const isPartial = total > run.requests;
  const isMissing = !isLoading && !error && run.requests === 0;
  const axis = Math.max(run.totalMs, 1);
  const logsHref = `${paths.dashboard.gateway.logs}?${new URLSearchParams({ run_id: runId }).toString()}`;

  const agent = runAgentLabel(run);
  const description = [agent, run.workflow, run.env, run.framework]
    .filter(Boolean)
    .join(" · ");

  return (
    <GatewayPageFrame
      title={isMissing ? "Run not found" : "Run details"}
      description={
        !isMissing &&
        (description ||
          (isPartial
            ? "Loaded requests that carried this run id."
            : "Every request that carried this run id."))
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
      {error && (
        <GatewayEmptyState
          icon="alertCircle"
          title="This run could not be loaded"
          description={error.message || "The gateway API did not answer."}
          actionLabel="Try again"
          onAction={() => refetch()}
        />
      )}

      {isLoading && (
        <Stack spacing={1.5} aria-busy="true" aria-label="Loading run">
          <Skeleton variant="rounded" height={64} />
          {[0, 1, 2, 3].map((i) => (
            <Skeleton key={i} variant="rounded" height={36} />
          ))}
        </Stack>
      )}

      {isMissing && (
        <GatewayEmptyState
          icon="runs"
          title="No requests carry this run id"
          description={`Check the id, or the time it ran: the gateway keeps request logs for this organization's retention period, and requests stored before run ids were recorded belong to no run. ${NO_AGENT_IN_LOG} A run that only called tools has its calls in MCP > Tool calls.`}
          actionLabel="All runs"
          onAction={() => navigate(paths.dashboard.gateway.runs)}
        />
      )}

      {!isLoading && !error && run.requests > 0 && (
        <Stack spacing={2.5} sx={{ minWidth: 0 }}>
          {isPartial && (
            <Box
              role="status"
              sx={{
                borderLeft: "3px solid",
                borderColor: "warning.main",
                pl: 1.5,
              }}
            >
              <Typography typography="s2" fontWeight="fontWeightMedium">
                {`Partial run: ${run.requests.toLocaleString()} of ${total.toLocaleString()} calls`}
              </Typography>
              <Typography typography="s2" color="text.secondary">
                Summary, timeline and breakdowns cover only the loaded calls.
                Open in Logs to investigate all calls.
              </Typography>
            </Box>
          )}

          <Box
            component="ul"
            aria-label="Summary"
            sx={{
              m: 0,
              p: 1.5,
              listStyle: "none",
              display: "grid",
              gridTemplateColumns: {
                xs: "repeat(2, minmax(0, 1fr))",
                sm: "repeat(3, minmax(0, 1fr))",
                md: "repeat(6, minmax(0, 1fr))",
              },
              gap: 1.5,
              borderRadius: 1,
              border: "1px solid",
              borderColor: "divider",
            }}
          >
            <SummaryItem label="Agent">
              {agent || EMPTY}
              {run.agentId && agent !== run.agentId && (
                <Box component="span" sx={{ display: "block" }}>
                  <RunAgentReference value={run.agentId} />
                </Box>
              )}
            </SummaryItem>
            <SummaryItem label={isPartial ? "Loaded calls" : "Requests"}>
              {run.requests}
            </SummaryItem>
            <SummaryItem
              label={isPartial ? "Errors in loaded calls" : "Errors"}
            >
              {run.errors}
            </SummaryItem>
            <SummaryItem label={isPartial ? "Cost of loaded calls" : "Cost"}>
              <CostTotal
                value={run.cost}
                unpriced={run.unpriced}
                requests={run.requests}
              />
            </SummaryItem>
            <SummaryItem label={isPartial ? "Observed duration" : "Duration"}>
              {formatDuration(run.totalMs)}
            </SummaryItem>
            <SummaryItem label={isPartial ? "Earliest loaded call" : "Started"}>
              <EventTime value={run.startedAt} />
            </SummaryItem>
          </Box>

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
            <Box
              sx={{
                display: "flex",
                justifyContent: "space-between",
                alignItems: "baseline",
                flexWrap: "wrap",
                gap: 1,
              }}
            >
              <Heading>Timeline</Heading>
              <Typography typography="s2" color="text.secondary">
                {isPartial
                  ? `${run.requests} loaded calls · Observed duration: ${formatDuration(run.totalMs)}`
                  : `${run.requests} calls over ${formatDuration(run.totalMs)}`}
              </Typography>
            </Box>
            {isPartial && (
              <Typography typography="s2" color="text.secondary" sx={{ mb: 1 }}>
                Offsets are relative to the earliest loaded call, not the full
                run&apos;s start.
              </Typography>
            )}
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
              {run.calls.map((call, i) => (
                <CallRow
                  key={call.id}
                  call={call}
                  axis={axis}
                  onOpen={setOpenLog}
                  first={i === 0}
                />
              ))}
            </Box>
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
