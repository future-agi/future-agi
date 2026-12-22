// The Providers list never claims "No providers yet" while a read that holds
// the providers failed: it says the list could not be loaded, offers Try
// again, and keeps any list it already has.
import React from "react";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { HelmetProvider } from "react-helmet-async";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { ThemeProvider } from "@mui/material/styles";
import { beforeEach, describe, expect, it, vi } from "vitest";

import ProviderManagementSection from "../ProviderManagementSection";
import { faTestTheme } from "../../__tests__/faTheme";

const state = vi.hoisted(() => ({
  config: null,
  configError: null,
  health: null,
  healthError: null,
  org: null,
  orgError: null,
  configRefetch: vi.fn(),
  healthRefetch: vi.fn(),
  orgRefetch: vi.fn(),
}));

vi.mock("ag-grid-react", async () => await import("./grid-mock"));

vi.mock("../hooks/useGatewayConfig", () => ({
  useGatewayConfig: () => ({
    data: state.configError ? undefined : state.config,
    isLoading: false,
    isError: !!state.configError,
    error: state.configError,
    refetch: state.configRefetch,
  }),
  useProviderHealth: () => ({
    data: state.healthError ? undefined : state.health,
    isLoading: false,
    isError: !!state.healthError,
    error: state.healthError,
    refetch: state.healthRefetch,
  }),
  useReloadConfig: () => ({ mutate: vi.fn(), isPending: false }),
  useRemoveProvider: () => ({ mutate: vi.fn(), isPending: false }),
  useUpdateProvider: () => ({ mutate: vi.fn(), isPending: false }),
  useUpdateConfig: () => ({ mutate: vi.fn(), isPending: false }),
  useFetchProviderModels: () => ({ mutate: vi.fn(), isPending: false }),
  gatewayConfigRefreshFailed: () => false,
  isSavedButNotApplied: () => false,
}));

vi.mock("../hooks/useOrgConfig", () => ({
  useOrgConfig: () => ({
    data: state.org,
    isLoading: false,
    isError: !!state.orgError,
    error: state.orgError,
    refetch: state.orgRefetch,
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

const ORG = {
  providers: {
    openai: {
      base_url: "https://api.openai.com",
      api_format: "openai",
      models: ["gpt-4o"],
    },
  },
};

function renderPage() {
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

const serverError = () =>
  Object.assign(new Error("Internal error"), {
    result: "Internal error",
  });

beforeEach(() => {
  state.config = { routing: {} };
  state.configError = null;
  state.health = { providers: [] };
  state.healthError = null;
  state.org = ORG;
  state.orgError = null;
  state.configRefetch.mockReset();
  state.healthRefetch.mockReset();
  state.orgRefetch.mockReset();
});

describe("Providers list when a read fails", () => {
  it("says the list could not be loaded when the org config and providers reads fail", async () => {
    const user = userEvent.setup();
    state.org = undefined;
    state.orgError = serverError();
    state.healthError = serverError();
    renderPage();
    expect(screen.queryByText("No providers yet")).toBeNull();
    expect(
      screen.getByText("Providers could not be loaded"),
    ).toBeInTheDocument();
    expect(screen.queryByText(/Internal error/)).toBeNull();
    expect(screen.queryByRole("button", { name: "Add provider" })).toBeNull();
    const retry = screen.getAllByRole("button", { name: "Try again" });
    expect(retry).toHaveLength(1);
    await user.click(retry[0]);
    expect(state.orgRefetch).toHaveBeenCalled();
    expect(state.healthRefetch).toHaveBeenCalled();
  });

  it("says the list could not be loaded when only the org config read fails", async () => {
    const user = userEvent.setup();
    state.org = undefined;
    state.orgError = serverError();
    renderPage();
    expect(screen.queryByText("No providers yet")).toBeNull();
    expect(
      screen.getByText("Providers could not be loaded"),
    ).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Try again" }));
    expect(state.orgRefetch).toHaveBeenCalled();
  });

  it("keeps an already loaded list and notes the failed refresh", async () => {
    const user = userEvent.setup();
    state.orgError = serverError();
    renderPage();
    expect(screen.getAllByTestId("ag-row")).toHaveLength(1);
    expect(screen.queryByText("No providers yet")).toBeNull();
    expect(
      screen.getByText(/The provider list could not be refreshed/),
    ).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Try again" }));
    expect(state.orgRefetch).toHaveBeenCalled();
  });

  it("shows one notice with one Try again when the gateway config and statistics reads both fail", async () => {
    const user = userEvent.setup();
    state.configError = serverError();
    state.healthError = serverError();
    renderPage();
    expect(screen.getAllByTestId("ag-row")).toHaveLength(1);
    expect(
      screen.getByText(/The provider list could not be refreshed/),
    ).toBeInTheDocument();
    expect(
      screen.queryByText(/Provider statistics could not be loaded/),
    ).toBeNull();
    const retry = screen.getAllByRole("button", { name: "Try again" });
    expect(retry).toHaveLength(1);
    await user.click(retry[0]);
    expect(state.configRefetch).toHaveBeenCalled();
    expect(state.healthRefetch).toHaveBeenCalled();
  });

  it("says the list comes from the gateway when saved settings never loaded", () => {
    state.org = undefined;
    state.orgError = serverError();
    state.config = {
      routing: {},
      providers: {
        openai: {
          base_url: "https://api.openai.com",
          api_format: "openai",
          models: ["gpt-4o"],
        },
      },
    };
    renderPage();
    expect(screen.getAllByTestId("ag-row")).toHaveLength(1);
    expect(screen.queryByText(/from the last read/)).toBeNull();
    expect(
      screen.getByText(/Saved provider settings could not be loaded/),
    ).toBeInTheDocument();
    expect(
      screen.getByText(/this list shows the gateway's providers/),
    ).toBeInTheDocument();
  });

  it("still shows No providers yet when every read answered with none", () => {
    state.org = { providers: {} };
    renderPage();
    expect(screen.getByText("No providers yet")).toBeInTheDocument();
    expect(screen.queryByText("Providers could not be loaded")).toBeNull();
  });
});
