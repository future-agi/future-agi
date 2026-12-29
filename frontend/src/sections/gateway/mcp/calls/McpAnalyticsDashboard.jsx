import React, { useMemo, useRef, useState } from "react";
import PropTypes from "prop-types";
import { useSearchParams } from "react-router-dom";
import Alert from "@mui/material/Alert";
import Box from "@mui/material/Box";
import Button from "@mui/material/Button";
import ButtonBase from "@mui/material/ButtonBase";
import Chip from "@mui/material/Chip";
import LinearProgress from "@mui/material/LinearProgress";
import MenuItem from "@mui/material/MenuItem";
import Skeleton from "@mui/material/Skeleton";
import Stack from "@mui/material/Stack";
import Tab from "@mui/material/Tab";
import Table from "@mui/material/Table";
import TableBody from "@mui/material/TableBody";
import TableCell from "@mui/material/TableCell";
import TableContainer from "@mui/material/TableContainer";
import TableHead from "@mui/material/TableHead";
import TableRow from "@mui/material/TableRow";
import { CustomTabs } from "src/components/tabs/tabs";
import TextField from "@mui/material/TextField";
import Typography from "@mui/material/Typography";

import Iconify from "src/components/iconify";
import { RouterLink } from "src/routes/components";
import AppLogo from "../../connectors/components/AppLogo";
import { GatewayEmptyState, GatewayStatusChip } from "../../components/frame";
import McpAnalyticsKpiStrip from "./McpAnalyticsKpiStrip";
import McpAnalyticsTrendChart from "./McpAnalyticsTrendChart";
import {
  MCP_ANALYTICS_RANGES,
  MCP_ANALYTICS_SCOPES,
  buildMcpCallLogsHref,
  formatCompactNumber,
  useMcpAnalytics,
} from "./mcpAnalyticsData";
import { HELD_FOR_APPROVAL } from "./toolCalls";
import { PageLink } from "../../components/frame";
import { READ_TIMEOUT_CODE } from "../../analytics/analyticsPageError";
import { useMCPToolCallFeatures } from "../hooks/useMCPToolCallFeatures";
import { useGatewayAdmin } from "../../hooks/useGatewayAdmin";
import { OWN_CALLS_ONLY } from "./toolCalls";

const NUM = { fontVariantNumeric: "tabular-nums", whiteSpace: "nowrap" };

function formatTimestamp(value) {
  if (!value) return "—";
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) return String(value);
  return date.toLocaleString(undefined, {
    month: "short",
    day: "numeric",
    hour: "2-digit",
    minute: "2-digit",
  });
}

function SegmentedPills({ items, value, onChange, ariaLabel, testIdPrefix }) {
  const buttonRefs = useRef([]);
  const activeIndex = Math.max(
    0,
    items.findIndex((item) => item.id === value),
  );

  const handleKeyDown = (event, index) => {
    if (!items.length) return;
    let nextIndex = null;
    if (event.key === "ArrowRight" || event.key === "ArrowDown") {
      nextIndex = (index + 1) % items.length;
    } else if (event.key === "ArrowLeft" || event.key === "ArrowUp") {
      nextIndex = (index - 1 + items.length) % items.length;
    } else if (event.key === "Home") {
      nextIndex = 0;
    } else if (event.key === "End") {
      nextIndex = items.length - 1;
    }
    if (nextIndex === null) return;
    event.preventDefault();
    const nextItem = items[nextIndex];
    if (nextItem) {
      onChange(nextItem.id);
      buttonRefs.current[nextIndex]?.focus();
    }
  };

  return (
    <Box
      role="radiogroup"
      aria-label={ariaLabel}
      sx={{
        display: "inline-flex",
        gap: 0.5,
        p: 0.5,
        borderRadius: 1,
        border: "1px solid",
        borderColor: "divider",
        bgcolor: "background.neutral",
      }}
    >
      {items.map((item, index) => {
        const active = item.id === value;
        const isTabStop = index === activeIndex;
        return (
          <ButtonBase
            key={item.id}
            ref={(el) => {
              buttonRefs.current[index] = el;
            }}
            role="radio"
            aria-checked={active}
            tabIndex={isTabStop ? 0 : -1}
            data-testid={`${testIdPrefix}-${item.id}`}
            onClick={() => onChange(item.id)}
            onKeyDown={(event) => handleKeyDown(event, index)}
            sx={{
              px: 1.25,
              py: 0.5,
              borderRadius: 0.75,
              typography: "s2",
              color: active ? "text.primary" : "text.secondary",
              bgcolor: active ? "background.paper" : "transparent",
              border: "1px solid",
              borderColor: active ? "divider" : "transparent",
            }}
          >
            {item.label}
          </ButtonBase>
        );
      })}
    </Box>
  );
}

