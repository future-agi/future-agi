import React, {
  useCallback,
  useEffect,
  useMemo,
  useRef,
  useState,
} from "react";
import PropTypes from "prop-types";
import Box from "@mui/material/Box";
import Alert from "@mui/material/Alert";
import Button from "@mui/material/Button";
import LinearProgress from "@mui/material/LinearProgress";
import { useTheme } from "@mui/material/styles";
import { useNavigate } from "react-router-dom";
import { paths } from "src/routes/paths";
import { ROW_HEIGHT, TABLE_HEADER_HEIGHT } from "src/theme/sizes";
import { TablePaginationCustom } from "src/components/table";
import Tooltip from "@mui/material/Tooltip";
import MenuItem from "@mui/material/MenuItem";
import TextField from "@mui/material/TextField";
import StackedRowCards from "../components/StackedRowCards";
import useCardLayout from "../components/useCardLayout";
import StackedCardsSkeleton from "../components/StackedCardsSkeleton";

import StatusBadge from "src/components/status-badge";
import {
  GatewayEmptyState,
  GatewayGrid,
  GatewayStatusChip,
} from "../components/frame";
import { GatewayIcon } from "../shell/gateway-icons";
import {
  EMPTY,
  ESTIMATED_COST_HINT,
  costTooltip,
  isEstimatedCost,
  unknownCostText,
} from "../utils/formatters";
import { REQUEST_TAG } from "../constants/requestTags";
import useRequestLogs from "./hooks/useRequestLogs";
import { MIN_LOG_SEARCH_LENGTH } from "./explorerFilters";
import { BUILTIN_COLUMNS } from "./columns/columnModel";
import { MetadataValue } from "./columns/MetadataCell";

import { GatewayValue } from "./columns/GatewayCell";

import EventTime from "../components/EventTime";
import {
  EVENT_TIME_CELL_STYLE,
  EVENT_TIME_COLUMN_MIN_WIDTH,
  eventTimeIso,
} from "../utils/eventTime";
import { formatMs, statusOf } from "./logStatus";
import { callEndOf } from "./callEnd";
import { NO_CHARGE, formatLogCostCell, noChargeComputed } from "./logCost";
import { providerLabel } from "../utils/providerLabel";
import { deniedLayerOf, deniedToolOf, denialReason } from "./enforcement";

// The Logs table: one dense row per request on the Future AGI grid (AG Grid
// with theme/ag-theme.js), newest first. Columns come from the column model
// (built-ins, Agent & billing, declared custom properties) and the Columns
// picker owns their order and visibility, so the grid keeps no column state
// of its own. Sorting and paging happen on the server: only the five fields
// the API can order by are sortable, and the grid never reorders a page.

// Grid headers and the card selector share the same API sort fields.
const SORT_COLUMNS = {
  startedAt: { field: "started_at", desc: "Newest first", asc: "Oldest first" },
  latencyMs: {
    field: "latency_ms",
    desc: "Slowest first",
    asc: "Fastest first",
  },
  cost: {
    field: "cost",
    desc: "Most expensive first",
    asc: "Least expensive first",
  },
  totalTokens: {
    field: "total_tokens",
    desc: "Most tokens first",
    asc: "Fewest tokens first",
  },
  statusCode: {
    field: "status_code",
    desc: "Status, high to low",
    asc: "Status, low to high",
  },
};

const SORT_FIELDS = Object.fromEntries(
  Object.entries(SORT_COLUMNS).map(([key, { field }]) => [key, field]),
);

const PAGE_SIZE_OPTIONS = [10, 25, 50, 100];
const DEFAULT_SORT = "-started_at";
const KEEP_PAGE_ORDER = () => 0;

// Filters that are not about which rows match.
const NOT_FILTERS = new Set(["page", "pageSize", "sort", "view"]);

const textSx = {
  display: "block",
  overflow: "hidden",
  textOverflow: "ellipsis",
  whiteSpace: "nowrap",
};

function Text({ children, title, sx }) {
  const value =
    children === null || children === undefined || children === ""
      ? EMPTY
      : children;
  return (
    <Box component="span" title={title} sx={{ ...textSx, ...sx }}>
      {value}
    </Box>
  );
}

