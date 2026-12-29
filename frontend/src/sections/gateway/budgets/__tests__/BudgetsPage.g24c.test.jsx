import React from "react";
import { HelmetProvider } from "react-helmet-async";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import userEvent from "@testing-library/user-event";
import { render, screen, within } from "src/utils/test-utils";

import BudgetRBACSection from "../BudgetRBACSection";
import { faTestTheme } from "../../__tests__/faTheme";

vi.mock(
  "ag-grid-react",
  async () => await import("../../providers/__tests__/grid-mock"),
);

const state = vi.hoisted(() => ({
  config: null,
  loading: false,
  canEdit: true,
}));

vi.mock("src/contexts/OrganizationContext", () => ({
  useOrganization: () => ({ orgLevel: 15 }),
}));
vi.mock("notistack", () => ({ enqueueSnackbar: vi.fn() }));
vi.mock("../../hooks/useGatewayAdmin", () => ({
  gatewayAdminRefusal: () => null,
  useGatewayAdmin: () => ({ canEdit: state.canEdit }),
}));
vi.mock("../../context/useGatewayContext", () => ({
  useGatewayContext: () => ({ gatewayId: "default", isLoading: false }),
}));
vi.mock("../../providers/hooks/useGatewayConfig", () => ({
  useGatewayConfig: () => ({
    data: state.config,
    isLoading: state.loading,
    error: null,
    refetch: vi.fn(),
  }),
  useRemoveBudget: () => ({ mutate: vi.fn(), isPending: false }),
  useSetBudget: () => ({ mutate: vi.fn(), isPending: false }),
  useUpdateConfig: () => ({ mutate: vi.fn(), isPending: false }),
}));
vi.mock("../hooks/useBudgetSpend", () => ({
  useBudgetSpend: () => ({
    data: { monthly: { total_spend: 12.5 } },
    isLoading: false,
    isError: false,
  }),
}));
vi.mock("../../analytics/hooks/useAnalyticsOverview", () => ({
  useAnalyticsOverview: () => ({ data: undefined, isLoading: false }),
}));

const original = window.matchMedia;
function setNarrow(narrow) {
  window.matchMedia = vi.fn((query) => ({
    matches: narrow && /max-width:\s*639/.test(query),
    media: query,
    onchange: null,
    addListener: () => {},
    removeListener: () => {},
    addEventListener: () => {},
    removeEventListener: () => {},
    dispatchEvent: () => false,
  }));
}

const BUDGETS = {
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
};

const renderPage = () =>
  render(
    <HelmetProvider>
      <BudgetRBACSection />
    </HelmetProvider>,
    { theme: faTestTheme("light") },
  );

beforeEach(() => {
  state.config = { budgets: BUDGETS, org_sections_enforced: ["budgets"] };
  state.loading = false;
  state.canEdit = true;
  setNarrow(true);
});
afterEach(() => {
  window.matchMedia = original;
});

describe("Budget levels as stacked cards below 640px (g24c)", () => {
  it("renders cards, not the grid", () => {
    renderPage();
    const list = screen.getByRole("list", { name: /budget levels/i });
    expect(within(list).getAllByRole("listitem")).toHaveLength(2);
    expect(screen.queryByTestId("ag-grid")).not.toBeInTheDocument();
  });

  it("leads with the name, then the pill, spent / limit and period", () => {
    renderPage();
    const list = screen.getByRole("list", { name: /budget levels/i });
    const card = within(within(list).getAllByRole("listitem")[0]);
    expect(card.getByText("Throttles")).toBeInTheDocument();
    expect(card.getByText(/\$12\.50/)).toBeInTheDocument();
    expect(card.getByText(/Monthly/)).toBeInTheDocument();
  });

  it("keeps Edit reachable by keyboard in the card's menu", async () => {
    const user = userEvent.setup();
    renderPage();
    const list = screen.getByRole("list", { name: /budget levels/i });
    await user.click(
      within(list).getAllByRole("button", { name: /^actions for/i })[0],
    );
    expect(screen.getByRole("menuitem", { name: "Edit" })).toBeInTheDocument();
  });

  it("links other levels to Org config from the card's menu", async () => {
    const user = userEvent.setup();
    renderPage();
    const list = screen.getByRole("list", { name: /budget levels/i });
    const buttons = within(list).getAllByRole("button", {
      name: /^actions for/i,
    });
    await user.click(buttons[buttons.length - 1]);
    expect(
      screen.getByRole("menuitem", { name: /edit in org config/i }),
    ).toBeInTheDocument();
  });

  it("cold load shows the skeleton and does not crash", () => {
    state.config = undefined;
    state.loading = true;
    renderPage();
    expect(screen.getByTestId("budgets-loading")).toBeInTheDocument();
  });

  it("config undefined without loading renders no cards and no crash", () => {
    state.config = undefined;
    renderPage();
    expect(screen.queryByTestId("ag-grid")).not.toBeInTheDocument();
  });

  it("desktop keeps the grid", () => {
    setNarrow(false);
    renderPage();
    expect(screen.getByTestId("ag-grid")).toBeInTheDocument();
    expect(screen.queryByTestId("stacked-row-cards")).not.toBeInTheDocument();
  });
});
