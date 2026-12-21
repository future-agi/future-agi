import React from "react";
import { Stack, Typography } from "@mui/material";
import { PageLink } from "../components/frame";

const MCPDeploymentRemedy = () => (
  <Stack
    spacing={0.5}
    sx={{
      maxWidth: 560,
      minWidth: 0,
      width: "100%",
      overflowWrap: "anywhere",
    }}
  >
    <Typography variant="body2" color="text.secondary">
      For a self-hosted gateway, ask your operator to configure
      AGENTCC_MCP_STATE_KEYS, set mcp.enabled: true and restart the gateway.
    </Typography>
    <PageLink href="https://github.com/future-agi/future-agi/blob/main/docs/gateway/mcp.md#run-it-on-your-own-gateway">
      Self-hosted MCP setup guide
    </PageLink>
  </Stack>
);

export default MCPDeploymentRemedy;