Text.propTypes = {
  children: PropTypes.node,
  title: PropTypes.string,
  sx: PropTypes.object,
};

function Flag({ icon, label, color }) {
  return (
    <Tooltip title={label} placement="top" arrow>
      <Box
        component="span"
        role="img"
        aria-label={label}
        sx={{ display: "inline-flex", color }}
      >
        <GatewayIcon name={icon} size={14} />
      </Box>
    </Tooltip>
  );
}

Flag.propTypes = {
  icon: PropTypes.string.isRequired,
  label: PropTypes.string.isRequired,
  color: PropTypes.string,
};

function parseCacheSimilarity(raw) {
  if (raw === null || raw === undefined || typeof raw === "boolean") {
    return null;
  }
  if (typeof raw === "string" && raw.trim() === "") {
    return null;
  }
  const num = Number(raw);
  if (!Number.isFinite(num) || num < 0 || num > 1) {
    return null;
  }
  return num.toFixed(2);
}

function CacheFlag({ data }) {
  if (!data.cache_hit) return null;
  const rawStatus = data.cache_status ?? data.metadata?.cache_status;
  const cacheStatus =
    typeof rawStatus === "string" ? rawStatus.trim().toLowerCase() : "";
  const isSemantic =
    cacheStatus === "hit_semantic" || cacheStatus === "semantic";
  if (!isSemantic) {
    return (
      <Flag icon="cache" label="Served from cache" color="text.secondary" />
    );
  }
  const simText = parseCacheSimilarity(
    data.cache_similarity ?? data.metadata?.cache_similarity,
  );
  const badgeLabel = simText ? `Semantic ${simText}` : "Semantic";
  const tooltipLabel = simText
    ? `Semantic cache hit (${simText})`
    : "Semantic cache hit";
  return (
    <Tooltip title={tooltipLabel} placement="top" arrow>
      <Box
        component="span"
        data-testid="semantic-cache-badge"
        sx={{ display: "inline-flex", alignItems: "center" }}
      >
        <StatusBadge
          role="info"
          size="sm"
          dot={false}
          icon={<GatewayIcon name="cache" size={12} />}
          label={badgeLabel}
        />
      </Box>
    </Tooltip>
  );
}

CacheFlag.propTypes = { data: PropTypes.object.isRequired };

// A request the gateway refused names who refused it, in the category
// filter's and the drawer's words (enforcement.js CATEGORY_LABELS), with its
// HTTP status after it as the quieter detail; a denied tool call has no
// status. The two may wrap over the cell's two lines (the column's minimum
// holds the widest, __tests__/RequestTable.refusalStatus.test.jsx), and the
// title carries both whole.
function RefusalStatus({ status }) {
  const title = status.code
    ? `${status.refusal} (HTTP ${status.code})`
    : status.refusal;
  return (
    <Box
      component="span"
      title={title}
      sx={{
        display: "inline-flex",
        alignItems: "center",
        gap: 0.5,
        minWidth: 0,
        maxWidth: "100%",
        typography: "s2",
      }}
    >
      <StatusBadge
        role={status.tone === "error" ? "danger" : "warning"}
        label={status.refusal}
        size="sm"
        dot={false}
      />
      {status.code && (
        <>
          {" "}
          <Box
            component="span"
            sx={{ color: "text.secondary", whiteSpace: "nowrap" }}
          >
            {status.code}
          </Box>
        </>
      )}
    </Box>
  );
}

RefusalStatus.propTypes = { status: PropTypes.object.isRequired };

