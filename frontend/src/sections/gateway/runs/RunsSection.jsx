import React, { useContext, useMemo, useState } from "react";
import PropTypes from "prop-types";
import { useNavigate, useSearchParams } from "react-router-dom";
import Box from "@mui/material/Box";
import Stack from "@mui/material/Stack";
import Button from "@mui/material/Button";
import IconButton from "@mui/material/IconButton";
import TextField from "@mui/material/TextField";
import Tooltip from "@mui/material/Tooltip";
import Typography from "@mui/material/Typography";

import { useDebounce } from "src/hooks/use-debounce";
import { paths } from "src/routes/paths";

import {
  GatewayEmptyState,
  GatewayFilterBar,
  GatewayGrid,
  GatewayPageFrame,
} from "../components/frame";
import RunCards from "./RunCards";
import RunAgentReference from "./RunAgentReference";
import useCardLayout from "../components/useCardLayout";
import StackedCardsSkeleton from "../components/StackedCardsSkeleton";
import RunLink from "../logs/RunLink";
import CopyReference from "../logs/CopyReference";
import { NO_AGENT_IN_LOG } from "../logs/explorerLabels";
import EventTime from "../components/EventTime";
import { EMPTY, formatDuration } from "../utils/formatters";
import { RUNS_PAGE_SIZE, useRuns } from "./hooks/useRunRequests";
import { readRuns, runAgentLabel, runCost } from "./runModel";
import { GATEWAY_MONO } from "../utils/fonts";
import SegmentedFilter from "../components/SegmentedFilter";
import RequestLoggingOffBanner from "../components/RequestLoggingOffBanner";
import { GatewayContext } from "../context/GatewayContext";
import { useGatewayConfig } from "../providers/hooks/useGatewayConfig";
import { GatewayIcon } from "../shell/gateway-icons";

// Agent runs that called the gateway: requests that carried a run id
// (x-agentcc-run-id), grouped by run over a time range by the API, last
// active first. Any run, also an older one, opens by its id.

const cellText = (value) => (value === "" || value == null ? EMPTY : value);

function Text({ value, mono, title }) {
  return (
    <Box
      component="span"
      title={title || (typeof value === "string" ? value : undefined)}
      sx={{
        display: "block",
        overflow: "hidden",
        textOverflow: "ellipsis",
        whiteSpace: "nowrap",
        fontVariantNumeric: "tabular-nums",
        ...(mono && { fontFamily: GATEWAY_MONO }),
      }}
    >
      {cellText(value)}
    </Box>
  );
}

Text.propTypes = {
  value: PropTypes.node,
  mono: PropTypes.bool,
  title: PropTypes.string,
};

// Each minimum holds its header (the label, 32 px of padding and, sortable,
// the 24 px sort arrow; GatewayGrid shows no menu button) and its widest
// value. Shown by default they add up to 1,080 px, so the grid fits the
// 1,144 px pane at 1440 px, and Steps, the widest flex, takes the spare room.
// Last call is a set width: its time is one length, held in the widest form
// the ruled event time takes (another year: "Nov 30, 2025, 11:59 PM"). Run is a set width too
// (RUN_WIDTH_PX). The grid fits at 1440 px. Tokens and Models start hidden (one choice away
// in the column menu's Choose Columns; the run page breaks the run down by
// model): with them the grid would scroll sideways at 1440 px.
// runs/__tests__/RunsPages.test.jsx checks all of it.

// Run reads "Open run" and a compact Copy run reference button, never the
// run id (1122 ruling, A6): a set width holds both (Inter 12 px "Open run"
// about 52 px, the 4 px gap, the 28 px icon button, 32 px of cell padding),
// whatever the id's length.
const RUN_WIDTH_PX = 132;

