import React, { useCallback } from "react";
import { useSearchParams } from "react-router-dom";
import Box from "@mui/material/Box";
import Stack from "@mui/material/Stack";
import Tab from "@mui/material/Tab";
import Tabs from "@mui/material/Tabs";

import { GatewayPageFrame } from "../components/frame";
import { useGatewayAdmin } from "../hooks/useGatewayAdmin";
import AccountPoolsAnalyticsTab from "./AccountPoolsAnalyticsTab";
import AccountPoolsPanel from "./AccountPoolsPanel";

const PAGE_TABS = [
  { id: "accounts", label: "Connected Accounts" },
  { id: "usage", label: "Usage & Logs" },
];

export default function ConnectedAccountsPage() {
  const { canEdit } = useGatewayAdmin();
  const [searchParams, setSearchParams] = useSearchParams();

  const rawTab = searchParams.get("tab");
  const activeTab = rawTab === "usage" ? "usage" : "accounts";
  const selectedAccountId = searchParams.get("account_pool_id") || "";

  const handleTabChange = useCallback(
    (_, nextTab) => {
      setSearchParams(
        (prev) => {
          const next = new URLSearchParams(prev);
          if (nextTab === "usage") {
            next.set("tab", "usage");
          } else {
            next.delete("tab");
            next.delete("account_pool_id");
          }
          return next;
        },
        { replace: true },
      );
    },
    [setSearchParams],
  );

  const handleViewAccountUsage = useCallback(
    (account) => {
      const accountId = account?.id ? String(account.id) : "";
      setSearchParams(
        (prev) => {
          const next = new URLSearchParams(prev);
          next.set("tab", "usage");
          if (accountId) next.set("account_pool_id", accountId);
          else next.delete("account_pool_id");
          return next;
        },
        { replace: false },
      );
    },
    [setSearchParams],
  );

  const handleSelectAccountId = useCallback(
    (accountId) => {
      setSearchParams(
        (prev) => {
          const next = new URLSearchParams(prev);
          next.set("tab", "usage");
          if (accountId) next.set("account_pool_id", String(accountId));
          else next.delete("account_pool_id");
          return next;
        },
        { replace: true },
      );
    },
    [setSearchParams],
  );

  return (
    <GatewayPageFrame
      adminNotice
      title="Connected Accounts"
      description="Connect and balance your team's AI accounts with automatic prompt-cache affinity and rate-limit failover."
      testId="gateway-connected-accounts-page"
    >
      <Stack spacing={2.5}>
        <Box sx={{ borderBottom: 1, borderColor: "divider" }}>
          <Tabs
            value={activeTab}
            onChange={handleTabChange}
            data-testid="connected-accounts-page-tabs"
          >
            {PAGE_TABS.map((tab) => (
              <Tab
                key={tab.id}
                value={tab.id}
                label={tab.label}
                data-testid={`connected-accounts-tab-${tab.id}`}
              />
            ))}
          </Tabs>
        </Box>

        {activeTab === "usage" ? (
          <AccountPoolsAnalyticsTab
            selectedAccountId={selectedAccountId}
            onSelectAccountId={handleSelectAccountId}
          />
        ) : (
          <AccountPoolsPanel
            canEdit={canEdit}
            hideHeader
            onViewUsage={handleViewAccountUsage}
          />
        )}
      </Stack>
    </GatewayPageFrame>
  );
}
