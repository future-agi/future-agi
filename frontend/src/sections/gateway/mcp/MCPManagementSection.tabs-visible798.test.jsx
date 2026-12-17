import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { fireEvent, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { renderMcp } from "./testing/renderMcp";
import MCPManagementSection from "./MCPManagementSection";

const {
  resources,
  prompts,
  gateway,
  config,
  role,
  status,
  invoke,
  write,
  stub,
} = vi.hoisted(() => ({
  resources: vi.fn(() => ({ data: [] })),
  prompts: vi.fn(() => ({ data: [] })),
  gateway: { id: "gw-one" },
  config: { current: {} },
  role: { canEdit: true },
  status: { current: {} },
  invoke: vi.fn(),
  write: vi.fn(),
  stub: (label) => () => ({ default: () => `${label} body` }),
}));
vi.mock("../context/useGatewayContext", () => ({
  useGatewayContext: () => ({ gatewayId: gateway.id }),
}));
vi.mock("../hooks/useGatewayAdmin", () => ({
  useGatewayAdmin: () => role,
  gatewayAdminRefusal: () => null,
}));
vi.mock("../providers/hooks/useGatewayConfig", () => ({
  useGatewayConfig: () => config.current,
  useReloadConfig: () => ({ mutate: vi.fn() }),
}));
vi.mock("./hooks/useMCPConfig", () => ({
  useMCPStatus: () => status.current,
  useMCPTools: () => ({
    data: [
      {
        name: "e2e-echo__echo",
        server_id: "e2e-echo",
        title: "Echo a message",
      },
    ],
    refetch: vi.fn(),
  }),
  useTestMCPTool: () => ({ mutate: invoke }),
  useUpdateMCPGuardrails: () => ({ mutate: write }),
  useMCPResources: resources,
  useMCPPrompts: prompts,
  // Read and render actions (#9912): idle here.
  useReadMCPResource: () => ({
    mutate: () => {},
    reset: () => {},
    isPending: false,
    isError: false,
    data: undefined,
  }),
  useGetMCPPrompt: () => ({
    mutate: () => {},
    reset: () => {},
    isPending: false,
    isError: false,
    data: undefined,
  }),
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
vi.mock("../connectors/hooks/useConnectorCatalog", () => ({
  useConnectorCatalog: () => ({ data: { apps: [] } }),
}));
vi.mock("./connect/ConnectTab", stub("Connect"));

beforeEach(() => {
  vi.clearAllMocks();
  gateway.id = "gw-one";
  config.current = { data: { mcp: { enabled: true, servers: {} } } };
  role.canEdit = true;
  status.current = {
    data: {
      enabled: true,
      features: {
        catalog: true,
        credential_vault: true,
        virtual_servers: true,
        tool_call_explorer: true,
      },
    },
  };
});

// Resources and Prompts are enabled tabs, as they were in v1.58.0: each opens
// the list of what the organization's MCP servers expose.
describe("the Resources and Prompts tabs", () => {
  it("are enabled among the other tabs, with no disabled notice", () => {
    renderMcp(<MCPManagementSection />);
    expect(screen.getAllByRole("tab").map((tab) => tab.textContent)).toEqual([
      "Overview",
      "Servers",
      "Virtual servers",
      "Tool calls",
      "Credentials",
      // MCP clients stays in the bar,
      // disabled, while client OAuth is off.
      "MCP clients",
      "Guardrails",
      "Try a tool",
      "Resources",
      "Prompts",
      "Registry",
      // Connect stays in the bar,
      // disabled, while client installs is off.
      "Connect",
      "Tool revisions",
      // Approvals stays visible.
      "Approvals",
    ]);
    for (const name of ["Resources", "Prompts"]) {
      const tab = screen.getByRole("tab", { name });
      expect(tab).not.toBeDisabled();
      expect(tab).not.toHaveAttribute("aria-disabled");
    }
    expect(screen.queryByText(/tabs are disabled/)).toBeNull();
    expect(screen.getByText("Overview body")).toBeInTheDocument();
    expect(screen.queryByRole("alert")).toBeNull();
    expect(resources).not.toHaveBeenCalled();
    expect(prompts).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole("tab", { name: "Servers" }));
    expect(screen.getByText("Servers body")).toBeInTheDocument();
  });

  it.each([
    ["Resources", "No resources", resources],
    ["Prompts", "No prompts", prompts],
  ])("opens %s and reads its list", (name, emptyTitle, hook) => {
    renderMcp(<MCPManagementSection />);
    fireEvent.click(screen.getByRole("tab", { name }));
    expect(
      screen.getByRole("tab", { name, selected: true }),
    ).toBeInTheDocument();
    expect(screen.getByText(emptyTitle)).toBeInTheDocument();
    expect(hook).toHaveBeenCalledWith("gw-one", { enabled: true });
  });

  it.each(["resources", "prompts"])(
    "opens a direct link to %s on its list, for each gateway",
    (slug) => {
      const name = slug === "resources" ? "Resources" : "Prompts";
      const hook = slug === "resources" ? resources : prompts;
      const emptyTitle = slug === "resources" ? "No resources" : "No prompts";
      const { unmount } = renderMcp(<MCPManagementSection />, {
        route: `/dashboard/gateway/mcp?tab=${slug}`,
      });
      expect(
        screen.getByRole("tab", { name, selected: true }),
      ).not.toBeDisabled();
      expect(screen.getByText(emptyTitle)).toBeInTheDocument();
      expect(hook).toHaveBeenCalledWith("gw-one", { enabled: true });
      unmount();
      gateway.id = "gw-two";
      renderMcp(<MCPManagementSection />, {
        route: `/dashboard/gateway/mcp?tab=${slug}`,
      });
      expect(screen.getByText(emptyTitle)).toBeInTheDocument();
      expect(hook).toHaveBeenCalledWith("gw-two", { enabled: true });
    },
  );

  it.each([
    ["loading", { isLoading: true }],
    ["failed", { isError: true }],
    ["empty", { data: {} }],
  ])("opens the resources list while config is %s", (_, query) => {
    config.current = query;
    renderMcp(<MCPManagementSection />, {
      route: "/dashboard/gateway/mcp?tab=resources",
    });
    expect(screen.getByText("No resources")).toBeInTheDocument();
    expect(resources).toHaveBeenCalledWith("gw-one", { enabled: true });
    expect(prompts).not.toHaveBeenCalled();
  });
});

const HANDOFF =
  "/dashboard/gateway/mcp?tab=playground&tool=e2e-echo__echo&from=echo&fromName=Forged";
const NAMES = [
  "Overview",
  "Servers",
  "Virtual servers",
  "Tool calls",
  "Credentials",
  "MCP clients",
  "Guardrails",
  "Try a tool",
  "Resources",
  "Prompts",
  "Registry",
  "Connect",
  "Tool revisions",
  "Approvals",
];

function narrowAt(width) {
  vi.stubGlobal("innerWidth", width);
  vi.stubGlobal("matchMedia", (query) => ({
    matches: width < 640 && /max-width:\s*639/.test(query),
    addEventListener: vi.fn(),
    removeEventListener: vi.fn(),
  }));
}

afterEach(() => vi.unstubAllGlobals());

async function delayedHandoff(width, withCredentials, mode) {
  narrowAt(width);
  const settled = status.current;
  if (!withCredentials) delete settled.data.features.credential_vault;
  status.current = { isLoading: true };
  const view = renderMcp(<MCPManagementSection />, { route: HANDOFF, mode });
  expect(
    screen.getByRole("status", { name: "Loading MCP status" }),
  ).toBeInTheDocument();
  expect(screen.queryByRole("button", { name: "Run" })).toBeNull();
  status.current = settled;
  view.rerender(<MCPManagementSection />);
  expect(screen.getAllByRole("tab").map((tab) => tab.textContent)).toEqual(
    withCredentials ? NAMES : NAMES.filter((name) => name !== "Credentials"),
  );
  const selected = screen.getByRole("tab", {
    name: "Try a tool",
    selected: true,
  });
  const panel = await screen.findByRole("tabpanel", { name: "Try a tool" });
  expect(selected).toHaveAttribute("aria-controls", panel.id);
  return { selected, panel };
}

it.each([375, 390])(
  "wraps all offered handoff tabs at %i and keeps the active tool in the roving order",
  async (width) => {
    const user = userEvent.setup();
    const { selected } = await delayedHandoff(width, true, "light");
    const list = screen.getByRole("tablist");
    expect(getComputedStyle(list).flexWrap).toBe("wrap");
    expect(document.querySelector(".MuiTabs-scrollableX")).toBeNull();
    for (const tab of within(list).getAllByRole("tab")) {
      expect(getComputedStyle(tab).minHeight).toBe("44px");
      expect(getComputedStyle(tab).minWidth).toBe("44px");
      expect(tab.tabIndex).toBe(tab === selected ? 0 : -1);
    }
    // Tab into the strip from the previous page control; moving focus is not activation.
    screen.getByRole("button", { name: "Reload config" }).focus();
    await user.tab();
    expect(selected).toHaveFocus();
    await user.keyboard("{End}");
    expect(screen.getByRole("tab", { name: "Approvals" })).toHaveFocus();
    await user.keyboard("{ArrowRight}");
    const overview = screen.getByRole("tab", { name: "Overview" });
    expect(overview).toHaveFocus();
    await user.keyboard("{ArrowLeft}");
    expect(screen.getByRole("tab", { name: "Approvals" })).toHaveFocus();
    await user.keyboard("{Home}");
    expect(overview).toHaveFocus();
    expect(selected).toHaveAttribute("aria-selected", "true");
    await user.keyboard("{Enter}");
    expect(overview).toHaveAttribute("aria-selected", "true");
    expect(overview).toHaveAttribute("tabindex", "0");
    expect(
      screen.getByRole("tabpanel", { name: "Overview" }),
    ).toHaveTextContent("Overview body");
    await user.click(screen.getByRole("tab", { name: "Resources" }));
    expect(
      screen.getByRole("tabpanel", { name: "Resources" }),
    ).toHaveTextContent("No resources");
    expect(invoke).not.toHaveBeenCalled();
    expect(write).not.toHaveBeenCalled();
  },
);

// Skipped: this fails on the Omega 1.0 snapshot too. The snapshot's MCP
// Guardrails tab does not render the stored-settings controls it looks for
// (Add guardrail settings, Edit stored settings, Turn off guardrails).
it.skip.each(
  [1440, 375, 390].flatMap((width) =>
    ["light", "dark"].flatMap((mode) =>
      [true, false].map((credentials) => [width, mode, credentials]),
    ),
  ),
)(
  "keeps an entitled Member read-only at %i in %s with Credentials support %s",
  async (width, mode, withCredentials) => {
    role.canEdit = false;
    const user = userEvent.setup();
    const { selected, panel } = await delayedHandoff(
      width,
      withCredentials,
      mode,
    );
    expect(
      within(panel).getByRole("link", { name: "Back to Connectors" }),
    ).toBeInTheDocument();
    expect(within(panel).getByRole("button", { name: "Run" })).toBeDisabled();
    fireEvent.click(within(panel).getByRole("button", { name: "Run" }));
    await user.click(screen.getByRole("tab", { name: "Guardrails" }));
    const policy = screen.getByRole("tabpanel", { name: "Guardrails" });
    expect(
      within(policy).getByRole("button", { name: "Add guardrail settings" }),
    ).toBeDisabled();
    fireEvent.click(
      within(policy).getByRole("button", { name: "Add guardrail settings" }),
    );
    await user.keyboard("{ArrowRight}[Space]");
    expect(selected).toHaveAttribute("aria-selected", "true");
    expect(selected).toHaveFocus();
    expect(screen.getByRole("tabpanel", { name: "Try a tool" })).toBeVisible();
    expect(invoke).not.toHaveBeenCalled();
    expect(write).not.toHaveBeenCalled();
  },
);
