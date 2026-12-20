import React, { useMemo, useState } from "react";
import PropTypes from "prop-types";
import Alert from "@mui/material/Alert";
import Box from "@mui/material/Box";
import Button from "@mui/material/Button";
import ButtonBase from "@mui/material/ButtonBase";
import Chip from "@mui/material/Chip";
import Link from "@mui/material/Link";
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
import { alpha, useTheme } from "@mui/material/styles";

import { RouterLink } from "src/routes/components";
import Iconify from "src/components/iconify";
import {
  ACCOUNT_POOL_ANALYTICS_RANGES,
  ACCOUNT_POOL_ANALYTICS_SCOPES,
  buildGatewayLogsHref,
  useAccountPoolAnalytics,
} from "./hooks/useAccountPoolAnalytics";
import { extractPoolError, useAccountPools } from "./hooks/useAccountPools";

const NUM_SX = { fontVariantNumeric: "tabular-nums", whiteSpace: "nowrap" };

function formatCompact(value) {
  const n = Number(value || 0);
  if (n >= 1_000_000) return `${(n / 1_000_000).toFixed(2)}M`;
  if (n >= 10_000) return `${(n / 1_000).toFixed(1)}K`;
  return n.toLocaleString();
}

function formatUsd(value) {
  const n = Number(value || 0);
  if (n > 0 && n < 0.01) return `$${n.toFixed(4)}`;
  return `$${n.toLocaleString(undefined, {
    minimumFractionDigits: 2,
    maximumFractionDigits: 2,
  })}`;
}

function formatPercent(value) {
  const n = Number(value || 0);
  return `${n.toFixed(1)}%`;
}

