import React from "react";
import { describe, expect, it, vi } from "vitest";
import { afterEach, beforeEach } from "vitest";
import { fireEvent, screen, within } from "@testing-library/react";

import { renderMcp } from "./testing/renderMcp";
import MCPManagementSection from "./MCPManagementSection";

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
  useMCPStatus: () => ({ data: { enabled: true, features: {} } }),
  useMCPResources: () => ({ data: [] }),
  useMCPPrompts: () => ({ data: [] }),
}));
vi.mock("./hooks/useMCPConfigPatch", () => ({
  useMCPConfigPatch: () => ({ mutate: vi.fn() }),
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
afterEach(() => {
  window.matchMedia = original;
});

describe("MCP section navigation", () => {
  beforeEach(() => setNarrow(true));

  it("lists the sections in a picker below 640px", () => {
    renderMcp(<MCPManagementSection />);
    const picker = screen.getByRole("combobox", { name: /^Section\b/ });
    expect(picker).toHaveTextContent("Overview");
    expect(screen.queryByRole("tablist")).not.toBeInTheDocument();
    fireEvent.mouseDown(picker);
    const menu = screen.getByRole("listbox");
    expect(within(menu).getAllByRole("option").length).toBeGreaterThan(10);
  });

  it("keeps the wrapping row at 640px and up", () => {
    setNarrow(false);
    const { container } = renderMcp(<MCPManagementSection />);
    expect(container.querySelector(".MuiTabs-scrollableX")).toBeNull();
    expect(getComputedStyle(screen.getByRole("tablist")).flexWrap).toBe("wrap");
  });
});
