// The "spent / limit" pair of the organization row used to sit on one line
// with an ellipsis, so a long pair (a sub-cent amount) was cut with only a
// native hover title. The pair now wraps at the " / " separator, each amount
// stays whole, and the row grows by a line when the pair wrapped. This runs
// the real AG Grid and reads the rendered row; jsdom has no layout, so the
// measured height of the pair and the ResizeObserver are stubbed.
import React from "react";
import { HelmetProvider } from "react-helmet-async";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { render, screen, waitFor, within, act } from "src/utils/test-utils";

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
const OVER_LIMIT_LINE = 20;
const PAST_LIMIT_LINE = 48;
const AMOUNTS_LINE = 16;

// What the stubbed layout reports for the pair, and the observers watching it.
const layout = { height: AMOUNTS_LINE, observers: [] };
const realRect = Element.prototype.getBoundingClientRect;

const page = () => (
  <HelmetProvider>
    <BudgetRBACSection />
  </HelmetProvider>
);

// The pair is the element that carries both amounts as its hover title.
const PAIR_TITLE = "$0.000005 / $0.000001";
const isPair = (el) => el.getAttribute?.("title") === PAIR_TITLE;
const pair = () => screen.getAllByTitle(PAIR_TITLE)[0];

// The height of the organization row (first part of the grid it shows in).
const orgRowHeight = (container) =>
  parseInt(
    container.querySelector('.ag-row[row-id="org_limit"]').style.height,
    10,
  );

// A resize of the pair, as the browser reports it.
const resizePair = () =>
  act(() => {
    layout.observers.forEach((o) => o.callback([], o));
  });

describe("Budgets: the spent and limit pair wraps whole", () => {
  beforeEach(() => {
    layout.height = AMOUNTS_LINE;
    layout.observers = [];
    Element.prototype.getBoundingClientRect = function rect() {
      if (isPair(this)) {
        return { width: 100, height: layout.height, top: 0, left: 0 };
      }
      return realRect.call(this);
    };
    vi.stubGlobal(
      "ResizeObserver",
      class {
        constructor(callback) {
          this.callback = callback;
          this.targets = [];
        }
        observe(el) {
          this.targets.push(el);
          if (isPair(el)) {
            layout.observers.push(this);
          }
        }
        unobserve() {}
        disconnect() {
          layout.observers = layout.observers.filter((o) => o !== this);
        }
      },
    );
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
    state.spend = {
      data: { monthly: { total_spend: 0.000005 } },
      isLoading: false,
    };
  });

  afterEach(() => {
    Element.prototype.getBoundingClientRect = realRect;
    vi.unstubAllGlobals();
  });

  it("shows both full amounts, each kept whole, on a pair that may wrap", () => {
    render(page(), { theme: faTestTheme("light") });
    const el = pair();
    expect(el).toHaveTextContent("$0.000005 / $0.000001");
    const style = getComputedStyle(el);
    expect(style.whiteSpace).not.toBe("nowrap");
    expect(style.textOverflow).not.toBe("ellipsis");
    ["$0.000005", "$0.000001"].forEach((amount) => {
      const part = within(el).getByText(amount);
      expect(getComputedStyle(part).whiteSpace).toBe("nowrap");
    });
  });

  it("adds a line to the row while the pair is wrapped, and takes it back", async () => {
    const { container } = render(page(), { theme: faTestTheme("light") });
    const past = BASE_HEIGHT + OVER_LIMIT_LINE + PAST_LIMIT_LINE;
    await waitFor(() => expect(orgRowHeight(container)).toBe(past));

    layout.height = AMOUNTS_LINE * 2;
    resizePair();
    await waitFor(() =>
      expect(orgRowHeight(container)).toBe(past + AMOUNTS_LINE),
    );

    layout.height = AMOUNTS_LINE;
    resizePair();
    await waitFor(() => expect(orgRowHeight(container)).toBe(past));
  });

  it("starts with the extra line when the pair is wrapped when it first shows", async () => {
    layout.height = AMOUNTS_LINE * 2;
    const { container } = render(page(), { theme: faTestTheme("light") });
    await waitFor(() =>
      expect(orgRowHeight(container)).toBe(
        BASE_HEIGHT + OVER_LIMIT_LINE + PAST_LIMIT_LINE + AMOUNTS_LINE,
      ),
    );
  });
});
