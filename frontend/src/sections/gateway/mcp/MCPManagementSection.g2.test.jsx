import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { fireEvent, screen } from "@testing-library/react";
import { renderMcp } from "./testing/renderMcp";
import MCPManagementSection from "./MCPManagementSection";

const { resources, prompts, gateway, config, stub, status } = vi.hoisted(
  () => ({
    status: { current: {} },
    resources: vi.fn(() => ({ data: [] })),
    prompts: vi.fn(() => ({ data: [] })),
    gateway: { id: "gw-one" },
    config: { current: {} },
    stub: (label) => () => ({ default: () => `${label} body` }),
  }),
);
vi.mock("../context/useGatewayContext", () => ({
  useGatewayContext: () => ({ gatewayId: gateway.id }),
}));
vi.mock("../hooks/useGatewayAdmin", () => ({
  useGatewayAdmin: () => ({ canEdit: true }),
}));
vi.mock("../providers/hooks/useGatewayConfig", () => ({
  useGatewayConfig: () => config.current,
  useReloadConfig: () => ({ mutate: vi.fn() }),
}));
vi.mock("./hooks/useMCPConfig", () => ({
  useMCPStatus: () => ({ data: status.current }),
  useMCPResources: resources,
  useMCPPrompts: prompts,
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

beforeEach(() => {
  vi.clearAllMocks();
  gateway.id = "gw-one";
  config.current = { data: { mcp: { enabled: true, servers: {} } } };
  status.current = {
    enabled: true,
    features: {
      catalog: true,
      credential_vault: true,
      virtual_servers: true,
      tool_call_explorer: true,
    },
  };
});

import { shownMCPTabs } from "./tabs";

// G2: no greyed or disabled tab. A tab with nothing yet stays enabled and
// opens its own empty state.
describe("MCP tabs are never disabled (G2)", () => {
  it("shownMCPTabs marks no tab disabled, whatever is off", () => {
    const tabs = shownMCPTabs({
      clientOAuth: false,
      clientInstalls: false,
      toolCallExplorer: false,
      credentialVault: true,
      virtualServers: true,
      credentialVaultOff: true,
      virtualServersOff: true,
    });
    expect(tabs.filter((tab) => tab.disabled)).toEqual([]);
    expect(tabs.filter((tab) => tab.offNotice)).toEqual([]);
  });

  it("renders every tab enabled, including MCP clients, Connect and Tool calls", () => {
    status.current = {
      enabled: true,
      features: {
        catalog: true,
        credential_vault: true,
        virtual_servers: true,
        tool_call_explorer: false,
      },
    };
    renderMcp(<MCPManagementSection />);
    for (const tab of screen.getAllByRole("tab")) {
      expect(tab, tab.textContent).not.toBeDisabled();
      expect(tab, tab.textContent).not.toHaveAttribute("aria-disabled");
    }
  });

  it.each(["MCP clients", "Connect", "Tool calls"])(
    "opens %s when its capability is off",
    (name) => {
      renderMcp(<MCPManagementSection />);
      const match = new RegExp(`^${name}`);
      fireEvent.click(screen.getByRole("tab", { name: match }));
      expect(
        screen.getByRole("tab", { name: match, selected: true }),
      ).toBeInTheDocument();
    },
  );
});