// A success is the usual row, so it reads as quiet digits; the chip is kept
// for what needs the eye: a 4xx, a 5xx, a guardrail block. A refusal reads
// as who refused it (RefusalStatus). A call that ended
// before its answer finished carries how it ended, in the drawer's words.
// The cell's spans take the click themselves (a chip would pass pointer
// events through to what lies under it), so a click on "Denied" opens the
// row like a click anywhere else on it.
function StatusCell({ data }) {
  const status = statusOf(data);
  const callEnd = callEndOf(data);
  return (
    <Box
      sx={{
        display: "flex",
        alignItems: "center",
        gap: 0.75,
        height: "100%",
        "& span": { pointerEvents: "auto" },
      }}
    >
      {status.refusal ? (
        <RefusalStatus status={status} />
      ) : status.tone === "healthy" ? (
        <Box
          component="span"
          sx={{
            typography: "s2",
            color: "text.secondary",
            fontVariantNumeric: "tabular-nums",
          }}
        >
          {status.label}
        </Box>
      ) : (
        <GatewayStatusChip
          tone={status.tone}
          label={status.label}
          showIcon={false}
        />
      )}
      {callEnd && (
        <Flag icon="alertCircle" label={callEnd.label} color="warning.dark" />
      )}
      {status.blocked && (
        <Flag
          icon="guardrails"
          label={
            status.withheld
              ? "Answer withheld by a guardrail"
              : "Blocked by a guardrail"
          }
          color="error.main"
        />
      )}
      {!status.blocked && data.guardrail_triggered && (
        <Flag
          icon="guardrails"
          label="Guardrail triggered"
          color="warning.dark"
        />
      )}
      <CacheFlag data={data} />
      {data.fallback_used && (
        <Flag icon="fallbacks" label="Fallback used" color="text.secondary" />
      )}
    </Box>
  );
}

StatusCell.propTypes = { data: PropTypes.object.isRequired };

const BUILTIN_RENDERERS = {
  // The ruled event time (utils/eventTime.js): absolute, the year only when
  // it is not this year, a <time> titled with the full timestamp. The cell
  // may break the text over two lines rather than cut it.
  startedAt: ({ data }) => (
    <Box
      sx={{
        ...EVENT_TIME_CELL_STYLE,
        height: "100%",
        fontVariantNumeric: "tabular-nums",
      }}
    >
      <EventTime value={data.started_at} />
    </Box>
  ),
  // A denied tool call has no model: its cell names the MCP tool refused
  // and the layer that refused it ("Refused by Run guard"), the reason on
  // hover.
  model: ({ data }) => {
    const tool = !data.model && deniedToolOf(data);
    const layer = tool && deniedLayerOf(data);
    if (layer) {
      const reason = denialReason({
        error_code: data.error_code,
        denied_by: data.metadata?.denied_by,
      });
      return (
        <Text title={`${tool}. Refused by ${layer}. ${reason}`}>
          {tool}
          <Box component="span" sx={{ color: "text.secondary" }}>
            {` · Refused by ${layer}`}
          </Box>
        </Text>
      );
    }
    const model = tool || data.model;
    return <Text title={model}>{model}</Text>;
  },
  provider: ({ data }) => {
    const label = providerLabel(data.provider, data.billing_mode);
    return <Text title={label || undefined}>{label}</Text>;
  },
  application: ({ data }) => (
    <Text>{data.metadata?.[REQUEST_TAG.APPLICATION]}</Text>
  ),
  service: ({ data }) => <Text>{data.metadata?.[REQUEST_TAG.SERVICE]}</Text>,
  statusCode: StatusCell,
  latencyMs: ({ data }) => (
    <Text sx={{ fontVariantNumeric: "tabular-nums" }}>
      {formatMs(data.latency_ms)}
    </Text>
  ),
  // A cost with no price found, or not known yet, is unknown, not free; one no
  // charge was computed for (refused before it was priced) is not $0.00
  // either (logCost.js).
  cost: ({ data }) =>
    unknownCostText(data) ? (
      <Text title={unknownCostText(data)}>{EMPTY}</Text>
    ) : noChargeComputed(data) ? (
      <Text title={NO_CHARGE}>{EMPTY}</Text>
    ) : isEstimatedCost(data) ? (
      <Text
        title={ESTIMATED_COST_HINT}
        sx={{ fontVariantNumeric: "tabular-nums" }}
      >
        {`${formatLogCostCell(data.cost)} (est.)`}
      </Text>
    ) : (
      <Text
        title={costTooltip(data.cost) ?? undefined}
        sx={{ fontVariantNumeric: "tabular-nums" }}
      >
        {formatLogCostCell(data.cost)}
      </Text>
    ),
  totalTokens: ({ data }) => (
    <Text
      title={`Total ${data.total_tokens ?? 0} tokens`}
      sx={{ fontVariantNumeric: "tabular-nums" }}
    >
      {`${data.input_tokens ?? 0} / ${data.output_tokens ?? 0}`}
    </Text>
  ),
  sessionId: ({ data }) => (
    <Text title={data.session_id}>{data.session_id}</Text>
  ),
};

