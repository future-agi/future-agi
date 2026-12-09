import React from "react";
import { Helmet } from "react-helmet-async";
import ConnectedAccountsPage from "src/sections/gateway/providers/ConnectedAccountsPage";

export default function GatewayConnectedAccounts() {
  return (
    <>
      <Helmet>
        <title>Connected Accounts · AI Gateway</title>
      </Helmet>
      <ConnectedAccountsPage />
    </>
  );
}
