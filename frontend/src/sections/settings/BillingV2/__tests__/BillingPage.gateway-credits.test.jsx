import React from "react";
import { describe, expect, it, vi } from "vitest";
import {
  QueryClient,
  QueryClientProvider,
  useQuery,
} from "@tanstack/react-query";
import { render, screen, waitFor } from "src/utils/test-utils";

const state = vi.hoisted(() => ({
  managedCreditsAvailable: true,
  get: vi.fn(),
}));

vi.mock("src/hooks/useDeploymentMode", () => ({
  useDeploymentMode: () => ({ isCloud: true, isLoading: false }),
}));

vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => ({ user: { organization_role: "Owner" } }),
}));

vi.mock("src/contexts/WorkspaceContext", () => ({
  useWorkspace: () => ({ currentWorkspaceRole: null }),
}));

vi.mock("src/sections/gateway/shell/page-status", () => ({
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
        managedCredits: "/agentcc/managed-credits/",
      },
      settings: {
        ...actual.endpoints?.settings,
        v2: {
          ...actual.endpoints?.settings?.v2,
          billingOverview: "/usage/v2/billing-overview/",
          invoices: "/usage/v2/invoices/",
          notifications: "/usage/v2/notifications/",
        },
      },
    },
    default: {
      ...actual.default,
      get: (...args) => state.get(...args),
    },
  };
});

vi.mock("../gateway-credits/GatewayCreditsSection", () => ({
  default: function MockGatewayCreditsSection() {
    const { isError } = useQuery({
      queryKey: ["gateway-credits", "summary"],
      queryFn: () => Promise.resolve(),
      enabled: false,
    });
    return isError ? null : <div data-testid="gateway-credits-section" />;
  },
}));

vi.mock("../useCustomBillingSummary", () => ({
  useCustomBillingSummary: () => ({
    data: null,
    isError: false,
    refetch: vi.fn(),
  }),
}));

vi.mock("../AutoReloadSettingsCard", () => ({ default: () => null }));
vi.mock("../BudgetManager", () => ({ default: () => null }));
vi.mock("../DataRetentionSection", () => ({ default: () => null }));
vi.mock("../PaymentMethods", () => ({ default: () => null }));
vi.mock("../SpendLimitCard", () => ({ default: () => null }));
vi.mock("../CustomContractAndCreditsCard", () => ({ default: () => null }));

import BillingPageV2 from "../BillingPage";

const billingOverview = {
  data: {
    result: {
      plan: "payg",
      period: "2026-12",
      total: 0,
      line_items: [],
    },
  },
};

function renderPage() {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  const view = render(
    <QueryClientProvider client={queryClient}>
      <BillingPageV2 />
    </QueryClientProvider>,
  );
  return { ...view, queryClient };
}

describe("BillingPageV2 managed credits availability", () => {
  it("mounts the credits section when the managed-credits API is available", async () => {
    state.get.mockImplementation((url) => {
      if (String(url).includes("managed-credits")) {
        return Promise.resolve({
          data: {
            result: {
              enabled: false,
              wallet_enabled: true,
              billing_available: true,
              available_usd: "0.00",
              granted_usd: "0.00",
            },
          },
        });
      }
      if (String(url).includes("billing-overview")) {
        return Promise.resolve(billingOverview);
      }
      return Promise.resolve({
        data: { result: { banners: [], invoices: [] } },
      });
    });

    renderPage();

    await waitFor(() => {
      expect(screen.getByTestId("gateway-credits-section")).toBeInTheDocument();
    });
  });

  it("does not mount the credits section when the managed-credits API is absent", async () => {
    state.get.mockImplementation((url) => {
      if (String(url).includes("managed-credits")) {
        return Promise.reject({ response: { status: 404 } });
      }
      if (String(url).includes("billing-overview")) {
        return Promise.resolve(billingOverview);
      }
      return Promise.resolve({
        data: { result: { banners: [], invoices: [] } },
      });
    });

    renderPage();

    await waitFor(() => {
      expect(screen.getByText("Current Period")).toBeInTheDocument();
    });
    expect(screen.queryByTestId("gateway-credits-section")).toBeNull();
  });

  it("removes the credits spacing when a cached refetch fails", async () => {
    let managedCreditsRequests = 0;
    state.get.mockImplementation((url) => {
      if (String(url).includes("managed-credits")) {
        managedCreditsRequests += 1;
        return managedCreditsRequests === 1
          ? Promise.resolve({
              data: {
                result: {
                  enabled: false,
                  wallet_enabled: true,
                  billing_available: true,
                  available_usd: "0.00",
                  granted_usd: "0.00",
                },
              },
            })
          : Promise.reject(new Error("background refetch failed"));
      }
      if (String(url).includes("billing-overview")) {
        return Promise.resolve(billingOverview);
      }
      return Promise.resolve({
        data: { result: { banners: [], invoices: [] } },
      });
    });

    const { queryClient } = renderPage();
    await waitFor(() => {
      expect(screen.getByTestId("gateway-credits-section")).toBeInTheDocument();
    });
    const creditsWrapper = screen.getByTestId(
      "gateway-credits-section",
    ).parentElement;

    await queryClient.refetchQueries({
      queryKey: ["gateway-credits", "summary"],
    });

    await waitFor(() => {
      expect(screen.queryByTestId("gateway-credits-section")).toBeNull();
    });
    expect(creditsWrapper).not.toBeInTheDocument();
  });
});
