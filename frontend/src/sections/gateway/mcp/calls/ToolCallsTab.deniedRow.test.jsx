import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";

import { renderMcp, DEMO_MCP, demoToolCall } from "../testing/renderMcp";
import { MCP_API } from "../api";
import { ROW_HEIGHT } from "src/theme/sizes";
import ToolCallsTab from "./ToolCallsTab";

// A denied call on the desktop table: its row says who refused it, its
// latency reads as Logs does ("0 ms"), and a click anywhere on the row,
// the Denied chip included, opens the same detail the phone card opens.

vi.mock("ag-grid-react", async () => {
  const { MockAgGrid } = await import("../testing/agGridMock");
  return { AgGridReact: MockAgGrid };
});

const api = vi.hoisted(() => ({ get: vi.fn() }));
vi.mock("src/utils/axios", async (importOriginal) => {
  const actual = await importOriginal();
  return { ...actual, default: { ...actual.default, get: api.get } };
});
vi.mock("src/components/traceDetail/TraceDetailDrawerV2", () => ({
  default: () => null,
}));

const DENIED = demoToolCall({
  id: 77,
  tool: "mock__echo",
  upstream_tool: "echo",
  server_id: "mock",
  outcome: "denied",
  is_error: true,
  error_class: "denied",
  error_origin: "gateway",
  error_code: "policy_unavailable",
  denied_by: "run_guard",
  latency_ms: 0,
  content_mode: "metadata",
});

beforeEach(() => {
  api.get.mockReset();
  api.get.mockImplementation(async (url) => {
    if (url === "/agentcc/gateways/gw-1/mcp-status/")
      return {
        data: {
          result: {
            enabled: true,
            features: {
              catalog: true,
              virtual_servers: true,
              tool_call_explorer: true,
            },
          },
        },
      };
    if (url === "/agentcc/gateways/gw-1/config/")
      return { data: { result: { mcp: DEMO_MCP } } };
    if (url === "/agentcc/gateways/gw-1/mcp-tools/")
      return { data: { result: [] } };
    if (url === "/agentcc/api-keys/") return { data: { result: [] } };
    if (url === MCP_API.toolCalls)
      return { data: { next: null, results: [DENIED] } };
    if (url.startsWith("/agentcc/mcp/tool-calls/"))
      return { data: { status: true, result: DENIED } };
    throw new Error(`unexpected GET ${url}`);
  });
});

describe("denied tool call row on the desktop table", () => {
  it("clicking the Denied chip opens the call's detail with who refused it", async () => {
    const user = userEvent.setup();
    renderMcp(<ToolCallsTab gatewayId="gw-1" />);
    const row = await screen.findByRole("row");
    await user.click(within(row).getByText("Denied"));
    const dialog = await screen.findByRole("dialog");
    expect(within(dialog).getByText("Refused by")).toBeInTheDocument();
    expect(within(dialog).getAllByText("Run guard").length).toBeGreaterThan(0);
  });

  it("the outcome cell names the layer that refused the call", async () => {
    renderMcp(<ToolCallsTab gatewayId="gw-1" />);
    const row = await screen.findByRole("row");
    const outcome = row.querySelector('[data-col="outcome"]');
    expect(within(outcome).getByText("Denied")).toBeInTheDocument();
    expect(outcome).toHaveTextContent("Refused by Run guard");
  });

  it("the rows are high enough for the second line of the outcome", async () => {
    renderMcp(<ToolCallsTab gatewayId="gw-1" />);
    await screen.findByRole("row");
    expect(screen.getByTestId("ag-grid")).toHaveAttribute(
      "data-row-height",
      String(ROW_HEIGHT.twoLine),
    );
  });

  it("latency reads with a space before ms, as in Logs", async () => {
    renderMcp(<ToolCallsTab gatewayId="gw-1" />);
    const row = await screen.findByRole("row");
    expect(row.querySelector('[data-col="latency"]')).toHaveTextContent(
      /^0 ms$/,
    );
  });
});
