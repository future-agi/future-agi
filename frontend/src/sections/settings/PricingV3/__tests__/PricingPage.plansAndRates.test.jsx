import { beforeEach, describe, expect, it, vi } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, render, screen, within } from "src/utils/test-utils";
import { computeAddonSpendLimitExcess } from "../AddonSpendLimitWarning";
import PricingPage from "../PricingPage";

const mocks = vi.hoisted(() => ({ get: vi.fn(), post: vi.fn() }));
vi.mock("src/utils/axios", async (importOriginal) => ({
  ...(await importOriginal()),
  default: { get: (...a) => mocks.get(...a), post: (...a) => mocks.post(...a) },
}));

const CATALOG = {
  plans: [
    { key: "developer", display_name: "Developer", rank: 0, monthly_usd: 0 },
    {
      key: "team",
      display_name: "Team",
      rank: 1,
      monthly_usd: 29,
      annual_usd: 312,
      default_hard_cap_usd: 87,
      workspaces: 3,
    },
    {
      key: "business",
      display_name: "Business",
      rank: 2,
      monthly_usd: 150,
      annual_usd: 1620,
      default_hard_cap_usd: 450,
      workspaces: 10,
    },
  ],
};
const tier = (key, display_name, platform_fee_monthly, is_current = false) => ({
  key,
  display_name,
  platform_fee_monthly,
  is_current,
  features: {},
});
const NEW_TIERS = (current) => [
  tier("developer", "Developer", 0, current === "developer"),
  tier("team", "Team", 29, current === "team"),
  tier("business", "Business", 150, current === "business"),
];
const RATE = {
  storage: {
    display_name: "Storage",
    display_unit: "GB",
    tiers: [{ up_to: null, price_per_unit: 2 }],
  },
};

let plans;
beforeEach(() => {
  mocks.get.mockReset();
  mocks.post.mockReset();
  mocks.get.mockImplementation(async (url) => ({
    data: { result: url.includes("plans-and-addons") ? plans : {} },
  }));
  mocks.post.mockResolvedValue({
    data: {
      result: {
        target_plan_display_name: "Team",
        estimated_charge_today_usd: 0,
        recurring_usd: 29,
        next_renewal_date: "2027-01-14",
      },
    },
  });
});
const show = () =>
  render(
    <QueryClientProvider
      client={
        new QueryClient({ defaultOptions: { queries: { retry: false } } })
      }
    >
      <PricingPage />
    </QueryClientProvider>,
  );

describe("Plans & Pricing", () => {
  it.each(["payg", "boost", "scale"])(
    "shows a customer on %s no price of the plans they are not on",
    async (plan) => {
      plans = {
        current_plan: plan,
        plan_v2: "team",
        pricing_v2: CATALOG,
        pricing: RATE,
        tiers: [tier("free", "Free", 0), tier("payg", "Pay-as-you-go", 0)],
        addons: [tier("boost", "Boost", 250), tier("scale", "Scale", 750)].map(
          ({ is_current: _c, ...a }) => a,
        ),
      };
      plans.tiers.forEach((one) => delete one.is_current);
      show();
      expect(await screen.findByTestId("usage-rate-table")).toHaveTextContent(
        "$2.00 per GB/mo",
      );
      expect(screen.queryByTestId("platform-rate-card-table")).toBeNull();
      expect(
        screen.getByText(/^The rates of your current plan/),
      ).toBeInTheDocument();
      fireEvent.click(screen.getByRole("button", { name: "All usage rates" }));
      expect(
        await screen.findByTestId("usage-rates-drawer-body"),
      ).toHaveTextContent("Storage");
      // The one notice that offers the new plans by name and price is set apart
      // from the customer's own plans and rates.
      const page = document.body.cloneNode(true);
      page
        .querySelector('[data-testid="new-plans-after-addon"]')
        ?.remove();
      expect(page.textContent).not.toMatch(
        /\$0 \/ req|judge runs|Text simulation is|Team \(\$29/,
      );
      if (plan === "boost" || plan === "scale") {
        expect(page.textContent).not.toMatch(
          /New customers start on Team|Upgrade to Team|Billed yearly:.*Team \$312/,
        );
      }
    },
  );

  it("shows the rates to a customer whose plan is changed by sales", async () => {
    plans = {
      current_plan: "enterprise",
      plan_v2: "business",
      allow_plan_change: false,
      pricing_v2: CATALOG,
      pricing: RATE,
      tiers: NEW_TIERS("business"),
      addons: [],
      custom_contract: {
        active: true,
        status: "active",
        plan_display_name: "Acme Plan",
      },
    };
    show();
    expect(
      await screen.findByTestId("platform-rate-card-table"),
    ).toBeInTheDocument();
    expect(screen.queryByTestId("usage-rate-table")).toBeNull();
    expect(
      screen.getByText(/Prices agreed in your contract come before/),
    ).toBeInTheDocument();
    expect(screen.queryByText("Feature comparison")).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "All usage rates" }));
    expect(
      await screen.findByTestId("usage-rates-drawer-body"),
    ).toHaveTextContent("Storage");
  });

  it("warns that a change of plan takes a cancellation back", async () => {
    plans = {
      current_plan: "business",
      plan_v2: "business",
      pending_cancel: true,
      cancel_at: "2027-01-14",
      pricing_v2: CATALOG,
      tiers: NEW_TIERS("business"),
      addons: [],
    };
    show();
    fireEvent.click(
      await screen.findByRole("button", { name: "Switch to Team" }),
    );
    expect(
      await screen.findByTestId("upgrade-takes-back-cancel"),
    ).toHaveTextContent("This change takes the cancellation back");
    expect(
      await screen.findByRole("button", { name: "Switch and keep paying" }),
    ).toBeInTheDocument();
  });

  it.each([
    [
      "sandbox_burst",
      "Dedicated Warm Pool",
      /removed immediately/,
      /end of the current billing period/,
    ],
    [
      "boost",
      "Boost",
      /until the end of the current billing period/,
      /immediately/,
    ],
  ])("says when %s ends", async (key, name, says, not) => {
    plans = {
      current_plan: "team",
      plan_v2: "team",
      pricing_v2: CATALOG,
      tiers: NEW_TIERS("team"),
      addons: [tier(key, name, 200, true)],
    };
    show();
    const card = await screen.findByTestId(`addon-card-${key}`);
    fireEvent.click(
      within(card).getByRole("button", { name: "Remove add-on" }),
    );
    const notice = await screen.findByTestId("addon-remove-timing-notice");
    expect(notice).toHaveTextContent(says);
    expect(notice).not.toHaveTextContent(not);
  });
});

describe("the spend limit suggested with an add-on", () => {
  const BUSINESS = {
    currentFixedFeesUsd: 150,
    addonMonthlyUsd: 250,
    planDefaultCapUsd: 450,
  };
  it("leaves room for usage", () => {
    expect(
      computeAddonSpendLimitExcess({ hardCapUsd: 300, ...BUSINESS }),
    ).toMatchObject({ exceeds: true, suggestedLimitUsd: 700 });
  });
  it("is not made for a default limit, which rises by itself", () => {
    expect(
      computeAddonSpendLimitExcess({
        hardCapUsd: 87,
        currentFixedFeesUsd: 29,
        addonMonthlyUsd: 200,
        planDefaultCapUsd: 87,
      }).exceeds,
    ).toBe(false);
  });
});
