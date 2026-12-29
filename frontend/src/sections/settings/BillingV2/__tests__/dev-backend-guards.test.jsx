import React from "react";
import PropTypes from "prop-types";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { render, renderHook, screen, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter } from "react-router-dom";
import { HelmetProvider } from "react-helmet-async";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { palette } from "src/theme/palette";
import { typography } from "src/theme/typography";
import { setRealBackendForTests } from "src/sections/develop/realBackendCaps";

const state = vi.hoisted(() => ({
  get: vi.fn(),
  post: vi.fn(),
}));

vi.mock("src/hooks/useDeploymentMode", () => ({
  useDeploymentMode: () => ({ isCloud: true, isLoading: false }),
}));
vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => ({
    role: "workspace_admin",
    user: { organization_role: "Owner" },
  }),
}));
vi.mock("src/contexts/WorkspaceContext", () => ({
  useWorkspace: () => ({ currentWorkspaceRole: null }),
}));
vi.mock("src/sections/gateway/shell/page-status", async (importOriginal) => ({
  ...(await importOriginal()),
  isGatewayControlHidden: () => false,
}));
vi.mock("src/utils/axios", async (importOriginal) => {
  const actual = await importOriginal();
  return {
    ...actual,
    endpoints: {
      ...actual.endpoints,
      gateway: {
        ...actual.endpoints?.gateway,
        managedCredits: undefined,
      },
      settings: {
        ...actual.endpoints?.settings,
        v2: {
          ...actual.endpoints?.settings?.v2,
          spendLimit: undefined,
        },
      },
    },
    default: {
      ...actual.default,
      get: (...args) => state.get(...args),
      post: (...args) => state.post(...args),
    },
  };
});

import BillingPageV2 from "../BillingPage";
import SpendLimitPanel from "../SpendLimitPanel";
import { useCentralBilling } from "../useCentralBilling";

function Providers({ children }) {
  return (
    <HelmetProvider>
      <QueryClientProvider
        client={
          new QueryClient({ defaultOptions: { queries: { retry: false } } })
        }
      >
        <ThemeProvider
          theme={createTheme({ palette: palette("light"), typography })}
        >
          <MemoryRouter>{children}</MemoryRouter>
        </ThemeProvider>
      </QueryClientProvider>
    </HelmetProvider>
  );
}
Providers.propTypes = { children: PropTypes.node };

beforeEach(() => {
  state.get.mockReset();
  state.post.mockReset();
  state.get.mockImplementation(async (url) => {
    if (String(url).includes("billing-overview")) {
      return {
        data: {
          result: {
            plan: "developer",
            plan_name: "Developer",
            price_monthly_usd: 0,
            spend_this_cycle_usd: 0,
            upcoming_invoice: null,
          },
        },
      };
    }
    if (String(url).includes("payment-methods")) {
      return { data: { result: [] } };
    }
    return { data: { result: {} } };
  });
});

afterEach(() => {
  setRealBackendForTests(null);
});

describe("dev backend capability guards for Billing V2", () => {
  it("never calls managed-credits summary when endpoints.gateway.managedCredits is absent", async () => {
    const { result } = renderHook(() => useCentralBilling(), {
      wrapper: Providers,
    });
    await waitFor(() => expect(result.current.isLoading).toBe(false));
    expect(result.current.creditsAvailable).toBe(false);
    expect(result.current.creditsError).toBe(false);
    expect(state.get).not.toHaveBeenCalled();
  });

  it("hides SpendLimitPanel, not the billing details, on real dev builds without v2 spendLimit endpoint", async () => {
    setRealBackendForTests(true);
    render(
      <Providers>
        <BillingPageV2 />
      </Providers>,
    );
    expect(await screen.findByText("Payment methods")).toBeInTheDocument();
    expect(await screen.findByText("Billing details")).toBeInTheDocument();
    expect(screen.queryByTestId("edit-spend-limit-btn")).toBeNull();
    expect(
      screen.queryByText(/AI Gateway credits couldn't be loaded/),
    ).toBeNull();
    expect(state.post).not.toHaveBeenCalled();
  });

  it("disables direct SpendLimitPanel edit actions on real dev builds without v2 spendLimit endpoint", async () => {
    setRealBackendForTests(true);
    render(
      <Providers>
        <SpendLimitPanel spend={12} />
      </Providers>,
    );
    const btn = await screen.findByTestId("edit-spend-limit-btn");
    expect(btn).toBeDisabled();
    expect(state.post).not.toHaveBeenCalled();
  });
});
