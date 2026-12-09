import React, { useState } from "react";
import PropTypes from "prop-types";
import Alert from "@mui/material/Alert";
import Box from "@mui/material/Box";
import ButtonBase from "@mui/material/ButtonBase";
import LinearProgress from "@mui/material/LinearProgress";
import Skeleton from "@mui/material/Skeleton";
import Table from "@mui/material/Table";
import TableBody from "@mui/material/TableBody";
import TableCell from "@mui/material/TableCell";
import TableContainer from "@mui/material/TableContainer";
import TableHead from "@mui/material/TableHead";
import TableRow from "@mui/material/TableRow";
import Typography from "@mui/material/Typography";
import { alpha, useTheme } from "@mui/material/styles";

import AppLogo from "../../connectors/components/AppLogo";
import McpAnalyticsKpiStrip from "./McpAnalyticsKpiStrip";
import McpAnalyticsTrendChart from "./McpAnalyticsTrendChart";
import {
  MCP_ANALYTICS_RANGES,
  MCP_ANALYTICS_SCOPES,
  formatCompactNumber,
  useMcpAnalytics,
} from "./mcpAnalyticsData";

function SegmentedPills({ items, value, onChange, ariaLabel, testIdPrefix }) {
  const theme = useTheme();
  const isDark = theme.palette.mode === "dark";
  return (
    <Box
      role="radiogroup"
      aria-label={ariaLabel}
      sx={{
        display: "inline-flex",
        gap: 0.5,
        p: 0.45,
        borderRadius: 1.25,
        border: "1px solid",
        borderColor: "divider",
        bgcolor: isDark
          ? alpha(theme.palette.common.white, 0.025)
          : alpha(theme.palette.grey[500], 0.055),
      }}
    >
      {items.map((item) => {
        const active = item.id === value;
        return (
          <ButtonBase
            key={item.id}
            role="radio"
            aria-checked={active}
            data-testid={`${testIdPrefix}-${item.id}`}
            onClick={() => onChange(item.id)}
            sx={{
              px: 1.25,
              py: 0.5,
              borderRadius: 1,
              fontSize: 12.5,
              fontWeight: active ? 600 : 500,
              color: active ? "text.primary" : "text.secondary",
              bgcolor: active ? "background.paper" : "transparent",
              boxShadow: active
                ? isDark
                  ? "0 1px 3px rgba(0,0,0,0.45)"
                  : "0 1px 3px rgba(15,23,42,0.08)"
                : "none",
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
  const theme = useTheme();
  const isPersonal = scope === "personal";
  const accent = isPersonal ? theme.palette.primary.main : theme.palette.info.main;
  return (
    <Box
      component="span"
      data-testid={`mcp-analytics-scope-pill-${isPersonal ? "personal" : "workspace"}`}
      sx={{
        px: 0.85,
        py: 0.2,
        borderRadius: 99,
        fontSize: 11,
        fontWeight: 600,
        whiteSpace: "nowrap",
        border: "1px solid",
        borderColor: alpha(accent, 0.3),
        bgcolor: alpha(accent, 0.08),
        color: accent,
      }}
    >
      {isPersonal ? "Personal" : "Workspace"}
    </Box>
  );
}

ScopePill.propTypes = { scope: PropTypes.string };

const NUM = { fontVariantNumeric: "tabular-nums", whiteSpace: "nowrap" };

function TopAppsTable({ apps }) {
  return (
    <Box
      data-testid="mcp-analytics-top-apps"
      sx={{
        borderRadius: 1.5,
        border: "1px solid",
        borderColor: "divider",
        bgcolor: "background.paper",
        minWidth: 0,
        overflow: "hidden",
      }}
    >
      <Box sx={{ px: 2, py: 1.5, borderBottom: "1px solid", borderColor: "divider" }}>
        <Typography typography="s1" fontWeight={600} color="text.primary">
          Top Apps &amp; Tools
        </Typography>
      </Box>
      <TableContainer sx={{ overflowX: "auto" }}>
        <Table size="small" sx={{ minWidth: 680 }}>
          <TableHead>
            <TableRow>
              <TableCell>App</TableCell>
              <TableCell>Scope</TableCell>
              <TableCell align="right">Calls</TableCell>
              <TableCell sx={{ width: 160 }}>Success</TableCell>
              <TableCell align="right">p50</TableCell>
              <TableCell align="right">Guardrail blocks</TableCell>
              <TableCell align="right">Errors</TableCell>
            </TableRow>
          </TableHead>
          <TableBody>
            {apps.length === 0 && (
              <TableRow>
                <TableCell colSpan={7}>
                  <Typography typography="s2" color="text.secondary" sx={{ py: 2 }}>
                    No tool calls in this range and scope.
                  </Typography>
                </TableCell>
              </TableRow>
            )}
            {apps.map((app) => (
              <TableRow key={app.id} data-testid={`mcp-analytics-app-row-${app.id}`}>
                <TableCell>
                  <Box sx={{ display: "flex", alignItems: "center", gap: 1.25, minWidth: 0 }}>
                    <AppLogo app={{ id: app.id, name: app.name }} size={24} />
                    <Box sx={{ minWidth: 0 }}>
                      <Typography typography="s2" fontWeight={600} noWrap>
                        {app.name}
                      </Typography>
                      {app.top_tool && (
                        <Typography typography="s3" color="text.secondary" noWrap>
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
                      value={Math.min(100, Math.max(0, Number(app.success_rate) || 0))}
                      color={app.success_rate >= 99 ? "success" : "warning"}
                      sx={{ flex: 1, height: 6, borderRadius: 99 }}
                    />
                    <Typography typography="s3" sx={NUM}>
                      {Number(app.success_rate || 0).toFixed(1)}%
                    </Typography>
                  </Box>
                </TableCell>
                <TableCell align="right" sx={NUM}>
                  {app.p50_latency_ms} ms
                </TableCell>
                <TableCell align="right" sx={NUM}>
                  {Number(app.guardrail_blocks || 0).toLocaleString()}
                </TableCell>
                <TableCell align="right" sx={NUM}>
                  {Number(app.errors || 0).toLocaleString()}
                </TableCell>
              </TableRow>
            ))}
          </TableBody>
        </Table>
      </TableContainer>
    </Box>
  );
}

TopAppsTable.propTypes = { apps: PropTypes.arrayOf(PropTypes.object).isRequired };

function TopClients({ clients }) {
  return (
    <Box
      data-testid="mcp-analytics-top-clients"
      sx={{
        p: 2,
        borderRadius: 1.5,
        border: "1px solid",
        borderColor: "divider",
        bgcolor: "background.paper",
        display: "flex",
        flexDirection: "column",
        gap: 1.5,
        minWidth: 0,
      }}
    >
      <Typography typography="s1" fontWeight={600} color="text.primary">
        Top Calling Clients
      </Typography>
      {clients.map((client) => (
        <Box key={client.id} data-testid={`mcp-analytics-client-${client.id}`}>
          <Box sx={{ display: "flex", justifyContent: "space-between", gap: 1, mb: 0.5 }}>
            <Typography typography="s2" fontWeight={500} noWrap>
              {client.name}
            </Typography>
            <Typography typography="s3" color="text.secondary" sx={NUM}>
              {formatCompactNumber(client.calls)} · {client.share_pct}%
            </Typography>
          </Box>
          <LinearProgress
            variant="determinate"
            value={Math.min(100, Math.max(0, Number(client.share_pct) || 0))}
            sx={{ height: 6, borderRadius: 99 }}
          />
        </Box>
      ))}
    </Box>
  );
}

TopClients.propTypes = { clients: PropTypes.arrayOf(PropTypes.object).isRequired };

export default function McpAnalyticsDashboard({ gatewayId }) {
  const [range, setRange] = useState("7d");
  const [scope, setScope] = useState("all");
  const { data, isLoading } = useMcpAnalytics(gatewayId, { range, scope });

  return (
    <Box
      data-testid="mcp-analytics-dashboard"
      sx={{ display: "flex", flexDirection: "column", gap: 2, minWidth: 0 }}
    >
      <Box
        sx={{
          display: "flex",
          alignItems: "center",
          justifyContent: "space-between",
          flexWrap: "wrap",
          gap: 1,
        }}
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
      </Box>

      {data?.source === "preview" && (
        <Alert severity="info" variant="outlined" data-testid="mcp-analytics-preview-notice">
          Showing sample analytics: this gateway has not reported MCP analytics yet.
        </Alert>
      )}

      {isLoading || !data ? (
        <Box sx={{ display: "flex", flexDirection: "column", gap: 1.5 }}>
          <Skeleton variant="rounded" height={96} />
          <Skeleton variant="rounded" height={280} />
        </Box>
      ) : (
        <>
          <McpAnalyticsKpiStrip summary={data.summary} />
          <McpAnalyticsTrendChart buckets={data.buckets || []} />
          <Box
            sx={{
              display: "grid",
              gridTemplateColumns: { xs: "minmax(0, 1fr)", lg: "minmax(0, 2.4fr) minmax(0, 1fr)" },
              gap: 1.5,
              minWidth: 0,
            }}
          >
            <TopAppsTable apps={data.top_apps || []} />
            <TopClients clients={data.top_clients || []} />
          </Box>
        </>
      )}
    </Box>
  );
}

McpAnalyticsDashboard.propTypes = {
  gatewayId: PropTypes.string,
};
