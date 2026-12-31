// Plans & Pricing with "Annual billing" on wrote $33.333333333333336 /mo for a
// $400 year. fCurrency keeps every digit it gets, so this file uses the real
// one: a stand-in that rounds hides the fault.
import { beforeEach, describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen, within } from "src/utils/test-utils";
import PricingPage from "../PricingPage";

const mockGet = vi.fn();

vi.mock("src/utils/axios", () => ({
  default: { get: (...args) => mockGet(...args), post: vi.fn() },
  endpoints: {
    settings: {
      v2: {
        plansAndAddons: "/usage/v2/plans-and-addons/",
        spendLimit: "/usage/v2/spend-limit/",
        planPreview: "/usage/v2/plan/preview/",
        planChange: "/usage/v2/plan/",
        addAddon: "/usage/v2/add-addon/",
        removeAddon: "/usage/v2/remove-addon/",
        reinstateAddon: "/usage/v2/reinstate-addon/",
        billingSettings: "/usage/v2/billing-settings/",
      },
      customBilling: "/usage/custom-billing/",
    },
  },
}));
vi.mock("src/components/snackbar", () => ({
  useSnackbar: () => ({ enqueueSnackbar: vi.fn() }),
}));
vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => ({ user: { id: "u-1", role: "Owner" } }),
}));
vi.mock("src/contexts/WorkspaceContext", () => ({
  useWorkspace: () => ({ currentWorkspaceRole: "Owner" }),
}));

// One plan as Cloud sends it (CatalogV2.public_dict): the month of a yearly
// price is rounded to the cent there.
const plan = (key, rank, monthly, annual, more) => ({
  key,
  display_name: key[0].toUpperCase() + key.slice(1),
  rank,
  self_serve: key !== "enterprise",
  monthly_usd: monthly,
  annual_usd: annual,
  default_hard_cap_usd: null,
  ...more,
});
const reply = (team, business) => {
  const plans = [
    plan("developer", 0, 0, 0, { annual_monthly_equivalent_usd: null }),
    plan("team", 1, ...team),
    plan("business", 2, ...business),
    plan("enterprise", 3, null, null, { annual_monthly_equivalent_usd: null }),
  ];
  return {
    data: {
      result: {
        current_plan: "developer",
        plan_v2: "developer",
        billing_interval: "monthly",
        signup_credit_eligible: true,
        pricing_v2: { plans, addons: [] },
        tiers: plans.map((p) => ({
          key: p.key,
          display_name: p.display_name,
          platform_fee_monthly: p.monthly_usd ?? 0,
          is_current: p.key === "developer",
          features: {},
        })),
        addons: [],
      },
    },
  };
};
const equivalent = (usd) => ({ annual_monthly_equivalent_usd: usd });

const openYearly = async (answer) => {
  mockGet.mockImplementation((url) =>
    Promise.resolve(
      url.includes("plans-and-addons") ? answer : { data: { result: {} } },
    ),
  );
  render(<PricingPage />);
  await screen.findByTestId("v2-plan-card-team");
  fireEvent.click(
    within(screen.getByTestId("annual-billing-toggle")).getByRole("checkbox"),
  );
  return {
    team: screen.getByTestId("v2-plan-card-team"),
    business: screen.getByTestId("v2-plan-card-business"),
  };
};

beforeEach(() => vi.clearAllMocks());

describe("the month of a yearly plan", () => {
  it.each([
    ["Cloud sends it", equivalent(33.33), equivalent(166.67)],
    ["the server sends none", {}, {}],
    ["the server sends null", equivalent(null), equivalent(null)],
  ])("is a price to the cent when %s", async (_, team, business) => {
    const cards = await openYearly(
      reply([40, 400, team], [200, 2000, business]),
    );

    expect(within(cards.team).getByText("$33.33")).toBeInTheDocument();
    expect(cards.team).toHaveTextContent("Billed yearly: $400/yr");
    expect(cards.team).toHaveTextContent(
      "The $33.33/mo annual minimum ($400/yr) counts 100% toward eligible usage.",
    );
    expect(within(cards.business).getByText("$166.67")).toBeInTheDocument();
    expect(cards.business).toHaveTextContent("Billed yearly: $2,000/yr");
    expect(
      screen.getByRole("columnheader", { name: "Team ($33.33/mo · $400/yr)" }),
    ).toBeInTheDocument();
    expect(
      screen.getByRole("columnheader", {
        name: "Business ($166.67/mo · $2,000/yr)",
      }),
    ).toBeInTheDocument();
    expect(document.body).not.toHaveTextContent(/33\.333|166\.666/);
  });

  it("stays the price of billing.yaml", async () => {
    const cards = await openYearly(
      reply([29, 312, equivalent(26)], [150, 1620, equivalent(135)]),
    );

    expect(within(cards.team).getByText("$26")).toBeInTheDocument();
    expect(cards.team).toHaveTextContent("Billed yearly: $312/yr");
    expect(within(cards.business).getByText("$135")).toBeInTheDocument();
    expect(cards.business).toHaveTextContent("Billed yearly: $1,620/yr");
  });
});
