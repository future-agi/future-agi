import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { act, fireEvent, screen, within } from "@testing-library/react";

import { renderMcp } from "./testing/renderMcp";
import MCPManagementSection from "./MCPManagementSection";

// The Approvals tab and the phone shortcut show how many requests wait for
// a decision, from the Approvals tab's own query.
const state = vi.hoisted(() => ({
  approvals: true,
  rows: [],
  isError: false,
  enabledArg: [],
}));
const { stub } = vi.hoisted(() => ({
  stub: (label) => () => ({ default: () => `${label} body` }),
}));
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
    data: { enabled: true, features: { approvals: state.approvals } },
  }),
  useMCPResources: () => ({ data: [] }),
  useMCPPrompts: () => ({ data: [] }),
}));
vi.mock("./hooks/useMCPConfigPatch", () => ({
  useMCPConfigPatch: () => ({ mutate: vi.fn() }),
}));
vi.mock("./approvals/useApprovals", () => ({
  useApprovals: (gatewayId, enabled) => {
    state.enabledArg.push([gatewayId, enabled]);
    return enabled
      ? { data: state.rows, isError: state.isError }
      : { data: undefined, isError: false };
  },
  useApprovalDecision: () => ({ mutateAsync: vi.fn(), isPending: false }),
  approvalRoutesReady: () => true,
}));
vi.mock("./overview/OverviewTab", stub("Overview"));
vi.mock("./servers/ServersTab", stub("Servers"));
vi.mock("./virtual/VirtualServersTab", stub("Virtual servers"));
vi.mock("./calls/ToolCallsTab", stub("Tool calls"));
vi.mock("./credentials/CredentialsTab", stub("Credentials"));
vi.mock("./clients/MCPClientsTab", stub("MCP clients"));
vi.mock("./guardrails/GuardrailsTab", stub("Guardrails"));
vi.mock("./playground/PlaygroundTab", stub("Try a tool"));
vi.mock("./connect/ConnectTab", stub("Connect"));
vi.mock("./approvals/ApprovalsTab", stub("Approvals"));

const FUTURE = "2099-01-01T00:00:00Z";
const pending = (id) => ({
  approval_id: id,
  status: "pending",
  expires_at: FUTURE,
});

const originalMatchMedia = window.matchMedia;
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
  state.approvals = true;
  state.isError = false;
  state.enabledArg = [];
  state.rows = [
    pending("a"),
    pending("b"),
    { approval_id: "c", status: "approved", expires_at: FUTURE },
  ];
  setNarrow(false);
});
afterEach(() => {
  window.matchMedia = originalMatchMedia;
});

describe("the Approvals tab's pending count", () => {
  it("shows how many approvals are pending", () => {
    renderMcp(<MCPManagementSection />);
    const tab = screen.getByRole("tab", { name: "Approvals (2 pending)" });
    expect(tab.textContent).toBe("Approvals2(2 pending)");
    expect(screen.getByTestId("approvals-pending-count").textContent).toBe("2");
    expect(state.enabledArg).toContainEqual(["gw-one", true]);
  });

  it("shows the plain label when nothing is pending", () => {
    state.rows = [{ approval_id: "c", status: "denied", expires_at: FUTURE }];
    renderMcp(<MCPManagementSection />);
    expect(screen.getByRole("tab", { name: "Approvals" })).toBeInTheDocument();
    expect(screen.queryByTestId("approvals-pending-count")).toBeNull();
  });

  it("reads no approvals while the deployment has them off", () => {
    state.approvals = false;
    renderMcp(<MCPManagementSection />);
    expect(screen.getByRole("tab", { name: "Approvals" })).toBeInTheDocument();
    expect(screen.queryByTestId("approvals-pending-count")).toBeNull();
    expect(state.enabledArg.every(([, enabled]) => enabled === false)).toBe(
      true,
    );
  });

  it("shows no count when the list cannot be read", () => {
    state.isError = true;
    renderMcp(<MCPManagementSection />);
    expect(screen.getByRole("tab", { name: "Approvals" })).toBeInTheDocument();
  });
});

describe("responsive navigation", () => {
  it("keeps the focused desktop tab when approvals become unreadable", () => {
    const { rerender } = renderMcp(<MCPManagementSection />);
    const overview = screen.getByRole("tab", { name: "Overview" });
    act(() => overview.focus());
    expect(overview).toHaveFocus();
    expect(state.enabledArg).toContainEqual(["gw-one", true]);

    state.enabledArg = [];
    state.approvals = false;
    rerender(<MCPManagementSection />);

    expect(state.enabledArg).not.toContainEqual(["gw-one", true]);
    expect(screen.getByRole("tab", { name: "Overview" })).toBe(overview);
    expect(overview).toHaveFocus();
  });

  it("keeps the phone section picker open as approval availability changes", () => {
    setNarrow(true);
    const { rerender } = renderMcp(<MCPManagementSection />);
    fireEvent.mouseDown(screen.getByRole("combobox", { name: /^Section\b/ }));
    const menu = screen.getByRole("listbox");
    expect(
      within(menu).getByRole("option", { name: "Approvals (2 pending)" }),
    ).toBeVisible();

    state.approvals = false;
    rerender(<MCPManagementSection />);

    expect(screen.getByRole("listbox")).toBe(menu);
    expect(
      within(menu).getByRole("option", { name: "Approvals" }),
    ).toBeVisible();

    state.approvals = true;
    rerender(<MCPManagementSection />);

    expect(screen.getByRole("listbox")).toBe(menu);
    expect(
      within(menu).getByRole("option", { name: "Approvals (2 pending)" }),
    ).toBeVisible();
  });

  it("shows the pending approvals shortcut beside the phone section picker", () => {
    setNarrow(true);
    renderMcp(<MCPManagementSection />);
    expect(screen.getByRole("combobox", { name: /^Section\b/ })).toBeVisible();
    expect(
      screen.getByRole("button", { name: "Approvals (2 pending)" }),
    ).toBeVisible();
    expect(screen.getByTestId("approvals-pending-count")).toHaveTextContent(
      "2",
    );
  });

  it("keeps the wrapping row, without arrows, at 640 px and up", () => {
    const { container } = renderMcp(<MCPManagementSection />);
    expect(container.querySelector(".MuiTabs-scrollableX")).toBeNull();
    expect(container.querySelector(".MuiTabScrollButton-root")).toBeNull();
  });
});
