import React from "react";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { HelmetProvider } from "react-helmet-async";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { ThemeProvider } from "@mui/material/styles";
import { beforeEach, describe, expect, it, vi } from "vitest";

import ProviderManagementSection from "../ProviderManagementSection";
import { faTestTheme } from "../../__tests__/faTheme";

const state = vi.hoisted(() => ({
  config: null,
  health: null,
  reloadMutate: null,
}));

vi.mock("ag-grid-react", async () => await import("./grid-mock"));

vi.mock("../hooks/useGatewayConfig", () => ({
  useGatewayConfig: () => ({
    data: state.config,
    isLoading: false,
    isError: false,
    refetch: vi.fn(),
  }),
  useProviderHealth: () => ({
    data: state.health,
    isLoading: false,
    isError: false,
    refetch: vi.fn(),
  }),
  useReloadConfig: () => ({ mutate: state.reloadMutate, isPending: false }),
  useRemoveProvider: () => ({ mutate: vi.fn(), isPending: false }),
  useUpdateProvider: () => ({ mutate: vi.fn(), isPending: false }),
  useUpdateConfig: () => ({ mutate: vi.fn(), isPending: false }),
  useFetchProviderModels: () => ({ mutate: vi.fn(), isPending: false }),
  gatewayConfigRefreshFailed: () => false,
  isSavedButNotApplied: () => false,
}));

vi.mock("../hooks/useOrgConfig", () => ({
  useOrgConfig: () => ({
    data: state.config,
    isLoading: false,
    isError: false,
    refetch: vi.fn(),
  }),
  useCreateOrgConfig: () => ({ mutate: vi.fn(), isPending: false }),
}));

vi.mock("../../context/useGatewayContext", () => ({
  useGatewayContext: () => ({
    gatewayId: "default",
    gateway: { id: "default" },
    isLoading: false,
    managedOffered: false,
  }),
}));

vi.mock("../../analytics/hooks/useAnalyticsOverview", () => ({
  useAnalyticsOverview: () => ({ data: undefined }),
}));
vi.mock("../../settings/OrgConfigEditor", () => ({ default: () => null }));
vi.mock("src/contexts/OrganizationContext", () => ({
  useOrganization: () => ({ orgLevel: 15 }),
}));
vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => ({
    role: "Owner",
    user: { organization_role: "Owner" },
  }),
}));
vi.mock("src/contexts/WorkspaceContext", () => ({
  useWorkspace: () => ({ currentWorkspaceRole: null }),
}));
vi.mock("src/sections/settings/BillingV2/useCentralBilling", () => ({
  useCentralBilling: () => ({
    credits: null,
    creditsAvailable: false,
    visible: false,
    isLoading: false,
  }),
}));
vi.mock("notistack", () => ({ enqueueSnackbar: vi.fn() }));

function renderProviders() {
  return render(
    <QueryClientProvider client={new QueryClient()}>
      <HelmetProvider>
        <ThemeProvider theme={faTestTheme("light")}>
          <MemoryRouter initialEntries={["/dashboard/gateway/providers"]}>
            <Routes>
              <Route
                path="/dashboard/gateway/providers"
                element={<ProviderManagementSection />}
              />
            </Routes>
          </MemoryRouter>
        </ThemeProvider>
      </HelmetProvider>
    </QueryClientProvider>,
  );
}

beforeEach(() => {
  state.config = {
    routing: {},
    providers: {
      openai: {
        base_url: "https://api.openai.com/v1",
        api_format: "openai",
        models: ["gpt-4o"],
      },
      azure: {
        base_url: "https://example.openai.azure.com",
        api_format: "openai",
        models: ["gpt-4o"],
      },
    },
  };
  state.health = { providers: [] };
  state.reloadMutate = vi.fn();
});

describe("OME-1752: Gateway Providers decluttered layout", () => {
  it("renders the provider list before secondary strips, drops static KPI cards, and keeps one primary action", async () => {
    const user = userEvent.setup();
    renderProviders();

    expect(
      screen.getByRole("heading", { level: 1, name: "Providers" }),
    ).toBeInTheDocument();
    expect(
      screen.queryByTestId("providers-to-oauth-accounts-btn"),
    ).not.toBeInTheDocument();
    expect(
      screen.getByTestId("providers-to-accounts-link"),
    ).toBeInTheDocument();

    // One primary button in header + secondary action inside overflow menu.
    expect(
      screen.getAllByRole("button", { name: "Add provider key" }),
    ).toHaveLength(1);
    expect(
      screen.queryByRole("button", { name: "Reload config" }),
    ).not.toBeInTheDocument();
    await user.click(
      screen.getByRole("button", { name: "More provider actions" }),
    );
    expect(
      screen.getByRole("menuitem", { name: "Reload config" }),
    ).toBeInTheDocument();

    // Static marketing KPI cards and non-empty Popular strip are gone.
    expect(screen.queryByText("Shared Across")).not.toBeInTheDocument();
    expect(screen.queryByText("Key Security")).not.toBeInTheDocument();
    expect(screen.queryByText("Encrypted at Rest")).not.toBeInTheDocument();
    expect(screen.queryByTestId("byok-popular-strip")).not.toBeInTheDocument();

    // The summary cards sit ABOVE the list they summarise.
    const firstRow = screen.getAllByTestId("ag-row")[0];
    const kpiStrip = screen.getByTestId("byok-kpi-strip");
    expect(
      Boolean(
        firstRow.compareDocumentPosition(kpiStrip) &
          Node.DOCUMENT_POSITION_PRECEDING,
      ),
    ).toBe(true);
  });

  it("lets an Owner reach Reload config from the keyboard", async () => {
    const user = userEvent.setup();
    renderProviders();

    screen.getByRole("button", { name: "More provider actions" }).focus();
    await user.keyboard("{Enter}");

    const item = await screen.findByRole("menuitem", { name: "Reload config" });
    await waitFor(() => expect(item).toHaveFocus());
    expect(item).toHaveAttribute("tabindex", "0");

    await user.keyboard("{Enter}");
    expect(state.reloadMutate).toHaveBeenCalledTimes(1);
    expect(state.reloadMutate.mock.calls[0][0]).toBe("default");
  });

  it("shows Popular providers strip only when the workspace has no providers", () => {
    state.config = { routing: {}, providers: {} };
    renderProviders();

    expect(screen.getByText("No providers yet")).toBeInTheDocument();
    expect(screen.getByTestId("byok-popular-strip")).toBeInTheDocument();
    expect(screen.queryByText("Shared Across")).not.toBeInTheDocument();
    expect(screen.queryByText("Key Security")).not.toBeInTheDocument();
  });
});