const runsColumns = () => [
  {
    colId: "run",
    headerName: "Run",
    width: RUN_WIDTH_PX,
    minWidth: RUN_WIDTH_PX,
    flex: 0,
    valueGetter: ({ data }) => data.runId,
    // The row opens the run too; the link is there for keyboard and middle
    // click. It reads like the other cells, coloured on hover. The id is
    // behind Copy run reference.
    cellRenderer: ({ data }) => (
      <Stack
        direction="row"
        spacing={0.5}
        alignItems="center"
        sx={{ height: 1 }}
      >
        <RunLink
          runId={data.runId}
          label="Open run"
          variant="inherit"
          underline="hover"
          noWrap
          sx={{
            fontFamily: "inherit",
            color: "inherit",
            "&:hover, &:focus-visible": { color: "primary.main" },
          }}
        />
        <CopyReference value={data.runId} noun="run" compact />
      </Stack>
    ),
  },
  {
    colId: "agent",
    headerName: "Agent",
    // Holds an agent name such as "agent-checkout-v2" whole (about 150 px) at 1440 px.
    minWidth: 184,
    flex: 0.5,
    valueGetter: ({ data }) => runAgentLabel(data),
    cellRenderer: ({ data, value }) => (
      <Stack
        direction="row"
        alignItems="center"
        gap={0.5}
        sx={{ height: 1, minWidth: 0 }}
      >
        <Text value={value} />
        {data.agentId && value !== data.agentId && (
          <RunAgentReference value={data.agentId} compact />
        )}
      </Stack>
    ),
  },
  {
    colId: "steps",
    headerName: "Steps",
    minWidth: 120,
    flex: 3,
    sortable: false,
    valueGetter: ({ data }) => data.steps.join(" → "),
    cellRenderer: ({ value }) => <Text value={value} />,
  },
  {
    colId: "requests",
    headerName: "Requests",
    minWidth: 124,
    flex: 0.5,
    valueGetter: ({ data }) => data.requests,
    cellRenderer: ({ value }) => <Text value={value} />,
  },
  {
    colId: "errors",
    headerName: "Errors",
    minWidth: 104,
    flex: 0.5,
    valueGetter: ({ data }) => data.errors,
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
    colId: "models",
    headerName: "Models",
    minWidth: 110,
    flex: 1,
    hide: true,
    sortable: false,
    valueGetter: ({ data }) => data.models.join(", "),
    cellRenderer: ({ value }) => <Text value={value} />,
  },
  {
    colId: "cost",
    headerName: "Cost",
    minWidth: 120,
    flex: 0.5,
    // Unknown (no call priced) sorts as missing, not as 0; a run with some
    // unpriced calls reads a floor.
    valueGetter: ({ data }) =>
      runCost(data, { cell: true }).unknown ? null : data.cost,
    cellRenderer: ({ data }) => {
      const { text, title } = runCost(data, { cell: true });
      return <Text value={text} title={title ?? undefined} />;
    },
  },
  {
    colId: "tokens",
    headerName: "Tokens",
    minWidth: 130,
    flex: 0.5,
    hide: true,
    valueGetter: ({ data }) => data.tokens,
    cellRenderer: ({ value }) => (
      <Text value={Number(value).toLocaleString()} />
    ),
  },
  {
    colId: "duration",
    headerName: "Duration",
    minWidth: 120,
    flex: 0.5,
    valueGetter: ({ data }) => data.durationMs,
    cellRenderer: ({ value }) => <Text value={formatDuration(value)} />,
  },
  {
    colId: "last",
    headerName: "Last call",
    width: 176,
    minWidth: 176,
    flex: 0,
    sort: "desc",
    valueGetter: ({ data }) => data.lastAt,
    cellRenderer: ({ value }) => <Text value={<EventTime value={value} />} />,
  },
];

const DAY_MS = 86400000;
const RANGES = [
  { value: "24h", label: "Last 24 hours", period: "last 24 hours", days: 1 },
  { value: "7d", label: "Last 7 days", period: "last 7 days", days: 7 },
  { value: "30d", label: "Last 30 days", period: "last 30 days", days: 30 },
];
const SEARCH_DELAY_MS = 300;

// The range, the search and the page are in the URL, so Back from a run (and
// a copied link) opens the list it was opened from.
function readQuery(params) {
  const page = Number(params.get("page"));
  return {
    range:
      RANGES.find(({ value }) => value === params.get("range")) || RANGES[0],
    search: params.get("search") || "",
    page: Number.isSafeInteger(page) && page > 0 ? page : 1,
  };
}

