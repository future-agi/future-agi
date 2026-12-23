import { describe, expect, it } from "vitest";

import { paths } from "src/routes/paths";

import {
  HIDDEN_GATEWAY_PAGES,
  HIDDEN_MCP_TABS,
  HIDDEN_ORG_CONFIG_TABS,
  hiddenPageRedirect,
  isGatewayPageHidden,
  isLogFilterHidden,
  isMcpTabHidden,
  isOrgConfigTabHidden,
} from "../page-status";

const gw = paths.dashboard.gateway;

// What this build hides, now that the gateway connects the MCP servers an
// organization saves (per-org pools, virtual servers at /mcp/v/{id}, the
// credential vault and one tool-call record per call) and the API serves the
// tool-call log, the vault and the server registry
// (agentcc/urls_mcp_toolcalls.py, urls_mcp_credentials.py,
// urls_mcp_registry.py).
describe("page status on the MCP and apps build", () => {
  it("shows the MCP page and hides only capabilities, policies and runs", () => {
    expect(isGatewayPageHidden("mcp")).toBe(false);
    expect(Object.keys(HIDDEN_GATEWAY_PAGES).sort()).toEqual([
      "capabilities",
      "policies",
      "runs",
    ]);
    expect(HIDDEN_GATEWAY_PAGES.capabilities.redirectTo).toBe(gw.models);
    expect(HIDDEN_GATEWAY_PAGES.policies.redirectTo).toBe(gw.guardrails.root);
  });

  // The request-logs API has no run_id filter and returns no run id
  // (agentcc/views/request_log.py, serializers/request_log.py).
  it("sends a runs URL to Logs", () => {
    expect(isGatewayPageHidden("runs")).toBe(true);
    expect(hiddenPageRedirect("runs")).toBe(gw.logs);
  });

  // What _apply_filters (agentcc/views/request_log.py) does not read, and an
  // error_category other than the one stored with a denied tool call.
  it("leaves out the Logs filters the API would ignore", () => {
    for (const key of [
      "runId",
      "agentId",
      "step",
      "policyVariant",
      "errorClass",
      "errorCategory",
    ]) {
      expect(isLogFilterHidden(key), key).toBe(true);
      expect(isLogFilterHidden(key, "any"), key).toBe(true);
    }
    expect(isLogFilterHidden("errorCategory", "denied")).toBe(false);
    for (const key of ["model", "sessionId", "billingMode", "accountPoolId"]) {
      expect(isLogFilterHidden(key, "any"), key).toBe(false);
    }
  });

  it("shows the servers, virtual servers, tool calls, credentials, registry and client-setup tabs", () => {
    for (const slug of [
      "servers",
      "virtual",
      "calls",
      "credentials",
      "registry",
      "connect",
    ]) {
      expect(isMcpTabHidden(slug), slug).toBe(false);
    }
  });

  it("retains Resources and Prompts visibly while leaving other tab gates unchanged", () => {
    // Approvals, Tool revisions and Registry stay visible: no MCP tab is
    // hidden (agentcc/urls_mcp_registry.py serves the registry).
    expect(Object.keys(HIDDEN_MCP_TABS)).toEqual([]);
    expect(isMcpTabHidden("registry")).toBe(false);
    expect(isMcpTabHidden("trust")).toBe(false);
    expect(isMcpTabHidden("resources")).toBe(false);
    expect(isMcpTabHidden("prompts")).toBe(false);
  });

  it("keeps MCP visible and restores the read-only A2A and Audit tabs", () => {
    for (const id of ["mcp", "a2a", "audit"]) {
      expect(isOrgConfigTabHidden(id)).toBe(false);
    }
    expect(Object.keys(HIDDEN_ORG_CONFIG_TABS)).toEqual([]);
  });
});
