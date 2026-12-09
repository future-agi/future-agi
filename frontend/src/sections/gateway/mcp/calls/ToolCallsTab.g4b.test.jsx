import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { fireEvent, screen, waitFor, within } from "@testing-library/react";

import { renderMcp, DEMO_MCP, demoToolCall } from "../testing/renderMcp";
import { MCP_API } from "../api";
import ToolCallsTab from "./ToolCallsTab";

vi.mock("ag-grid-react", async () => {
  const { MockAgGrid } = await import("../testing/agGridMock");
  return { AgGridReact: MockAgGrid };
});

const api = vi.hoisted(() => ({ get: vi.fn(), calls: [] }));
vi.mock("src/utils/axios", async (importOriginal) => {
  const actual = await importOriginal();
  return { ...actual, default: { ...actual.default, get: api.get } };
});

const original = window.matchMedia;
function setNarrow(narrow) {
  window.matchMedia = vi.fn((query) => ({
    matches: narrow && /max-width:\s*639/.test(query),
    media: query,
    onchange: null,
    addListener: () => {},
    removeListener: () => {},
    addEventListener: () => {},
    removeEventListener: () => {},
    dispatchEvent: () => false,
  }));
}

const CALLS = [
  demoToolCall({
    id: 1,
    started_at: "2026-10-20T09:38:36Z",
    latency_ms: 103,
    outcome: "success",
  }),
  demoToolCall({
    id: 2,
    started_at: "2026-10-20T09:30:00Z",
    server_id: "crm-tools",
    tool: "crm-tools__find_account",
    upstream_tool: "find_account",
    latency_ms: 2500,
    outcome: "denied",
  }),
];

beforeEach(() => {
  setNarrow(true);
  api.get.mockReset();
  api.calls = [];
  api.get.mockImplementation(async (url, config) => {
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
    if (url === MCP_API.toolCalls) {
      api.calls.push(config?.params);
      return { data: { next: null, previous: null, results: CALLS } };
    }
    throw new Error(`unexpected GET ${url}`);
  });
});
afterEach(() => {
  window.matchMedia = original;
});

describe("Tool calls stacked cards below 640px (G-4)", () => {
  it("renders each call as a card, not the grid", async () => {
    renderMcp(<ToolCallsTab gatewayId="gw-1" />);
    const list = await screen.findByRole("list", { name: /tool calls/i });
    expect(within(list).getAllByRole("listitem")).toHaveLength(2);
    expect(screen.queryByTestId("ag-grid")).not.toBeInTheDocument();
  });

  it("puts the tool first, then the pill, server, time and duration", async () => {
    renderMcp(<ToolCallsTab gatewayId="gw-1" />);
    const list = await screen.findByRole("list", { name: /tool calls/i });
    const card = within(within(list).getAllByRole("listitem")[0]);
    expect(card.getByText("delete_customer_data")).toBeInTheDocument();
    expect(card.getByText("Success")).toBeInTheDocument();
    expect(card.getByText("support-tools")).toBeInTheDocument();
    expect(card.getByText(/Oct 20/)).toBeInTheDocument();
    expect(card.getByText(/103 ms/)).toBeInTheDocument();
  });

  it("opens the call detail from a card, by tap", async () => {
    renderMcp(<ToolCallsTab gatewayId="gw-1" />);
    const list = await screen.findByRole("list", { name: /tool calls/i });
    fireEvent.click(within(list).getByText("find_account"));
    expect(await screen.findByRole("dialog")).toBeInTheDocument();
  });

  it("folds the filters behind one Filters button that still filters", async () => {
    renderMcp(<ToolCallsTab gatewayId="gw-1" />);
    await screen.findByRole("list", { name: /tool calls/i });
    expect(screen.queryByLabelText("Run ID")).not.toBeInTheDocument();
    const button = screen.getByRole("button", { name: "Filters" });
    expect(button).toHaveAttribute("aria-expanded", "false");
    fireEvent.click(button);
    fireEvent.change(await screen.findByLabelText("Run ID"), {
      target: { value: "run_9" },
    });
    await waitFor(() =>
      expect(api.calls.some((p) => p?.run_id === "run_9")).toBe(true),
    );
    expect(screen.getByRole("button", { name: "Filters (1)" })).toBeVisible();
  });

  it("keeps Refresh and Load more reachable", async () => {
    renderMcp(<ToolCallsTab gatewayId="gw-1" />);
    await screen.findByRole("list", { name: /tool calls/i });
    expect(screen.getByRole("button", { name: "Refresh" })).toBeInTheDocument();
    expect(screen.getByText(/2 calls shown/)).toBeInTheDocument();
  });

  it("sorts the cards from a Sort by select", async () => {
    renderMcp(<ToolCallsTab gatewayId="gw-1" />);
    await screen.findByRole("list", { name: /tool calls/i });
    fireEvent.mouseDown(screen.getByRole("combobox", { name: /sort by/i }));
    fireEvent.click(await screen.findByRole("option", { name: /slowest/i }));
    const items = screen.getAllByRole("listitem");
    expect(within(items[0]).getByText("find_account")).toBeInTheDocument();
  });

  it("keeps the grid and every filter in view at 640px and wider", async () => {
    setNarrow(false);
    renderMcp(<ToolCallsTab gatewayId="gw-1" />);
    expect(await screen.findByTestId("ag-grid")).toBeInTheDocument();
    expect(screen.queryByRole("list", { name: /tool calls/i })).toBeNull();
    // The four common filters stay inline; the rarer ones (Run ID among
    // them) are one click away behind More filters.
    for (const name of ["Time", "Outcome", "Server", "Tool"])
      expect(screen.getByRole("combobox", { name })).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "More filters" }));
    expect(await screen.findByLabelText("Run ID")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /^Filters/ })).toBeNull();
  });
});