SegmentedPills.propTypes = {
  items: PropTypes.arrayOf(
    PropTypes.shape({ id: PropTypes.string, label: PropTypes.string }),
  ).isRequired,
  value: PropTypes.string.isRequired,
  onChange: PropTypes.func.isRequired,
  ariaLabel: PropTypes.string.isRequired,
  testIdPrefix: PropTypes.string.isRequired,
};

function ScopePill({ scope }) {
  const isPersonal = scope === "personal";
  return (
    <Chip
      size="small"
      variant="outlined"
      data-testid={`mcp-analytics-scope-pill-${isPersonal ? "personal" : "workspace"}`}
      label={isPersonal ? "Personal" : "Workspace"}
    />
  );
}

ScopePill.propTypes = { scope: PropTypes.string };

function ByConnectorTable({ apps, range, scope, callLog, onViewCallLogs }) {
  return (
    <TableContainer
      sx={{ overflowX: "auto" }}
      data-testid="mcp-analytics-top-apps"
    >
      <Table size="small" sx={{ minWidth: 720 }}>
        <TableHead>
          <TableRow>
            <TableCell>Connector</TableCell>
            <TableCell>Scope</TableCell>
            <TableCell align="right">Calls</TableCell>
            <TableCell sx={{ width: 150 }}>Success</TableCell>
            <TableCell align="right">p50</TableCell>
            <TableCell align="right">Guardrail blocks</TableCell>
            <TableCell align="right">Errors</TableCell>
            {callLog && <TableCell align="right">Call logs</TableCell>}
          </TableRow>
        </TableHead>
        <TableBody>
          {apps.length === 0 ? (
            <TableRow>
              <TableCell colSpan={callLog ? 8 : 7}>
                <Typography
                  typography="s2"
                  color="text.secondary"
                  sx={{ py: 2 }}
                >
                  No connector calls in this range and scope.
                </Typography>
              </TableCell>
            </TableRow>
          ) : (
            apps.map((app) => {
              const id = app.connector_id || app.id;
              const name = app.name || app.connector_name || id;
              const target = { connectorId: id, range, scope };
              const href = buildMcpCallLogsHref(target);
              return (
                <TableRow
                  key={id}
                  hover
                  data-testid={`mcp-analytics-app-row-${id}`}
                >
                  <TableCell>
                    <Box
                      sx={{
                        display: "flex",
                        alignItems: "center",
                        gap: 1.25,
                        minWidth: 0,
                      }}
                    >
                      <AppLogo app={{ id, name }} size={24} />
                      <Box sx={{ minWidth: 0 }}>
                        <Typography typography="s2" noWrap>
                          {name}
                        </Typography>
                        {app.top_tool && (
                          <Typography
                            typography="s3"
                            color="text.secondary"
                            noWrap
                          >
                            {app.top_tool}
                          </Typography>
                        )}
                      </Box>
                    </Box>
                  </TableCell>
                  <TableCell>
                    <ScopePill scope={app.scope} />
                  </TableCell>
                  <TableCell align="right" sx={NUM}>
                    {formatCompactNumber(app.calls)}
                  </TableCell>
                  <TableCell>
                    <Box sx={{ display: "flex", alignItems: "center", gap: 1 }}>
                      <LinearProgress
                        variant="determinate"
                        value={Math.min(
                          100,
                          Math.max(0, Number(app.success_rate) || 0),
                        )}
                        color={
                          Number(app.success_rate) >= 99 ? "success" : "warning"
                        }
                        sx={{ flex: 1, height: 6, borderRadius: 99 }}
                      />
                      <Typography typography="s3" sx={NUM}>
                        {Number(app.success_rate || 0).toFixed(1)}%
                      </Typography>
                    </Box>
                  </TableCell>
                  <TableCell align="right" sx={NUM}>
                    {Math.round(Number(app.p50_latency_ms || 0))} ms
                  </TableCell>
                  <TableCell align="right" sx={NUM}>
                    {Number(app.guardrail_blocks || 0).toLocaleString()}
                  </TableCell>
                  <TableCell align="right" sx={NUM}>
                    {Number(app.errors || 0).toLocaleString()}
                  </TableCell>
                  {callLog && (
                    <TableCell align="right">
                      <PageLink
                        to={href}
                        onClick={(event) => {
                          if (onViewCallLogs) {
                            event.preventDefault();
                            onViewCallLogs(target);
                          }
                        }}
                        data-testid={`mcp-analytics-view-logs-connector-${id}`}
                      >
                        View call logs
                      </PageLink>
                    </TableCell>
                  )}
                </TableRow>
              );
            })
          )}
        </TableBody>
      </Table>
    </TableContainer>
  );
}

