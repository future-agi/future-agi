// What the Budgets page says about a tag budget (the gateway's own count, and
// whether it waits for a save), and what a member reads in place of a zero.
import React from "react";
import { HelmetProvider } from "react-helmet-async";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { render, screen, within } from "src/utils/test-utils";

import BudgetRBACSection from "../BudgetRBACSection";
import { faTestTheme } from "../../__tests__/faTheme";
import { lastGrid } from "../../providers/__tests__/grid-mock";

vi.mock(
  "ag-grid-react",
  async () => await import("../../providers/__tests__/grid-mock"),
);

const state = vi.hoisted(() => ({
  budgets: null,
  orgLevel: 15,
  asked: null,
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
    data: { budgets: state.budgets, org_sections_enforced: ["budgets"] },
    isLoading: false,
    refetch: vi.fn(),
  }),
  useRemoveBudget: () => ({ mutate: vi.fn(), isPending: false }),
  useSetBudget: () => ({ mutate: vi.fn(), isPending: false }),
  useUpdateConfig: () => ({ mutate: vi.fn(), isPending: false }),
}));
vi.mock("../hooks/useBudgetSpend", () => ({
  useBudgetSpend: (periods) => {
    state.asked = periods;
    return { data: state.spend, isLoading: false, isError: false };
  },
}));
vi.mock("../../analytics/hooks/useAnalyticsOverview", () => ({
  useAnalyticsOverview: () => ({ data: null, isLoading: false }),
}));

const renderPage = () =>
  render(
    <HelmetProvider>
      <BudgetRBACSection />
    </HelmetProvider>,
    { theme: faTestTheme("light") },
  );
const row = (id) =>
  within(screen.getByTestId(`budget-row-${id}`).closest("tr"));
const heightOf = (id) =>
  lastGrid.props.getRowHeight({
    data: lastGrid.props.rowData.find((one) => one.id === id),
  });
const WAITS =
  "Counts every request with this tag since the update. Save it in Org config to let it block them.";

describe("Budgets page: tags", () => {
  beforeEach(() => {
    state.orgLevel = 15;
    state.budgets = {
      enabled: true,
      org_limit: 25,
      hard_limit: true,
      tags: {
        "season:winter": { limit: 5, period: "daily" },
        "season:summer": { limit: 5, period: "daily", request_tags: true },
        "season:spring": { limit: 5, period: "daily", hard: false },
        "season:autumn": { limit: 5, period: "daily", request_tags: true },
      },
    };
    state.spend = {
      monthly: { total_spend: 1, tag_spend: {} },
      daily: {
        total_spend: 1,
        tag_spend: {
          "season:winter": 6,
          "season:summer": 2,
          "season:spring": 0,
        },
      },
    };
  });

  it("shows what the gateway counted for each tag against its limit", () => {
    renderPage();
    expect(state.asked).toEqual(["daily", "monthly"]);
    expect(row("tags:season:summer").getByText("$2.00")).toBeInTheDocument();
    expect(row("tags:season:summer").getByText("40% used")).toBeInTheDocument();
    expect(row("tags:season:spring").getByText("0% used")).toBeInTheDocument();
    // Its spend is not known: no zero.
    expect(
      row("tags:season:autumn").getByText(/^Counted by the gateway/),
    ).toBeInTheDocument();
    expect(
      screen.getByText(/^Tag spend is the gateway's own count\./),
    ).toBeInTheDocument();
  });

  it("says beside a budget from before the update that it does not block yet", () => {
    renderPage();
    expect(row("tags:season:winter").getByText("$6.00")).toBeInTheDocument();
    expect(row("tags:season:winter").getByText(WAITS)).toBeInTheDocument();
    expect(heightOf("tags:season:winter")).toBeGreaterThan(
      heightOf("tags:season:summer"),
    );
    // Saved since, and one that only warns: nothing to say.
    expect(screen.getAllByText(WAITS)).toHaveLength(1);
  });
});

describe("Budgets page: a member", () => {
  beforeEach(() => {
    state.orgLevel = 3;
    state.budgets = {
      enabled: true,
      org_limit: 25,
      hard_limit: true,
      tags: { "season:winter": { limit: 5, request_tags: true } },
    };
  });

  it("reads the organization's spend where Analytics shows it too, not the own calls", () => {
    state.spend = {
      monthly: { total_spend: 0, organization_spend: 26, tag_spend: {} },
    };
    renderPage();
    expect(state.asked).toEqual(["monthly"]);
    expect(row("org_limit").getByText("$26.00")).toBeInTheDocument();
    expect(row("org_limit").getByText("104% used")).toBeInTheDocument();
  });

  it("reads who sees the spend elsewhere, and never a zero", () => {
    state.spend = { monthly: { total_spend: 0, tag_spend: {} } };
    renderPage();
    expect(
      row("org_limit").getByText(
        "Only an Owner or Admin sees the spend · limit $25.00",
      ),
    ).toBeInTheDocument();
    expect(row("org_limit").queryByRole("progressbar")).toBeNull();
    expect(screen.queryByText(/% used/)).toBeNull();
    expect(screen.queryByText(/Organization spend for each budget/)).toBeNull();
  });
});
