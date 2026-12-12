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

// A4: page-level inputs are 32 px, the height of the FilterSelects
// beside them; the theme's small field alone is shorter.
describe("Tool calls toolbar (r6b)", () => {
  it("makes the three ID fields 32 px high, like the filter selects", async () => {
    routeGets([demoToolCall()]);
    renderMcp(<ToolCallsTab gatewayId="gw-1" />);
    fireEvent.click(
      await screen.findByRole(
        "button",
        { name: "More filters" },
        { timeout: 5000 },
      ),
    );
    await screen.findByRole("textbox", { name: "Run ID" }, { timeout: 5000 });
    for (const name of ["Run ID", "Agent ID", "Key ID"]) {
      const field = screen.getByRole("textbox", { name });
      const root = field.closest(".MuiOutlinedInput-root");
      expect(getComputedStyle(root).height).toBe("32px");
    }
  });
});

// A17: the bar keeps one row of plain selects (no floating labels); the
// rarer filters sit behind More filters. A Key column that would only repeat
// the caller kind is left out.
describe("Tool calls filter bar (r6b, A17)", () => {
  it("shows Time, Outcome, Server and Tool inline and the rest behind More filters", async () => {
    routeGets([demoToolCall()]);
    const { container } = renderMcp(<ToolCallsTab gatewayId="gw-1" />);
    const more = await screen.findByRole(
      "button",
      { name: "More filters" },
      { timeout: 5000 },
    );
    for (const name of ["Time", "Outcome", "Server", "Tool"])
      expect(screen.getByRole("combobox", { name })).toBeInTheDocument();
    expect(screen.queryByRole("combobox", { name: "Billing mode" })).toBeNull();
    expect(screen.queryByRole("combobox", { name: "Latency" })).toBeNull();
    expect(screen.queryByRole("textbox", { name: "Run ID" })).toBeNull();
    expect(container.querySelector(".MuiInputLabel-root")).toBeNull();

    fireEvent.click(more);
    expect(more).toHaveAttribute("aria-expanded", "true");
    expect(
      await screen.findByRole("combobox", { name: "Billing mode" }),
    ).toBeInTheDocument();
    expect(
      screen.getByRole("combobox", { name: "Latency" }),
    ).toBeInTheDocument();
    for (const name of ["Run ID", "Agent ID", "Key ID"])
      expect(screen.getByRole("textbox", { name })).toHaveAttribute(
        "placeholder",
        name,
      );
    expect(container.querySelector(".MuiInputLabel-root")).toBeNull();
  });

  it("leaves out the Key column when no call has a named key", async () => {
    routeGets([demoToolCall({ principal_kind: "key" })]);
    const { container } = renderMcp(<ToolCallsTab gatewayId="gw-1" />);
    await screen.findAllByRole("row", {}, { timeout: 5000 });
    expect(container.querySelector('[data-col="outcome"]')).not.toBeNull();
    expect(container.querySelector('[data-col="key"]')).toBeNull();
  });
});
