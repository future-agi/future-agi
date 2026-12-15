// The spend for the organization level arrives after the page first renders.
// The grid keeps the row it already made (rows have stable ids) and did not
// ask for the row height again, so a row that turned past its limit stayed
// short and its "Spent / limit" cell was clipped. This runs the real AG Grid
// (not the stand-in) and reads the height of the rendered row.
import React from "react";
import { HelmetProvider } from "react-helmet-async";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { render, screen } from "src/utils/test-utils";

import BudgetRBACSection from "../BudgetRBACSection";
import { faTestTheme } from "../../__tests__/faTheme";

const state = vi.hoisted(() => ({
  config: null,
  spend: { data: undefined, isLoading: true },
}));

vi.mock("src/contexts/OrganizationContext", () => ({
  useOrganization: () => ({ orgLevel: 15 }),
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
    data: state.spend.data,
    isLoading: state.spend.isLoading,
    isError: false,
  }),
}));
vi.mock("../../analytics/hooks/useAnalyticsOverview", () => ({
  useAnalyticsOverview: () => ({
    data: { total_cost: { value: "0.087701" }, total_requests: { value: 603 } },
    isLoading: false,
  }),
}));

const BASE_HEIGHT = 56;
const PAST_LIMIT_LINE = 48;

// A new element each time, so a re-render reaches the hooks' new state.
const page = () => (
  <HelmetProvider>
    <BudgetRBACSection />
  </HelmetProvider>
);

// The heights of the organization row, in each part of the grid it shows in.
const orgRowHeights = (container) =>
  [...container.querySelectorAll('.ag-row[row-id="org_limit"]')].map((el) =>
    parseInt(el.style.height, 10),
  );

describe("Budgets: row height when the spend arrives", () => {
  beforeEach(() => {
    state.config = {
      budgets: {
        enabled: true,
        default_period: "monthly",
        org_limit: {
          limit: 0.000001,
          on_exceed: "block",
          alert_threshold: 80,
          saved_at: "2026-10-21T08:00:00.000Z",
        },
      },
      org_sections_enforced: ["budgets"],
    };
    state.spend = { data: undefined, isLoading: true };
  });

  it("grows the organization row to fit the line saying spend is past the limit", async () => {
    const { container, rerender } = render(page(), {
      theme: faTestTheme("light"),
    });
    expect(orgRowHeights(container)[0]).toBe(BASE_HEIGHT);

    state.spend = {
      data: { monthly: { total_spend: 0.000005 } },
      isLoading: false,
    };
    rerender(page());

    // The grid applies the new row data on its own schedule.
    expect((await screen.findAllByText("500% used")).length).toBeGreaterThan(0);
    const heights = orgRowHeights(container);
    expect(heights.length).toBeGreaterThan(0);
    heights.forEach((h) =>
      expect(h).toBeGreaterThanOrEqual(BASE_HEIGHT + PAST_LIMIT_LINE),
    );
  });
});
