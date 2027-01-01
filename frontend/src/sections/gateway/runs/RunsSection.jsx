import React, { useEffect, useMemo, useState } from "react";
import PropTypes from "prop-types";
import { useNavigate, useSearchParams } from "react-router-dom";
import { useQueryClient } from "@tanstack/react-query";
import Box from "@mui/material/Box";
import Stack from "@mui/material/Stack";
import Button from "@mui/material/Button";
import IconButton from "@mui/material/IconButton";
import TextField from "@mui/material/TextField";
import Tooltip from "@mui/material/Tooltip";
import Typography from "@mui/material/Typography";

import { TablePaginationCustom } from "src/components/table";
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
import RangeToggle from "../components/RangeToggle";
import StackedCardsSkeleton from "../components/StackedCardsSkeleton";
import {
  loadColumnState,
  saveColumnState,
} from "../components/frame/column-state";
import RunLink from "../logs/RunLink";
import CopyReference from "../logs/CopyReference";
import EventTime from "../components/EventTime";
import { EMPTY, formatDuration } from "../utils/formatters";
import { RUNS_PAGE_SIZE, useRuns } from "./hooks/useRuns";
import {
  RUN_RANGES,
  WIDEST_RANGE,
  rangeOf,
  readRunsQuery,
  updateRunsQuery,
} from "./queryState";
import RunsLoggingNotice from "./RunsLoggingNotice";
import { runAgentLabel, runCost } from "./runModel";
import { GATEWAY_MONO } from "../utils/fonts";
import { GatewayIcon } from "../shell/gateway-icons";

// Agent runs that called the gateway: requests that carried a run id
// (x-agentcc-run-id), grouped by run. The server searches, sorts and pages
// over every run of the chosen period; an older run opens by its id.

const STATE_KEY = "gateway-runs";

// The columns the server can sort by. The grid keeps the server's order.
const SORT_KEYS = {
  agent: "agent_id",
  requests: "request_count",
  errors: "error_count",
  cost: "total_cost",
  tokens: "total_tokens",
  duration: "duration",
  last: "last_request_at",
};
const DEFAULT_ORDERING = "-last_request_at";
const SERVER_SORTED = {
  comparator: () => 0,
  sortingOrder: ["desc", "asc"],
};

function orderingOf(columnState) {
  const sorted = columnState?.find((c) => c.sort && SORT_KEYS[c.colId]);
  if (!sorted) return DEFAULT_ORDERING;
  return `${sorted.sort === "desc" ? "-" : ""}${SORT_KEYS[sorted.colId]}`;
}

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

const RUNS_COLUMNS = [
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
    valueGetter: ({ data }) => data.steps.join(" · "),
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
    cellRenderer: ({ value }) => <Text value={value} />,
  },
  {
    colId: "models",
    headerName: "Models",
    minWidth: 110,
    flex: 1,
    hide: true,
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
    valueGetter: ({ data }) => data.lastAt,
    cellRenderer: ({ value }) => <Text value={<EventTime value={value} />} />,
  },
];

const runsColumns = (ordering) =>
  RUNS_COLUMNS.map((column) => {
    const key = SORT_KEYS[column.colId];
    if (!key) return { ...column, sortable: false };
    const sorted = key === ordering.replace(/^-/, "");
    return {
      ...column,
      sortable: true,
      ...(sorted && { sort: ordering.startsWith("-") ? "desc" : "asc" }),
    };
  });

