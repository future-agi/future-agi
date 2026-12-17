import React from "react";
import PropTypes from "prop-types";
import Alert from "@mui/material/Alert";
import AlertTitle from "@mui/material/AlertTitle";
import Box from "@mui/material/Box";
import Button from "@mui/material/Button";

import MCPDeploymentRemedy from "./MCPDeploymentRemedy";
import { isMCPEnabled, isMCPTurnedOff } from "./utils";
import { isMCPRuntimeOff } from "./hooks/mcpRuntimeState";
import {
  HOSTED_UNAVAILABLE_MESSAGE,
  HOSTED_UNAVAILABLE_TITLE,
  isHostedDeployment,
  useOptionalGatewayContext,
} from "./hooks/hostedAvailability";
import { GATEWAY_MONO } from "../utils/fonts";
import { GATEWAY_ADMIN_ONLY } from "../constants/gatewayAdmin";

// While the org's MCP is off, every tab says what adding does there: saved
// servers, credentials and settings are kept, and connect once MCP is on.
// The banner's title says MCP is off; this line does not say it again.
export const MCP_ORG_OFF_LINE =
  "What you add here is saved and connects when you turn MCP on.";
// Try a tool runs a tool through the gateway, which lists and serves the
// org's tools only while MCP is on; its tab says so while MCP is off.
export const MCP_TURN_ON_TO_TEST = "Turn on MCP to test";
// Connect still opens while MCP is off. Its tab's hover hint says what
// turning MCP on does, and does not repeat the banner's title.
export const MCP_ORG_OFF_HINT = "Turn on MCP to connect servers and clients.";

// The MCP page's verdict, from the status API (the gateway's own answer) and
// the org's saved mcp section. It says "on" only when the API answers
// enabled: true; every other state names what is true and, where the
// console can fix it, how.
export function mcpVerdict({
  status,
  isError,
  mcpConfig,
  hosted,
  deploymentModeConfirmed,
}) {
  if (isError) {
    return {
      kind: "status_error",
      tone: "warning",
      label: "Status unknown",
      severity: "warning",
      title: "MCP status could not be loaded",
      message:
        "The status request failed. Saved settings may still be available. MCP runtime status is unknown.",
    };
  }
  if (status === undefined) return { kind: "loading" };

  const reason = status?.reason;
  const hostedDeployment = isHostedDeployment({
    status,
    gatewayHosted: hosted,
    deploymentModeConfirmed,
  });
  if (isMCPTurnedOff(status) || status?.gateway_mcp_enabled === false) {
    if (hostedDeployment) {
      return {
        kind: "hosted_off",
        tone: "neutral",
        label: HOSTED_UNAVAILABLE_TITLE,
        severity: "info",
        title: HOSTED_UNAVAILABLE_TITLE,
        message: HOSTED_UNAVAILABLE_MESSAGE,
        reason: reason || "gateway_mcp_disabled",
      };
    }
    return {
      kind: "gateway_off",
      tone: "neutral",
      label: "MCP off on this gateway",
      severity: "info",
      title: "MCP is turned off on this gateway",
      message:
        "MCP is off on this gateway. Saved settings do not turn it on. The hosted profile requires MCP to remain off; self-hosted runtime configuration is managed separately.",
      reason,
    };
  }
  if (reason === "gateway_unreachable") {
    return {
      kind: "unreachable",
      tone: "error",
      label: "Gateway unreachable",
      severity: "error",
      title: "The gateway could not be reached",
      message: "Live server health and tool counts are unavailable.",
    };
  }

  // A retained deployment restriction cannot be fixed by an org opt-in.
  // Report uncertainty until the runtime answers authoritatively, rather than
  // offering an action that the shell's matching runtime guard must refuse.
  if (!isMCPRuntimeOff(status)) {
    // Opt-in must be reachable before the first server is added. The gateway's
    // explicit on answer still wins over a stale saved switch.
    const enabled = isMCPEnabled(status);
    if (mcpConfig && mcpConfig.enabled !== true && !enabled) {
      return {
        kind: "org_off",
        tone: "neutral",
        label: "MCP off for this organization",
        severity: "warning",
        title: "MCP is off for this organization",
        message: `The gateway connects servers and serves their tools only while MCP is on. ${MCP_ORG_OFF_LINE}`,
        action: "Turn on MCP",
      };
    }
    const servers = mcpConfig?.servers;
    const hasServers =
      servers && typeof servers === "object" && Object.keys(servers).length > 0;
    if (mcpConfig && !hasServers) {
      return { kind: "empty", tone: "neutral", label: "No servers yet" };
    }
    if (enabled) {
      return { kind: "on", tone: "healthy", label: "MCP on" };
    }
  }
  return {
    kind: "not_reported",
    tone: "warning",
    label: "Not reported",
    severity: "warning",
    title: "The gateway did not report MCP as on for this organization",
    message:
      "Servers may not be connected. Reload the config, then check again.",
    reason,
  };
}

// The banner for a state that needs attention; nothing for "on", "empty"
// or while loading (the page header's chip says those). `titleId` names the
// title's element, so other controls can point at its sentence.
const MCPStatusBanner = ({
  status,
  isError,
  mcpConfig,
  hosted,
  onTurnOn,
  turningOn,
  onRetry,
  retrying,
  titleId,
}) => {
  const gwCtx = useOptionalGatewayContext();
  const verdict = mcpVerdict({
    status,
    isError,
    mcpConfig,
    hosted: hosted ?? gwCtx?.hosted,
    deploymentModeConfirmed: gwCtx?.deploymentModeConfirmed,
  });
  if (!verdict.title) return null;
  const retry =
    onRetry &&
    (verdict.kind === "status_error" || verdict.kind === "unreachable");

  return (
    <Alert
      severity={verdict.severity}
      action={
        verdict.action && onTurnOn ? (
          <Button
            color="inherit"
            variant="outlined"
            onClick={onTurnOn}
            disabled={turningOn}
          >
            {verdict.action}
          </Button>
        ) : retry ? (
          <Button
            color="inherit"
            variant="outlined"
            onClick={onRetry}
            disabled={retrying}
            sx={{ whiteSpace: "nowrap" }}
          >
            {retrying ? "Checking…" : "Try again"}
          </Button>
        ) : undefined
      }
      sx={{ typography: "s1", alignItems: "center" }}
    >
      <AlertTitle
        id={titleId}
        sx={{ typography: "s1", fontWeight: 600, mb: 0.25 }}
      >
        {verdict.title}
      </AlertTitle>
      <Box component="span">{verdict.message}</Box>
      {verdict.action && !onTurnOn && (
        <Box component="span" sx={{ display: "block", mt: 0.5 }}>
          {GATEWAY_ADMIN_ONLY}
        </Box>
      )}
      {verdict.reason && (
        <>
          {" Reason: "}
          <Box component="code" sx={{ fontFamily: GATEWAY_MONO }}>
            {verdict.reason}
          </Box>
        </>
      )}
      {verdict.kind === "gateway_off" && (
        <Box sx={{ mt: 1 }}>
          <MCPDeploymentRemedy />
        </Box>
      )}
    </Alert>
  );
};

MCPStatusBanner.propTypes = {
  status: PropTypes.object,
  isError: PropTypes.bool,
  mcpConfig: PropTypes.object,
  onTurnOn: PropTypes.func,
  turningOn: PropTypes.bool,
  onRetry: PropTypes.func,
  retrying: PropTypes.bool,
  hosted: PropTypes.bool,
  titleId: PropTypes.string,
};

export default MCPStatusBanner;
