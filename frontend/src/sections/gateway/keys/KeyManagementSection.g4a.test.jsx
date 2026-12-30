import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";

import { screen } from "src/utils/test-utils";

import KeyManagementSection from "./KeyManagementSection";
import { renderPage as render } from "../guardrails/__tests__/helpers";

const state = vi.hoisted(() => ({
  orgLevel: 15,
  query: { data: undefined, isLoading: true },
  revoke: vi.fn(),
  update: vi.fn(),
  sync: vi.fn(),
}));

// Keep the actual role hook, table, drawer and edit/revoke dialogs. All data
// and assets are synthetic; this suite must never need a network request.
vi.mock("src/contexts/OrganizationContext", () => ({
  useOrganization: () => ({
    orgLevel: state.orgLevel,
    currentOrganizationId: "org-a",
    isReady: true,
  }),
}));
vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => ({ user: { id: "signed-in-user" } }),
}));
vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock(
  "ag-grid-react",
  async () => await import("../providers/__tests__/grid-mock"),
);
vi.mock("../providers/ui/CreditBalanceChip", () => ({ default: () => null }));
vi.mock("react-apexcharts", () => ({ default: () => null }));
vi.mock("./CreateKeyDialog", () => ({ default: () => null }));
vi.mock("../context/useGatewayContext", () => ({
  useGatewayContext: () => ({ gatewayId: "fixture-gateway" }),
}));
vi.mock("./hooks/useApiKeys", () => ({
  useApiKeys: () => state.query,
  useApiKeyLimits: () => ({ data: undefined, refetch: vi.fn() }),
  useApiKeyDetail: () => ({ data: undefined, isLoading: false }),
  useSyncApiKeys: () => ({ mutate: state.sync, isPending: false }),
  useRevokeApiKey: () => ({ mutate: state.revoke, isPending: false }),
  useRotateApiKey: () => ({ mutate: vi.fn(), isPending: false }),
  useUpdateApiKey: () => ({
    mutate: state.update,
    isPending: false,
    isError: false,
  }),
}));
vi.mock("../analytics/hooks/useAnalyticsOverview", () => ({
  useAnalyticsOverview: () => ({ data: undefined, isError: false }),
}));
vi.mock("../analytics/hooks/useAnalyticsUsage", () => ({
  useAnalyticsUsage: () => ({ data: undefined, isError: false }),
}));

function phone() {
  window.matchMedia = vi.fn().mockImplementation((query) => ({
    matches: /max-width:\s*639/.test(query),
    media: query,
    onchange: null,
    addListener: vi.fn(),
    removeListener: vi.fn(),
    addEventListener: vi.fn(),
    removeEventListener: vi.fn(),
    dispatchEvent: vi.fn(),
  }));
}

beforeEach(() => {
  vi.clearAllMocks();
  state.orgLevel = 15;
  phone();
});

// The keys query has no rows until it answers, so the page must not read the
// rows while the query is pending, errored or not yet enabled.
describe("API keys below 640px before the keys arrive", () => {
  it("renders the loading state while the query is pending", () => {
    state.query = { data: undefined, isLoading: true };
    expect(() => render(<KeyManagementSection />)).not.toThrow();
    expect(screen.queryByTestId("stacked-row-card")).not.toBeInTheDocument();
  });

  it("renders its error state when the query failed", () => {
    state.query = {
      data: undefined,
      isLoading: false,
      isError: true,
      error: new Error("gateway unreachable"),
      refetch: vi.fn(),
    };
    expect(() => render(<KeyManagementSection />)).not.toThrow();
    expect(screen.getByText("Gateway keys could not be loaded")).toBeVisible();
    expect(screen.getByRole("button", { name: "Try again" })).toBeVisible();
  });

  it("does not throw when the query is idle with no data", () => {
    state.query = { data: undefined, isLoading: false, isError: false };
    expect(() => render(<KeyManagementSection />)).not.toThrow();
    expect(screen.queryByTestId("stacked-row-card")).not.toBeInTheDocument();
  });

  it("shows the cards once the keys arrive", () => {
    state.query = {
      data: [
        {
          id: "fixture-first",
          name: "First key",
          status: "active",
          owner: "First owner",
          organization: "org-a",
          allowedModels: [],
          allowedProviders: [],
        },
      ],
      isLoading: false,
    };
    render(<KeyManagementSection />);
    expect(screen.getAllByTestId("stacked-row-card")).toHaveLength(1);
  });
});