// The grid's own minimum width per built-in (the column model's widths size
// the old table's cells) and its share of the spare room: model ids are long,
// application and service are often empty. Each minimum holds its header (the
// label, 32 px of padding and, on a sortable column, the 24 px sort arrow;
// this grid has no menu button) and its widest value, such as a timestamp or
// "$0.000999"; the ten add up to 1,184 px, so the table fits at 1440 px
// (logs/__tests__/RequestTable.fit.test.jsx). A timestamp is the ruled event
// time and breaks over two lines before it is cut
// (__tests__/RequestTable.timeFit.test.jsx); a long model id ends in an ellipsis there, its cell's title holding it.
const GRID_MIN_WIDTH = {
  // At least the event-time column minimum plus the cell padding.
  startedAt: Math.max(168, EVENT_TIME_COLUMN_MIN_WIDTH + 32),
  model: 144,
  provider: 96,
  application: 110,
  service: 88,
  // A refusal's label and code over two lines ("Rate limited by" / "your
  // gateway 429"); the 20 px over a bare code come from Model, which flexes.
  statusCode: 132,
  latencyMs: 112,
  cost: 120,
  totalTokens: 108,
  sessionId: 106,
};
// Provider takes a little more of the spare room: a managed request reads
// "Future AGI managed", which fits in full at 1440
// px with the default columns; at its minimum the cell's title holds it.
const FLEX = { model: 2.4, startedAt: 1.2, provider: 1.3 };

// The Columns picker owns which columns show (with saved views); AG Grid's own
// Choose Columns, reachable by right-clicking a header, would hide columns
// behind it. The header menu keeps its other items.
const withoutColumnChooser = ({ defaultItems }) =>
  defaultItems.filter((item) => item !== "columnChooser");

// The ten columns' minimums (1,184 px) fit the grid at 1440 px only: at 1280
// and 1024 px the columns run past the grid's right edge. From tablet width
// up, Timestamp, which every layout keeps first (columnModel's locked
// column), stays pinned at the left while the rest scroll, at a fixed width
// (a pinned column with flex takes a share of the whole grid); the grid
// shades the right edge while columns lie past it. A phone pins nothing: a
// pinned column would take most of its little room. null unpins: AG Grid
// keeps a pin a column def leaves undefined.
const PINNED_TIME = {
  pinned: "left",
  width: GRID_MIN_WIDTH.startedAt,
  flex: 0,
};

// Whether the window is a phone's (narrower than md), from the window's own
// width, following a resize.
function usePhoneWidth() {
  const theme = useTheme();
  const below = theme.breakpoints.values.md;
  const read = useCallback(
    () => typeof window !== "undefined" && window.innerWidth < below,
    [below],
  );
  const [phone, setPhone] = useState(read);
  useEffect(() => {
    const onResize = () => setPhone(read());
    onResize();
    window.addEventListener("resize", onResize);
    return () => window.removeEventListener("resize", onResize);
  }, [read]);
  return phone;
}

// Reserve Tab for the run controls while moving within this cell; let the
// grid handle the move to another cell once the controls are exhausted.
function tabWithinRunCell({ event }) {
  if (event.key !== "Tab") return false;
  const cell = event.target?.closest(".ag-cell");
  if (!cell) return false;
  const controls = Array.from(
    cell.querySelectorAll("a[href], button:not(:disabled)"),
  );
  const current = controls.indexOf(event.target);
  const next =
    current === -1
      ? event.shiftKey
        ? controls.at(-1)
        : controls[0]
      : controls[current + (event.shiftKey ? -1 : 1)];
  if (!next) return false;
  event.preventDefault();
  next.focus();
  return true;
}

