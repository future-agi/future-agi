import StackedCardsSkeleton from "../../components/StackedCardsSkeleton";
import React, { useCallback, useEffect, useMemo, useState } from "react";
import PropTypes from "prop-types";
import Alert from "@mui/material/Alert";
import Box from "@mui/material/Box";
import Button from "@mui/material/Button";
import Typography from "@mui/material/Typography";
import TextField from "@mui/material/TextField";
import Menu from "@mui/material/Menu";
import MenuItem from "@mui/material/MenuItem";
import { useSearchParams } from "react-router-dom";
import { useQueryClient } from "@tanstack/react-query";
import { ROW_HEIGHT } from "src/theme/sizes";
import { paths } from "src/routes/paths";
import { isGatewayPageHidden } from "../../shell/page-status";
import { useDebounce } from "src/hooks/use-debounce";

import {
  GatewayEmptyState,
  GatewayFilterBar,
  GatewayGrid,
  GatewayStatusChip,
} from "../../components/frame";
import { useGatewayConfig } from "../../providers/hooks/useGatewayConfig";
import { useApiKeys } from "../../keys/hooks/useApiKeys";
import { useGatewayAdmin } from "../../hooks/useGatewayAdmin";
import EventTime from "../../components/EventTime";
import CopyReference from "../../logs/CopyReference";
import { formatEventTime } from "../../utils/eventTime";
import { formatMs } from "../../logs/logStatus";
import { refuserLabel, denialReason } from "../../logs/enforcement";
import { useMCPTools } from "../hooks/useMCPConfig";
import { useMCPToolCall, useMCPToolCalls } from "../hooks/useMCPToolCalls";
import { useMCPReleaseFeatures } from "../hooks/useMCPReleaseFeatures";
import { useMCPToolCallFeatures } from "../hooks/useMCPToolCallFeatures";
import FilterSelect from "../components/FilterSelect";
import McpIcon from "../components/McpIcon";
import NotAvailableState from "../components/NotAvailableState";
import NarrowFilters from "../components/NarrowFilters";
import useCardLayout from "../../components/useCardLayout";
import ToolCallCards from "./ToolCallCards";
import ToolCallDrawer from "./ToolCallDrawer";
import ReviewApprovalLink from "./ReviewApprovalLink";
import RunGuardControl from "./RunGuardControl";
import { RUN_GUARD_QUERY_KEY, isRunId } from "./runGuard";
import { EXPORT_FORMATS, downloadToolCallExport } from "./exportToolCalls";
import {
  EMPTY_FILTERS,
  LATENCIES,
  OUTCOMES,
  OWN_CALLS_ONLY,
  RANGES,
  SCOPES,
  billingLabel,
  callOutcomeOf,
  formatMicros,
  hasFilters,
  isHeldForApproval,
  keyLabel,
  outcomeOf,
  toolCallParams,
  toolLabel,
  virtualServerNames,
} from "./toolCalls";
import { PageLink } from "../../components/frame";

// The Key cell: the key's label (keyLabel), with the key id behind Copy key
// reference; copying does not open the call.
function KeyCell({ value, data }) {
  return (
    <Box
      sx={{
        display: "flex",
        alignItems: "center",
        gap: 0.5,
        height: 1,
        minWidth: 0,
      }}
    >
      <Box
        component="span"
        sx={{
          minWidth: 0,
          overflow: "hidden",
          textOverflow: "ellipsis",
          whiteSpace: "nowrap",
        }}
      >
        {value}
      </Box>
      {data?.api_key_id && (
        <Box sx={{ flexShrink: 0 }}>
          <CopyReference value={data.api_key_id} noun="key" compact />
        </Box>
      )}
    </Box>
  );
}

KeyCell.propTypes = { value: PropTypes.string, data: PropTypes.object };

function CallTimeCell({ value }) {
  return <EventTime value={value} />;
}

CallTimeCell.propTypes = { value: PropTypes.string };

// The status chip passes pointer events through to what lies under it; in a
// row that opens on click the chip takes the click itself, so a click on
// "Denied" opens the call like a click anywhere else on the row.
const CLICKABLE_CHIP = { "& span": { pointerEvents: "auto" } };