ByConnectorTable.propTypes = {
  apps: PropTypes.arrayOf(PropTypes.object).isRequired,
  range: PropTypes.string,
  scope: PropTypes.string,
  callLog: PropTypes.bool,
  onViewCallLogs: PropTypes.func,
};

function ActorAttributionTable({
  rows,
  kind,
  connectorId,
  range,
  scope,
  callLog,
  onViewCallLogs,
}) {
  const labelHeader = kind === "user" ? "User" : "API key";

  return (
    <TableContainer
      sx={{ overflowX: "auto" }}
      data-testid={`mcp-analytics-table-${kind}`}
    >
      <Table size="small" sx={{ minWidth: 720 }}>
        <TableHead>
          <TableRow>
            <TableCell>{labelHeader}</TableCell>
            <TableCell align="right">Calls</TableCell>
            <TableCell align="right">Success rate</TableCell>
            <TableCell align="right">Errors</TableCell>
            <TableCell align="right">Guardrail blocks</TableCell>
            <TableCell>Top connector / tool</TableCell>
            <TableCell>Last called</TableCell>
            {callLog && <TableCell align="right">Call logs</TableCell>}
          </TableRow>
        </TableHead>
        <TableBody>
          {rows.length === 0 ? (
            <TableRow>
              <TableCell colSpan={callLog ? 8 : 7}>
                <Typography
                  typography="s2"
                  color="text.secondary"
                  sx={{ py: 2 }}
                >
                  No attributed calls in this window.
                </Typography>
              </TableCell>
            </TableRow>
          ) : (
            rows.map((row, idx) => {
              const id =
                kind === "user"
                  ? row.user_id || row.id || String(idx)
                  : row.api_key_id || row.id || String(idx);
              const primaryLabel =
                kind === "user"
                  ? row.display_name ||
                    row.user_label ||
                    row.email ||
                    row.user_email ||
                    row.user_id ||
                    "Unknown user"
                  : row.key_name ||
                    row.api_key_name ||
                    row.key_label ||
                    row.api_key_id ||
                    "Unknown key";
              const userEmail = row.email || row.user_email;
              const secondaryLabel =
                kind === "user"
                  ? userEmail && userEmail !== primaryLabel
                    ? userEmail
                    : row.user_id
                  : row.key_prefix || row.api_key_id;

              const filterTarget = {
                connectorId: connectorId || row.top_connector_id || undefined,
                userId: kind === "user" ? row.user_id || row.id : undefined,
                apiKeyId:
                  kind === "api_key" ? row.api_key_id || row.id : undefined,
                range,
                scope,
              };
              const href = buildMcpCallLogsHref(filterTarget);

              return (
                <TableRow
                  key={id}
                  hover
                  data-testid={`mcp-analytics-row-${kind}-${id}`}
                >
                  <TableCell>
                    <Box sx={{ minWidth: 0 }}>
                      <Typography typography="s2" noWrap>
                        {primaryLabel}
                      </Typography>
                      {secondaryLabel && (
                        <Typography
                          typography="s3"
                          color="text.secondary"
                          noWrap
                        >
                          {secondaryLabel}
                        </Typography>
                      )}
                    </Box>
                  </TableCell>
                  <TableCell align="right" sx={NUM}>
                    {formatCompactNumber(row.calls ?? row.total_calls ?? 0)}
                  </TableCell>
                  <TableCell align="right" sx={NUM}>
                    {Number(row.success_rate ?? 0).toFixed(1)}%
                  </TableCell>
                  <TableCell align="right" sx={NUM}>
                    {Number(
                      row.errors ?? row.error_count ?? 0,
                    ).toLocaleString()}
                  </TableCell>
                  <TableCell align="right" sx={NUM}>
                    {Number(row.guardrail_blocks ?? 0).toLocaleString()}
                  </TableCell>
                  <TableCell>
                    <Typography typography="s2" color="text.secondary" noWrap>
                      {[row.top_connector || row.top_connector_id, row.top_tool]
                        .filter(Boolean)
                        .join(" · ") || "—"}
                    </Typography>
                  </TableCell>
                  <TableCell sx={NUM}>
                    <Typography typography="s3" color="text.secondary" noWrap>
                      {formatTimestamp(row.last_called_at || row.last_used_at)}
                    </Typography>
                  </TableCell>
                  {callLog && (
                    <TableCell align="right">
                      <PageLink
                        to={href}
                        onClick={(event) => {
                          if (onViewCallLogs) {
                            event.preventDefault();
                            onViewCallLogs(filterTarget);
                          }
                        }}
                        data-testid={`mcp-analytics-view-logs-${kind}-${id}`}
                      >
                        View call logs
                      </PageLink>
                    </TableCell>
                  )}
                </TableRow>
              );
            })
          )}
        </TableBody>
      </Table>
    </TableContainer>
  );
}

