import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen } from "@testing-library/react";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { HelmetProvider } from "react-helmet-async";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { palette } from "src/theme/palette";
import { typography } from "src/theme/typography";
import MCPManagementSection from "./MCPManagementSection";

const { statusQuery, configQuery } = vi.hoisted(() => ({
  statusQuery: { current: {} },
  configQuery: { current: {} },
}));

vi.mock("src/contexts/OrganizationContext", () => ({
  useOrganization: () => ({ currentOrganizationId: "org-a", orgLevel: 8 }),
}));
vi.mock("../context/useGatewayContext", () => ({
  useGatewayContext: () => ({ gatewayId: "gw-1", isLoading: false }),
}));
vi.mock("../providers/hooks/useGatewayConfig", async (importOriginal) => ({
  ...(await importOriginal()),
  useReloadConfig: () => ({ mutate: vi.fn(), isPending: false }),
  useGatewayConfig: () => configQuery.current,
}));
vi.mock("notistack", () => ({ enqueueSnackbar: vi.fn() }));
vi.mock("./hooks/useMCPConfig", () => ({
  useMCPStatus: () => ({
    isFetchedAfterMount: true,
    fetchStatus: "idle",
    ...statusQuery.current,
  }),
}));
vi.mock("./hooks/useMCPConfigPatch", () => ({
  useMCPConfigPatch: () => ({ mutate: vi.fn(), isPending: false }),
}));
vi.mock("./hooks/usePendingApprovalCount", () => ({
  usePendingApprovalCount: () => 0,
}));
vi.mock("./calls/SiemExportDrawer", () => ({ default: () => null }));

vi.mock("./overview/OverviewTab", () => ({ default: () => <div>overview tab</div> }));
vi.mock("./servers/ServersTab", () => ({ default: () => <div>servers tab</div> }));
vi.mock("./registry/RegistryTab", () => ({ default: () => <div>registry tab</div> }));
vi.mock("./connect/ConnectTab", () => ({ default: () => <div>connect tab</div> }));
vi.mock("./virtual/VirtualServersTab", () => ({ default: () => <div>virtual tab</div> }));
vi.mock("./guardrails/GuardrailsTab", () => ({ default: () => <div>guardrails tab</div> }));
vi.mock("./trust/TrustTab", () => ({ default: () => <div>trust tab</div> }));
vi.mock("./approvals/ApprovalsTab", () => ({ default: () => <div>approvals tab</div> }));
vi.mock("./calls/ToolCallsTab", () => ({ default: () => <div>calls tab</div> }));
vi.mock("./credentials/CredentialsTab", () => ({ default: () => <div>credentials tab</div> }));
vi.mock("./clients/MCPClientsTab", () => ({ default: () => <div>clients tab</div> }));
vi.mock("./playground/PlaygroundTab", () => ({ default: () => <div>playground tab</div> }));
vi.mock("./resources/ResourcesTab", () => ({ default: () => <div>resources tab</div> }));
vi.mock("./prompts/PromptsTab", () => ({ default: () => <div>prompts tab</div> }));

const testTheme = createTheme({ palette: palette("light"), typography });

function renderShell(url = "/dashboard/gateway/mcp") {
  return render(
    <HelmetProvider>
      <ThemeProvider theme={testTheme}>
        <MemoryRouter initialEntries={[url]}>
          <Routes>
            <Route
              path="/dashboard/gateway/mcp"
              element={<MCPManagementSection />}
            />
            <Route
              path="/dashboard/gateway/mcp/:tab"
              element={<MCPManagementSection />}
            />
          </Routes>
        </MemoryRouter>
      </ThemeProvider>
    </HelmetProvider>,
  );
}

describe("MCPManagementSection tablist keyboard navigation", () => {
  beforeEach(() => {
    statusQuery.current = {
      data: {
        enabled: false,
        features: {
          catalog: true,
          credential_vault: true,
          virtual_servers: true,
          client_oauth: true,
          client_installs: true,
          tool_call_explorer: true,
        },
      },
      isError: false,
    };
    configQuery.current = {
      data: {
        mcp: {
          enabled: false,
          servers: { "crm-tools": { url: "http://x/mcp" } },
        },
      },
    };
  });

  it("navigates across all enabled tabs including openable OffNoticeTab with ArrowRight, ArrowLeft, Home, End, and steps out of disabled OffNoticeTab", () => {
    renderShell();
    const allTabs = screen.getAllByRole("tab");
    const enabledTabs = allTabs.filter(
      (tab) => tab.getAttribute("aria-disabled") !== "true",
    );
    const disabledTab = allTabs.find(
      (tab) => tab.getAttribute("aria-disabled") === "true",
    );
    expect(enabledTabs.length).toBeGreaterThan(2);
    expect(disabledTab).toBeTruthy();
    expect(enabledTabs.some((tab) => tab.textContent?.includes("Connect"))).toBe(
      true,
    );

    enabledTabs[0].focus();
    expect(document.activeElement).toBe(enabledTabs[0]);

    for (let i = 0; i < enabledTabs.length - 1; i += 1) {
      fireEvent.keyDown(document.activeElement, { key: "ArrowRight" });
      expect(document.activeElement).toBe(enabledTabs[i + 1]);
    }

    for (let i = enabledTabs.length - 1; i > 0; i -= 1) {
      fireEvent.keyDown(document.activeElement, { key: "ArrowLeft" });
      expect(document.activeElement).toBe(enabledTabs[i - 1]);
    }

    fireEvent.keyDown(enabledTabs[0], { key: "End" });
    expect(document.activeElement).toBe(enabledTabs[enabledTabs.length - 1]);

    fireEvent.keyDown(document.activeElement, { key: "Home" });
    expect(document.activeElement).toBe(enabledTabs[0]);

    disabledTab.focus();
    expect(document.activeElement).toBe(disabledTab);
    fireEvent.keyDown(disabledTab, { key: "ArrowRight" });
    expect(enabledTabs).toContain(document.activeElement);
  });
});
