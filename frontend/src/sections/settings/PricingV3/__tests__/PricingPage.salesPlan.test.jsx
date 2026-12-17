import { describe, it, expect, vi, beforeEach } from "vitest";
import {
  render,
  screen,
  waitFor,
  fireEvent,
  within,
} from "src/utils/test-utils";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import SalesPlanCard from "../SalesPlanCard";
import { ENTERPRISE_SALES_URL } from "../salesPlan";

const mockGet = vi.fn();
const mockPost = vi.fn();
const mockPut = vi.fn();

vi.mock("src/utils/axios", () => ({
  default: {
    get: (...args) => mockGet(...args),
    post: (...args) => mockPost(...args),
    put: (...args) => mockPut(...args),
  },
  endpoints: {
    settings: {
      v2: {
        plansAndAddons: "/usage/v2/plans-and-addons/",
        upgradeToPayg: "/usage/v2/upgrade-to-payg/",
        addAddon: "/usage/v2/add-addon/",
        removeAddon: "/usage/v2/remove-addon/",
      },
    },
  },
}));

vi.mock("notistack", () => ({
  enqueueSnackbar: vi.fn(),
}));

vi.mock("src/pages/dashboard/settings/stripeVariables", () => ({
  stripePromise: Promise.resolve({}),
}));

const tier = (key, displayName, fee, isCurrent = false) => ({
  key,
  display_name: displayName,
  platform_fee_monthly: fee,
  is_current: isCurrent,
  features: {},
});

const catalogPlan = (key, displayName, overrides = {}) => ({
  key,
  display_name: displayName,
  self_serve: true,
  monthly_usd: 0,
  contract_floor_annual_usd: null,
  ...overrides,
});

// The plans-and-addons reply a Developer org gets: tiers[] gives Enterprise a
// 0.0 platform fee, while the pricing_v2 catalog says it is not self-serve.
function v2Plans(catalogPlans) {
  return {
    data: {
      result: {
        current_plan: "developer",
        plan_v2: "developer",
        billing_interval: "monthly",
        tiers: [
          tier("developer", "Developer", 0, true),
          tier("team", "Team", 29),
          tier("business", "Business", 150),
          tier("enterprise", "Enterprise", 0),
        ],
        addons: [],
        pricing_v2: { plans: catalogPlans },
      },
    },
  };
}

const LIST_CATALOG = [
  catalogPlan("developer", "Developer"),
  catalogPlan("team", "Team", { monthly_usd: 29 }),
  catalogPlan("business", "Business", { monthly_usd: 150 }),
  catalogPlan("enterprise", "Enterprise", {
    self_serve: false,
    monthly_usd: null,
    contract_floor_annual_usd: 45000,
  }),
];

function renderWithQuery(ui) {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(<QueryClientProvider client={qc}>{ui}</QueryClientProvider>);
}

describe("SalesPlanCard", () => {
  it("prices a contract plan as Custom from the catalog's contract floor and links to sales", () => {
    expect(ENTERPRISE_SALES_URL).toBe(
      "https://futureagi.com/talk-to-human/?topic=Enterprise+pricing",
    );
    render(
      <SalesPlanCard
        tier={tier("enterprise", "Enterprise", 0)}
        catalogPlan={catalogPlan("enterprise", "Enterprise", {
          self_serve: false,
          contract_floor_annual_usd: 45000,
        })}
      />,
    );
    expect(screen.getByText("Custom")).toBeInTheDocument();
    expect(screen.getByText("From $45,000/yr")).toBeInTheDocument();
    const salesLink = screen.getByRole("link", { name: "Talk to sales" });
    expect(salesLink).toHaveAttribute("href", ENTERPRISE_SALES_URL);
    expect(salesLink).toHaveAttribute("target", "_blank");
    expect(screen.queryByRole("button")).not.toBeInTheDocument();
  });

  it("leaves the floor out when the catalog has none and shows Current plan when it is the org's plan", () => {
    render(
      <SalesPlanCard
        tier={tier("enterprise", "Enterprise", 0, true)}
        catalogPlan={catalogPlan("enterprise", "Enterprise", {
          self_serve: false,
          contract_floor_annual_usd: null,
        })}
        isCurrent
      />,
    );
    expect(screen.getByText("Custom")).toBeInTheDocument();
    expect(screen.queryByText(/^From /)).not.toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Current plan" })).toBeDisabled();
    expect(screen.queryByRole("link")).not.toBeInTheDocument();
  });
});

