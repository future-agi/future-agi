import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { screen, within } from "@testing-library/react";

import { renderMcp, DEMO_MCP, demoToolCall } from "../testing/renderMcp";
import ToolCallsTab from "./ToolCallsTab";

// An approval card too large to review links its call's full arguments in
// Tool calls (?tab=calls&call=<id>). That view only reads: it shows the
// stored arguments and offers no Approve (or any decision) and sends no
// write. Loopback mocks and synthetic values only.
vi.mock("ag-grid-react", async () => {
  const { MockAgGrid } = await import("../testing/agGridMock");
  return { AgGridReact: MockAgGrid };
});
vi.mock("src/components/traceDetail/TraceDetailDrawerV2", () => ({
  default: () => null,
}));
const api = vi.hoisted(() => ({ get: vi.fn(), post: vi.fn() }));
vi.mock("src/utils/axios", async (importOriginal) => {
  const actual = await importOriginal();
  return {
    ...actual,
    default: { ...actual.default, get: api.get, post: api.post },
  };
});

const LIST_URL = "/agentcc/mcp/tool-calls/";
const held = demoToolCall({
  id: 31,
  tool: "mailgun__send_message",
  upstream_tool: "send_message",
  server_id: "mailgun",
  outcome: "denied",
  error_class: "approval_required",
  error_code: "approval_required",
  error_origin: "gateway",
  error_message: "Approval is required.",
  content_mode: "full",
  outcomes: {
    attempts: [
      { step: "gateway", result: "denied", code: "approval_required" },
    ],
    approval: { approval_id: "test-approval-31", status: "pending" },
    limits: {},
  },
});
const ARGUMENTS = {
  domain_name: "mg.example.test",
  body: { to: "bo@example.test", text: "y".repeat(20000) },
};

beforeEach(() => {
  api.post.mockReset();
  api.get.mockReset().mockImplementation(async (url) => {
    if (url === "/agentcc/gateways/gw-1/mcp-status/")
      return {
        data: {
          result: {
            enabled: true,
            features: { tool_call_explorer: true, approvals: true },
          },
        },
      };
    if (url === "/agentcc/gateways/gw-1/config/")
      return { data: { result: { mcp: DEMO_MCP } } };
    if (url === "/agentcc/gateways/gw-1/mcp-tools/")
      return { data: { result: [] } };
    if (url === "/agentcc/api-keys/") return { data: { result: [] } };
    if (url === LIST_URL) return { data: { next: null, results: [] } };
    if (url === `${LIST_URL}31/`)
      return { data: { result: { ...held, arguments: ARGUMENTS } } };
    throw new Error(`unexpected GET ${url}`);
  });
});

describe("the full arguments an approval card links to", () => {
  it("shows them read-only, with no Approve or other decision", async () => {
    renderMcp(<ToolCallsTab gatewayId="gw-1" />, {
      route: "/dashboard/gateway/mcp?tab=calls&call=31",
    });
    const drawer = await screen.findByRole("dialog");
    await within(drawer).findByText(/mg\.example\.test/);
    expect(drawer).toHaveTextContent("bo@example.test");
    expect(
      within(drawer).queryAllByRole("button", { name: /approve|deny/i }),
    ).toHaveLength(0);
    expect(
      within(drawer).queryAllByRole("link", { name: /\bapprove\b|deny/i }),
    ).toHaveLength(0);
    expect(within(drawer).queryByText(/^approve/i)).toBeNull();
    expect(api.post).not.toHaveBeenCalled();
  });
});
