import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { fireEvent, screen, within } from "@testing-library/react";

import { renderMcp, DEMO_MCP, demoToolCall } from "../testing/renderMcp";
import ToolCallsTab from "./ToolCallsTab";

// The Tool calls tab with the explorer switch off opens its own empty state
// (never a blank tab). At phone width the eight filters collapse into one
// Filters button and the results are a stacked card list.

vi.mock("ag-grid-react", async () => {
  const { MockAgGrid } = await import("../testing/agGridMock");
  return { AgGridReact: MockAgGrid };
});
const phone = { on: false };
const originalMatchMedia = window.matchMedia;
function applyPhone() {
  window.matchMedia = vi.fn((query) => ({
    matches: phone.on && /max-width:\s*639/.test(query),
    media: query,
    onchange: null,
    addListener: () => {},
    removeListener: () => {},
    addEventListener: () => {},
    removeEventListener: () => {},
    dispatchEvent: () => false,
  }));
}
const api = vi.hoisted(() => ({ get: vi.fn() }));
vi.mock("src/utils/axios", async (importOriginal) => {
  const actual = await importOriginal();
  return { ...actual, default: { ...actual.default, get: api.get } };
});

const local = (...args) => new Date(...args).toISOString();
const LIST_URL = "/agentcc/mcp/tool-calls/";

function routeGets(rows, { explorer = true, status } = {}) {
  api.get.mockImplementation(async (url) => {
    if (url === "/agentcc/gateways/gw-1/mcp-status/") {
      if (status) throw status;
      return {
        data: {
          result: {
            enabled: true,
            features: { tool_call_explorer: explorer },
          },
        },
      };
    }
    if (url === "/agentcc/gateways/gw-1/config/")
      return { data: { result: { mcp: DEMO_MCP } } };
    if (url === "/agentcc/gateways/gw-1/mcp-tools/")
      return { data: { result: [] } };
    if (url === "/agentcc/api-keys/") return { data: { result: [] } };
    if (url === LIST_URL) return { data: { next: null, results: rows } };
    throw new Error(`unexpected GET ${url}`);
  });
}

beforeEach(() => {
  api.get.mockReset();
  phone.on = false;
  applyPhone();
  vi.useFakeTimers({ toFake: ["Date"] });
  vi.setSystemTime(new Date(2026, 10, 22, 9, 0, 0));
});
afterEach(() => {
  vi.useRealTimers();
  window.matchMedia = originalMatchMedia;
});

describe("Tool calls tab, explorer switch off", () => {
  it("shows Not available in this deployment with the reason and no action", async () => {
    routeGets([], { explorer: false });
    const { container } = renderMcp(<ToolCallsTab gatewayId="gw-1" />);
    expect(
      await screen.findByText("Not available in this deployment"),
    ).toBeInTheDocument();
    expect(
      screen.getByText(
        "The tool-call log is switched off for this deployment, so no calls are listed here.",
      ),
    ).toBeInTheDocument();
    expect(container.querySelector("button")).toBeNull();
    expect(api.get.mock.calls.filter(([url]) => url === LIST_URL)).toHaveLength(
      0,
    );
  });

  it("says the page could not be loaded when the status is unread, with Try again", async () => {
    routeGets([], { status: new Error("down") });
    renderMcp(<ToolCallsTab gatewayId="gw-1" />);
    expect(
      await screen.findByText(/Tool calls could not be loaded/),
    ).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Try again" })).toBeInTheDocument();
    expect(screen.queryByText("Not available in this deployment")).toBeNull();
  });

  it("shows a loading state, not an empty page, while the status is read", () => {
    api.get.mockImplementation(() => new Promise(() => {}));
    const { container } = renderMcp(<ToolCallsTab gatewayId="gw-1" />);
    expect(container).not.toBeEmptyDOMElement();
    expect(screen.queryByText("Not available in this deployment")).toBeNull();
  });
});

describe("Tool calls tab at phone width", () => {
  const rows = () => [
    demoToolCall({ id: 1, started_at: local(2026, 10, 22, 6, 41, 36) }),
    demoToolCall({
      id: 2,
      outcome: "denied",
      started_at: local(2025, 9, 20, 3, 1, 40),
    }),
  ];

  it("collapses the filters into one Filters button with a count badge", async () => {
    phone.on = true;
    applyPhone();
    routeGets(rows());
    renderMcp(<ToolCallsTab gatewayId="gw-1" />, {
      route: "/?server=crm-tools",
    });
    const button = await screen.findByRole("button", { name: /^Filters/ });
    expect(button).toHaveTextContent("Filters (1)");
    expect(screen.queryByLabelText("Run ID")).toBeNull();
    expect(screen.queryByLabelText("Outcome")).toBeNull();
    fireEvent.click(button);
    expect(await screen.findByLabelText("Run ID")).toBeVisible();
    expect(screen.getByLabelText("Agent ID")).toBeVisible();
    expect(screen.getByLabelText("Key ID")).toBeVisible();
    for (const name of ["Billing mode", "Server", "Tool", "Outcome", "Latency"])
      expect(screen.getByLabelText(name)).toBeInTheDocument();
  });

  it("lists the calls as cards, with the ruled time, and opens the drawer", async () => {
    phone.on = true;
    applyPhone();
    routeGets(rows());
    renderMcp(<ToolCallsTab gatewayId="gw-1" />);
    const list = await screen.findByRole("list", { name: "Tool calls" });
    expect(screen.queryByTestId("ag-grid")).toBeNull();
    const cards = within(list).getAllByRole("listitem");
    expect(cards).toHaveLength(2);
    const today = within(cards[0]).getByText("06:41 AM");
    expect(today.tagName).toBe("TIME");
    expect(cards[0].textContent).not.toMatch(/:36/);
    expect(within(cards[0]).getByText("Success")).toBeInTheDocument();
    expect(within(cards[0]).getByText("support-tools")).toBeInTheDocument();
    expect(within(cards[0]).getByText(/103 ms/)).toBeInTheDocument();
    expect(
      within(cards[1]).getByText("Oct 20, 2025, 03:01 AM"),
    ).toBeInTheDocument();
    expect(within(cards[1]).getByText("Denied")).toBeInTheDocument();
    fireEvent.click(within(cards[0]).getByRole("button"));
    expect(await screen.findByRole("dialog")).toBeInTheDocument();
  });

  it("keeps the desktop grid and the eight filters at desktop width", async () => {
    routeGets(rows());
    renderMcp(<ToolCallsTab gatewayId="gw-1" />);
    expect(await screen.findAllByRole("row")).toHaveLength(2);
    // The four common filters stay inline; the rarer ones (Run ID among
    // them) are one click away behind More filters.
    for (const name of ["Time", "Outcome", "Server", "Tool"])
      expect(screen.getByRole("combobox", { name })).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "More filters" }));
    expect(await screen.findByLabelText("Run ID")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /^Filters/ })).toBeNull();
    expect(screen.queryByRole("list", { name: "Tool calls" })).toBeNull();
  });
});