describe("PricingPage contract plans", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    mockPost.mockResolvedValue({ data: { result: {} } });
  });

  it("sells Enterprise through a Talk to sales link, never as a $0 self-serve upgrade", async () => {
    mockGet.mockResolvedValue(v2Plans(LIST_CATALOG));

    const { default: PricingPage } = await import("../PricingPage");
    renderWithQuery(<PricingPage />);

    const salesLinks = await screen.findAllByRole("link", {
      name: "Talk to sales",
    });
    const card = salesLinks
      .map((link) => link.closest('[data-testid$="-enterprise"]'))
      .find(Boolean);
    expect(card).toBeTruthy();
    expect(within(card).getByText("Enterprise")).toBeInTheDocument();
    expect(within(card).getByText("Custom")).toBeInTheDocument();
    expect(
      within(card)
        .getByRole("link", { name: "Talk to sales" })
        .getAttribute("href"),
    ).toMatch(/^https:\/\/futureagi\.com\/talk-to-human/);
    expect(within(card).queryByRole("button")).not.toBeInTheDocument();
    expect(within(card).queryByText(/no usage caps/i)).not.toBeInTheDocument();
    expect(within(card).queryByText("$0")).not.toBeInTheDocument();

    // Team and Business keep a self-serve upgrade.
    expect(
      screen.getAllByRole("button", { name: /^Upgrade to / }),
    ).toHaveLength(2);
    expect(mockPost).not.toHaveBeenCalledWith(
      "/usage/v2/plan/preview/",
      expect.anything(),
    );
  });

  it("treats any tier the catalog marks self_serve=false as a contract plan priced from its floor", async () => {
    const payload = v2Plans({
      developer: catalogPlan("developer", "Developer"),
      team: catalogPlan("team", "Team", { monthly_usd: 29 }),
      dedicated: catalogPlan("dedicated", "Dedicated", {
        self_serve: false,
        monthly_usd: null,
        contract_floor_annual_usd: 12000,
      }),
    });
    payload.data.result.tiers = [
      tier("developer", "Developer", 0, true),
      tier("team", "Team", 29),
      tier("dedicated", "Dedicated", 0),
    ];
    mockGet.mockResolvedValue(payload);

    const { default: PricingPage } = await import("../PricingPage");
    renderWithQuery(<PricingPage />);

    const card = await screen.findByTestId("sales-plan-card-dedicated");
    expect(within(card).getByText("Custom")).toBeInTheDocument();
    expect(within(card).getByText("From $12,000/yr")).toBeInTheDocument();
    expect(
      within(card).getByRole("link", { name: "Talk to sales" }),
    ).toHaveAttribute("href", ENTERPRISE_SALES_URL);
    expect(within(card).queryByRole("button")).not.toBeInTheDocument();
  });

  it("shows a 202 contact_sales reply as info, never as Plan updated successfully!", async () => {
    const { enqueueSnackbar } = await import("notistack");
    const salesMessage =
      "Enterprise is a custom contract. Our sales team has been notified.";
    mockGet.mockResolvedValue(v2Plans(LIST_CATALOG));
    mockPost.mockImplementation((url) => {
      if (String(url).includes("preview")) {
        return Promise.resolve({
          data: {
            result: {
              current_plan: "developer",
              target_plan: "team",
              target_plan_display_name: "Team",
              billing_interval: "monthly",
              direction: "upgrade",
              estimated_charge_today_usd: 15,
              recurring_usd: 29,
              next_renewal_date: "2027-01-01",
            },
          },
        });
      }
      return Promise.resolve({
        status: 202,
        data: {
          status: true,
          message: salesMessage,
          result: { contact_sales: true, plan: "team", message: salesMessage },
        },
      });
    });

    const { default: PricingPage } = await import("../PricingPage");
    renderWithQuery(<PricingPage />);

    const [upgradeBtn] = await screen.findAllByRole("button", {
      name: /^Upgrade to /,
    });
    fireEvent.click(upgradeBtn);
    await screen.findByTestId("upgrade-proration-preview");
    const confirmBtn = screen.getByRole("button", { name: /Confirm upgrade/i });
    await waitFor(() => expect(confirmBtn).toBeEnabled());
    fireEvent.click(confirmBtn);

    await waitFor(() => {
      expect(enqueueSnackbar).toHaveBeenCalledWith(salesMessage, {
        variant: "info",
      });
    });
    expect(enqueueSnackbar).not.toHaveBeenCalledWith(
      "Plan updated successfully!",
      expect.anything(),
    );
    await waitFor(() => {
      expect(
        screen.queryByTestId("upgrade-proration-preview"),
      ).not.toBeInTheDocument();
    });
  });
});