function toColDef(
  col,
  sort,
  { pinTime = false, runMetadataById, observedRunMetadata } = {},
) {
  const base = {
    colId: col.id,
    headerName: col.label,
    minWidth: (col.kind === "builtin" && GRID_MIN_WIDTH[col.key]) || col.width,
    flex: FLEX[col.key] || 1,
    sortable: false,
    suppressHeaderMenuButton: true,
    ...(col.kind === "builtin" &&
      col.key === "startedAt" &&
      (pinTime ? PINNED_TIME : { pinned: null })),
  };
  if (col.kind === "metadata") {
    return {
      ...base,
      flex: 0,
      width: col.width,
      // eGridCell: the keyboard focuses the grid cell, and the value's
      // tooltip follows it.
      cellRenderer: ({ data, eGridCell }) => (
        <MetadataValue
          metadata={data.metadata}
          name={col.name}
          cell={eGridCell}
        />
      ),
    };
  }
  if (col.kind === "gateway") {
    return {
      ...base,

      ...(col.key === "agentRunId" && {
        suppressKeyboardEvent: tabWithinRunCell,
      }),

      cellRenderer: ({ data }) => (
        <GatewayValue
          column={col.key}
          log={data}
          runMetadataById={runMetadataById}
          observedRunMetadata={observedRunMetadata}
        />
      ),
    };
  }
  const field = SORT_FIELDS[col.key];
  const active = field && sort.replace(/^-/, "") === field;
  return {
    ...base,
    cellRenderer: BUILTIN_RENDERERS[col.key],
    ...(field && {
      sortable: true,
      comparator: KEEP_PAGE_ORDER,
      sortingOrder: ["desc", "asc"],
      sort: active ? (sort.startsWith("-") ? "desc" : "asc") : undefined,
    }),
  };
}

// Sorting on the cards, where there are no column headers.

const CARD_SORTS = Object.values(SORT_COLUMNS).flatMap(
  ({ field, desc, asc }) => [
    { value: `-${field}`, label: desc },
    { value: field, label: asc },
  ],
);

function LogCards({ rows, sort, onSort, onOpen, cardsRef }) {
  const known = CARD_SORTS.some((o) => o.value === sort);
  return (
    <Box
      ref={cardsRef}
      sx={{ display: "flex", flexDirection: "column", gap: 1, pb: 1 }}
    >
      <TextField
        select
        size="small"
        label="Sort by"
        value={known ? sort : DEFAULT_SORT}
        onChange={(event) => onSort(event.target.value)}
        sx={{
          "& .MuiInputBase-root": { height: 44, borderRadius: "6px" },
          "& .MuiInputBase-root .MuiSelect-select": {
            minHeight: 44,
            boxSizing: "border-box",
            display: "flex",
            alignItems: "center",
          },
        }}
      >
        {CARD_SORTS.map((o) => (
          <MenuItem key={o.value} value={o.value}>
            {o.label}
          </MenuItem>
        ))}
      </TextField>
      <StackedRowCards
        aria-label="Requests"
        rows={rows}
        getId={(row) => row.id}
        onOpen={(row) => onOpen(row.id)}
        renderTitle={(row) =>
          row.path || row.model || deniedToolOf(row) || EMPTY
        }
        renderMeta={(row) => [
          <EventTime key="time" value={row.started_at} />,
          [row.path && row.model ? row.model : null, formatMs(row.latency_ms)]
            .filter(Boolean)
            .join(" · "),
          BUILTIN_RENDERERS.cost({ data: row }),
        ]}
        renderStatus={(row) => <StatusCell data={row} />}
      />
    </Box>
  );
}

LogCards.propTypes = {
  rows: PropTypes.array.isRequired,
  sort: PropTypes.string.isRequired,
  onSort: PropTypes.func.isRequired,
  onOpen: PropTypes.func.isRequired,

  cardsRef: PropTypes.object,
};

function hasFilters(filters) {
  return Object.entries(filters).some(
    ([key, value]) =>
      !NOT_FILTERS.has(key) &&
      value !== "" &&
      value != null &&
      (key !== "search" ||
        String(value).trim().length >= MIN_LOG_SEARCH_LENGTH),
  );
}

