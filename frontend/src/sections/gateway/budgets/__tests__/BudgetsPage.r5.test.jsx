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

describe("R5 budget remove confirm and card menu", () => {
  it("the remove confirm has an X and keeps its title while it closes", async () => {
    const user = userEvent.setup();
    renderPage();
    const list = screen.getByRole("list", { name: /budget levels/i });
    await user.click(
      within(list).getAllByRole("button", { name: /^actions for/i })[0],
    );
    await user.click(screen.getByRole("menuitem", { name: "Remove" }));
    const dialog = await screen.findByRole("dialog");
    expect(
      within(dialog).getByRole("heading", {
        name: "Remove the Organization budget?",
      }),
    ).toBeInTheDocument();
    expect(
      within(dialog).getByRole("button", { name: /close/i }),
    ).toBeInTheDocument();
    await user.click(
      within(dialog).getByRole("button", { name: "Remove budget" }),
    );
    expect(screen.queryByRole("heading", { name: "Remove budget" })).toBeNull();
  });

  it("puts one 32 px menu next to the pill, with no bottom action row", () => {
    renderPage();
    const list = screen.getByRole("list", { name: /budget levels/i });
    const card = within(within(list).getAllByRole("listitem")[0]);
    expect(card.getAllByRole("button", { name: /^actions for/i })).toHaveLength(
      1,
    );
    expect(card.queryByRole("button", { name: /^edit budget/i })).toBeNull();
    expect(card.queryByRole("link", { name: /org config/i })).toBeNull();
  });

  it("uses the sentence case Hard limit level word", () => {
    state.config = {
      budgets: {
        enabled: true,
        hard_limit: { limit: 30, saved_at: "2026-10-21T08:00:00.000Z" },
      },
      org_sections_enforced: ["budgets"],
    };
    renderPage();
    const list = screen.getByRole("list", { name: /budget levels/i });
    expect(within(list).getByText("Hard limit")).toBeInTheDocument();
    expect(within(list).queryByText("Hard Limit")).toBeNull();
  });
});
