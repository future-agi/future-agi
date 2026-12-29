import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { screen } from "@testing-library/react";

import { renderMcp, DEMO_MCP, demoToolCall } from "../testing/renderMcp";
import { MCP_API } from "../api";
import OverviewTab from "./OverviewTab";

// Recent tool calls on the overview read a call the approval gate held as
// "Held for approval", as Tool calls does, and a refused call as "Denied".
vi.mock("../../context/useGatewayContext", () => ({
  useGatewayContext: () => ({
    gatewayId: "gw-1",
    gateway: { id: "gw-1", baseUrl: "http://gateway.example.test/v1" },
  }),
}));

const api = vi.hoisted(() => ({ get: vi.fn() }));
vi.mock("../../hooks/useGatewayAdmin", () => ({
  useGatewayAdmin: () => ({ canEdit: true }),
}));
vi.mock("src/utils/axios", async (importOriginal) => {
  const actual = await importOriginal();
  return { ...actual, default: { ...actual.default, get: api.get } };
});

const STATUS = {
  enabled: true,
  features: { tool_call_explorer: true, virtual_servers: true },
  sessions: 0,
  tools: 2,
  resources: 0,
  prompts: 0,
  servers: [{ server_id: "crm-tools", healthy: true, tool_count: 2 }],
};

beforeEach(() => {
  api.get.mockReset();
  api.get.mockImplementation(async (url) => {
    if (url === "/agentcc/gateways/gw-1/config/")
      return { data: { result: { mcp: DEMO_MCP } } };
    if (url === "/agentcc/gateways/gw-1/mcp-status/")
      return { data: { result: STATUS } };
    if (url === MCP_API.toolCalls)
      return {
        data: {
          next: null,
          results: [
            demoToolCall({
              id: 51,
              outcome: "denied",
              error_code: "approval_required",
              error_class: "approval_required",
              principal_kind: "key",
              tool: "crm-tools__send_note",
              upstream_tool: "send_note",
              server_id: "crm-tools",
            }),
            demoToolCall({
              id: 52,
              outcome: "denied",
              error_code: "tool_budget_exhausted",
              error_class: "budget",
              principal_kind: "key",
              tool: "crm-tools__find_account",
              upstream_tool: "find_account",
              server_id: "crm-tools",
            }),
          ],
        },
      };
    throw new Error(`unexpected GET ${url}`);
  });
});

describe("OverviewTab recent calls", () => {
  it("shows a held call as held and a refused call as denied", async () => {
    renderMcp(<OverviewTab gatewayId="gw-1" />);
    expect(await screen.findByText("Held for approval")).toBeVisible();
    expect(screen.getByText("Denied")).toBeVisible();
  });
});
