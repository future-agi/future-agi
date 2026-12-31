import { replaceEqualDeep } from "@tanstack/react-query";
import { isMCPTurnedOff } from "../utils";

// Django's ordinary boolean status (including an empty/org-off result) and
// its legacy non-org-scoped response prove the MCP status route answered.
// Typed unreachable/unknown reasons and malformed flags cannot prove a change.
function reportsRuntimeAvailable(status) {
  return (
    typeof status?.enabled === "boolean" &&
    (status.reason == null || status.reason === "gateway_not_org_scoped")
  );
}

export function isMCPRuntimeOff(status) {
  return (
    isMCPTurnedOff(status) ||
    (!reportsRuntimeAvailable(status) &&
      status?.lastKnownDeploymentOff === true)
  );
}

// The gateway itself said that it serves MCP, in this answer or in the last one
// before its status checks began to fail (kept below).
export function isMCPRuntimeKnownOn(status) {
  return !isMCPRuntimeOff(status) && status?.gateway_mcp_enabled === true;
}

// Retain only the restriction, not a stale status verdict. Store it atomically
// with each result in the gateway's query cache so shell/list observers and
// captured manual refetches agree, even after unmounting. A cold unknown stays
// unknown, and an authoritative runtime response releases the restriction.
// In the same way a check that did not reach the gateway keeps its last "on",
// so one failed poll does not close a page that is in use. The hosted
// fail-closed answer sends gateway_mcp_enabled: false for such a check.
export function retainMCPRuntimeRestriction(previous, status) {
  let retained = status;
  if (
    isMCPRuntimeOff(previous) &&
    !isMCPTurnedOff(status) &&
    !reportsRuntimeAvailable(status)
  ) {
    retained = { ...status, lastKnownDeploymentOff: true };
  } else if (
    isMCPRuntimeKnownOn(previous) &&
    status?.reason === "gateway_unreachable"
  ) {
    retained = { ...status, gateway_mcp_enabled: true };
  }
  return replaceEqualDeep(previous, retained);
}
