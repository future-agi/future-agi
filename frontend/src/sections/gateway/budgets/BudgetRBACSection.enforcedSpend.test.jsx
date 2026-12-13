import React from "react";
import { describe, it, expect, vi } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen } from "@testing-library/react";

import BudgetRBACSection from "./BudgetRBACSection";

vi.mock("react-router-dom", async () => {
  const actual = await vi.importActual("react-router-dom");
  return {
    ...actual,
    useParams: () => ({ tab: "dashboard" }),
    useNavigate: () => vi.fn(),
  };
});

vi.mock("../context/useGatewayContext", () => ({
  useGatewayContext: () => ({ gatewayId: "default", isLoading: false }),
}));

vi.mock("../providers/hooks/useGatewayConfig", () => ({
  useGatewayConfig: () => ({
    isLoading: false,
    data: {
      budgets: {
        enabled: true,
        default_period: "daily",
        org_period: "daily",
        org_limit: 0.01,
      },
      rbac: {},
    },
  }),
  useRemoveBudget: () => ({ mutate: vi.fn(), isPending: false }),
  useSetBudget: () => ({ mutate: vi.fn(), isPending: false }),
}));

vi.mock("../analytics/hooks/useAnalyticsOverview", () => ({
  useAnalyticsOverview: () => ({
    data: { total_cost: { value: 0.094 }, total_requests: { value: 3 } },
  }),
}));

vi.mock("./hooks/useBudgetSpend", () => ({
  canonicalBudgetPeriod: (p) => (p || "monthly").toLowerCase(),
  useBudgetSpend: () => ({
    data: {
      daily: {
        total_spend: 0.094,
        per_key: {},
        per_user: {},
        per_model: {},
      },
    },
    isLoading: false,
    isError: false,
  }),
}));

describe("OME-1530: BudgetRBACSection shows enforced spend counter", () => {
  it("displays live enforced daily spend ($0.0940) instead of defaulting to $0.00", () => {
    const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    render(
      <QueryClientProvider client={qc}>
        <BudgetRBACSection />
      </QueryClientProvider>,
    );

    expect(screen.getByText(/\$0\.0940\s*\/\s*\$0\.01/)).toBeInTheDocument();
  });
});
