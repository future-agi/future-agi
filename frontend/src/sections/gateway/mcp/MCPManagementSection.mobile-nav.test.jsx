import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { fireEvent, screen, within } from "@testing-library/react";
import { useSearchParams } from "react-router-dom";

import MCPManagementSection from "./MCPManagementSection";
import { renderMcp } from "./testing/renderMcp";

const state = vi.hoisted(() => ({ count: 2 }));
vi.mock("../context/useGatewayContext", () => ({
  useGatewayContext: () => ({ gatewayId: "gw-one" }),
}));
vi.mock("../hooks/useGatewayAdmin", () => ({
  useGatewayAdmin: () => ({ canEdit: true }),
}));
vi.mock("../providers/hooks/useGatewayConfig", () => ({
  useGatewayConfig: () => ({ data: { mcp: { enabled: true, servers: {} } } }),
  useReloadConfig: () => ({ mutate: vi.fn() }),
}));
vi.mock("./hooks/useMCPConfig", () => ({
  useMCPStatus: () => ({
    data: {
      enabled: true,
      features: { approvals: true, tool_call_explorer: true },
    },
  }),
}));
vi.mock("./hooks/useMCPConfigPatch", () => ({
  useMCPConfigPatch: () => ({ mutate: vi.fn() }),
}));
vi.mock("./hooks/usePendingApprovalCount", () => ({
  usePendingApprovalCount: (_, enabled) => (enabled ? state.count : 0),
}));
vi.mock("./overview/OverviewTab", () => ({ default: () => "Overview body" }));
vi.mock("./calls/ToolCallsTab", () => ({ default: () => "Tool calls body" }));
vi.mock("./approvals/ApprovalsTab", () => ({
  default: () => "Approvals body",
}));

const originalMatchMedia = window.matchMedia;
beforeEach(() => {
  state.count = 2;
  window.matchMedia = vi.fn((query) => ({
    matches: /max-width:\s*639/.test(query),
    media: query,
    addListener: () => {},
    removeListener: () => {},
    addEventListener: () => {},
    removeEventListener: () => {},
  }));
});
afterEach(() => {
  window.matchMedia = originalMatchMedia;
});

function QueryProbe() {
  const [params] = useSearchParams();
  return <output data-testid="query">{params.toString()}</output>;
}

const picker = () => screen.getByRole("combobox", { name: /^Section\b/ });
const shortcut = { name: "Approvals (2 pending)" };

function renderCalls() {
  renderMcp(
    <>
      <MCPManagementSection />
      <QueryProbe />
    </>,
    { route: "/dashboard/gateway/mcp?tab=calls&call=7" },
  );
}

describe("MCP navigation on a phone", () => {
  it("shows the active section and a shortcut to pending approvals", () => {
    renderCalls();
    expect(picker()).toHaveTextContent("Tool calls");
    const approvals = screen.getByRole("button", shortcut);
    expect(within(approvals).getByText("2")).toBeVisible();
    fireEvent.click(approvals);
    expect(picker()).toHaveTextContent("Approvals (2 pending)");
    expect(picker()).toHaveFocus();
    expect(screen.getByText("Approvals body")).toBeVisible();
    expect(screen.queryByRole("button", shortcut)).not.toBeInTheDocument();
    expect(screen.getByTestId("query")).toHaveTextContent(
      "tab=approvals&call=7",
    );
  });

  it("shows the pending count in the section menu and keeps the tab links", () => {
    renderCalls();
    fireEvent.mouseDown(picker());
    const approvals = screen.getByRole("option", shortcut);
    expect(approvals).toBeVisible();
    fireEvent.click(approvals);
    expect(picker()).toHaveTextContent("Approvals (2 pending)");
    fireEvent.mouseDown(picker());
    fireEvent.click(screen.getByRole("option", { name: "Overview" }));
    expect(picker()).toHaveTextContent("Overview");
    expect(screen.getByTestId("query")).toHaveTextContent(/^call=7$/);
  });

  it("shows no count or shortcut when nothing needs review", () => {
    state.count = 0;
    renderCalls();
    expect(picker()).toHaveTextContent("Tool calls");
    expect(screen.queryByRole("button", { name: /Approvals/ })).toBeNull();
    fireEvent.mouseDown(picker());
    expect(screen.getByRole("option", { name: "Approvals" })).toBeVisible();
  });
});
