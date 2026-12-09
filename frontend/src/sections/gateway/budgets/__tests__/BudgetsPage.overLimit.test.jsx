// The walk set a $0.000001 organization budget that blocks, and one request
// later the page read "$0.000005 / $0.000001, 500% used" with no word on how
// spend got past a blocking limit. The gateway checks each request against
// the spend recorded before it, so the request that crosses the limit still
// runs and the ones after it are stopped; the cell now says so.
import React from "react";
import { HelmetProvider } from "react-helmet-async";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { render, screen, within } from "src/utils/test-utils";

import BudgetRBACSection from "../BudgetRBACSection";
import { faTestTheme } from "../../__tests__/faTheme";

vi.mock(
  "ag-grid-react",
  async () => await import("../../providers/__tests__/grid-mock"),
);

const state = vi.hoisted(() => ({
  config: null,
  orgLevel: 15,
  spend: {},
}));

vi.mock("src/contexts/OrganizationContext", () => ({
  useOrganization: () => ({ orgLevel: state.orgLevel }),
}));
vi.mock("notistack", () => ({ enqueueSnackbar: vi.fn() }));
vi.mock("../../context/useGatewayContext", () => ({
  useGatewayContext: () => ({ gatewayId: "default", isLoading: false }),
}));
vi.mock("../../providers/hooks/useGatewayConfig", () => ({
  useGatewayConfig: () => ({
    data: state.config,
    isLoading: false,
    error: null,
    refetch: vi.fn(),
  }),
  useRemoveBudget: () => ({ mutate: vi.fn(), isPending: false }),
  useSetBudget: () => ({ mutate: vi.fn(), isPending: false }),
  useUpdateConfig: () => ({ mutate: vi.fn(), isPending: false }),
}));
vi.mock("../hooks/useBudgetSpend", () => ({
  useBudgetSpend: () => ({
    data: state.spend,
    isLoading: false,
    isError: false,
  }),
}));
vi.mock("../../analytics/hooks/useAnalyticsOverview", () => ({
  useAnalyticsOverview: () => ({
    data: {
      total_cost: { value: "0.087701" },
      total_requests: { value: 603 },
    },
    isLoading: false,
  }),
}));

const DEMO_BUDGETS = {
  enabled: true,
  default_period: "monthly",
  org_limit: {
    limit: 25,
    on_exceed: "throttle",
    throttle_rpm: 4,
    alert_threshold: 80,
    saved_at: "2026-10-21T08:00:00.000Z",
  },
  keys: { "support-bot": { hard: false, limit: 5, period: "monthly" } },
  tags: {
    "workload:batch-eval": { hard: true, limit: 0.0004, period: "daily" },
  },
};

function renderPage() {
  return render(
    <HelmetProvider>
      <BudgetRBACSection />
    </HelmetProvider>,
    { theme: faTestTheme("light") },
  );
}

const row = (id) => screen.getByTestId(`budget-row-${id}`).closest("tr");

// The cell of a row under the column with this header (the grid stand-in
// renders the columns in order).
function cell(id, header) {
  const headers = within(screen.getByTestId("ag-grid"))
    .getAllByRole("columnheader")
    .map((th) => th.textContent);
  const index = headers.indexOf(header);
  expect(index).toBeGreaterThanOrEqual(0);
  return row(id).querySelectorAll("td")[index];
}

const SPENT = 0.000005;
const LIMIT = 0.000001;

function budgetsWith(orgLimit, extra = {}) {
  return {
    budgets: {
      ...DEMO_BUDGETS,
      ...extra,
      org_limit: { ...DEMO_BUDGETS.org_limit, ...orgLimit },
    },
    org_sections_enforced: ["budgets"],
  };
}

const WHY =
  /checked before each request, so the one that crossed the limit still ran/i;

describe("Budgets: spend past the limit", () => {
  beforeEach(() => {
    state.orgLevel = 15;
    state.spend = { monthly: { total_spend: SPENT } };
  });

  it("says why spend is past a blocking limit, next to the share used", () => {
    state.config = budgetsWith({ limit: LIMIT, on_exceed: "block" });
    renderPage();
    const used = cell("org_limit", "Spent / limit");
    expect(within(used).getByText("500% used")).toBeInTheDocument();
    const why = within(used).getByText(WHY);
    expect(why).toHaveTextContent(/Later ones are blocked\.$/);
  });

  it("says later requests are throttled for a throttling limit", () => {
    state.config = budgetsWith({ limit: LIMIT, on_exceed: "throttle" });
    renderPage();
    const used = cell("org_limit", "Spent / limit");
    expect(within(used).getByText(WHY)).toHaveTextContent(
      /Later ones are throttled\.$/,
    );
  });

  it("adds nothing under the limit, or for a limit that only warns", () => {
    state.config = budgetsWith({ limit: 25, on_exceed: "block" });
    const { unmount } = renderPage();
    expect(
      within(cell("org_limit", "Spent / limit")).queryByText(WHY),
    ).not.toBeInTheDocument();
    unmount();
    state.config = budgetsWith({ limit: LIMIT, on_exceed: "alert" });
    renderPage();
    expect(
      within(cell("org_limit", "Spent / limit")).queryByText(WHY),
    ).not.toBeInTheDocument();
  });

  it("adds nothing while budgets are switched off", () => {
    state.config = budgetsWith(
      { limit: LIMIT, on_exceed: "block" },
      { enabled: false },
    );
    renderPage();
    expect(
      within(cell("org_limit", "Spent / limit")).queryByText(WHY),
    ).not.toBeInTheDocument();
  });
});