// A call the approval gate held reads "Held for approval", not "Denied"; a
// denied call names the layer that refused it under its chip, as its card
// does ("Refused by Run guard"), with the reason on hover.
function OutcomeCell({ value, data }) {
  const outcome = data ? callOutcomeOf(data) : outcomeOf(value);
  const chip = <GatewayStatusChip tone={outcome.tone} label={outcome.label} />;
  const held = isHeldForApproval(data);
  const layer =
    !held && data?.outcome === "denied"
      ? refuserLabel(data.error_code, data.denied_by)
      : "";
  return (
    <Box
      sx={{
        display: "flex",
        flexDirection: "column",
        alignItems: "flex-start",
        justifyContent: "center",
        height: 1,
        minWidth: 0,
        ...CLICKABLE_CHIP,
      }}
    >
      {chip}
      {held && <ReviewApprovalLink call={data} />}
      {layer && (
        <Box
          component="span"
          title={denialReason(data)}
          sx={{
            typography: "s3",
            color: "text.secondary",
            maxWidth: 1,
            overflow: "hidden",
            textOverflow: "ellipsis",
            whiteSpace: "nowrap",
          }}
        >
          {`Refused by ${layer}`}
        </Box>
      )}
    </Box>
  );
}

OutcomeCell.propTypes = { value: PropTypes.string, data: PropTypes.object };

function RunCell({ value }) {
  if (!value) return "—";
  // No run page to open: the id stays off the screen, as elsewhere.
  if (isGatewayPageHidden("runs")) {
    return <CopyReference value={value} noun="run" compact />;
  }
  return (
    <PageLink
      to={paths.dashboard.gateway.runDetail(value)}
      onClick={(event) => event.stopPropagation()}
    >
      View run
    </PageLink>
  );
}

RunCell.propTypes = { value: PropTypes.string };

// Every tools/call through the org's MCP endpoints, newest first: who called
// which tool on which server, how it ended, how long it took and what it cost.
// Filters go to the API; a row opens the call's detail.
export default function ToolCallsTab({ gatewayId }) {
  const { explorer, download, off, failed, loading, retry } =
    useMCPToolCallFeatures(gatewayId);
  // Unmount the entire explorer (including menu/detail/trace state) on OFF.
  // A switch the deployment has off says so; a status that failed says it
  // could not be read, and one still loading shows the loading state.
  if (explorer)
    return <EnabledToolCallsTab gatewayId={gatewayId} download={download} />;
  if (off)
    return (
      <NotAvailableState reason="The tool-call log is switched off for this deployment, so no calls are listed here." />
    );
  if (failed)
    return (
      <Alert
        severity="error"
        action={
          <Button
            variant="outlined"
            color="inherit"
            size="small"
            onClick={() => retry()}
          >
            Try again
          </Button>
        }
      >
        Tool calls could not be loaded. The tool-call log did not answer.
      </Alert>
    );
  return loading ? <StackedCardsSkeleton /> : null;
}

