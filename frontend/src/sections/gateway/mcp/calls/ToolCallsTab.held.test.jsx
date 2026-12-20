import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { fireEvent, screen, within } from "@testing-library/react";

import { renderMcp, DEMO_MCP, demoToolCall } from "../testing/renderMcp";
import ToolCallsTab from "./ToolCallsTab";

// A call held at the approval gate (error_code approval_required) reads as an
// amber outcome in the grid, on a phone's cards and in the drawer. The drawer
// and cards explain that the tool did not run. A call really denied stays a
// red "Denied" with no approval link.

vi.mock("ag-grid-react", async () => {
  const { MockAgGrid } = await import("../testing/agGridMock");
  return { AgGridReact: MockAgGrid };
});
vi.mock("src/components/traceDetail/TraceDetailDrawerV2", () => ({
  default: () => null,
}));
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

const LIST_URL = "/agentcc/mcp/tool-calls/";
const approvalId = "aB3_-".repeat(30);
const approvalHref = `/dashboard/gateway/mcp?tab=approvals&approval=${approvalId}`;

function routeGets(rows) {
  api.get.mockImplementation(async (url) => {
    if (url === "/agentcc/gateways/gw-1/mcp-status/")
      return {
        data: {
          result: { enabled: true, features: { tool_call_explorer: true } },
        },
      };
    if (url === "/agentcc/gateways/gw-1/config/")
      return { data: { result: { mcp: DEMO_MCP } } };
    if (url === "/agentcc/gateways/gw-1/mcp-tools/")
      return { data: { result: [] } };
    if (url === "/agentcc/api-keys/") return { data: { result: [] } };
    if (url === LIST_URL) return { data: { next: null, results: rows } };
    throw new Error(`unexpected GET ${url}`);
  });
}

const held = (overrides = {}) =>
  demoToolCall({
    id: 7,
    tool: "mailgun__send_message",
    upstream_tool: "send_message",
    server_id: "mailgun",
    outcome: "denied",
    error_class: "approval_required",
    error_code: "approval_required",
    error_origin: "gateway",
    error_message: "Approval is required.",
    content_mode: "metadata",
    outcomes: {
      attempts: [
        { step: "gateway", result: "denied", code: "approval_required" },
      ],
      approval: { approval_id: approvalId, status: "pending" },
      limits: {},
    },
    ...overrides,
  });
const denied = (overrides = {}) =>
  demoToolCall({
    id: 8,
    outcome: "denied",
    error_class: "budget",
    error_code: "tool_budget_exhausted",
    content_mode: "metadata",
    ...overrides,
  });

beforeEach(() => {
  api.get.mockReset();
  phone.on = false;
  applyPhone();
});
afterEach(() => {
  window.matchMedia = originalMatchMedia;
});

describe("a call held for approval", () => {
  it("shows a review link in the held outcome cell without opening the drawer", async () => {
    routeGets([held(), denied({ approval_id: approvalId })]);
    renderMcp(<ToolCallsTab gatewayId="gw-1" />);
    const rows = await screen.findAllByRole("row");
    expect(rows).toHaveLength(2);
    const outcome = (row) => within(row.querySelector('[data-col="outcome"]'));
    expect(outcome(rows[0]).getByText("Held for approval")).toBeVisible();
    expect(outcome(rows[1]).getByText("Denied")).toBeVisible();
    expect(
      outcome(rows[1]).queryByRole("link", { name: "Review approval" }),
    ).toBeNull();
    const link = outcome(rows[0]).getByRole("link", {
      name: "Review approval",
    });
    expect(link).toHaveAttribute("href", approvalHref);
    fireEvent.click(link);
    expect(screen.queryByRole("dialog")).toBeNull();
  });

  it("opens a drawer that links to its approval card", async () => {
    routeGets([held(), denied()]);
    renderMcp(<ToolCallsTab gatewayId="gw-1" />);
    const rows = await screen.findAllByRole("row");
    fireEvent.click(rows[0]);
    const drawer = await screen.findByRole("dialog");
    expect(
      within(drawer).getByText("Held for approval - not run"),
    ).toBeInTheDocument();
    expect(within(drawer).queryByText("Denied")).toBeNull();
    const link = within(drawer).getByRole("link", {
      name: "Review approval",
    });
    expect(link.getAttribute("href")).toBe(approvalHref);
  });

  it("omits the approval link when the record names no approval", async () => {
    routeGets([held({ outcomes: undefined })]);
    renderMcp(<ToolCallsTab gatewayId="gw-1" />);
    fireEvent.click((await screen.findAllByRole("row"))[0]);
    const drawer = await screen.findByRole("dialog");
    expect(
      within(drawer).queryByRole("link", { name: /approval/i }),
    ).toBeNull();
  });

  it("gives a really denied call no approval link", async () => {
    routeGets([denied({ approval_id: approvalId })]);
    renderMcp(<ToolCallsTab gatewayId="gw-1" />);
    fireEvent.click((await screen.findAllByRole("row"))[0]);
    const drawer = await screen.findByRole("dialog");
    expect(within(drawer).getByText("Denied")).toBeInTheDocument();
    expect(
      within(drawer).queryByText("Held for approval - not run"),
    ).toBeNull();
    expect(
      within(drawer).queryByRole("link", { name: "Review approval" }),
    ).toBeNull();
  });

  it("reads Held for approval - not run on a phone's card", async () => {
    phone.on = true;
    applyPhone();
    routeGets([held(), denied()]);
    renderMcp(<ToolCallsTab gatewayId="gw-1" />);
    const list = await screen.findByRole("list", { name: "Tool calls" });
    const cards = within(list).getAllByRole("listitem");
    expect(
      within(cards[0]).getByText("Held for approval - not run"),
    ).toBeInTheDocument();
    expect(
      within(cards[0]).getByRole("link", { name: "Review approval" }),
    ).toHaveAttribute("href", approvalHref);
    expect(within(cards[1]).getByText("Denied")).toBeInTheDocument();
  });
});
