import React from "react";
import { HelmetProvider } from "react-helmet-async";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { render, screen, waitFor, within } from "src/utils/test-utils";

import BudgetRBACSection from "../BudgetRBACSection";
import { faTestTheme } from "../../__tests__/faTheme";

const state = vi.hoisted(() => ({
  config: null,
  spend: { data: undefined, isLoading: false },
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
    data: { total_cost: { value: "1240.50" }, total_requests: { value: 603 } },
    isLoading: false,
  }),
}));

const originalMatchMedia = window.matchMedia;
const realRect = Element.prototype.getBoundingClientRect;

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

const renderPage = (mode = "light") =>
  render(
    <HelmetProvider>
      <BudgetRBACSection />
    </HelmetProvider>,
    { theme: faTestTheme(mode) },
  );

const rowHeight = (container, id) =>
  parseInt(
    container.querySelector(`.ag-row[row-id="${id}"]`).style.height,
    10,
  );

describe("Budgets over-limit spend cell", () => {
  beforeEach(() => {
    setNarrow(false);
    state.config = {
      budgets: {
        enabled: true,
        default_period: "monthly",
        org_limit: {
          limit: 1000,
          on_exceed: "block",
          alert_threshold: 80,
          saved_at: "2026-10-21T08:00:00.000Z",
        },
      },
      org_sections_enforced: ["budgets"],
    };
    state.spend = {
      data: { monthly: { total_spend: 1240.5 } },
      isLoading: false,
    };
  });

  afterEach(() => {
    window.matchMedia = originalMatchMedia;
    Element.prototype.getBoundingClientRect = realRect;
    vi.unstubAllGlobals();
  });

  it.each(["light", "dark"])(
    "renders full amounts, over amount and capped progress bar on desktop in %s mode",
    async (mode) => {
      const { container } = renderPage(mode);

      const [pair] = await screen.findAllByTitle("$1240.50 / $1,000.00");
      expect(pair).toHaveTextContent("$1240.50 / $1,000.00");
      expect(getComputedStyle(pair).whiteSpace).not.toBe("nowrap");
      expect(getComputedStyle(pair).textOverflow).not.toBe("ellipsis");

      expect((await screen.findAllByText("124% used")).length).toBeGreaterThan(
        0,
      );

      const [over] = await screen.findAllByText(/^\$240\.50 over$/);
      expect(over).toBeInTheDocument();
      expect(getComputedStyle(over).whiteSpace).not.toBe("nowrap");
      expect(getComputedStyle(over).textOverflow).not.toBe("ellipsis");

      const bar = screen.getAllByRole("progressbar")[0];
      expect(bar).toHaveAttribute("aria-valuenow", "100");
      expect(Number(bar.getAttribute("aria-valuenow"))).toBeLessThanOrEqual(
        100,
      );
      expect(bar).toHaveClass("MuiLinearProgress-colorError");
      const fill = bar.querySelector(".MuiLinearProgress-bar");
      expect(fill).not.toBeNull();
      expect(fill.style.transform).toBe("translateX(0%)");

      await waitFor(() => expect(rowHeight(container, "org_limit")).toBe(124));
    },
  );

  it.each(["light", "dark"])(
    "renders full amounts, over amount and capped progress bar on 390px cards in %s mode",
    (mode) => {
      setNarrow(true);
      renderPage(mode);

      const list = screen.getByRole("list", { name: /budget levels/i });
      const card = within(within(list).getAllByRole("listitem")[0]);

      expect(card.getByTitle("$1240.50 / $1,000.00")).toHaveTextContent(
        "$1240.50 / $1,000.00",
      );
      expect(card.getByText("124% used")).toBeInTheDocument();
      expect(card.getByText(/^\$240\.50 over$/)).toBeInTheDocument();

      const bar = card.getByRole("progressbar");
      expect(bar).toHaveAttribute("aria-valuenow", "100");
      expect(Number(bar.getAttribute("aria-valuenow"))).toBeLessThanOrEqual(
        100,
      );
      expect(bar).toHaveClass("MuiLinearProgress-colorError");
    },
  );

  it("shows the over amount and grows row height for an active warn-only budget", async () => {
    state.config = {
      budgets: {
        enabled: true,
        default_period: "monthly",
        org_limit: {
          limit: 1000,
          on_exceed: "alert",
          alert_threshold: 80,
          saved_at: "2026-10-21T08:00:00.000Z",
        },
      },
      org_sections_enforced: ["budgets"],
    };

    const { container } = renderPage("light");

    expect(
      (await screen.findAllByText(/^\$240\.50 over$/))[0],
    ).toBeInTheDocument();
    await waitFor(() => expect(rowHeight(container, "org_limit")).toBe(76));
  });

  it("omits the over amount when budgets are switched off", async () => {
    state.config = {
      budgets: {
        enabled: false,
        default_period: "monthly",
        org_limit: {
          limit: 1000,
          on_exceed: "block",
          alert_threshold: 80,
          saved_at: "2026-10-21T08:00:00.000Z",
        },
      },
      org_sections_enforced: ["budgets"],
    };

    const desktop = renderPage("light");
    const [pair] = await screen.findAllByTitle("$1240.50 / $1,000.00");
    expect(pair).toHaveTextContent("$1240.50 / $1,000.00");
    expect((await screen.findAllByText("124% used")).length).toBeGreaterThan(0);
    expect(screen.queryByText(/^\$240\.50 over$/)).toBeNull();
    expect(screen.queryByText(/\$\S+\s+over\b/i)).toBeNull();
    await waitFor(() =>
      expect(rowHeight(desktop.container, "org_limit")).toBe(56),
    );
    desktop.unmount();

    setNarrow(true);
    renderPage("light");
    const list = screen.getByRole("list", { name: /budget levels/i });
    const card = within(within(list).getAllByRole("listitem")[0]);
    expect(card.getByTitle("$1240.50 / $1,000.00")).toHaveTextContent(
      "$1240.50 / $1,000.00",
    );
    expect(card.queryByText(/\$\S+\s+over\b/i)).toBeNull();
  });

  it("omits the over amount on an overridden budget while keeping it on the enforced one", async () => {
    state.config = {
      budgets: {
        enabled: true,
        default_period: "monthly",
        org_limit: {
          limit: 1000,
          on_exceed: "block",
          alert_threshold: 80,
          saved_at: "2026-10-21T08:00:00.000Z",
        },
        hard_limit: {
          limit: 900,
          on_exceed: "block",
          alert_threshold: 80,
          saved_at: "2026-10-22T08:00:00.000Z",
          in_force: true,
        },
      },
      org_sections_enforced: ["budgets"],
    };

    const { container } = renderPage("light");

    expect(
      (await screen.findAllByTitle("$1240.50 / $1,000.00"))[0],
    ).toBeInTheDocument();
    expect(
      (await screen.findAllByTitle("$1240.50 / $900.00"))[0],
    ).toBeInTheDocument();
    expect(
      (await screen.findAllByText(/^\$340\.50 over$/))[0],
    ).toBeInTheDocument();
    expect(screen.queryByText(/^\$240\.50 over$/)).toBeNull();

    await waitFor(() => expect(rowHeight(container, "org_limit")).toBe(76));
    await waitFor(() => expect(rowHeight(container, "hard_limit")).toBe(124));
  });

  it("formats the over amount without float artifacts and caps extreme spend at 100 percent", async () => {
    state.config.budgets.org_limit.limit = 1000.1;
    state.spend = {
      data: { monthly: { total_spend: 1000.3 } },
      isLoading: false,
    };
    const first = renderPage("light");
    expect(
      (await screen.findAllByText(/^\$0\.20 over$/))[0],
    ).toBeInTheDocument();
    first.unmount();

    state.config.budgets.org_limit.limit = 1000;
    state.spend = {
      data: { monthly: { total_spend: 5000 } },
      isLoading: false,
    };
    renderPage("light");
    expect((await screen.findAllByText("500% used")).length).toBeGreaterThan(0);
    expect(
      (await screen.findAllByText(/^\$4000\.00 over$/))[0],
    ).toBeInTheDocument();
    expect(screen.getAllByRole("progressbar")[0]).toHaveAttribute(
      "aria-valuenow",
      "100",
    );
  });

  it("omits the over amount while spend stays within the budget", async () => {
    state.spend = {
      data: { monthly: { total_spend: 500 } },
      isLoading: false,
    };
    const { container } = renderPage("light");
    expect((await screen.findAllByText("50% used")).length).toBeGreaterThan(0);
    expect(screen.queryByText(/\$\S+\s+over\b/i)).toBeNull();
    expect(screen.getAllByRole("progressbar")[0]).toHaveAttribute(
      "aria-valuenow",
      "50",
    );
    await waitFor(() => expect(rowHeight(container, "org_limit")).toBe(56));
  });
});
