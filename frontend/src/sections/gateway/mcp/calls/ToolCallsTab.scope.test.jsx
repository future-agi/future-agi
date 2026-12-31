import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { fireEvent, screen, waitFor } from "@testing-library/react";

import { renderMcp, DEMO_MCP, demoToolCall } from "../testing/renderMcp";
import { MCP_API } from "../api";
import ToolCallsTab from "./ToolCallsTab";

// Analytics leaves its connection scope in the address (?scope=) and the API
// filters the list by it (futureagi/agentcc/views/mcp_tool_calls.py), so the
// tab must show that filter and let it be cleared.

vi.mock("ag-grid-react", async () => {
  const { MockAgGrid } = await import("../testing/agGridMock");
  return { AgGridReact: MockAgGrid };
});

const api = vi.hoisted(() => ({ get: vi.fn() }));
vi.mock("src/utils/axios", async (importOriginal) => {
  const actual = await importOriginal();
  return { ...actual, default: { ...actual.default, get: api.get } };
});

function routeGets(callsFor) {
  api.get.mockImplementation(async (url, options = {}) => {
    if (url === "/agentcc/gateways/gw-1/mcp-status/")
      return {
        data: {
          result: {
            enabled: true,
            features: { tool_call_explorer: true, tool_call_download: true },
          },
        },
      };
    if (url === "/agentcc/gateways/gw-1/config/")
      return { data: { result: { mcp: DEMO_MCP } } };
    if (
      url === "/agentcc/gateways/gw-1/mcp-tools/" ||
      url === "/agentcc/api-keys/"
    )
      return { data: { result: [] } };
    // A page of AgentccToolCallListResponseSerializer.
    if (url === MCP_API.toolCalls)
      return {
        data: {
          next: null,
          previous: null,
          results: callsFor(options.params || {}),
        },
      };
    throw new Error(`unexpected GET ${url}`);
  });
}

const requests = () =>
  api.get.mock.calls
    .filter(([url]) => url === MCP_API.toolCalls)
    .map(([, options]) => options.params);

beforeEach(() => {
  api.get.mockReset();
});

describe("ToolCallsTab opened with a connection scope", () => {
  it("says the filter matched nothing, not that no call was made", async () => {
    routeGets(({ scope }) => (scope === "personal" ? [] : [demoToolCall()]));
    renderMcp(<ToolCallsTab gatewayId="gw-1" />, { route: "/?scope=personal" });
    expect(await screen.findByText("No tool calls match")).toBeInTheDocument();
    expect(screen.queryByText("No tool calls yet")).not.toBeInTheDocument();
    expect(requests().at(-1).scope).toBe("personal");

    fireEvent.click(screen.getByRole("button", { name: "Clear filters" }));
    expect(await screen.findByRole("row")).toBeInTheDocument();
    expect(requests().at(-1).scope).toBeUndefined();
  });

  it("counts and shows the scope, and widens to all scopes", async () => {
    routeGets(() => [demoToolCall()]);
    renderMcp(<ToolCallsTab gatewayId="gw-1" />, { route: "/?scope=personal" });
    await screen.findByRole("row");
    expect(requests().at(-1).scope).toBe("personal");

    fireEvent.click(screen.getByRole("button", { name: "More filters (1)" }));
    const scope = await screen.findByRole("combobox", {
      name: "Connection scope",
    });
    expect(scope).toHaveTextContent("Personal");

    fireEvent.mouseDown(scope);
    fireEvent.click(await screen.findByRole("option", { name: "All scopes" }));
    await waitFor(() => expect(requests().at(-1).scope).toBeUndefined());
    expect(
      await screen.findByRole("button", { name: "More filters" }),
    ).toBeInTheDocument();
  });
});
