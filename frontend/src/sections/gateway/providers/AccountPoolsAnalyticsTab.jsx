import React, { useMemo, useState } from "react";
import PropTypes from "prop-types";
import {
  Alert, Box, Button, MenuItem, Stack, Table, TableBody,
  TableCell, TableContainer, TableHead, TableRow, TextField, Typography,
} from "@mui/material";
import useAccountPoolAnalytics from "./hooks/useAccountPoolAnalytics";

export default function AccountPoolsAnalyticsTab({ onInspectLogs }) {
  const [range, setRange] = useState("7d");
  const [scope, setScope] = useState("all");
  const [selectedAccountId, setSelectedAccountId] = useState("");
  const { data, loading, error } = useAccountPoolAnalytics({
    range,
    scope,
    accountPoolId: selectedAccountId,
  });

  const summary = data?.summary || {};
  const byAccount = useMemo(() => data?.by_account || [], [data?.by_account]);
  const byUser = data?.by_user || [];
  const byApiKey = data?.by_api_key || [];

  const allAccountIdsCsv = useMemo(
    () =>
      byAccount
        .map((row) => row.account_pool_id)
        .filter(Boolean)
        .join(","),
    [byAccount],
  );

  const resolveAggregateAccountFilter = (row) => {
    if (selectedAccountId) return selectedAccountId;
    if (Array.isArray(row?.account_pool_ids) && row.account_pool_ids.length > 0) {
      return row.account_pool_ids.filter(Boolean).join(",");
    }
    return allAccountIdsCsv;
  };

  return (
    <Stack spacing={3}>
      <Stack direction="row" spacing={2} alignItems="center" flexWrap="wrap">
        <TextField
          select
          size="small"
          label="Account"
          value={selectedAccountId}
          onChange={(e) => setSelectedAccountId(e.target.value)}
          inputProps={{ "data-testid": "analytics-account-filter" }}
          sx={{ minWidth: 200 }}
        >
          <MenuItem value="">All Accounts</MenuItem>
          {byAccount.map((acc) => (
            <MenuItem key={acc.account_pool_id} value={acc.account_pool_id}>
              {acc.label || acc.provider || acc.account_pool_id}
            </MenuItem>
          ))}
        </TextField>
        <TextField select size="small" label="Window" value={range} onChange={(e) => setRange(e.target.value)}>
          <MenuItem value="24h">Last 24 hours</MenuItem>
          <MenuItem value="7d">Last 7 days</MenuItem>
          <MenuItem value="30d">Last 30 days</MenuItem>
          <MenuItem value="90d">Last 90 days</MenuItem>
        </TextField>
        <TextField select size="small" label="Scope" value={scope} onChange={(e) => setScope(e.target.value)}>
          <MenuItem value="all">All scopes</MenuItem>
          <MenuItem value="personal">Personal</MenuItem>
          <MenuItem value="workspace">Workspace</MenuItem>
        </TextField>
      </Stack>

      {error && <Alert severity="error">{error}</Alert>}

      <Stack direction={{ xs: "column", sm: "row" }} spacing={2}>
        {[
          { label: "Requests", value: summary.total_requests ?? 0 },
          { label: "Tokens", value: summary.total_tokens ?? 0 },
          { label: "Cost (USD)", value: `$${Number(summary.total_cost_usd || 0).toFixed(4)}` },
          { label: "Users", value: summary.unique_users ?? 0 },
          { label: "API Keys", value: summary.unique_api_keys ?? 0 },
        ].map((kpi) => (
          <Box key={kpi.label} sx={{ flex: 1, p: 2, border: 1, borderColor: "divider", borderRadius: 1 }}>
            <Typography variant="caption" color="text.secondary">{kpi.label}</Typography>
            <Typography variant="h6">{loading ? "..." : kpi.value}</Typography>
          </Box>
        ))}
      </Stack>

      <Typography variant="subtitle1">By Connected Account</Typography>
      <TableContainer>
        <Table size="small">
          <TableHead>
            <TableRow>
              <TableCell>Account</TableCell><TableCell>Provider</TableCell>
              <TableCell align="right">Requests</TableCell><TableCell align="right">Tokens</TableCell>
              <TableCell align="right">Cost</TableCell><TableCell align="right">Logs</TableCell>
            </TableRow>
          </TableHead>
          <TableBody>
            {byAccount.map((row) => (
              <TableRow key={row.account_pool_id}>
                <TableCell>{row.label || "Connected account"}</TableCell>
                <TableCell>{row.provider}</TableCell>
                <TableCell align="right">{row.requests}</TableCell>
                <TableCell align="right">{row.tokens}</TableCell>
                <TableCell align="right">${Number(row.cost_usd || 0).toFixed(4)}</TableCell>
                <TableCell align="right">
                  {onInspectLogs && (
                    <Button
                      size="small"
                      onClick={() =>
                        onInspectLogs({
                          accountPoolId: row.account_pool_id,
                          range,
                        })
                      }
                    >
                      View logs
                    </Button>
                  )}
                </TableCell>
              </TableRow>
            ))}
          </TableBody>
        </Table>
      </TableContainer>

      <Typography variant="subtitle1">By User</Typography>
      <TableContainer>
        <Table size="small">
          <TableHead>
            <TableRow>
              <TableCell>User</TableCell>
              <TableCell align="right">Requests</TableCell>
              <TableCell align="right">Tokens</TableCell>
              <TableCell align="right">Cost</TableCell>
              <TableCell align="right">Logs</TableCell>
            </TableRow>
          </TableHead>
          <TableBody>
            {byUser.map((row) => (
              <TableRow key={row.user_id}>
                <TableCell>{row.email || row.name || (row.user_id === "unattributed" ? "Unattributed" : "Workspace member")}</TableCell>
                <TableCell align="right">{row.requests}</TableCell>
                <TableCell align="right">{row.tokens}</TableCell>
                <TableCell align="right">${Number(row.cost_usd || 0).toFixed(4)}</TableCell>
                <TableCell align="right">
                  {onInspectLogs && row.user_id && row.user_id !== "unattributed" && (
                    <Button
                      size="small"
                      data-testid={`user-view-logs-${row.user_id}`}
                      onClick={() =>
                        onInspectLogs({
                          accountPoolId: resolveAggregateAccountFilter(row),
                          userId: row.user_id,
                          range,
                        })
                      }
                    >
                      View logs
                    </Button>
                  )}
                </TableCell>
              </TableRow>
            ))}
          </TableBody>
        </Table>
      </TableContainer>

      <Typography variant="subtitle1">By API Key</Typography>
      <TableContainer>
        <Table size="small">
          <TableHead>
            <TableRow>
              <TableCell>API Key</TableCell>
              <TableCell align="right">Requests</TableCell>
              <TableCell align="right">Tokens</TableCell>
              <TableCell align="right">Cost</TableCell>
              <TableCell align="right">Logs</TableCell>
            </TableRow>
          </TableHead>
          <TableBody>
            {byApiKey.map((row) => (
              <TableRow key={row.api_key_id}>
                <TableCell>{row.name || row.key_prefix || (row.api_key_id === "unattributed" ? "Unattributed" : "API key")}</TableCell>
                <TableCell align="right">{row.requests}</TableCell>
                <TableCell align="right">{row.tokens}</TableCell>
                <TableCell align="right">${Number(row.cost_usd || 0).toFixed(4)}</TableCell>
                <TableCell align="right">
                  {onInspectLogs && row.api_key_id && row.api_key_id !== "unattributed" && (
                    <Button
                      size="small"
                      data-testid={`apikey-view-logs-${row.api_key_id}`}
                      onClick={() =>
                        onInspectLogs({
                          accountPoolId: resolveAggregateAccountFilter(row),
                          apiKeyId: row.api_key_id,
                          range,
                        })
                      }
                    >
                      View logs
                    </Button>
                  )}
                </TableCell>
              </TableRow>
            ))}
          </TableBody>
        </Table>
      </TableContainer>
    </Stack>
  );
}

AccountPoolsAnalyticsTab.propTypes = {
  onInspectLogs: PropTypes.func,
};