export default function RunsSection() {
  const navigate = useNavigate();
  const stacked = useCardLayout();
  const gatewayId = useContext(GatewayContext)?.gatewayId;
  const gatewayConfig = useGatewayConfig(gatewayId, {
    meta: { errorHandled: true },
  });
  const [searchParams, setSearchParams] = useSearchParams();
  const { range, search, page } = readQuery(searchParams);
  const updateQuery = (patch) =>
    setSearchParams(
      (current) => {
        const next = new URLSearchParams(current);
        // Another range or search starts at its first page.
        next.delete("page");
        Object.entries(patch).forEach(([key, value]) => {
          if (value) next.set(key, String(value));
          else next.delete(key);
        });
        return next;
      },
      { replace: true },
    );
  // One end per range and refresh, so the pages of a list hold the same runs.
  const [refreshed, setRefreshed] = useState(0);
  // eslint-disable-next-line react-hooks/exhaustive-deps
  const asOf = useMemo(() => Date.now(), [range.value, refreshed]);
  const query = useDebounce(search.trim(), SEARCH_DELAY_MS);
  const { data, isLoading, error, refetch } = useRuns({
    start: new Date(asOf - range.days * DAY_MS).toISOString(),
    end: new Date(asOf).toISOString(),
    search: query,
    page,
  });
  const [openId, setOpenId] = useState("");

  const runs = useMemo(() => readRuns(data?.results), [data]);
  const columns = useMemo(() => runsColumns(), []);
  const total = data?.count ?? 0;
  const pages = Math.max(1, Math.ceil(total / RUNS_PAGE_SIZE));
  const unrecorded = data?.unrecorded ?? 0;
  // A page past the last: the window moved on, so fewer runs are left.
  const pageGone = page > 1 && error?.statusCode === 404;

  const openRun = (event) => {
    event.preventDefault();
    const id = openId.trim();
    if (id) navigate(paths.dashboard.gateway.runDetail(id));
  };

  return (
    <GatewayPageFrame
      title="Runs"
      description="Agent runs that called the gateway: requests that carried a run id, grouped by run."
      actions={
        <Tooltip title="Refresh">
          <IconButton
            size="small"
            aria-label="Refresh"
            onClick={() => setRefreshed((count) => count + 1)}
          >
            <GatewayIcon name="refresh" size={16} />
          </IconButton>
        </Tooltip>
      }
    >
      <RequestLoggingOffBanner
        logging={gatewayConfig?.data?.logging}
        storageMode={gatewayConfig?.data?.gateway_log_storage_mode}
      />
      <GatewayFilterBar
        search={search}
        onSearchChange={(value) => updateQuery({ search: value })}
        searchPlaceholder="Search by run, agent, workflow, step or model"
        actions={
          <Box
            component="form"
            onSubmit={openRun}
            sx={{ display: "flex", gap: 1 }}
          >
            <Box
              component="label"
              sx={{ display: "flex", flexDirection: "column", gap: 0.5 }}
            >
              <Typography typography="s3" color="text.secondary">
                Run id
              </Typography>
              <TextField
                size="small"
                value={openId}
                onChange={(event) => setOpenId(event.target.value)}
                placeholder="Open a run by id"
                inputProps={{ "aria-label": "Open a run by id" }}
                sx={{
                  width: { xs: "100%", sm: 220 },
                  "& .MuiOutlinedInput-root": { height: "32px" },
                }}
              />
            </Box>
            <Button
              type="submit"
              variant="outlined"
              sx={{ alignSelf: "flex-end" }}
            >
              Open
            </Button>
          </Box>
        }
      >
        <SegmentedFilter
          value={range.value}
          options={RANGES}
          onChange={(value) =>
            updateQuery({ range: value === RANGES[0].value ? "" : value })
          }
          aria-label="Time range"
        />
      </GatewayFilterBar>

      {!error && runs.length > 0 && (
        <Typography typography="s2" color="text.secondary">
          {`${runs.length.toLocaleString()} of ${total.toLocaleString()} ${total === 1 ? "run" : "runs"} with a request in the ${range.period}. `}
          Counts cover the requests in this time range; open a run for all of
          its requests, or open an older run by its id.
          {pages > 1 && " Sorting orders the runs on this page."}
        </Typography>
      )}
      {!error && unrecorded > 0 && (
        <Typography typography="s2" color="text.secondary">
          {`${unrecorded.toLocaleString()} agent ${unrecorded === 1 ? "request" : "requests"} in this time range ${unrecorded === 1 ? "was" : "were"} stored before run ids were recorded, so no run here counts ${unrecorded === 1 ? "it" : "them"}.`}
        </Typography>
      )}

      {error ? (
        <GatewayEmptyState
          icon="alertCircle"
          title="Runs could not be loaded"
          description={
            pageGone
              ? "This time range now has fewer pages of runs."
              : error.message || "The gateway API did not answer."
          }
          actionLabel={pageGone ? "Open the first page" : "Try again"}
          onAction={() => (pageGone ? updateQuery({}) : refetch())}
        />
      ) : stacked && isLoading ? (
        <StackedCardsSkeleton />
      ) : stacked && !isLoading && runs.length > 0 ? (
        <RunCards rows={runs} />
      ) : (
        <GatewayGrid
          rowData={isLoading ? undefined : runs}
          loading={isLoading}
          columnDefs={columns}
          stateKey="gateway-runs"
          getRowId={(params) => params.data.runId}
          onRowClicked={(event) => {
            if (event.event?.target?.closest?.("a, button")) return;
            navigate(paths.dashboard.gateway.runDetail(event.data.runId));
          }}
          rowStyle={{ cursor: "pointer" }}
          rowHeight={36}
          emptyState={
            query
              ? {
                  variant: "no-results",
                  title: "No matching runs",
                  description: `No run in the ${range.period} matches this search.`,
                  actionLabel: "Clear search",
                  onAction: () => updateQuery({ search: "" }),
                }
              : {
                  icon: "runs",
                  title: `No agent runs in the ${range.period}`,
                  description: `Chat completion, embedding and rerank requests that send an x-agentcc-run-id header (with x-agentcc-agent-id and x-agentcc-step) are grouped here by run, with the tool calls the gateway refused. ${NO_AGENT_IN_LOG} Choose a longer time range for older runs.`,
                }
          }
        />
      )}

      {!error && pages > 1 && (
        <Stack
          direction="row"
          spacing={1}
          alignItems="center"
          justifyContent="flex-end"
        >
          <Typography typography="s2" color="text.secondary">
            {`Page ${page} of ${pages}`}
          </Typography>
          <Button
            variant="outlined"
            disabled={page <= 1}
            onClick={() => updateQuery({ page: page - 1 })}
          >
            Previous
          </Button>
          <Button
            variant="outlined"
            disabled={page >= pages}
            onClick={() => updateQuery({ page: page + 1 })}
          >
            Next
          </Button>
        </Stack>
      )}
    </GatewayPageFrame>
  );
}