ActorAttributionTable.propTypes = {
  rows: PropTypes.arrayOf(PropTypes.object).isRequired,
  kind: PropTypes.oneOf(["user", "api_key"]).isRequired,
  connectorId: PropTypes.string,
  range: PropTypes.string,
  scope: PropTypes.string,
  callLog: PropTypes.bool,
  onViewCallLogs: PropTypes.func,
};

function RecentCallsTable({ calls, range, scope, callLog, onViewCallLogs }) {
  return (
    <TableContainer
      sx={{ overflowX: "auto" }}
      data-testid="mcp-analytics-table-recent"
    >
      <Table size="small" sx={{ minWidth: 720 }}>
        <TableHead>
          <TableRow>
            <TableCell>Time</TableCell>
            <TableCell>Connector</TableCell>
            <TableCell>Tool</TableCell>
            <TableCell>User / key</TableCell>
            <TableCell>Outcome</TableCell>
            <TableCell align="right">Latency</TableCell>
            {callLog && <TableCell align="right">Call logs</TableCell>}
          </TableRow>
        </TableHead>
        <TableBody>
          {calls.length === 0 ? (
            <TableRow>
              <TableCell colSpan={callLog ? 7 : 6}>
                <Typography
                  typography="s2"
                  color="text.secondary"
                  sx={{ py: 2 }}
                >
                  No recent tool calls in this window.
                </Typography>
              </TableCell>
            </TableRow>
          ) : (
            calls.map((call, idx) => {
              const id = call.id || String(idx);
              const callStatus = call.outcome || call.status || "unknown";
              const isOk = callStatus === "success" || callStatus === "ok";
              const failedTone =
                callStatus === HELD_FOR_APPROVAL.value
                  ? HELD_FOR_APPROVAL.tone
                  : "error";
              const target = {
                connectorId: call.connector_id || call.server_id || undefined,
                callId: call.id || undefined,
                range,
                scope,
              };
              const href = buildMcpCallLogsHref(target);
              return (
                <TableRow
                  key={id}
                  hover
                  data-testid={`mcp-analytics-recent-row-${id}`}
                >
                  <TableCell sx={NUM}>
                    <Typography typography="s3" color="text.secondary" noWrap>
                      {formatTimestamp(
                        call.called_at || call.created_at || call.timestamp,
                      )}
                    </Typography>
                  </TableCell>
                  <TableCell>
                    <Typography typography="s2" noWrap>
                      {call.connector_name ||
                        call.connector_id ||
                        call.server_id ||
                        "—"}
                    </Typography>
                  </TableCell>
                  <TableCell>
                    <Typography typography="s2" noWrap>
                      {call.tool || call.tool_name || call.upstream_tool || "—"}
                    </Typography>
                  </TableCell>
                  <TableCell>
                    <Typography typography="s3" color="text.secondary" noWrap>
                      {[
                        call.user_label || call.user_email || call.user_id,
                        call.api_key_name || call.api_key_id,
                      ]
                        .filter(Boolean)
                        .join(" · ") || "—"}
                    </Typography>
                  </TableCell>
                  <TableCell>
                    <GatewayStatusChip
                      tone={isOk ? "healthy" : failedTone}
                      label={
                        isOk
                          ? "Success"
                          : callStatus.charAt(0).toUpperCase() +
                            callStatus.slice(1).replace(/_/g, " ")
                      }
                    />
                  </TableCell>
                  <TableCell align="right" sx={NUM}>
                    {call.latency_ms != null
                      ? `${Math.round(Number(call.latency_ms))} ms`
                      : "—"}
                  </TableCell>
                  {callLog && (
                    <TableCell align="right">
                      <PageLink
                        to={href}
                        onClick={(event) => {
                          if (onViewCallLogs) {
                            event.preventDefault();
                            onViewCallLogs(target);
                          }
                        }}
                        data-testid={`mcp-analytics-recent-view-${id}`}
                      >
                        View call logs
                      </PageLink>
                    </TableCell>
                  )}
                </TableRow>
              );
            })
          )}
        </TableBody>
      </Table>
    </TableContainer>
  );
}