// Keep explicit run metadata once learned, even when another page or filter
// omits it. The Runs pages group the same log API's requests; their first
// observed request time is not authoritative run metadata.
function useObservedRunMetadata(rows) {
  const known = useRef(new Map());
  const next = useMemo(() => {
    let metadata = known.current;
    for (const row of rows ?? []) {
      if (row.agent_run_id == null || row.agent_run_id === "") continue;
      const runId = String(row.agent_run_id);
      const previous = metadata.get(runId);
      const observedName =
        typeof row.agent_run_name === "string" ? row.agent_run_name.trim() : "";
      const name =
        previous?.name || (observedName !== runId.trim() ? observedName : "");
      const startedAt =
        previous?.startedAt || eventTimeIso(row.agent_run_started_at);
      if (
        (!name && !startedAt) ||
        (name === previous?.name && startedAt === previous?.startedAt)
      ) {
        continue;
      }
      if (metadata === known.current) metadata = new Map(metadata);
      metadata.set(runId, { name, startedAt });
    }
    return metadata;
  }, [rows]);
  useEffect(() => {
    known.current = next;
  }, [next]);
  return next;
}

const RequestTable = ({
  filters,
  setFilter,
  setFilters,
  onSelectLog,
  onClearFilters,
  onRetryRefresh,
  columns = BUILTIN_COLUMNS,
  runMetadataById,
  refetchInterval,
  onGridReady,
  cardsRef,
  onResults,
}) => {
  const page = parseInt(filters.page, 10) || 1;
  const pageSize = parseInt(filters.pageSize, 10) || 25;
  const sort = filters.sort || DEFAULT_SORT;

  const { data, isLoading, isFetching, isPlaceholderData, error, refetch } =
    useRequestLogs({
      filters,
      page,
      pageSize,
      refetchInterval,
    });

  const results = data?.result?.results ?? data?.results;
  const totalCount = data?.result?.count ?? data?.count ?? 0;
  const observedRunMetadata = useObservedRunMetadata(results);

  // KEEP_PAGE_ORDER means these rows are also the visible grid order. Bind
  // them to their query: keepPreviousData must never enable traversal of a
  // new filter/sort/page using the old page's rows.
  const resultsKey = JSON.stringify(filters);
  const resultsReady = Boolean(
    Array.isArray(results) &&
      !isLoading &&
      !isFetching &&
      !isPlaceholderData &&
      !error,
  );
  // failed: the list could not be read at all (the error tile shows).
  const resultsFailed = Boolean(error && !results);
  useEffect(() => {
    onResults?.(results, {
      queryKey: resultsKey,
      ready: resultsReady,
      failed: resultsFailed,
    });
  }, [onResults, results, resultsKey, resultsReady, resultsFailed]);

  const navigate = useNavigate();
  const phone = usePhoneWidth();
  const cards = useCardLayout();

  const columnDefs = useMemo(
    () =>
      columns.map((col) =>
        toColDef(col, sort, {
          pinTime: !phone,
          runMetadataById,
          observedRunMetadata,
        }),
      ),
    [columns, sort, phone, runMetadataById, observedRunMetadata],
  );

  // The grid tells us which column the user sorted; the server does the rest.
  const handleSortChanged = useCallback(
    (event) => {
      const state = event.api.getColumnState().find((c) => c.sort);
      const key = state && columns.find((c) => c.id === state.colId)?.key;
      const field = key && SORT_FIELDS[key];
      const next = field
        ? `${state.sort === "desc" ? "-" : ""}${field}`
        : DEFAULT_SORT;
      if (next === sort) return;
      setFilters({ ...filters, sort: next, page: "1" });
    },
    [columns, filters, setFilters, sort],
  );

  const handleRowClicked = useCallback(
    (event) => {
      // A link inside the row (a run id) opens its own page.
      if (event.event?.target?.closest?.("a, button")) return;
      onSelectLog(event.data.id);
    },
    [onSelectLog],
  );

  if (error && !results) {
    return (
      <GatewayEmptyState
        variant="error"
        icon="alertCircle"
        title="Request logs could not be loaded"
        description={
          error.message || "The gateway did not respond. Try again in a moment."
        }
        actionLabel="Try again"
        onAction={() => refetch()}
      />
    );
  }

  const filtered = hasFilters(filters);

  return (
    <Box
      sx={{
        // The grid fills the page and scrolls inside itself. The cards are
        // as long as they are: squeezed to the room left on the screen, they
        // would run out of this box and under the frame's floating-button
        // room (GatewayPageFrame), which then takes the last cards' taps.
        flex: cards ? "1 0 auto" : 1,
        minHeight: 0,
        display: "flex",
        flexDirection: "column",
      }}
    >
      {/* Kept in the layout so a refetch does not shift the table. */}
      <Box sx={{ height: 2, flexShrink: 0 }}>
        {(isFetching || isPlaceholderData) && (
          <LinearProgress aria-label="Updating requests" sx={{ height: 2 }} />
        )}
      </Box>
      {error && results && (
        <Alert
          severity="warning"
          action={
            <Button
              variant="outlined"
              color="inherit"
              disabled={isFetching}
              onClick={() => (onRetryRefresh ?? refetch)()}
            >
              Try again
            </Button>
          }
        >
          Request logs could not be refreshed. Showing stale data from the last
          successful load.
        </Alert>
      )}
      {cards && isLoading ? (
        <StackedCardsSkeleton />
      ) : cards && !isLoading && results && results.length > 0 ? (
        <LogCards
          cardsRef={cardsRef}
          rows={results}
          sort={sort}
          onSort={(next) => setFilters({ ...filters, sort: next, page: "1" })}
          onOpen={onSelectLog}
        />
      ) : (
        <GatewayGrid
          rowData={isLoading ? undefined : results || []}
          loading={isLoading}
          columnDefs={columnDefs}
          getRowId={(params) => String(params.data.id)}
          onRowClicked={handleRowClicked}
          onGridReady={onGridReady}
          onSortChanged={handleSortChanged}
          getMainMenuItems={withoutColumnChooser}
          rowHeight={ROW_HEIGHT.default}
          headerHeight={TABLE_HEADER_HEIGHT.default}
          suppressMovableColumns
          scrollCue
          rowStyle={{ cursor: "pointer" }}
          emptyState={
            filtered
              ? {
                  icon: "search",

                  title: "No matching requests",
                  description:
                    "No request matches these filters. Clear them, or widen the time range.",
                  actionLabel: "Clear filters",
                  onAction: onClearFilters,

                  sx: {
                    "& .MuiButton-root": { minHeight: { xs: 44, sm: 32 } },
                  },
                }
              : {
                  icon: "logs",
                  title: "No requests yet",
                  description:
                    "Every request sent through the gateway shows up here within a few seconds.",

                  // The overview holds the endpoint snippet and the setup
                  // steps that send the first request (D2: one action).
                  actionLabel: "Send a first request",
                  onAction: () => navigate(paths.dashboard.gateway.overview),
                }
          }
        />
      )}
      {results && results.length > 0 && (
        <TablePaginationCustom
          count={totalCount}
          page={Math.max(0, page - 1)}
          rowsPerPage={pageSize}
          rowsPerPageOptions={PAGE_SIZE_OPTIONS}
          onPageChange={(_event, next) => setFilter("page", String(next + 1))}
          onRowsPerPageChange={(event) =>
            setFilters({
              ...filters,
              pageSize: String(event.target.value),
              page: "1",
            })
          }
          sx={{ flexShrink: 0, borderTop: 0 }}
        />
      )}
    </Box>
  );
};

RequestTable.propTypes = {
  filters: PropTypes.object.isRequired,
  setFilter: PropTypes.func.isRequired,
  setFilters: PropTypes.func.isRequired,
  onSelectLog: PropTypes.func.isRequired,
  onClearFilters: PropTypes.func,
  onRetryRefresh: PropTypes.func,
  columns: PropTypes.arrayOf(PropTypes.object),
  // Optional run records keyed by string id, independent of request results.
  // The request logs API currently supplies only the run id.
  runMetadataById: PropTypes.instanceOf(Map),
  refetchInterval: PropTypes.oneOfType([PropTypes.number, PropTypes.bool]),
  onGridReady: PropTypes.func,
  cardsRef: PropTypes.object,
  // Called with the rows the table lists, each time they change.
  onResults: PropTypes.func,
};

export { SORT_FIELDS };
export default RequestTable;