function EnabledToolCallsTab({ gatewayId, download }) {
  const { canEdit: readsAllCalls } = useGatewayAdmin();
  const features = useMCPReleaseFeatures(gatewayId);
  // Recorded virtual servers stay readable while the status loads or fails,
  // and after the switch is turned off.
  const virtualServers =
    (features.shown?.virtualServers ?? features.virtualServers) ||
    features.off?.virtualServers === true;
  // A link may open the list on one server (?server=<id>, from a server's
  // detail) or one agent run (?run=<id>, which also shows the run's guard).
  const [searchParams] = useSearchParams();
  // Below 640px the rows are stacked cards and the filters fold away.
  const cards = useCardLayout();
  const urlRangeRaw = searchParams.get("range") || "";
  const urlRange = RANGES.some((r) => r.value === urlRangeRaw)
    ? urlRangeRaw
    : "";
  const urlScopeRaw = searchParams.get("scope") || "";
  const urlScope =
    urlScopeRaw === "personal" || urlScopeRaw === "workspace"
      ? urlScopeRaw
      : "";
  const [filters, setFilters] = useState(() => ({
    ...EMPTY_FILTERS,
    ...(urlRange ? { range: urlRange } : {}),
    scope: urlScope,
    serverId: searchParams.get("server") || "",
    runId: searchParams.get("run") || "",
    connectorId: searchParams.get("connector_id") || "",
    userId: searchParams.get("user_id") || "",
    apiKeyId: searchParams.get("api_key_id") || "",
  }));
  const urlConnectorId = searchParams.get("connector_id") || "";
  const urlUserId = searchParams.get("user_id") || "";
  const urlApiKeyId = searchParams.get("api_key_id") || "";
  useEffect(() => {
    setFilters((prev) => {
      const nextRange = urlRange || prev.range;
      if (
        prev.connectorId === urlConnectorId &&
        prev.userId === urlUserId &&
        prev.apiKeyId === urlApiKeyId &&
        prev.range === nextRange &&
        prev.scope === urlScope
      ) {
        return prev;
      }
      return {
        ...prev,
        range: nextRange,
        scope: urlScope,
        connectorId: urlConnectorId,
        userId: urlUserId,
        apiKeyId: urlApiKeyId,
      };
    });
  }, [urlConnectorId, urlUserId, urlApiKeyId, urlRange, urlScope]);
  // One anchor for the displayed query and its export; pagination keeps it.
  const [timeAnchor, setTimeAnchor] = useState(() => new Date());
  // A link may open one stored call (?call=<id>, from an approval card).
  const linkedId = /^\d{1,18}$/.test(searchParams.get("call") || "")
    ? Number(searchParams.get("call"))
    : null;
  const [openId, setOpenId] = useState(linkedId);
  // The run's guard is read once the typed Run ID settles, not per keystroke.
  const settledRunId = useDebounce(filters.runId, 400);
  const [selectedRunId, setSelectedRunId] = useState("");
  const [exportAnchor, setExportAnchor] = useState(null);
  const [exporting, setExporting] = useState(false);
  const [exportError, setExportError] = useState("");

  const queryClient = useQueryClient();
  const { data: config } = useGatewayConfig(gatewayId);
  const { data: tools } = useMCPTools(gatewayId);
  const { data: keys } = useApiKeys(gatewayId);

  const params = useMemo(
    () => toolCallParams(filters, timeAnchor),
    [filters, timeAnchor],
  );
  const {
    data,
    isLoading,
    isError,
    refetch,
    hasNextPage,
    fetchNextPage,
    isFetchingNextPage,
  } = useMCPToolCalls(params, { gatewayId });

  const rows = useMemo(
    () => (data?.pages || []).flatMap((page) => page?.results || []),
    [data],
  );

  // Let callers inspect any displayed run without changing the list filters.
  // Only the selected run makes a guard request, even when many rows have IDs.
  const displayedRuns = useMemo(
    () => [...new Set(rows.map((row) => row.agent_run_id).filter(isRunId))],
    [rows],
  );
  const selectedRun = displayedRuns.includes(selectedRunId)
    ? selectedRunId
    : "";
  const guardRunId = filters.runId
    ? settledRunId === filters.runId && isRunId(settledRunId) && settledRunId
    : selectedRun;

  const mcp = config?.mcp;
  const vsNames = useMemo(() => virtualServerNames(mcp), [mcp]);
  const keyNames = useMemo(() => {
    const names = {};
    (keys || []).forEach((key) => {
      const id = key.gatewayKeyId || key.gateway_key_id;
      if (id && key.name) names[id] = key.name;
    });
    return names;
  }, [keys]);

  const serverOptions = useMemo(
    () =>
      Object.keys(mcp?.servers || {})
        .sort()
        .map((id) => ({ value: id, label: id })),
    [mcp],
  );
  const toolOptions = useMemo(
    () =>
      (tools || [])
        .filter(
          (tool) => !filters.serverId || tool.server_id === filters.serverId,
        )
        .map((tool) => tool.name)
        .sort()
        .map((name) => ({ value: name, label: name })),
    [tools, filters.serverId],
  );

  const setFilter = useCallback(
    (key) => (value) => {
      setTimeAnchor(new Date());
      setFilters((prev) => ({
        ...prev,
        [key]: value,
        // A tool belongs to one server: a new server clears the tool.
        ...(key === "serverId" ? { tool: "" } : {}),
      }));
    },
    [],
  );

  const refresh = () => {
    const now = new Date();
    setTimeAnchor(now);
    // A changed bound starts a new first-page query. All time (or a second
    // click in the same instant) still needs an explicit refetch.
    if (toolCallParams(filters, now).from === params.from) refetch();
    // The shown run's guard is read again with the list.
    queryClient.invalidateQueries({ queryKey: [RUN_GUARD_QUERY_KEY] });
  };

  // A Key column helps only when a call's key has a name; otherwise every
  // cell would repeat "Unnamed key" or the caller, so it is left out (the
  // call's detail still says which key).
  const namedKeys = rows.some((row) => keyNames[row.api_key_id]);

  const columnDefs = useMemo(
    () =>
      [
        {
          headerName: "Time",
          colId: "time",
          field: "started_at",
          // The stored instant sorts; the cell is the ruled event time.
          cellRenderer: CallTimeCell,
          minWidth: 150,
          flex: 1.1,
        },
        {
          headerName: "Tool",
          colId: "tool",
          valueGetter: ({ data: row }) => toolLabel(row),
          minWidth: 140,
          flex: 1.4,
        },
        {
          headerName: "Server",
          colId: "server",
          field: "server_id",
          minWidth: 100,
        },
        {
          headerName: "Virtual server",
          colId: "virtual",
          valueGetter: ({ data: row }) =>
            row.virtual_server_id
              ? vsNames[row.virtual_server_id] ||
                (config ? "Deleted virtual server" : "—")
              : "—",
          minWidth: 110,
        },
        {
          headerName: "Outcome",
          colId: "outcome",
          field: "outcome",
          cellRenderer: OutcomeCell,
          // The link or the refusing layer sits below the chip so the column
          // needs no extra width.
          minWidth: 160,
        },
        {
          headerName: "Latency",
          colId: "latency",
          field: "latency_ms",
          valueFormatter: ({ value }) => formatMs(value),
          minWidth: 90,
          flex: 0.7,
        },
        {
          headerName: "Key",
          colId: "key",
          valueGetter: ({ data: row }) => keyLabel(keyNames, row),
          cellRenderer: KeyCell,
          // The cell cuts a long key name; hovering shows all of it.
          tooltipValueGetter: ({ data: row }) => keyLabel(keyNames, row),
          minWidth: 120,
        },
        {
          headerName: "Billing mode",
          colId: "billing",
          field: "billing_mode",
          valueFormatter: ({ value }) => billingLabel(value),
          tooltipValueGetter: ({ value }) => billingLabel(value),
          // Room for "Future AGI managed" in full.
          minWidth: 150,
          flex: 1,
        },
        {
          headerName: "Cost",
          colId: "cost",
          field: "billed_cost_micros",
          valueFormatter: ({ value }) => formatMicros(value),
          minWidth: 100,
          flex: 0.7,
        },
        {
          headerName: "Agent run",
          colId: "run",
          field: "agent_run_id",
          cellRenderer: RunCell,
          minWidth: 100,
          flex: 0.8,
        },
      ]
        .filter((column) => virtualServers || column.colId !== "virtual")
        .filter((column) => namedKeys || column.colId !== "key"),
    [vsNames, keyNames, virtualServers, config, namedKeys],
  );

  useEffect(() => {
    if (!download) {
      setExportAnchor(null);
      setExportError("");
    }
  }, [download]);

  const runExport = async (format) => {
    if (!download) return;
    setExportAnchor(null);
    setExportError("");
    setExporting(true);
    try {
      await downloadToolCallExport(filters, format, timeAnchor);
    } catch (error) {
      setExportError(error?.message || "The export could not be made.");
    } finally {
      setExporting(false);
    }
  };

  const filtered = hasFilters(filters);
  const activeFilters = Object.entries(filters).filter(
    ([key, value]) => value && !(key === "range" && value === "all"),
  ).length;
  const moreActive = [
    "runId",
    "agentId",
    "apiKeyId",
    "userId",
    "connectorId",
    "scope",
    "billingMode",
    "minLatency",
  ].filter((key) => filters[key]).length;
  const open = rows.find((row) => row.id === openId) || null;

  let body;
  if (isError) {
    body = (
      <Alert
        severity="error"
        action={
          <Button
            variant="outlined"
            color="inherit"
            size="small"
            onClick={() => refetch()}
          >
            Try again
          </Button>
        }
      >
        Tool calls could not be loaded. The tool-call log did not answer.
      </Alert>
    );
  } else if (!isLoading && rows.length === 0) {
    body = filtered ? (
      <GatewayEmptyState
        variant="no-results"
        title="No tool calls match"
        description={
          readsAllCalls
            ? "No recorded call matches these filters."
            : `None of your own calls match these filters. ${OWN_CALLS_ONLY}`
        }
        actionLabel="Clear filters"
        onAction={() => setFilters(EMPTY_FILTERS)}
      />
    ) : (
      <GatewayEmptyState
        icon="mcp"
        title="No tool calls yet"
        description={
          readsAllCalls
            ? "Every call an agent or MCP client makes through the gateway's MCP endpoint is recorded here, allowed or denied."
            : `No tool call is recorded for you. A call with a gateway key counts for the person who created the key. ${OWN_CALLS_ONLY}`
        }
      />
    );
  } else {
    const height = Math.min(
      Math.max(ROW_HEIGHT.twoLine * (rows.length || 6) + 42, 240),
      640,
    );
    body = (
      <>
        {cards && isLoading ? (
          <StackedCardsSkeleton />
        ) : cards && rows.length > 0 ? (
          <ToolCallCards
            rows={rows}
            formatTime={formatEventTime}
            onOpen={setOpenId}
          />
        ) : (
          <GatewayGrid
            rowData={isLoading ? undefined : rows}
            loading={isLoading}
            columnDefs={columnDefs}
            stateKey="gateway-mcp-tool-calls"
            getRowId={(params) => String(params.data.id)}
            onRowClicked={(event) => setOpenId(event.data.id)}
            rowStyle={{ cursor: "pointer" }}
            // The outcome of a denied or held call has a second line.
            rowHeight={ROW_HEIGHT.twoLine}
            height={height}
          />
        )}
        <Box
          sx={{
            display: "flex",
            alignItems: "center",
            justifyContent: "space-between",
            gap: 1,
            flexWrap: "wrap",
          }}
        >
          <Typography typography="s2" color="text.secondary">
            {isLoading
              ? ""
              : `${rows.length} ${rows.length === 1 ? "call" : "calls"} shown${hasNextPage ? ", newest first" : ""}`}
          </Typography>
          {hasNextPage && (
            <Button
              variant="outlined"
              onClick={() => fetchNextPage()}
              disabled={isFetchingNextPage}
            >
              {isFetchingNextPage ? "Loading" : "Load more"}
            </Button>
          )}
        </Box>
      </>
    );
  }

  return (
    <Box sx={{ display: "flex", flexDirection: "column", gap: 1.5 }}>
      <GatewayFilterBar
        actions={
          <>
            {download && (
              <>
                <Button
                  variant="outlined"
                  aria-haspopup="menu"
                  disabled={exporting}
                  onClick={(event) => setExportAnchor(event.currentTarget)}
                >
                  {exporting ? "Exporting" : "Export"}
                </Button>
                <Menu
                  anchorEl={exportAnchor}
                  open={Boolean(exportAnchor)}
                  onClose={() => setExportAnchor(null)}
                  disableScrollLock
                >
                  <Typography
                    typography="s3"
                    color="text.secondary"
                    sx={{ px: 2, py: 0.75, display: "block", maxWidth: 260 }}
                  >
                    The calls these filters show, without arguments, results or
                    error text.
                  </Typography>
                  {EXPORT_FORMATS.map(({ value, label }) => (
                    <MenuItem
                      key={value}
                      onClick={() => runExport(value)}
                      sx={{ typography: "s2" }}
                    >
                      {label}
                    </MenuItem>
                  ))}
                </Menu>
              </>
            )}
            <Button
              variant="outlined"
              startIcon={<McpIcon name="refresh" size={16} />}
              onClick={refresh}
            >
              Refresh
            </Button>
          </>
        }
      >
        <NarrowFilters
          narrow={cards}
          activeCount={activeFilters}
          moreActiveCount={moreActive}
          more={
            <>
              {[
                ["runId", "Run ID"],
                ["agentId", "Agent ID"],
                ["apiKeyId", "Key ID"],
                ["userId", "User ID"],
                ["connectorId", "Connector ID"],
              ].map(([key, label]) => (
                <TextField
                  key={key}
                  size="small"
                  label={label}
                  value={filters[key]}
                  onChange={(event) => setFilter(key)(event.target.value)}
                  sx={{ flex: { xs: "1 1 140px", sm: "0 1 160px" } }}
                />
              ))}
              <FilterSelect
                label="Connection scope"
                value={filters.scope}
                onChange={setFilter("scope")}
                options={SCOPES}
                allLabel="All scopes"
                minWidth={140}
              />
              <FilterSelect
                label="Billing mode"
                value={filters.billingMode}
                onChange={setFilter("billingMode")}
                options={["byok", "managed"].map((value) => ({
                  value,
                  label: billingLabel(value),
                }))}
                allLabel="All billing modes"
                minWidth={160}
              />
              <FilterSelect
                label="Latency"
                value={filters.minLatency}
                onChange={setFilter("minLatency")}
                options={LATENCIES}
                allLabel="Any latency"
                minWidth={130}
              />
              {!filters.runId && displayedRuns.length > 0 && (
                <FilterSelect
                  label="Run guard"
                  allLabel="Inspect a run"
                  value={selectedRun}
                  onChange={setSelectedRunId}
                  options={displayedRuns.map((runId) => ({
                    value: runId,
                    label: runId,
                  }))}
                />
              )}
            </>
          }
        >
          <FilterSelect
            label="Time"
            value={filters.range}
            onChange={setFilter("range")}
            options={RANGES.map(({ value, label }) => ({ value, label }))}
            allLabel={null}
            minWidth={140}
          />
          <FilterSelect
            label="Outcome"
            value={filters.outcome}
            onChange={setFilter("outcome")}
            options={OUTCOMES.map(({ value, label }) => ({ value, label }))}
            allLabel="All outcomes"
          />
          <FilterSelect
            label="Server"
            value={filters.serverId}
            onChange={setFilter("serverId")}
            options={serverOptions}
            allLabel="All servers"
          />
          <FilterSelect
            label="Tool"
            value={filters.tool}
            onChange={setFilter("tool")}
            options={toolOptions}
            allLabel="All tools"
            minWidth={180}
          />
        </NarrowFilters>
      </GatewayFilterBar>

      {download && exportError && <Alert severity="error">{exportError}</Alert>}

      {guardRunId && <RunGuardControl key={guardRunId} runId={guardRunId} />}

      {body}

      <ToolCallDrawer
        gatewayId={gatewayId}
        call={open}
        onClose={() => setOpenId(null)}
        virtualServerName={
          open
            ? vsNames[open.virtual_server_id] || (config ? undefined : "—")
            : undefined
        }
        keyName={open ? keyNames[open.api_key_id] : undefined}
      />
      {!open && linkedId !== null && openId === linkedId && (
        <LinkedToolCallDrawer
          gatewayId={gatewayId}
          id={linkedId}
          onClose={() => setOpenId(null)}
          vsNames={vsNames}
          keyNames={keyNames}
        />
      )}
    </Box>
  );
}

// A linked call (?call=<id>) the loaded list does not hold, read on its own
// so it opens whatever the list's filters or page.
function LinkedToolCallDrawer({ gatewayId, id, onClose, vsNames, keyNames }) {
  const { data } = useMCPToolCall(id, gatewayId);
  const call = data?.id === id ? data : null;
  return (
    <ToolCallDrawer
      gatewayId={gatewayId}
      call={call}
      onClose={onClose}
      virtualServerName={call ? vsNames[call.virtual_server_id] : undefined}
      keyName={call ? keyNames[call.api_key_id] : undefined}
    />
  );
}

LinkedToolCallDrawer.propTypes = {
  gatewayId: PropTypes.string,
  id: PropTypes.number.isRequired,
  onClose: PropTypes.func.isRequired,
  vsNames: PropTypes.object.isRequired,
  keyNames: PropTypes.object.isRequired,
};

EnabledToolCallsTab.propTypes = {
  gatewayId: PropTypes.string,
  download: PropTypes.bool,
};

ToolCallsTab.propTypes = {
  gatewayId: PropTypes.string,
};