function formatLastUsed(value) {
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

function SegmentedControl({ items, value, onChange, ariaLabel, testIdPrefix }) {
  const theme = useTheme();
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
        bgcolor: alpha(theme.palette.text.primary, 0.03),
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
              borderRadius: 0.75,
              typography: "s2",
              fontWeight: active ? 600 : 400,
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

SegmentedControl.propTypes = {
  items: PropTypes.arrayOf(
    PropTypes.shape({ id: PropTypes.string, label: PropTypes.string }),
  ).isRequired,
  value: PropTypes.string.isRequired,
  onChange: PropTypes.func.isRequired,
  ariaLabel: PropTypes.string.isRequired,
  testIdPrefix: PropTypes.string.isRequired,
};

function KpiCard({ label, value, detail, testId }) {
  return (
    <Box
      data-testid={testId}
      sx={{
        p: 2,
        borderRadius: 1,
        border: "1px solid",
        borderColor: "divider",
        bgcolor: "background.paper",
        display: "flex",
        flexDirection: "column",
        gap: 0.5,
        minWidth: 0,
      }}
    >
      <Typography typography="s3" color="text.secondary" fontWeight={500}>
        {label}
      </Typography>
      <Typography
        variant="h5"
        color="text.primary"
        fontWeight={600}
        sx={NUM_SX}
      >
        {value}
      </Typography>
      <Typography typography="s3" color="text.secondary" sx={NUM_SX}>
        {detail}
      </Typography>
    </Box>
  );
}

KpiCard.propTypes = {
  label: PropTypes.string.isRequired,
  value: PropTypes.string.isRequired,
  detail: PropTypes.string.isRequired,
  testId: PropTypes.string,
};

// The account filter a user or API key row's View Logs carries: the chosen
// account, else every account the row routed through, else every account in
// the window (All Accounts). Never only the row's top account, which would
// hide its requests on the other accounts.
function aggregateAccountFilter(row, selectedAccountId, allAccountIdsCsv) {
  if (selectedAccountId) return selectedAccountId;
  if (Array.isArray(row?.account_pool_ids) && row.account_pool_ids.length > 0) {
    return row.account_pool_ids.filter(Boolean).join(",");
  }
  return allAccountIdsCsv;
}

function AttributionTable({ rows, kind, selectedAccountId, allAccountIdsCsv }) {
  const labelHeader =
    kind === "user" ? "User" : kind === "api_key" ? "API Key" : "Account";
  const topHeader = kind === "account" ? "Top Model" : "Top Account / Model";

  return (
    <TableContainer sx={{ overflowX: "auto" }}>
      <Table size="small" data-testid={`account-analytics-table-${kind}`}>
        <TableHead>
          <TableRow>
            <TableCell>{labelHeader}</TableCell>
            <TableCell align="right">Requests</TableCell>
            <TableCell align="right">Tokens (Cached %)</TableCell>
            <TableCell align="right">Cost</TableCell>
            <TableCell align="right">Errors</TableCell>
            <TableCell>{topHeader}</TableCell>
            <TableCell>Last Used</TableCell>
            <TableCell align="right">Logs</TableCell>
          </TableRow>
        </TableHead>
        <TableBody>
          {rows.length === 0 ? (
            <TableRow>
              <TableCell colSpan={8}>
                <Typography
                  typography="s2"
                  color="text.secondary"
                  sx={{ py: 2 }}
                >
                  No attributed requests in this window.
                </Typography>
              </TableCell>
            </TableRow>
          ) : (
            rows.map((row, idx) => {
              const rowId =
                kind === "user"
                  ? row.user_id || row.id || String(idx)
                  : kind === "api_key"
                    ? row.api_key_id || row.id || String(idx)
                    : row.account_pool_id || row.id || String(idx);
              const primaryLabel =
                kind === "user"
                  ? row.display_name ||
                    row.user_label ||
                    row.email ||
                    row.user_email ||
                    (row.user_id === "unattributed"
                      ? "Unattributed"
                      : "Workspace member")
                  : kind === "api_key"
                    ? row.key_name ||
                      row.api_key_name ||
                      row.key_label ||
                      row.key_prefix ||
                      (row.api_key_id === "unattributed"
                        ? "Unattributed"
                        : "API key")
                    : row.label || row.account_label || "Connected account";
              const userEmail = row.email || row.user_email;
              const secondaryLabel =
                kind === "user"
                  ? userEmail && userEmail !== primaryLabel
                    ? userEmail
                    : ""
                  : kind === "api_key"
                    ? row.key_prefix || ""
                    : [
                        row.provider,
                        row.scope === "workspace_pool"
                          ? "Team Shared"
                          : row.scope === "personal"
                            ? "Personal"
                            : row.scope,
                      ]
                        .filter(Boolean)
                        .join(" · ");

              const totalTokens = Number(row.tokens ?? row.total_tokens ?? 0);
              const cachedTokens = Number(row.cached_tokens ?? 0);
              const cachePct =
                row.cache_hit_rate != null
                  ? Number(row.cache_hit_rate)
                  : totalTokens > 0
                    ? (cachedTokens / totalTokens) * 100
                    : 0;
              const errors = Number(row.error_count ?? row.errors ?? 0);
              const reqs = Number(row.requests ?? row.total_requests ?? 0);
              const errorRate =
                row.error_rate != null
                  ? Number(row.error_rate)
                  : reqs > 0
                    ? (errors / reqs) * 100
                    : 0;
              const topDetail =
                kind === "account"
                  ? row.top_model || "—"
                  : [row.top_account_label || row.top_account, row.top_model]
                      .filter(Boolean)
                      .join(" · ") || "—";

              // Requests with no user or key have nothing to filter logs by.
              const unattributed =
                (kind === "user" && row.user_id === "unattributed") ||
                (kind === "api_key" && row.api_key_id === "unattributed");
              const logsHref = buildGatewayLogsHref({
                accountPoolId:
                  kind === "account"
                    ? row.account_pool_id || row.id
                    : aggregateAccountFilter(
                        row,
                        selectedAccountId,
                        allAccountIdsCsv,
                      ),
                userId: kind === "user" ? row.user_id || row.id : undefined,
                apiKeyId:
                  kind === "api_key" ? row.api_key_id || row.id : undefined,
              });

              return (
                <TableRow
                  key={rowId}
                  hover
                  data-testid={`account-analytics-row-${kind}-${rowId}`}
                >
                  <TableCell>
                    <Box sx={{ minWidth: 0 }}>
                      <Typography typography="s1" fontWeight={600} noWrap>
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
                  <TableCell align="right" sx={NUM_SX}>
                    {formatCompact(reqs)}
                  </TableCell>
                  <TableCell align="right" sx={NUM_SX}>
                    {formatCompact(totalTokens)} ({formatPercent(cachePct)})
                  </TableCell>
                  <TableCell align="right" sx={NUM_SX}>
                    {formatUsd(row.total_cost_usd ?? row.cost_usd ?? 0)}
                  </TableCell>
                  <TableCell align="right" sx={NUM_SX}>
                    {errors.toLocaleString()} ({formatPercent(errorRate)})
                  </TableCell>
                  <TableCell>
                    <Typography typography="s2" color="text.secondary" noWrap>
                      {topDetail}
                    </Typography>
                  </TableCell>
                  <TableCell sx={NUM_SX}>
                    <Typography typography="s3" color="text.secondary" noWrap>
                      {formatLastUsed(row.last_used_at || row.last_used)}
                    </Typography>
                  </TableCell>
                  <TableCell align="right">
                    {!unattributed && (
                      <Link
                        component={RouterLink}
                        href={logsHref}
                        data-testid={`account-analytics-view-logs-${kind}-${rowId}`}
                        underline="always"
                        typography="s2"
                      >
                        View Logs
                      </Link>
                    )}
                  </TableCell>
                </TableRow>
              );
            })
          )}
        </TableBody>
      </Table>
    </TableContainer>
  );
}

AttributionTable.propTypes = {
  rows: PropTypes.arrayOf(PropTypes.object).isRequired,
  kind: PropTypes.oneOf(["user", "api_key", "account"]).isRequired,
  selectedAccountId: PropTypes.string,
  allAccountIdsCsv: PropTypes.string,
};

function RecentLogsTable({ logs, selectedAccountId }) {
  return (
    <TableContainer sx={{ overflowX: "auto" }}>
      <Table size="small" data-testid="account-analytics-table-recent">
        <TableHead>
          <TableRow>
            <TableCell>Time</TableCell>
            <TableCell>Account</TableCell>
            <TableCell>Model</TableCell>
            <TableCell>User / Key</TableCell>
            <TableCell align="right">Tokens</TableCell>
            <TableCell align="right">Cost</TableCell>
            <TableCell align="right">Latency</TableCell>
            <TableCell>Status</TableCell>
            <TableCell align="right">Logs</TableCell>
          </TableRow>
        </TableHead>
        <TableBody>
          {logs.length === 0 ? (
            <TableRow>
              <TableCell colSpan={9}>
                <Typography
                  typography="s2"
                  color="text.secondary"
                  sx={{ py: 2 }}
                >
                  No recent requests in this window.
                </Typography>
              </TableCell>
            </TableRow>
          ) : (
            logs.map((entry, idx) => {
              const id = entry.id || entry.request_id || String(idx);
              const isError =
                Boolean(entry.is_error) ||
                (Number(entry.status_code) >= 400 &&
                  Number(entry.status_code) < 600);
              const logsHref = buildGatewayLogsHref({
                accountPoolId: entry.account_pool_id || selectedAccountId,
                logId: entry.id || undefined,
              });

              return (
                <TableRow
                  key={id}
                  hover
                  data-testid={`account-analytics-recent-row-${id}`}
                >
                  <TableCell sx={NUM_SX}>
                    <Typography typography="s3" color="text.secondary" noWrap>
                      {formatLastUsed(
                        entry.started_at || entry.created_at || entry.timestamp,
                      )}
                    </Typography>
                  </TableCell>
                  <TableCell>
                    <Typography typography="s1" fontWeight={500} noWrap>
                      {entry.account_label || "Connected account"}
                    </Typography>
                  </TableCell>
                  <TableCell>
                    <Typography typography="s2" noWrap>
                      {entry.model || "—"}
                    </Typography>
                  </TableCell>
                  <TableCell>
                    <Typography typography="s3" color="text.secondary" noWrap>
                      {[
                        entry.user_label ||
                          entry.user_email ||
                          (entry.user_id === "unattributed"
                            ? "Unattributed"
                            : entry.user_id
                              ? "Workspace member"
                              : null),
                        entry.api_key_name ||
                          (entry.api_key_id === "unattributed"
                            ? "Unattributed"
                            : entry.api_key_id
                              ? "API key"
                              : null),
                      ]
                        .filter(Boolean)
                        .join(" · ") || "—"}
                    </Typography>
                  </TableCell>
                  <TableCell align="right" sx={NUM_SX}>
                    {formatCompact(entry.total_tokens ?? 0)}
                  </TableCell>
                  <TableCell align="right" sx={NUM_SX}>
                    {formatUsd(entry.cost_usd ?? entry.total_cost_usd ?? 0)}
                  </TableCell>
                  <TableCell align="right" sx={NUM_SX}>
                    {entry.latency_ms != null
                      ? `${Math.round(Number(entry.latency_ms))} ms`
                      : "—"}
                  </TableCell>
                  <TableCell>
                    <Chip
                      size="small"
                      variant="outlined"
                      color={isError ? "error" : "success"}
                      label={
                        entry.status_code
                          ? String(entry.status_code)
                          : isError
                            ? "Error"
                            : "OK"
                      }
                    />
                  </TableCell>
                  <TableCell align="right">
                    <Link
                      component={RouterLink}
                      href={logsHref}
                      data-testid={`account-analytics-recent-view-${id}`}
                      underline="always"
                      typography="s2"
                    >
                      View Logs
                    </Link>
                  </TableCell>
                </TableRow>
              );
            })
          )}
        </TableBody>
      </Table>
    </TableContainer>
  );
}

RecentLogsTable.propTypes = {
  logs: PropTypes.arrayOf(PropTypes.object).isRequired,
  selectedAccountId: PropTypes.string,
};

export default function AccountPoolsAnalyticsTab({
  selectedAccountId = "",
  onSelectAccountId,
}) {
  const [range, setRange] = useState("7d");
  const [scope, setScope] = useState("all");
  const [subTab, setSubTab] = useState("user");

  const poolsQuery = useAccountPools();
  const analyticsQuery = useAccountPoolAnalytics({
    range,
    scope,
    accountPoolId: selectedAccountId,
  });

  const data = analyticsQuery.data;
  const summary = data?.summary;

  const accountOptions = useMemo(() => {
    const map = new Map();
    const poolAccounts = Array.isArray(poolsQuery.data?.accounts)
      ? poolsQuery.data.accounts
      : [];
    for (const acc of poolAccounts) {
      if (acc?.id) {
        map.set(String(acc.id), {
          id: String(acc.id),
          label: acc.label || acc.provider || "Connected account",
        });
      }
    }
    for (const row of data?.by_account || []) {
      const id = String(row.account_pool_id || row.id || "");
      if (id && !map.has(id)) {
        map.set(id, {
          id,
          label:
            row.label ||
            row.account_label ||
            row.provider ||
            "Connected account",
        });
      }
    }
    if (selectedAccountId && !map.has(selectedAccountId)) {
      map.set(selectedAccountId, {
        id: selectedAccountId,
        label: "Connected account",
      });
    }
    return Array.from(map.values());
  }, [poolsQuery.data, data?.by_account, selectedAccountId]);

  const allAccountIdsCsv = useMemo(
    () =>
      (data?.by_account || [])
        .map((row) => row.account_pool_id)
        .filter(Boolean)
        .join(","),
    [data?.by_account],
  );

  const openLogsHref = buildGatewayLogsHref({
    accountPoolId: selectedAccountId || undefined,
  });

  const isEmpty =
    !analyticsQuery.isLoading &&
    !analyticsQuery.isError &&
    (summary?.total_requests ?? 0) === 0 &&
    (data?.by_user?.length ?? 0) === 0 &&
    (data?.by_api_key?.length ?? 0) === 0 &&
    (data?.by_account?.length ?? 0) === 0 &&
    (data?.recent_logs?.length ?? 0) === 0;

  return (
    <Stack spacing={2} data-testid="account-pools-analytics-tab">
      {/* Filter Bar */}
      <Stack
        direction={{ xs: "column", md: "row" }}
        justifyContent="space-between"
        alignItems={{ xs: "stretch", md: "center" }}
        spacing={1.25}
      >
        <Stack
          direction="row"
          spacing={1}
          alignItems="center"
          flexWrap="wrap"
          useFlexGap
        >
          <SegmentedControl
            ariaLabel="Usage time range"
            testIdPrefix="account-analytics-range"
            items={ACCOUNT_POOL_ANALYTICS_RANGES}
            value={range}
            onChange={setRange}
          />
          <SegmentedControl
            ariaLabel="Usage connection scope"
            testIdPrefix="account-analytics-scope"
            items={ACCOUNT_POOL_ANALYTICS_SCOPES}
            value={scope}
            onChange={setScope}
          />
          <TextField
            select
            size="small"
            value={selectedAccountId}
            onChange={(e) => onSelectAccountId?.(e.target.value)}
            SelectProps={{ displayEmpty: true }}
            inputProps={{
              "aria-label": "Filter by connected account",
              "data-testid": "account-analytics-account-select",
            }}
            sx={{ minWidth: 200 }}
          >
            <MenuItem value="">All Accounts</MenuItem>
            {accountOptions.map((opt) => (
              <MenuItem key={opt.id} value={opt.id}>
                {opt.label}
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
            startIcon={<Iconify icon="solar:refresh-linear" width={16} />}
            disabled={analyticsQuery.isFetching}
            onClick={() => analyticsQuery.refetch()}
            data-testid="account-analytics-refresh-btn"
          >
            Refresh
          </Button>
          <Button
            size="small"
            variant="outlined"
            component={RouterLink}
            href={openLogsHref}
            endIcon={<Iconify icon="solar:arrow-right-linear" width={15} />}
            data-testid="account-analytics-open-logs-link"
          >
            Open in Gateway Logs
          </Button>
        </Stack>
      </Stack>

      {/* Error state */}
      {analyticsQuery.isError && (
        <Alert
          severity="warning"
          data-testid="account-analytics-error"
          action={
            <Button
              variant="outlined"
              size="small"
              color="inherit"
              onClick={() => analyticsQuery.refetch()}
              data-testid="account-analytics-retry-btn"
            >
              Try again
            </Button>
          }
        >
          {extractPoolError(
            analyticsQuery.error,
            "Connected account usage analytics could not be loaded.",
          )}
        </Alert>
      )}

      {/* Loading skeleton */}
      {analyticsQuery.isLoading ? (
        <Stack spacing={1.5} data-testid="account-analytics-loading">
          <Box
            sx={{
              display: "grid",
              gridTemplateColumns: {
                xs: "1fr",
                sm: "repeat(2, minmax(0, 1fr))",
                lg: "repeat(4, minmax(0, 1fr))",
              },
              gap: 1.5,
            }}
          >
            {[0, 1, 2, 3].map((k) => (
              <Skeleton key={k} variant="rounded" height={96} />
            ))}
          </Box>
          <Skeleton variant="rounded" height={240} />
        </Stack>
      ) : analyticsQuery.isError && !analyticsQuery.data ? null : (
        <>
          {/* 4 KPI Strip */}
          <Box
            data-testid="account-analytics-kpi-strip"
            sx={{
              display: "grid",
              gridTemplateColumns: {
                xs: "1fr",
                sm: "repeat(2, minmax(0, 1fr))",
                lg: "repeat(4, minmax(0, 1fr))",
              },
              gap: 1.5,
            }}
          >
            <KpiCard
              testId="account-analytics-kpi-requests"
              label="Total Requests"
              value={formatCompact(summary?.total_requests ?? 0)}
              detail={`${(summary?.error_count ?? 0).toLocaleString()} errors (${formatPercent(summary?.error_rate ?? 0)}) · ${Math.round(summary?.avg_latency_ms ?? 0)} ms avg`}
            />
            <KpiCard
              testId="account-analytics-kpi-tokens"
              label="Tokens & Cache Hit %"
              value={formatCompact(summary?.total_tokens ?? 0)}
              detail={`${formatCompact(summary?.cached_tokens ?? 0)} cached · ${formatPercent(summary?.cache_hit_rate ?? 0)} cache hit`}
            />
            <KpiCard
              testId="account-analytics-kpi-cost"
              label="Estimated Cost"
              value={formatUsd(summary?.total_cost_usd ?? 0)}
              detail={`Window: ${range} · Scope: ${scope}`}
            />
            <KpiCard
              testId="account-analytics-kpi-actors"
              label="Active Users & Keys"
              value={`${(summary?.unique_users ?? 0).toLocaleString()} users · ${(summary?.unique_api_keys ?? 0).toLocaleString()} keys`}
              detail={`${(summary?.active_accounts ?? 0).toLocaleString()} active connected accounts`}
            />
          </Box>

          {/* Empty state vs Attribution sub-tabs */}
          {isEmpty ? (
            <Box
              data-testid="account-analytics-empty"
              sx={{
                p: 4,
                textAlign: "center",
                borderRadius: 1,
                border: "1px dashed",
                borderColor: "divider",
                bgcolor: "background.paper",
              }}
            >
              <Typography typography="m3" fontWeight={600} sx={{ mb: 0.5 }}>
                No routed requests in this window
              </Typography>
              <Typography
                typography="s2"
                color="text.secondary"
                sx={{ mb: 1.5 }}
              >
                {selectedAccountId
                  ? "No requests have routed through this connected account in the selected time range."
                  : "Send requests through your connected accounts to see per-user, per-API-key, and per-account attribution here."}
              </Typography>
              {selectedAccountId && (
                <Button
                  size="small"
                  variant="outlined"
                  onClick={() => onSelectAccountId?.("")}
                  data-testid="account-analytics-clear-account-btn"
                >
                  Show all accounts
                </Button>
              )}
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
              <Box sx={{ borderBottom: 1, borderColor: "divider", px: 1.5 }}>
                <CustomTabs
                  value={subTab}
                  onChange={(_, next) => setSubTab(next)}
                  data-testid="account-analytics-subtabs"
                >
                  <Tab
                    value="user"
                    label={`By User (${data?.by_user?.length ?? 0})`}
                    data-testid="account-analytics-subtab-user"
                  />
                  <Tab
                    value="api_key"
                    label={`By API Key (${data?.by_api_key?.length ?? 0})`}
                    data-testid="account-analytics-subtab-api_key"
                  />
                  <Tab
                    value="account"
                    label={`By Account (${data?.by_account?.length ?? 0})`}
                    data-testid="account-analytics-subtab-account"
                  />
                  <Tab
                    value="recent"
                    label={`Recent Logs (${data?.recent_logs?.length ?? 0})`}
                    data-testid="account-analytics-subtab-recent"
                  />
                </CustomTabs>
              </Box>

              {subTab === "user" && (
                <AttributionTable
                  kind="user"
                  rows={data?.by_user || []}
                  selectedAccountId={selectedAccountId}
                  allAccountIdsCsv={allAccountIdsCsv}
                />
              )}
              {subTab === "api_key" && (
                <AttributionTable
                  kind="api_key"
                  rows={data?.by_api_key || []}
                  selectedAccountId={selectedAccountId}
                  allAccountIdsCsv={allAccountIdsCsv}
                />
              )}
              {subTab === "account" && (
                <AttributionTable
                  kind="account"
                  rows={data?.by_account || []}
                  selectedAccountId={selectedAccountId}
                />
              )}
              {subTab === "recent" && (
                <RecentLogsTable
                  logs={data?.recent_logs || []}
                  selectedAccountId={selectedAccountId}
                />
              )}
            </Box>
          )}
        </>
      )}
    </Stack>
  );
}

AccountPoolsAnalyticsTab.propTypes = {
  selectedAccountId: PropTypes.string,
  onSelectAccountId: PropTypes.func,
};
