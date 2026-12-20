import React from "react";
import { Helmet } from "react-helmet-async";
import ConnectedAccountsPage from "src/sections/gateway/providers/ConnectedAccountsPage";

const GatewayConnectedAccounts = () => (
  <>
    <Helmet>
      <title>Connected Accounts | Future AGI</title>
    </Helmet>
    <ConnectedAccountsPage />
  </>
);

export default GatewayConnectedAccounts;
