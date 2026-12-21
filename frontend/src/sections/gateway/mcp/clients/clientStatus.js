import { isMCPTurnedOff } from "../utils";

// Client authorization is a deployment gate (AGENTCC_MCP_CLIENT_OAUTH_ENABLED,
// agentcc/mcp_features.py), never organization-writable configuration, so no
// one turns it on from this page. An Owner or Admin reads who does and how;
// anyone else is pointed at an Owner or Admin.
export const CLIENTS_OFF_MEMBER_LINE =
  "Client authorization is off. Ask an Owner or Admin of this organization to turn it on.";
export const CLIENTS_OFF_ADMIN_LINE =
  "Client authorization is off for this deployment. It lets MCP clients sign in to the gateway with OAuth instead of a personal gateway API key.";
export const CLIENTS_OFF_ADMIN_REMEDY =
  "It is a deployment setting, so it can't be turned on from this page. For a self-hosted gateway, ask your operator to set AGENTCC_MCP_CLIENT_OAUTH_ENABLED to true for both the platform and the gateway, turn on mcp.oauth, and restart both.";
export const CLIENTS_SETUP_DOCS =
  'Setup steps: docs/gateway/mcp.md, section "Independent deployment sub-features", in your Future AGI checkout.';

export function isClientOAuthStatusKnown({
  isFetchedAfterMount,
  fetchStatus,
  statusError,
  mcpStatus,
}) {
  return (
    isFetchedAfterMount &&
    fetchStatus === "idle" &&
    !statusError &&
    typeof mcpStatus?.enabled === "boolean" &&
    (mcpStatus.reason == null ||
      mcpStatus.reason === "gateway_not_org_scoped" ||
      isMCPTurnedOff(mcpStatus)) &&
    typeof mcpStatus.features?.client_oauth === "boolean"
  );
}
