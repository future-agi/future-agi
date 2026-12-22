import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { Route, Routes } from "react-router-dom";
import { HelmetProvider } from "react-helmet-async";
import { render, screen } from "src/utils/test-utils";
import BudgetRBACSection from "../BudgetRBACSection";

vi.mock("notistack", async (importOriginal) => ({
  ...(await importOriginal()),
  enqueueSnackbar: vi.fn(),
}));

vi.mock("src/contexts/OrganizationContext", () => ({
  useOrganization: () => ({ orgLevel: 8 }),
}));

vi.mock(
  "ag-grid-react",
  async () => await import("../../providers/__tests__/grid-mock"),
);

let mockConfig;

vi.mock("../../context/useGatewayContext", () => ({
  useGatewayContext: () => ({ gatewayId: "default", isLoading: false }),
}));

vi.mock("../../providers/hooks/useGatewayConfig", async (importOriginal) => ({
  ...(await importOriginal()),
  useGatewayConfig: () => ({ isLoading: false, data: mockConfig }),
  useRemoveBudget: () => ({ mutate: vi.fn(), isPending: false }),
  useUpdateConfig: () => ({
    mutate: vi.fn(),
    mutateAsync: vi.fn(),
    isPending: false,
  }),
}));

vi.mock("@tanstack/react-query", async (orig) => ({
  ...(await orig()),
  useQueryClient: () => ({ invalidateQueries: vi.fn() }),
}));

vi.mock("../hooks/useBudgetSpend", () => ({
  useBudgetSpend: () => ({
    data: { monthly: { total_spend: 5 }, daily: { total_spend: 1 } },
    isLoading: false,
    isError: false,
  }),
}));

vi.mock("../../analytics/hooks/useAnalyticsOverview", () => ({
  useAnalyticsOverview: () => ({
    data: { total_cost: { value: 5 }, total_requests: { value: 3 } },
  }),
}));

function renderPage() {
  window.history.pushState({}, "", "/dashboard/gateway/budgets");
  return render(
    <HelmetProvider>
      <Routes>
        <Route
          path="/dashboard/gateway/budgets"
          element={<BudgetRBACSection />}
        />
      </Routes>
    </HelmetProvider>,
  );
}

describe("BudgetRBACSection copy and pluralization", () => {
  beforeEach(() => {
    mockConfig = {
      org_sections_enforced: ["budgets"],
      budgets: {
        org_limit: {
          limit: 100,
          on_exceed: "throttle",
          throttle_rpm: 1,
          saved_at: "2026-10-21T08:00:00.000Z",
        },
        teams: {
          ops: {
            limit: 0,
            on_exceed: "warn",
          },
        },
      },
    };
  });

  it("renders 'No limit' without repeating 'limit' and uses singular '1 request a minute'", () => {
    renderPage();

    expect(
      screen.getByText("Counted by the gateway · No limit"),
    ).toBeInTheDocument();
    expect(screen.queryByText(/limit No limit/i)).not.toBeInTheDocument();

    expect(
      screen.getByText(
        "1 request a minute per gateway replica past the limit",
      ),
    ).toBeInTheDocument();
    expect(screen.queryByText(/1 requests a minute/i)).not.toBeInTheDocument();
  });
});
