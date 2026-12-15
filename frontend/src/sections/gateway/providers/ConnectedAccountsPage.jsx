import React, { useState } from "react";
import { useNavigate } from "react-router-dom";
import { Box, Stack, Tab, Tabs, Typography } from "@mui/material";
import { paths } from "src/routes/paths";
import AccountPoolsPanel from "./AccountPoolsPanel";
import AccountPoolsAnalyticsTab from "./AccountPoolsAnalyticsTab";

export default function ConnectedAccountsPage() {
  const [tab, setTab] = useState("accounts");
  const navigate = useNavigate();

  const handleInspectLogs = (accountPoolId) => {
    navigate(`${paths.dashboard.gateway.logs}?account_pool_id=${encodeURIComponent(accountPoolId)}`);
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
