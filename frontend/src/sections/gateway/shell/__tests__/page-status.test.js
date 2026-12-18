import { describe, expect, it } from "vitest";

import { paths } from "src/routes/paths";

import {
  HIDDEN_GATEWAY_PAGES,
  HIDDEN_MCP_TABS,
  HIDDEN_ORG_CONFIG_TABS,
  isGatewayPageHidden,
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
  it("shows the MCP page and hides only capabilities and policies", () => {
    expect(isGatewayPageHidden("mcp")).toBe(false);
    expect(Object.keys(HIDDEN_GATEWAY_PAGES).sort()).toEqual([
      "capabilities",
      "policies",
    ]);
    expect(HIDDEN_GATEWAY_PAGES.capabilities.redirectTo).toBe(gw.models);
    expect(HIDDEN_GATEWAY_PAGES.policies.redirectTo).toBe(gw.guardrails.root);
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

  it("retains Resources and Prompts visibly while hiding unbacked approvals", () => {
    // Approvals routes (/agentcc/mcp/approvals/) are not served on this API;
    // Tool revisions and Registry remain visible.
    expect(Object.keys(HIDDEN_MCP_TABS)).toEqual(["approvals"]);
    expect(isMcpTabHidden("approvals")).toBe(true);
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
