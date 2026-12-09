import React from "react";
import { HelmetProvider } from "react-helmet-async";
import { describe, expect, it, vi } from "vitest";
import { render } from "src/utils/test-utils";

import BudgetRBACSection from "./BudgetRBACSection";
import { lastGrid } from "../providers/__tests__/grid-mock";
import { expectEventTimeColumn } from "../components/__tests__/eventTimeColumn";
import {
  columnOf,
  gridBudget1440,
  minimumGridWidth,
} from "../logs/__tests__/gridFit";

// The Last saved column shows the ruled time ("Nov 21, 03:50 AM"); its
// narrow column cut the older value with an ellipsis.

vi.mock("src/contexts/OrganizationContext", () => ({
  useOrganization: () => ({ orgLevel: 8 }),
}));
vi.mock(
  "ag-grid-react",
  async () => await import("../providers/__tests__/grid-mock"),
);
vi.mock("../context/useGatewayContext", () => ({
  useGatewayContext: () => ({ gatewayId: "default", isLoading: false }),
}));
vi.mock("../providers/hooks/useGatewayConfig", () => ({
  useGatewayConfig: () => ({
    isLoading: false,
    data: {
      budgets: {
        hard_limit: {
          limit: 1000,
          spent: 125,
          alertThreshold: 75,
          onExceed: "block",
          saved_at: "2025-10-21T08:00:00Z",
        },
      },
      auth: { enabled: true },
      rbac: {},
    },
  }),
  useRemoveBudget: () => ({ mutate: vi.fn(), isPending: false }),
  useSetBudget: () => ({ mutate: vi.fn(), isPending: false }),
  useUpdateConfig: () => ({ mutate: vi.fn(), isPending: false }),
}));
vi.mock("./hooks/useBudgetSpend", () => ({
  useBudgetSpend: () => ({
    data: { monthly: { total_spend: 125, per_user: {}, per_key: {} } },
    isLoading: false,
    isError: false,
  }),
}));
vi.mock("../analytics/hooks/useAnalyticsOverview", () => ({
  useAnalyticsOverview: () => ({ data: undefined, isError: false }),
}));

describe("Budgets Last saved column", () => {
  it("shows the whole ruled time", () => {
    render(
      <HelmetProvider>
        <BudgetRBACSection />
      </HelmetProvider>,
    );
    expectEventTimeColumn(columnOf(lastGrid.props, "savedAtMs"), "Last saved");
    expect(minimumGridWidth(lastGrid.props)).toBeLessThanOrEqual(
      gridBudget1440(),
    );
  });
});
