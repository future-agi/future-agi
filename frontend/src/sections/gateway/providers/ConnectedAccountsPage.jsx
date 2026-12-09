import React from "react";
import { GatewayPageFrame } from "../components/frame";
import { useGatewayAdmin } from "../hooks/useGatewayAdmin";
import AccountPoolsPanel from "./AccountPoolsPanel";

export default function ConnectedAccountsPage() {
  const { canEdit } = useGatewayAdmin();

  return (
    <GatewayPageFrame
      adminNotice
      title="Connected Accounts"
      description="Connect and balance your team's AI accounts with automatic prompt-cache affinity and rate-limit failover."
      testId="gateway-connected-accounts-page"
    >
      <AccountPoolsPanel canEdit={canEdit} hideHeader />
    </GatewayPageFrame>
  );
}
