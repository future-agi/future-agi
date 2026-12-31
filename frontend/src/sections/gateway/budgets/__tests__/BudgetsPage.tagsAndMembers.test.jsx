// What the Budgets page says about a tag budget (the gateway's own count, and
// whether it waits for a save), and what a member reads in place of a zero.
import React from "react";
import { HelmetProvider } from "react-helmet-async";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { render, screen, within } from "src/utils/test-utils";

import BudgetRBACSection from "../BudgetRBACSection";
import { faTestTheme } from "../../__tests__/faTheme";
import { lastGrid } from "../../providers/__tests__/grid-mock";
import { formatDateTime } from "../../utils/formatters";

vi.mock(
  "ag-grid-react",
  async () => await import("../../providers/__tests__/grid-mock"),
);

const state = vi.hoisted(() => ({
  budgets: null,
  waiting: [],
  keyMatches: undefined,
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
    data: {
      budgets: state.budgets,
      waiting_tag_budgets: state.waiting,
      budget_key_matches: state.keyMatches,
      org_sections_enforced: ["budgets"],
    },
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
  "Blocks only requests with the metadata tag:season. The others with this tag are counted since the update. Let it block all in Org config.";
const STARTED = "2026-12-26T11:02:00Z";
const wide = window.matchMedia;

afterEach(() => {
  window.matchMedia = wide;
});

describe("Budgets page: a key budget whose key is gone", () => {
  const GONE = "Not in force: no key has this name or ID.";
  beforeEach(() => {
    state.budgets = {
      enabled: true,
      keys: { "gone-key": { limit: 5 }, "live-key": { limit: 5 } },
      teams: { "gone-key": { limit: 5 } },
    };
    state.waiting = [];
    state.spend = {};
    state.keyMatches = {
      "gone-key": { matched: false },
      "live-key": { matched: true },
    };
  });
  afterEach(() => {
    state.keyMatches = undefined;
  });

  it("says that it is not in force, in a taller row, and says it of no other", () => {
    renderPage();
    expect(row("keys:gone-key").getByText(GONE)).toBeInTheDocument();
    expect(screen.getAllByText(GONE)).toHaveLength(1);
    expect(heightOf("keys:gone-key")).toBeGreaterThan(
      heightOf("keys:live-key"),
    );
  });

  it("says nothing while the server does not tell which keys match", () => {
    state.keyMatches = undefined;
    renderPage();
    expect(screen.queryByText(GONE)).not.toBeInTheDocument();
  });
});

describe("Budgets page: tags", () => {
  beforeEach(() => {
    state.orgLevel = 15;
    state.budgets = {
      enabled: true,
      org_limit: 25,
      hard_limit: true,
      tags: {
        "season:winter": { limit: 5, period: "daily" },
        "season:summer": { limit: 5, period: "daily" },
        "season:spring": { limit: 5, period: "daily", hard: false },
        "season:autumn": { limit: 5, period: "daily" },
      },
    };
    state.waiting = ["season:winter"];
    state.spend = {
      monthly: { total_spend: 1, tag_spend: {} },
      daily: {
        total_spend: 1,
        tag_spend: {
          "season:winter": 6,
          "season:summer": 2,
          "season:spring": 0,
        },
        tag_spend_since: { "season:autumn": STARTED },
      },
    };
  });

  it("shows what the gateway counted for each tag against its limit", () => {
    renderPage();
    expect(state.asked).toEqual(["daily", "monthly"]);
    expect(row("tags:season:summer").getByText("$2.00")).toBeInTheDocument();
    expect(row("tags:season:summer").getByText("40% used")).toBeInTheDocument();
    expect(row("tags:season:spring").getByText("0% used")).toBeInTheDocument();
    // Its spend is not known: no zero, and from when it is counted.
    expect(
      row("tags:season:autumn").getByText(
        `Counted by the gateway since ${formatDateTime(STARTED)}, when it started · limit $5.00`,
      ),
    ).toBeInTheDocument();
    expect(
      screen.getByText(/^Tag spend is the gateway's own count\./),
    ).toBeInTheDocument();
  });

  it("says beside a budget from before the update what it blocks, and what it only counts", () => {
    renderPage();
    expect(row("tags:season:winter").getByText("$6.00")).toBeInTheDocument();
    expect(row("tags:season:winter").getByText(WAITS)).toBeInTheDocument();
    expect(
      row("tags:season:winter").getByText("Blocks only tag:season"),
    ).toBeVisible();
    expect(row("tags:season:summer").getByText("Blocks")).toBeVisible();
    expect(heightOf("tags:season:winter")).toBeGreaterThan(
      heightOf("tags:season:summer"),
    );
    // The others wait for nothing.
    expect(screen.getAllByText(WAITS)).toHaveLength(1);
  });

  it("says that one which throttles throttles only those", () => {
    state.budgets.tags["season:winter"] = {
      limit: 5,
      period: "daily",
      on_exceed: "throttle",
      throttle_rpm: 2,
    };
    renderPage();
    const throttled = row("tags:season:winter");
    expect(throttled.getByText("Throttles only tag:season")).toBeVisible();
    expect(
      throttled.getByText(/^Throttles only .* Let it throttle all in Org/),
    ).toBeInTheDocument();
  });

  it("says that model limits without a limit above them do not apply yet", () => {
    state.budgets.tags["season:winter"] = {
      limit: 0,
      period: "daily",
      per_model: { "gpt-4o": 5 },
    };
    const { unmount } = renderPage();
    const winter = row("tags:season:winter");
    const idle =
      "Its model limits do not apply yet, because it has no limit of its own.";
    expect(
      winter.getByText(`${idle} Let them apply in Org config.`),
    ).toBeInTheDocument();
    expect(winter.getByText("Does not apply yet")).toBeVisible();
    expect(winter.queryByText(/^Blocks only/)).toBeNull();
    unmount();

    state.orgLevel = 3;
    renderPage();
    expect(row("tags:season:winter").getByText(idle)).toBeInTheDocument();
  });

  it("says the same on the cards of a narrow page", () => {
    window.matchMedia = (query) => ({
      ...wide(query),
      matches: /max-width:\s*639/.test(query),
    });
    renderPage();
    expect(screen.queryByTestId("ag-grid")).toBeNull();
    const card = within(screen.getByText(WAITS).closest("li"));
    expect(card.getByText("Blocks only tag:season")).toBeInTheDocument();
    expect(card.getByText("$6.00")).toBeInTheDocument();
  });

  it("asks nobody to change it who cannot", () => {
    state.orgLevel = 3;
    state.spend = { monthly: { total_spend: 0, organization_spend: 1 } };
    renderPage();
    expect(
      row("tags:season:winter").getByText(
        /Blocks only requests with the metadata tag:season\. The others with this tag are counted since the update, and not blocked yet\.$/,
      ),
    ).toBeInTheDocument();
    expect(screen.queryByText(/Let it block/)).toBeNull();
    // Logs that their keep time deleted are not in a member's number.
    expect(
      screen.getByText(/from the request logs that are still kept\.$/),
    ).toBeInTheDocument();
  });
});

describe("Budgets page: a member", () => {
  beforeEach(() => {
    state.orgLevel = 3;
    state.budgets = {
      enabled: true,
      org_limit: 25,
      hard_limit: true,
      tags: { "season:winter": { limit: 5 } },
    };
    state.waiting = [];
  });

  it("reads the organization's spend where Analytics shows it too, not the own calls", () => {
    state.spend = {
      monthly: { total_spend: 0, organization_spend: 26, tag_spend: {} },
    };
    renderPage();
    expect(state.asked).toEqual(["monthly"]);
    expect(row("org_limit").getByText("$26.00")).toBeInTheDocument();
    expect(row("org_limit").getByText("104% used")).toBeInTheDocument();
    expect(
      screen.getByText(/Every request in your organization/),
    ).toBeInTheDocument();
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
    // Nor do the numbers of the last 30 days claim to be the organization's.
    expect(screen.queryByText(/Every request in your organization/)).toBeNull();
    expect(
      screen.getByText(/^Only an Owner or Admin sees the spend of the whole/),
    ).toBeInTheDocument();
  });
});
