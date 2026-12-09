import React from "react";
import { beforeEach, afterEach, describe, expect, it, vi } from "vitest";
import { fireEvent, screen } from "@testing-library/react";

import { renderMcp, DEMO_MCP, demoToolCall } from "../testing/renderMcp";
import ToolCallsTab from "./ToolCallsTab";

vi.mock("src/hooks/use-responsive", () => ({ useResponsive: () => false }));
vi.mock("ag-grid-react", async () => {
  const { MockAgGrid } = await import("../testing/agGridMock");
  return { AgGridReact: MockAgGrid };
});
const api = vi.hoisted(() => ({ get: vi.fn() }));
vi.mock("src/utils/axios", async (importOriginal) => {
  const actual = await importOriginal();
  return { ...actual, default: { ...actual.default, get: api.get } };
});

const LIST_URL = "/agentcc/mcp/tool-calls/";
const KEY_ID = "key_5bedce7c58ba2ea7428d44be";
const VS_ID = "vs_01M5CA9CSQ7WV0A7Z7W8T71E58";
const APPROVAL_ID = "apr_01HZZZZZZZZZZZZZZZZZZZZZZZ";

function routeGets(rows, { pendingList = false } = {}) {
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
      return {
        data: { result: { mcp: { ...DEMO_MCP, virtual_servers: {} } } },
      };
    if (url === "/agentcc/gateways/gw-1/mcp-tools/")
      return { data: { result: [] } };
    if (url === "/agentcc/api-keys/")
      return {
        data: { result: [{ gateway_key_id: KEY_ID, gatewayKeyId: KEY_ID }] },
      };
    if (url === LIST_URL) {
      if (pendingList) return new Promise(() => {});
      return { data: { next: null, results: rows } };
    }
    if (url === "/agentcc/siem/destinations/")
      return {
        data: { result: { export_available: false, destinations: [] } },
      };
    if (url === "/agentcc/siem/deliveries/")
      return { data: { result: { deliveries: [] } } };
    throw new Error(`unexpected GET ${url}`);
  });
}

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

beforeEach(() => {
  api.get.mockReset();
  setNarrow(false);
});
afterEach(() => {
  window.matchMedia = original;
});

describe("Tool calls (ux-r5-g1)", () => {
  it("never prints a key id or virtual server id as content", async () => {
    routeGets([demoToolCall({ principal_kind: "" })]);
    const { container } = renderMcp(<ToolCallsTab gatewayId="gw-1" />);
    await screen.findByRole("row", {}, { timeout: 5000 });
    // No call's key has a name, so the grid leaves the Key column out.
    expect(await screen.findByText("Deleted virtual server")).toBeTruthy();
    expect(container.textContent).not.toContain(KEY_ID);
    expect(container.textContent).not.toContain(VS_ID);
  });

  it("keeps the approval id out of the drawer and inside Copy reference", async () => {
    routeGets([
      demoToolCall({
        outcomes: {
          approval: { approval_id: APPROVAL_ID, status: "approved" },
        },
      }),
    ]);
    renderMcp(<ToolCallsTab gatewayId="gw-1" />);
    const row = await screen.findAllByRole("row");
    fireEvent.click(row[row.length - 1]);
    await screen.findByText("Approval");
    expect(document.body.textContent).not.toContain(APPROVAL_ID);
    expect(document.body.textContent).toContain("Approved");
    expect(
      screen.getAllByRole("button", { name: /Copy reference/ }).length,
    ).toBeGreaterThan(0);
  });

  it("uses 32px toolbar controls: no small buttons, no 30px inputs", async () => {
    routeGets([demoToolCall()]);
    renderMcp(<ToolCallsTab gatewayId="gw-1" />);
    await screen.findByRole("row", {}, { timeout: 5000 });
    for (const name of ["Export", "Refresh"]) {
      const button = screen.getByRole("button", { name: new RegExp(name) });
      expect(button.className).not.toMatch(/sizeSmall/);
    }
    fireEvent.click(screen.getByRole("button", { name: "More filters" }));
    const field = screen.getByRole("textbox", { name: "Run ID" });
    const root = field.closest(".MuiOutlinedInput-root");
    const css = Array.from(document.querySelectorAll("style"))
      .map((s) => s.textContent)
      .join("");
    expect(css).not.toMatch(/height:\s*30px/);
    expect(root).toBeTruthy();
  });

  it("shows stacked card skeletons, not a grid, while loading at 390", async () => {
    setNarrow(true);
    routeGets([], { pendingList: true });
    renderMcp(<ToolCallsTab gatewayId="gw-1" />);
    expect(await screen.findByTestId("stacked-cards-skeleton")).toBeTruthy();
    expect(screen.queryByTestId("ag-grid")).toBeNull();
  });
});
