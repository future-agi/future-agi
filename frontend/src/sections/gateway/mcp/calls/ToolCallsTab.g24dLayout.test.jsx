import React from "react";
import { describe, expect, it, vi } from "vitest";
import { screen } from "@testing-library/react";

import { renderMcp, DEMO_MCP, demoToolCall } from "../testing/renderMcp";
import { MCP_API } from "../api";
import ToolCallsTab from "./ToolCallsTab";

const grid = vi.hoisted(() => ({ props: null }));
vi.mock("ag-grid-react", async () => {
  const { MockAgGrid } = await import("../testing/agGridMock");
  return {
    AgGridReact: (props) => {
      grid.props = props;
      return MockAgGrid(props);
    },
  };
});
const api = vi.hoisted(() => ({ get: vi.fn() }));
vi.mock("src/utils/axios", async (importOriginal) => {
  const actual = await importOriginal();
  return { ...actual, default: { ...actual.default, get: api.get } };
});

describe("Tool calls grid (G-24d)", () => {
  it("has columns that fit a 1440 pane without sideways scroll", async () => {
    api.get.mockImplementation(async (url) => {
      if (url === "/agentcc/gateways/gw-1/mcp-status/")
        return {
          data: {
            result: {
              enabled: true,
              features: {
                catalog: true,
                credential_vault: true,
                virtual_servers: true,
                tool_call_explorer: true,
                tool_call_download: true,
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
        return {
          data: { next: null, previous: null, results: [demoToolCall()] },
        };
      throw new Error(`unexpected GET ${url}`);
    });
    renderMcp(<ToolCallsTab gatewayId="gw-1" />);
    await screen.findByTestId("ag-grid");
    const total = grid.props.columnDefs.reduce(
      (sum, col) => sum + (col.minWidth || 0),
      0,
    );
    expect(total).toBeLessThanOrEqual(1100);
  });
});
