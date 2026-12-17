/* eslint-disable react-refresh/only-export-components */
import React from "react";

import FeatureOffState from "src/components/feature-off-state";
import Box from "@mui/material/Box";
import { GATEWAY_MONO } from "../utils/fonts";

// The Connectors page's body on a deployment that runs with MCP off. It is a
// state, not an error: nothing failed, and there is nothing to connect here.
// It uses the app's one off-state shape (components/feature-off-state),
// written for the person who opened Connectors: what is off, who can turn it
// on (once), the setup guide and a link to send to an admin. The gateway's
// environment variable, config key and restart sit in the collapsed
// "For admins" section only. The page frame draws the header.
export const CONNECTORS_OFF_TITLE = "Connectors aren't turned on";
export const CONNECTORS_OFF_LINE =
  "An administrator can turn them on for this deployment.";
export const MCP_SETUP_GUIDE =
  "https://github.com/future-agi/future-agi/blob/main/docs/gateway/mcp.md#run-it-on-your-own-gateway";

const ADMIN_DETAILS = (
  <p>
    Connectors run on the gateway&apos;s MCP. Configure{" "}
    <Box component="code" sx={{ fontFamily: GATEWAY_MONO }}>AGENTCC_MCP_STATE_KEYS</Box>, set <Box component="code" sx={{ fontFamily: GATEWAY_MONO }}>mcp.enabled: true</Box> in
    the gateway config, then restart the gateway.
  </p>
);

const MCPOffState = () => (
  <FeatureOffState
    testId="connectors-off-state"
    showHeader={false}
    title="Connectors"
    status={CONNECTORS_OFF_TITLE}
    adminLine={CONNECTORS_OFF_LINE}
    docsHref={MCP_SETUP_GUIDE}
    adminDetails={ADMIN_DETAILS}
  />
);

export default MCPOffState;
