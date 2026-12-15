import React, { useState } from "react";
import { useNavigate, useSearchParams } from "react-router-dom";
import { Box, Stack, Tab, Tabs, Typography } from "@mui/material";
import { paths } from "src/routes/paths";
import AccountPoolsPanel from "./AccountPoolsPanel";
import AccountPoolsAnalyticsTab from "./AccountPoolsAnalyticsTab";

export default function ConnectedAccountsPage() {
  const [searchParams] = useSearchParams();
  const initialTab =
    searchParams.get("tab") === "usage" || searchParams.get("tab") === "analytics"
      ? "analytics"
      : "accounts";
  const [tab, setTab] = useState(initialTab);
  const navigate = useNavigate();

  const handleInspectLogs = (target) => {
    const params = new URLSearchParams();
    if (typeof target === "string") {
      if (target) params.set("account_pool_id", target);
    } else if (target && typeof target === "object") {
      if (target.accountPoolId) params.set("account_pool_id", target.accountPoolId);
      if (target.userId) params.set("user_id", target.userId);
      if (target.apiKeyId) params.set("api_key_id", target.apiKeyId);
      if (target.range) params.set("range", target.range);
    }
    const qs = params.toString();
    navigate(qs ? `${paths.dashboard.gateway.logs}?${qs}` : paths.dashboard.gateway.logs);
  };

  return (
    <Stack spacing={3} sx={{ p: 3 }}>
      <Box>
        <Typography variant="h5">Connected Accounts</Typography>
        <Typography variant="body2" color="text.secondary">
          Manage OAuth provider accounts and inspect per-user and per-API-key usage.
        </Typography>
      </Box>

      <Tabs value={tab} onChange={(_, next) => setTab(next)}>
        <Tab value="accounts" label="Accounts" />
        <Tab value="analytics" label="Analytics" />
      </Tabs>

      {tab === "accounts" ? (
        <AccountPoolsPanel onInspectLogs={handleInspectLogs} />
      ) : (
        <AccountPoolsAnalyticsTab onInspectLogs={handleInspectLogs} />
      )}
    </Stack>
  );
}
