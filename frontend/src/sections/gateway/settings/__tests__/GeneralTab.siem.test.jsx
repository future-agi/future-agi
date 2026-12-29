// Settings > General shows a SIEM export card that names the SIEM export state the deployment reports
// (mcp-status features.siem_export) and says how to turn it on.
import React from "react";
import { HelmetProvider } from "react-helmet-async";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { render, screen, within } from "src/utils/test-utils";
import userEvent from "@testing-library/user-event";

import GatewaySettingsSection from "../GatewaySettingsSection";
import SiemExportPanel from "../SiemExportPanel";

const status = vi.hoisted(() => ({
  value: { data: undefined, isLoading: false },
}));
const tabState = vi.hoisted(() => ({ tab: "" }));

vi.mock("react-router-dom", async () => {
  const actual = await vi.importActual("react-router-dom");
  return {
    ...actual,
    useNavigate: () => (to) => {
      const target = typeof to === "string" ? to : to?.search || "";
      const match = target.match(/[?&]tab=([^&]+)/);
      tabState.tab = match ? decodeURIComponent(match[1]) : "";
    },
    useParams: () => ({}),
    useSearchParams: () => [
      new URLSearchParams(tabState.tab ? `tab=${tabState.tab}` : ""),
      vi.fn(),
    ],
  };
});
vi.mock("src/contexts/OrganizationContext", () => ({
  useOrganization: () => ({ orgLevel: 8 }),
}));
vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => ({ user: { organization_role: "Member" } }),
}));
vi.mock("src/contexts/WorkspaceContext", () => ({
  useWorkspace: () => ({ currentWorkspaceRole: null }),
}));
vi.mock("src/sections/settings/BillingV2/useCentralBilling", () => ({
  useCentralBilling: () => ({ visible: false, credits: null }),
}));
vi.mock("../../mcp/hooks/useMCPConfig", () => ({
  useMCPStatus: () => status.value,
}));
vi.mock("../../providers/hooks/useGatewayConfig", () => ({
  useGatewayConfig: () => ({
    data: {
      server: { host: "localhost", port: 8080 },
      logging: {},
      cost_tracking: {},
    },
    isLoading: false,
  }),
  useReloadConfig: () => ({ isPending: false, mutate: vi.fn() }),
}));
vi.mock("../../context/useGatewayContext", () => ({
  useGatewayContext: () => ({
    gatewayId: "gw-1",
    isLoading: false,
    gateway: {
      id: "gw-1",
      name: "Gateway One",
      baseUrl: "https://example.com",
      status: "healthy",
      providerCount: 1,
      modelCount: 2,
    },
  }),
}));
vi.mock("../OrgConfigSection", () => ({
  default: () => <div>Org config section</div>,
}));
vi.mock("../EmailAlertsCard", () => ({
  default: () => <div>Email alerts card</div>,
}));
vi.mock("../hooks/useBatchJobs", () => ({
  useSubmitBatch: () => ({ mutate: vi.fn(), isPending: false }),
  useBatchStatus: () => ({ data: [], isLoading: false }),
  useCancelBatch: () => ({ mutate: vi.fn(), isPending: false }),
}));

const renderPanel = (props = {}) =>
  render(<SiemExportPanel gatewayId="gw-1" {...props} />);
const panel = () => screen.getByTestId("gateway-siem-export");

describe("Settings > General: SIEM export", () => {
  beforeEach(() => {
    status.value = { data: undefined, isLoading: false };
    tabState.tab = "";
  });

  it("shows Checking while the status query is loading", () => {
    status.value = { data: undefined, isLoading: true };
    renderPanel();
    expect(
      within(panel()).getByRole("status", {
        name: "Checking SIEM export status",
      }),
    ).toBeInTheDocument();
    expect(panel()).not.toHaveTextContent("AGENTCC_SIEM_EXPORT_ENABLED");
  });

  it("says On when the deployment switch is on", () => {
    status.value = {
      data: { features: { siem_export: true } },
      isLoading: false,
    };
    renderPanel();
    expect(within(panel()).getByText("On")).toBeInTheDocument();
    expect(panel()).toHaveTextContent(
      "Add a destination under Connectors & MCP when MCP is enabled",
    );
    expect(panel()).toHaveTextContent(
      "They leave when the operator runs python manage.py agentcc_siem_deliver regularly.",
    );
    expect(panel()).not.toHaveTextContent("AGENTCC_SIEM_EXPORT_ENABLED");
  });

  it("asks nobody to run a command on a hosted gateway", () => {
    status.value = {
      data: { features: { siem_export: true } },
      isLoading: false,
    };
    renderPanel({ hosted: true });
    expect(within(panel()).getByText("On")).toBeInTheDocument();
    expect(panel()).not.toHaveTextContent("agentcc_siem_deliver");
  });

  it("says Off and names the switch on self-hosted gateways", () => {
    status.value = {
      data: { features: { siem_export: false } },
      isLoading: false,
    };
    renderPanel({ hosted: false });
    expect(within(panel()).getByText("Off")).toBeInTheDocument();
    expect(panel()).toHaveTextContent("AGENTCC_SIEM_EXPORT_ENABLED");
  });

  it("says Off with hosted copy when running on a hosted gateway", () => {
    status.value = {
      data: { features: { siem_export: false } },
      isLoading: false,
    };
    renderPanel({ hosted: true });
    expect(within(panel()).getByText("Off")).toBeInTheDocument();
    expect(panel()).not.toHaveTextContent("AGENTCC_SIEM_EXPORT_ENABLED");
    expect(panel()).toHaveTextContent(/hosted gateway/i);
  });

  it("uses neutral copy without enable instructions when the status is unknown", () => {
    renderPanel();
    expect(within(panel()).queryByText("On")).toBeNull();
    expect(within(panel()).queryByText("Off")).toBeNull();
    expect(panel()).not.toHaveTextContent("AGENTCC_SIEM_EXPORT_ENABLED");
    expect(panel()).toHaveTextContent(/could not be checked right now/i);
  });

  it("renders the SIEM export card on the General tab of GatewaySettingsSection and hides it on another tab", async () => {
    const user = userEvent.setup();
    const queryClient = new QueryClient({
      defaultOptions: {
        queries: { retry: false },
        mutations: { retry: false },
      },
    });
    status.value = {
      data: { features: { siem_export: true } },
      isLoading: false,
    };
    const { rerender } = render(
      <QueryClientProvider client={queryClient}>
        <HelmetProvider>
          <GatewaySettingsSection />
        </HelmetProvider>
      </QueryClientProvider>,
    );
    expect(screen.getByTestId("gateway-siem-export")).toBeInTheDocument();
    expect(within(panel()).getByText("On")).toBeInTheDocument();

    const orgConfigTab = screen.getByRole("tab", { name: /org config/i });
    await user.click(orgConfigTab);
    expect(tabState.tab).toBe("org-config");
    rerender(
      <QueryClientProvider client={queryClient}>
        <HelmetProvider>
          <GatewaySettingsSection />
        </HelmetProvider>
      </QueryClientProvider>,
    );
    expect(screen.queryByTestId("gateway-siem-export")).toBeNull();
  });
});
