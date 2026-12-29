import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { fireEvent, screen, within } from "@testing-library/react";

import { renderMcp, DEMO_MCP, demoToolCall } from "../testing/renderMcp";
import ToolCallsTab from "./ToolCallsTab";
import { MCP_API } from "../api";

vi.mock("ag-grid-react", async () => {
  const { MockAgGrid } = await import("../testing/agGridMock");
  return { AgGridReact: MockAgGrid };
});
const api = vi.hoisted(() => ({ get: vi.fn() }));
vi.mock("src/utils/axios", async (importOriginal) => {
  const actual = await importOriginal();
  return { ...actual, default: { ...actual.default, get: api.get } };
});

const KEY = "00000000-0000-4000-8000-000000000201";
const RUN = "run_4f9c2a7e11b0";

function routeGets(rows) {
  api.get.mockImplementation(async (url) => {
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
    if (url === "/agentcc/gateways/gw-1/mcp-tools/")
      return { data: { result: [] } };
    if (url === "/agentcc/api-keys/") return { data: { result: [] } };
    if (url === MCP_API.toolCalls)
      return { data: { next: null, results: rows } };
    if (typeof url === "string" && url.startsWith("/agentcc/mcp/tool-calls/"))
      return { data: { status: true, result: rows[0] } };
    throw new Error(`unexpected GET ${String(url)}`);
  });
}

describe("Tool calls ids (g24d words)", () => {
  beforeEach(() => {
    api.get.mockReset();
  });

  it("shows no key uuid or run id in the table", async () => {
    routeGets([demoToolCall({ api_key_id: KEY, agent_run_id: RUN })]);
    renderMcp(<ToolCallsTab gatewayId="gw-1" />);
    await screen.findByRole("row");
    expect(document.body.textContent).not.toContain(KEY);
    expect(document.body.textContent).not.toContain(RUN);
  });

  it("shows no raw id in the drawer; one Copy reference copies them", async () => {
    const writeText = vi.fn().mockResolvedValue();
    Object.assign(navigator, { clipboard: { writeText } });
    routeGets([demoToolCall({ api_key_id: KEY, agent_run_id: RUN })]);
    renderMcp(<ToolCallsTab gatewayId="gw-1" />);
    fireEvent.click(await screen.findByRole("row"));
    const drawer = await screen.findByRole("dialog");
    expect(drawer.textContent).not.toContain(KEY);
    expect(drawer.textContent).not.toContain(RUN);
    expect(drawer.textContent).not.toContain("tc_01M5CATN89F208ECV2SCS5VMTV");
    const buttons = within(drawer).getAllByRole("button", {
      name: "Copy reference",
    });
    expect(buttons).toHaveLength(1);
    fireEvent.click(buttons[0]);
    expect(writeText.mock.calls[0][0]).toContain(KEY);
    expect(writeText.mock.calls[0][0]).toContain(RUN);
  });
});
