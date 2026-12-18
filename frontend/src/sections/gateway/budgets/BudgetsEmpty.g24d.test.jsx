import React from "react";
import { HelmetProvider } from "react-helmet-async";
import { describe, expect, it, vi } from "vitest";
import { render, screen } from "src/utils/test-utils";
import userEvent from "@testing-library/user-event";

import BudgetRBACSection from "./BudgetRBACSection";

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
    data: { budgets: {}, auth: { enabled: true }, rbac: {} },
  }),
  useRemoveBudget: () => ({ mutate: vi.fn(), isPending: false }),
  useSetBudget: () => ({ mutate: vi.fn(), isPending: false }),
  useUpdateConfig: () => ({ mutate: vi.fn(), isPending: false }),
}));
vi.mock("./hooks/useBudgetSpend", () => ({
  useBudgetSpend: () => ({ data: undefined, isLoading: false, isError: false }),
}));
vi.mock("../analytics/hooks/useAnalyticsOverview", () => ({
  useAnalyticsOverview: () => ({ data: undefined, isError: false }),
}));

describe("Budgets empty state (g24d, D2)", () => {
  it("has one Set budget action, in the tile, and opens the dialog", async () => {
    render(
      <HelmetProvider>
        <BudgetRBACSection />
      </HelmetProvider>,
    );
    expect(screen.getAllByRole("button", { name: "Set budget" })).toHaveLength(
      1,
    );
    expect(document.body.textContent).not.toMatch(/Set budget above/);
    await userEvent.click(screen.getByRole("button", { name: "Set budget" }));
    expect(screen.getByRole("dialog")).toBeInTheDocument();
  });
});
