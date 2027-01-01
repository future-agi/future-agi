import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { Route, Routes } from "react-router-dom";
import { HelmetProvider } from "react-helmet-async";
import { render, screen } from "src/utils/test-utils";
import userEvent from "@testing-library/user-event";

import BudgetRBACSection from "../BudgetRBACSection";
import SetBudgetDialog from "../SetBudgetDialog";
import BudgetsConfigTab from "../../settings/BudgetsConfigTab";

vi.mock("notistack", async (importOriginal) => ({
  ...(await importOriginal()),
  enqueueSnackbar: vi.fn(),
}));

let mockOrgLevel = 15;
let mockConfig = null;
let mockSpend = {};

vi.mock("src/contexts/OrganizationContext", () => ({
  useOrganization: () => ({ orgLevel: mockOrgLevel }),
}));

vi.mock(
  "ag-grid-react",
  async () => await import("../../providers/__tests__/grid-mock"),
);

vi.mock("../../context/useGatewayContext", () => ({
  useGatewayContext: () => ({ gatewayId: "default", isLoading: false }),
}));

vi.mock("../../providers/hooks/useGatewayConfig", async (importOriginal) => ({
  ...(await importOriginal()),
  useGatewayConfig: () => ({ isLoading: false, data: mockConfig }),
  useRemoveBudget: () => ({ mutate: vi.fn(), isPending: false }),
  useSetBudget: () => ({ mutateAsync: vi.fn(), isPending: false }),
  useUpdateConfig: () => ({
    mutate: vi.fn(),
    mutateAsync: vi.fn(),
    isPending: false,
  }),
}));

vi.mock("../../hooks/useAvailableModels", () => ({
  useAvailableModels: () => [],
}));

vi.mock("../../keys/hooks/useApiKeys", () => ({
  useApiKeys: () => ({ data: [], isLoading: false, isError: false }),
}));

vi.mock("@tanstack/react-query", async (orig) => ({
  ...(await orig()),
  useQueryClient: () => ({ invalidateQueries: vi.fn() }),
}));

vi.mock("../hooks/useBudgetSpend", () => ({
  useBudgetSpend: () => ({
    data: mockSpend,
    isLoading: false,
    isError: false,
  }),
}));

vi.mock("../../analytics/hooks/useAnalyticsOverview", () => ({
  useAnalyticsOverview: () => ({
    data: { total_cost: { value: null }, total_requests: { value: 1 } },
    isLoading: false,
  }),
}));

const amountsPair = (pair) => (_, el) =>
  el.getAttribute("title") === pair && el.textContent === pair;

function renderBudgetsPage() {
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

describe("Unpriced model budget copy and live spend display", () => {
  beforeEach(() => {
    mockOrgLevel = 15;
    mockConfig = {
      org_sections_enforced: ["budgets"],
      budgets: {
        enabled: true,
        org_limit: {
          limit: 50,
          on_exceed: "block",
          saved_at: "2026-10-21T08:00:00.000Z",
        },
      },
    };
    mockSpend = {
      monthly: { total_spend: 50, per_key: {}, per_user: {}, per_model: {} },
    };
  });

  it("shows live gateway spend and unpriced note for blocking budgets", () => {
    renderBudgetsPage();
    const pair = amountsPair("$50.00 / $50.00");
    expect(screen.getByText(pair)).toBeInTheDocument();
    expect(screen.getByText("100% used")).toBeInTheDocument();
    const note = screen.getByTestId("budgets-unpriced-note");
    expect(note).toHaveTextContent(
      /models without a price conservatively.*full budget limit/i,
    );
    expect(
      screen.getByRole("link", {
        name: "Set custom model prices in Org config",
      }),
    ).toBeInTheDocument();
  });

  it("uses view-only wording in the unpriced note for members", () => {
    mockOrgLevel = 3;
    mockSpend = {
      monthly: { total_spend: 0, organization_spend: 50 },
    };
    renderBudgetsPage();
    const pair = amountsPair("$50.00 / $50.00");
    expect(screen.getByText(pair)).toBeInTheDocument();
    expect(
      screen.getByRole("link", {
        name: "View custom model prices in Org config",
      }),
    ).toBeInTheDocument();
    expect(
      screen.queryByRole("link", {
        name: "Set custom model prices in Org config",
      }),
    ).toBeNull();
  });

  it("shows unpriced note in SetBudgetDialog only when blocking", async () => {
    const user = userEvent.setup({ pointerEventsCheck: 0 });
    const { rerender } = render(
      <SetBudgetDialog
        open
        onClose={vi.fn()}
        gatewayId="default"
        budgetEditorHref="/dashboard/gateway/settings?tab=org-config&section=budgets"
      />,
    );

    const note = screen.getByTestId("unpriced-models-budget-note");
    expect(note).toHaveTextContent(
      /single unpriced call can exhaust the budget.*Custom pricing/i,
    );

    await user.click(screen.getByLabelText("When limit is exceeded"));
    await user.click(screen.getByRole("option", { name: /Warn/ }));
    expect(screen.queryByTestId("unpriced-models-budget-note")).toBeNull();

    rerender(
      <SetBudgetDialog
        open
        onClose={vi.fn()}
        gatewayId="default"
        budget={{ level: "org_limit", limit: 0, on_exceed: "block" }}
      />,
    );
    expect(screen.queryByTestId("unpriced-models-budget-note")).toBeNull();
  });

  it("explains conservative unpriced counting in Org config > Budgets", () => {
    render(
      <BudgetsConfigTab
        budgets={{ enabled: true, org_limit: 50, hard_limit: true }}
        costTracking={{}}
        onBudgetsChange={vi.fn()}
        onCostTrackingChange={vi.fn()}
      />,
    );
    const note = screen.getByTestId("budgets-unpriced-models-note");
    expect(note).toHaveTextContent(
      /models without a price count conservatively.*Custom pricing below/i,
    );
    expect(
      screen.getByText(/Add prices for unpriced models here/i),
    ).toBeInTheDocument();
  });
});