export default function RunsSection() {
  const navigate = useNavigate();
  const queryClient = useQueryClient();
  const stacked = useCardLayout();
  const [searchParams, setSearchParams] = useSearchParams();
  const { range, search, page, asOf } = readRunsQuery(searchParams);
  const updateQuery = (patch) =>
    setSearchParams((current) => updateRunsQuery(current, patch), {
      replace: true,
    });
  const [ordering, setOrdering] = useState(() =>
    orderingOf(loadColumnState(STATE_KEY)),
  );
  const [openId, setOpenId] = useState("");

  const settledSearch = useDebounce(search.trim(), 300);
  const { data, isLoading, isPlaceholderData, error, refetch } = useRuns({
    range,
    search: settledSearch,
    page,
    ordering,
    asOf,
  });
  const loading = isLoading || isPlaceholderData;
  const columns = useMemo(() => runsColumns(ordering), [ordering]);

  const runs = data?.runs ?? [];
  const total = data?.count ?? 0;
  const lastPage = Math.max(1, Math.ceil(total / RUNS_PAGE_SIZE));
  const { period } = rangeOf(range);

  // Stored requests are deleted after a time, and an address can be typed, so
  // it can name a page that does not exist.
  const pastTheEnd = Boolean(data) && !isPlaceholderData && page > lastPage;
  useEffect(() => {
    if (!pastTheEnd) return;
    setSearchParams((current) => updateRunsQuery(current, { page: lastPage }), {
      replace: true,
    });
  }, [pastTheEnd, lastPage, setSearchParams]);

  const sortRuns = (event) => {
    const state = event.api.getColumnState();
    saveColumnState(STATE_KEY, state);
    const next = orderingOf(state);
    if (next === ordering) return;
    setOrdering(next);
    updateQuery({ page: 1 });
  };

  // A later page belongs to the list as it was when page 1 was read, so a
  // refresh opens page 1 of the list as it is now.
  const refresh = () => {
    if (page === 1) {
      refetch();
      return;
    }
    queryClient.invalidateQueries({
      queryKey: ["gateway-runs", "list"],
      refetchType: "none",
    });
    updateQuery({ page: 1 });
  };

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
          <IconButton size="small" aria-label="Refresh" onClick={refresh}>
            <GatewayIcon name="refresh" size={16} />
          </IconButton>
        </Tooltip>
      }
    >
      <GatewayFilterBar
        search={search}
        onSearchChange={(value) => updateQuery({ search: value, page: 1 })}
        searchPlaceholder="Search by run, agent, step or model"
        actions={
          <Box
            component="form"
            onSubmit={openRun}
            sx={{ display: "flex", gap: 1 }}
          >
            <TextField
              size="small"
              label="Run id"
              value={openId}
              onChange={(event) => setOpenId(event.target.value)}
              inputProps={{ "aria-label": "Open a run by id" }}
              sx={{ width: { xs: "100%", sm: 220 } }}
            />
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
        <Box sx={{ alignSelf: { sm: "flex-end" } }}>
          <RangeToggle
            value={range}
            options={RUN_RANGES}
            onChange={(value) => updateQuery({ range: value, page: 1 })}
          />
        </Box>
      </GatewayFilterBar>

      <RunsLoggingNotice />

      {!error && total > 0 && (
        <Typography typography="s2" color="text.secondary">
          {`${total.toLocaleString()} ${settledSearch ? "matching " : ""}${total === 1 ? "run" : "runs"} in ${period}`}
          {asOf && (
            <>
              , as of <EventTime value={asOf} />
            </>
          )}
          .
          {rangeOf(range).days &&
            " Counts cover the requests in this period; open a run for all of its requests."}
        </Typography>
      )}

      {error ? (
        <GatewayEmptyState
          variant="error"
          icon="alertCircle"
          title="Runs could not be loaded"
          description={error.message || "The gateway API did not answer."}
          actionLabel="Try again"
          onAction={() => refetch()}
        />
      ) : stacked && loading ? (
        <StackedCardsSkeleton />
      ) : stacked && runs.length > 0 ? (
        <RunCards rows={runs} />
      ) : (
        <GatewayGrid
          rowData={isLoading ? undefined : runs}
          loading={loading}
          columnDefs={columns}
          defaultColDef={SERVER_SORTED}
          stateKey={STATE_KEY}
          onSortChanged={sortRuns}
          getRowId={(params) => params.data.runId}
          onRowClicked={(event) => {
            if (event.event?.target?.closest?.("a, button")) return;
            navigate(paths.dashboard.gateway.runDetail(event.data.runId));
          }}
          rowStyle={{ cursor: "pointer" }}
          rowHeight={36}
          emptyState={
            settledSearch
              ? {
                  variant: "no-results",
                  title: "No matching runs",
                  description: `No run in ${period} matches this search.`,
                  actionLabel: "Clear search",
                  onAction: () => updateQuery({ search: "", page: 1 }),
                }
              : {
                  icon: "runs",
                  title: `No agent runs in ${period}`,
                  description:
                    "Requests that send an x-agentcc-run-id header (with x-agentcc-agent-id and x-agentcc-step) are grouped here by run, with the tool calls the gateway refused. Requests stored before run ids were recorded belong to no run.",
                  ...(range !== WIDEST_RANGE && {
                    actionLabel: "Show all stored runs",
                    onAction: () =>
                      updateQuery({ range: WIDEST_RANGE, page: 1 }),
                  }),
                }
          }
        />
      )}

      {!error && lastPage > 1 && (
        <TablePaginationCustom
          count={total}
          page={Math.min(page, lastPage) - 1}
          rowsPerPage={RUNS_PAGE_SIZE}
          rowsPerPageOptions={[RUNS_PAGE_SIZE]}
          onPageChange={(_event, next) =>
            updateQuery({ page: next + 1, asOf: data.asOf })
          }
        />
      )}
    </GatewayPageFrame>
  );
}
