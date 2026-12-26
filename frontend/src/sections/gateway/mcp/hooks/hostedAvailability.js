import { useContext } from "react";
import { GatewayContext } from "../../context/GatewayContext";
import { isMCPRuntimeKnownOn, isMCPRuntimeOff } from "./mcpRuntimeState";

export const HOSTED_UNAVAILABLE_TITLE =
  "Not yet available on Future AGI Cloud";
export const HOSTED_UNAVAILABLE_MESSAGE =
  "MCP, connectors, managed tools, and connector triggers are not yet available on Future AGI Cloud.";
export const HOSTED_UNKNOWN_MESSAGE =
  "Gateway status could not be verified. MCP, connectors, managed tools, and connector triggers remain unavailable until status confirms them.";

export function useOptionalGatewayContext() {
  return useContext(GatewayContext) || null;
}

export function isHostedDeployment({
  status,
  gatewayHosted,
  deploymentModeConfirmed,
} = {}) {
  if (status?.deployment_profile === "hosted") return true;
  if (status?.deployment_profile === "self-hosted") return false;
  if (gatewayHosted === true) {
    return deploymentModeConfirmed !== false;
  }
  return false;
}

export function isGatewayRuntimeSurfaceOff(status) {
  return isMCPRuntimeOff(status) || status?.gateway_mcp_enabled === false;
}

export function isHostedClosed({
  status,
  isError = false,
  isLoading = false,
  gatewayHosted,
  deploymentModeConfirmed,
} = {}) {
  const hosted = isHostedDeployment({
    status,
    gatewayHosted,
    deploymentModeConfirmed,
  });
  if (!hosted) return false;
  if (isGatewayRuntimeSurfaceOff(status)) return true;
  // A later check that failed does not close a surface the gateway serves.
  if (isMCPRuntimeKnownOn(status)) return false;
  if (
    isError ||
    isLoading ||
    !status ||
    status?.reason === "gateway_unreachable"
  ) {
    return true;
  }
  return false;
}
