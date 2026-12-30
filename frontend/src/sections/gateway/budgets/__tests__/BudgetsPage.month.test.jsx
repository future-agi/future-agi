// Budgets > Last 30 days, and the spend of several periods read at once.
import React from "react";
import { HelmetProvider } from "react-helmet-async";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { render, screen, userEvent, within } from "src/utils/test-utils";

import BudgetRBACSection from "../BudgetRBACSection";
import { lastGrid } from "../../providers/__tests__/grid-mock";

const state = vi.hoisted(() => ({ month: {}, spend: {} }));

vi.mock("src/contexts/OrganizationContext", () => ({
  useOrganization: () => ({ orgLevel: 8 }),
}));
vi.mock(
  "ag-grid-react",
  async () => await import("../../providers/__tests__/grid-mock"),
);
vi.mock("../../context/useGatewayContext", () => ({
  useGatewayContext: () => ({ gatewayId: "default", isLoading: false }),
}));
vi.mock("../../providers/hooks/useGatewayConfig", () => ({
  useGatewayConfig: () => ({
    isLoading: false,
    data: {
      budgets: {
        org_limit: 100,
        org_period: "daily",
        hard_limit: { limit: 1000, period: "monthly", onExceed: "block" },
      },
    },
  }),
  useRemoveBudget: () => ({ mutate: vi.fn(), isPending: false }),
  useSetBudget: () => ({ mutate: vi.fn(), isPending: false }),
  useUpdateConfig: () => ({ mutate: vi.fn(), isPending: false }),
}));
vi.mock("../hooks/useBudgetSpend", () => ({
  useBudgetSpend: () => state.spend,
}));
vi.mock("../../analytics/hooks/useAnalyticsOverview", () => ({
  useAnalyticsOverview: () => state.month,
}));

const renderPage = () =>
  render(
    <HelmetProvider>
      <BudgetRBACSection />
    </HelmetProvider>,
  );
const monthSection = () => screen.getByRole("region", { name: "Last 30 days" });
const month = (cost, requests) => ({
  data: { total_cost: cost, total_requests: { value: requests } },
});

beforeEach(() => {
  state.month = month({ value: "50" }, 10);
  state.spend = { data: {}, isLoading: false, isError: false };
});

describe("Budgets > Last 30 days", () => {
  it("shows placeholders, not dashes, while it loads", () => {
    state.month = { isLoading: true };
    renderPage();
    expect(within(monthSection()).queryByText("—")).toBeNull();
    expect(monthSection().querySelectorAll(".MuiSkeleton-root")).toHaveLength(
      3,
    );
  });

  it("says that the read failed and reads again on request", async () => {
    const refetch = vi.fn();
    state.month = { isError: true, refetch };
    renderPage();
    const alert = within(monthSection()).getByRole("alert");
    expect(alert).toHaveTextContent("The last 30 days could not be loaded.");
    await userEvent.click(within(alert).getByRole("button"));
    expect(refetch).toHaveBeenCalledTimes(1);
  });

  it("gives no average cost when no request had a price", () => {
    state.month = month({ value: null, unpriced_requests: 4 }, 4);
    renderPage();
    expect(within(monthSection()).getAllByText("—")).toHaveLength(2);
    expect(monthSection()).not.toHaveTextContent("$0.00");
  });

  it("marks the average as a floor when some had none", () => {
    state.month = month({ value: "1", unpriced_requests: 1 }, 3);
    renderPage();
    expect(monthSection()).toHaveTextContent(/≥\s\$0\.3333/);
  });

  it("averages a fully priced month", () => {
    renderPage();
    expect(monthSection()).toHaveTextContent(/\$5(\.00)?/);
  });
});

describe("Budgets with two periods", () => {
  const rows = () =>
    Object.fromEntries(lastGrid.props.rowData.map((row) => [row.period, row]));

  it("keeps a loaded $0 while the other period loads", () => {
    state.spend = {
      data: { daily: { total_spend: 0 } },
      isLoading: true,
      isError: false,
    };
    renderPage();
    expect(rows().daily).toMatchObject({ spend: 0, spendLoading: false });
    expect(rows().monthly).toMatchObject({ spend: null, spendLoading: true });
  });

  it("marks only the period whose read failed", () => {
    state.spend = {
      data: { daily: { total_spend: 3 } },
      isLoading: false,
      isError: true,
    };
    renderPage();
    expect(rows().daily).toMatchObject({ spend: 3, spendFailed: false });
    expect(rows().monthly).toMatchObject({ spend: null, spendFailed: true });
  });

  it("draws no negative bar", () => {
    state.spend = {
      data: { daily: { total_spend: -5 }, monthly: { total_spend: 5000 } },
      isLoading: false,
      isError: false,
    };
    renderPage();
    const values = screen
      .getAllByRole("progressbar")
      .map((bar) => Number(bar.getAttribute("aria-valuenow")));
    expect(Math.min(...values)).toBeGreaterThanOrEqual(0);
    expect(Math.max(...values)).toBeLessThanOrEqual(100);
  });
});