RecentCallsTable.propTypes = {
  calls: PropTypes.arrayOf(PropTypes.object).isRequired,
  range: PropTypes.string,
  scope: PropTypes.string,
  callLog: PropTypes.bool,
  onViewCallLogs: PropTypes.func,
};

export default function McpAnalyticsDashboard({
  gatewayId,
  connectorId: connectorIdProp,
  onConnectorChange,
  onViewCallLogs,
}) {
  const [searchParams, setSearchParams] = useSearchParams();
  // The deployment can have the Call log off; then no link may lead to it.
  const { explorer: callLog } = useMCPToolCallFeatures(gatewayId);
  const { canEdit: readsAllCalls } = useGatewayAdmin();
  const validRangeIds = useMemo(
    () => new Set(MCP_ANALYTICS_RANGES.map((r) => r.id)),
    [],
  );
  const validScopeIds = useMemo(
    () => new Set(MCP_ANALYTICS_SCOPES.map((s) => s.id)),
    [],
  );
  const validBreakdowns = useMemo(
    () => new Set(["connector", "user", "api_key", "recent"]),
    [],
  );

  const readRange = (sp) => {
    const v = sp.get("range");
    return v && validRangeIds.has(v) ? v : "7d";
  };
  const readScope = (sp) => {
    const v = sp.get("scope");
    return v && validScopeIds.has(v) ? v : "all";
  };
  const readBreakdown = (sp) => {
    const v = sp.get("breakdown");
    return v && validBreakdowns.has(v) ? v : "connector";
  };

  const [range, setRangeState] = useState(() => readRange(searchParams));
  const [scope, setScopeState] = useState(() => readScope(searchParams));
  const [subTab, setSubTabState] = useState(() => readBreakdown(searchParams));

  const setRange = (nextRange) => {
    const resolved = validRangeIds.has(nextRange) ? nextRange : "7d";
    setRangeState(resolved);
    setSearchParams(
      (prev) => {
        const next = new URLSearchParams(prev);
        if (resolved && resolved !== "7d") next.set("range", resolved);
        else next.delete("range");
        return next;
      },
      { replace: true },
    );
  };

  const setScope = (nextScope) => {
    const resolved = validScopeIds.has(nextScope) ? nextScope : "all";
    setScopeState(resolved);
    setSearchParams(
      (prev) => {
        const next = new URLSearchParams(prev);
        if (resolved && resolved !== "all") next.set("scope", resolved);
        else next.delete("scope");
        return next;
      },
      { replace: true },
    );
  };

  const setSubTab = (nextTab) => {
    const resolved = validBreakdowns.has(nextTab) ? nextTab : "connector";
    setSubTabState(resolved);
    setSearchParams(
      (prev) => {
        const next = new URLSearchParams(prev);
        if (resolved && resolved !== "connector")
          next.set("breakdown", resolved);
        else next.delete("breakdown");
        return next;
      },
      { replace: true },
    );
  };

  const connectorId =
    connectorIdProp !== undefined
      ? connectorIdProp
      : searchParams.get("connector_id") || "";

  const handleConnectorChange = (nextId) => {
    if (onConnectorChange) {
      onConnectorChange(nextId);
      return;
    }
    setSearchParams(
      (prev) => {
        const next = new URLSearchParams(prev);
        if (nextId) next.set("connector_id", nextId);
        else next.delete("connector_id");
        return next;
      },
      { replace: true },
    );
  };

  const { data, isLoading, isError, error, isFetching, refetch } =
    useMcpAnalytics(gatewayId, { range, scope, connectorId });
  const { data: allAppsData } = useMcpAnalytics(gatewayId, {
    range,
    scope,
    connectorId: "",
  });

  const connectorOptions = useMemo(() => {
    const map = new Map();
    for (const app of allAppsData?.apps || data?.apps || []) {
      const id = String(app.connector_id || app.id || "");
      if (id) map.set(id, { id, name: app.name || app.connector_name || id });
    }
    if (connectorId && !map.has(connectorId)) {
      map.set(connectorId, { id: connectorId, name: connectorId });
    }
    return Array.from(map.values());
  }, [allAppsData?.apps, data?.apps, connectorId]);

  const isEmpty =
    !isLoading &&
    !isError &&
    (data?.summary?.total_calls ?? 0) === 0 &&
    (data?.apps?.length ?? 0) === 0 &&
    (data?.by_user?.length ?? 0) === 0 &&
    (data?.by_api_key?.length ?? 0) === 0 &&
    (data?.recent_calls?.length ?? 0) === 0;

  return (
    <Box
      data-testid="mcp-analytics-dashboard"
      sx={{ display: "flex", flexDirection: "column", gap: 2, minWidth: 0 }}
    >
      <Stack
        direction={{ xs: "column", md: "row" }}
        alignItems={{ xs: "stretch", md: "center" }}
        justifyContent="space-between"
        spacing={1.25}
      >
        <Stack
          direction="row"
          spacing={1}
          alignItems="center"
          flexWrap="wrap"
          useFlexGap
        >
          <SegmentedPills
            ariaLabel="Analytics time range"
            testIdPrefix="mcp-analytics-range"
            items={MCP_ANALYTICS_RANGES}
            value={range}
            onChange={setRange}
          />
          <SegmentedPills
            ariaLabel="Analytics connection scope"
            testIdPrefix="mcp-analytics-scope"
            items={MCP_ANALYTICS_SCOPES}
            value={scope}
            onChange={setScope}
          />
          <TextField
            select
            size="small"
            value={connectorId}
            onChange={(e) => handleConnectorChange(e.target.value)}
            SelectProps={{ displayEmpty: true }}
            inputProps={{
              "aria-label": "Filter by connector",
              "data-testid": "mcp-analytics-connector-select",
            }}
            sx={{ minWidth: 190 }}
          >
            <MenuItem value="">All connectors</MenuItem>
            {connectorOptions.map((opt) => (
              <MenuItem key={opt.id} value={opt.id}>
                {opt.name}
              </MenuItem>
            ))}
          </TextField>
        </Stack>

        <Stack
          direction="row"
          spacing={1}
          alignItems="center"
          flexWrap="wrap"
          useFlexGap
        >
          <Button
            size="small"
            variant="outlined"
            startIcon={<Iconify icon="solar:refresh-linear" width={14} />}
            disabled={isFetching}
            onClick={() => refetch()}
            data-testid="mcp-analytics-refresh-btn"
          >
            Refresh
          </Button>
          {callLog && (
            <Button
              size="small"
              variant="outlined"
              component={RouterLink}
              href={buildMcpCallLogsHref({
                connectorId: connectorId || undefined,
                range,
                scope,
              })}
              onClick={(event) => {
                if (onViewCallLogs) {
                  event.preventDefault();
                  onViewCallLogs({
                    connectorId: connectorId || undefined,
                    range,
                    scope,
                  });
                }
              }}
              data-testid="mcp-analytics-open-call-log-btn"
            >
              Open call log
            </Button>
          )}
        </Stack>
      </Stack>

      {isError && (
        <Alert
          severity="warning"
          data-testid="mcp-analytics-error"
          action={
            <Button
              variant="outlined"
              size="small"
              color="inherit"
              onClick={() => refetch()}
              data-testid="mcp-analytics-retry-btn"
            >
              Try again
            </Button>
          }
        >
          {error?.code === READ_TIMEOUT_CODE
            ? error.detail
            : "MCP analytics could not be loaded. Check your gateway connection and try again."}
        </Alert>
      )}

      {isLoading ? (
        <Box
          data-testid="mcp-analytics-loading"
          sx={{ display: "flex", flexDirection: "column", gap: 1.5 }}
        >
          <Skeleton variant="rounded" height={96} />
          <Skeleton variant="rounded" height={240} />
        </Box>
      ) : !isError && data ? (
        <>
          <McpAnalyticsKpiStrip summary={data.summary} />

          {Array.isArray(data.buckets) && data.buckets.length > 0 && (
            <McpAnalyticsTrendChart buckets={data.buckets} />
          )}

          {isEmpty ? (
            <Box data-testid="mcp-analytics-empty">
              <GatewayEmptyState
                icon="mcp"
                title="No MCP tool calls in this window"
                description={
                  readsAllCalls
                    ? connectorId
                      ? "No tool calls have been recorded for this connector in the selected range."
                      : "Tool calls routed through your connected apps and MCP servers will appear here with per-user and per-API-key attribution."
                    : `No tool call is recorded for you in the selected range. ${OWN_CALLS_ONLY}`
                }
                actionLabel={connectorId ? "Show all connectors" : undefined}
                onAction={
                  connectorId ? () => handleConnectorChange("") : undefined
                }
              />
            </Box>
          ) : (
            <Box
              sx={{
                borderRadius: 1,
                border: "1px solid",
                borderColor: "divider",
                bgcolor: "background.paper",
                overflow: "hidden",
              }}
            >
              <Box sx={{ px: 1.5 }}>
                <CustomTabs
                  value={subTab}
                  onChange={(_, next) => setSubTab(next)}
                  data-testid="mcp-analytics-subtabs"
                >
                  <Tab
                    value="connector"
                    label={`By connector (${data.apps?.length ?? 0})`}
                    data-testid="mcp-analytics-subtab-connector"
                  />
                  <Tab
                    value="user"
                    label={`By user (${data.by_user?.length ?? 0})`}
                    data-testid="mcp-analytics-subtab-user"
                  />
                  <Tab
                    value="api_key"
                    label={`By API key (${data.by_api_key?.length ?? 0})`}
                    data-testid="mcp-analytics-subtab-api_key"
                  />
                  <Tab
                    value="recent"
                    label={`Recent calls (${data.recent_calls?.length ?? 0})`}
                    data-testid="mcp-analytics-subtab-recent"
                  />
                </CustomTabs>
              </Box>

              {subTab === "connector" && (
                <ByConnectorTable
                  apps={data.apps || []}
                  range={range}
                  scope={scope}
                  callLog={callLog}
                  onViewCallLogs={onViewCallLogs}
                />
              )}
              {subTab === "user" && (
                <ActorAttributionTable
                  kind="user"
                  rows={data.by_user || []}
                  connectorId={connectorId}
                  range={range}
                  scope={scope}
                  callLog={callLog}
                  onViewCallLogs={onViewCallLogs}
                />
              )}
              {subTab === "api_key" && (
                <ActorAttributionTable
                  kind="api_key"
                  rows={data.by_api_key || []}
                  connectorId={connectorId}
                  range={range}
                  scope={scope}
                  callLog={callLog}
                  onViewCallLogs={onViewCallLogs}
                />
              )}
              {subTab === "recent" && (
                <RecentCallsTable
                  calls={data.recent_calls || []}
                  range={range}
                  scope={scope}
                  callLog={callLog}
                  onViewCallLogs={onViewCallLogs}
                />
              )}
            </Box>
          )}
        </>
      ) : null}
    </Box>
  );
}

McpAnalyticsDashboard.propTypes = {
  gatewayId: PropTypes.string,
  connectorId: PropTypes.string,
  onConnectorChange: PropTypes.func,
  onViewCallLogs: PropTypes.func,
};
