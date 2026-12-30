import { describe, it, expect, vi, beforeEach } from "vitest";
import { render, screen, fireEvent, within } from "src/utils/test-utils";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import {
  resolveOneTimeCreditTerms,
  resolvePlanIntervalQuote,
} from "../pricingV2Catalog";
import {
  buildPlanWalletSummary,
  resolveCatalogPlans,
} from "../hostedSandboxPricing";
import PricingPage, { resolveMatrixPlans } from "../PricingPage";

const mockGet = vi.fn();
const mockPost = vi.fn();

vi.mock("src/utils/axios", () => ({
  default: {
    get: (...args) => mockGet(...args),
    post: (...args) => mockPost(...args),
  },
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

vi.mock("src/utils/format-number", () => ({
  fCurrency: (val) => `$${Number(val || 0).toFixed(2)}`,
}));

vi.mock("src/components/snackbar", () => ({
  useSnackbar: () => ({ enqueueSnackbar: vi.fn() }),
}));

vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => ({
    user: { id: "u-1", role: "Owner" },
  }),
}));

vi.mock("src/contexts/WorkspaceContext", () => ({
  useWorkspace: () => ({ currentWorkspaceRole: "Owner" }),
}));

const PRICING_V2_CATALOG = {
  one_time_credits: {
    signup_usd: 10,
    card_verified_usd: 10,
    recurring: false,
    applies_to: "all_platform_usage",
  },
  plans: [
    {
      key: "developer",
      display_name: "Developer",
      rank: 0,
      self_serve: true,
      monthly_usd: 0,
      annual_usd: 0,
      annual_monthly_equivalent_usd: null,
      default_hard_cap_usd: null,
      workspaces: 1,
      sandbox_concurrency: 20,
      gpu_concurrency: 1,
      max_session_hours: 1,
      retention: { included_days: 14 },
    },
    {
      key: "team",
      display_name: "Team",
      rank: 1,
      self_serve: true,
      monthly_usd: 29,
      annual_usd: 312,
      annual_monthly_equivalent_usd: 26,
      default_hard_cap_usd: 87,
      workspaces: 3,
      sandbox_concurrency: 100,
      sandbox_elastic_concurrency: 250,
      gpu_concurrency: 8,
      max_session_hours: 8,
      retention: { included_days: 30 },
    },
    {
      key: "business",
      display_name: "Business",
      rank: 2,
      self_serve: true,
      monthly_usd: 150,
      annual_usd: 1620,
      annual_monthly_equivalent_usd: 135,
      default_hard_cap_usd: 450,
      workspaces: 10,
      sandbox_concurrency: 1000,
      sandbox_elastic_concurrency: 2500,
      gpu_concurrency: 32,
      max_session_hours: 24,
      retention: { included_days: 90 },
    },
    {
      key: "enterprise",
      display_name: "Enterprise",
      rank: 3,
      self_serve: false,
      monthly_usd: null,
      annual_usd: null,
      contract_floor_annual_usd: 30000,
      default_hard_cap_usd: null,
      workspaces: -1,
      sandbox_concurrency: 10000,
      gpu_concurrency: -1,
      max_session_hours: -1,
      retention: { included_days: 365, contract: true },
    },
  ],
  addons: [],
};

function buildPlansResponse(overrides = {}) {
  return {
    data: {
      result: {
        current_plan: "developer",
        plan_v2: "developer",
        billing_interval: "monthly",
        signup_credit_eligible: true,
        pricing_v2: PRICING_V2_CATALOG,
        tiers: [
          {
            key: "developer",
            display_name: "Developer",
            platform_fee_monthly: 0,
            is_current: true,
            features: {},
          },
          {
            key: "team",
            display_name: "Team",
            platform_fee_monthly: 29,
            is_current: false,
            features: {},
          },
          {
            key: "business",
            display_name: "Business",
            platform_fee_monthly: 150,
            is_current: false,
            features: {},
          },
          {
            key: "enterprise",
            display_name: "Enterprise",
            platform_fee_monthly: 0,
            is_current: false,
            features: {},
          },
        ],
        addons: [],
        ...overrides,
      },
    },
  };
}

function renderPricingPage(reply = buildPlansResponse()) {
  mockGet.mockImplementation((url) => {
    if (url.includes("plans-and-addons")) return Promise.resolve(reply);
    if (url.includes("custom-billing"))
      return Promise.resolve({ data: { result: {} } });
    return Promise.resolve({ data: { result: {} } });
  });
  const qc = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  return render(
    <QueryClientProvider client={qc}>
      <PricingPage />
    </QueryClientProvider>,
  );
}

describe("Single-quote interval sync, credit-grant scope/expiry, and RL pricing guard", () => {
  beforeEach(() => {
    vi.clearAllMocks();
  });

  it("derives monthly and annual quotes, minimums, and spend-cap basis from one quote source", () => {
    const teamMonthly = resolvePlanIntervalQuote(
      PRICING_V2_CATALOG.plans[1],
      "monthly",
    );
    expect(teamMonthly).toMatchObject({
      interval: "monthly",
      isAnnual: false,
      monthlyMinUsd: 29,
      annualTotalUsd: 312,
      effectiveMonthlyMinUsd: 29,
      defaultHardCapUsd: 87,
      capMultiplier: 3,
    });

    const teamAnnual = resolvePlanIntervalQuote(
      PRICING_V2_CATALOG.plans[1],
      "annual",
    );
    expect(teamAnnual).toMatchObject({
      interval: "annual",
      isAnnual: true,
      monthlyMinUsd: 29,
      annualTotalUsd: 312,
      effectiveMonthlyMinUsd: 26,
      defaultHardCapUsd: 87,
      capMultiplier: 3,
    });

    const { plansByKey: annualPlans } = resolveCatalogPlans(
      PRICING_V2_CATALOG,
      {
        interval: "annual",
      },
    );
    expect(annualPlans.team.activePriceLabel).toBe("$26/mo min");
    expect(annualPlans.team.cardSummary).toBe(
      "Includes $26/mo of usage ($312/yr). Unlimited members.",
    );
    expect(annualPlans.team.defaultHardCapLabel).toBe(
      "$87/mo default editable hard cap (3× $29/mo monthly minimum)",
    );
    expect(annualPlans.business.activePriceLabel).toBe("$135/mo min");
    expect(annualPlans.business.cardSummary).toBe(
      "Includes $135/mo of usage ($1,620/yr). Unlimited members.",
    );
    expect(annualPlans.business.defaultHardCapLabel).toBe(
      "$450/mo default editable hard cap (3× $150/mo monthly minimum)",
    );

    const annualSummary = buildPlanWalletSummary(annualPlans, {
      interval: "annual",
    });
    expect(annualSummary).toContain("Team ($26/mo billed yearly, $312/yr)");
    expect(annualSummary).toContain(
      "Business ($135/mo billed yearly, $1,620/yr)",
    );
    expect(annualSummary).toContain("$87/mo on Team and $450/mo on Business");
    expect(annualSummary).not.toContain("Team ($29/mo)");
    expect(annualSummary).not.toContain("Business ($150/mo)");
  });

  it("keeps V2 plan cards, minimum summaries, spend-cap basis, and feature matrix headers in sync when toggling Annual billing", async () => {
    renderPricingPage();

    const teamCard = await screen.findByTestId("v2-plan-card-team");
    const businessCard = screen.getByTestId("v2-plan-card-business");

    // Monthly baseline: cards and comparison header agree on $29 / $150
    expect(teamCard).toHaveTextContent("$29.00");
    expect(teamCard).toHaveTextContent(
      "3 workspaces, 100 concurrent sandboxes, 30-day retention. Your $29.00/mo minimum counts 100% toward eligible usage. Default spend cap $87.00/mo, editable.",
    );
    expect(businessCard).toHaveTextContent("$150.00");
    expect(businessCard).toHaveTextContent(
      "10 workspaces, 1,000 concurrent sandboxes, 90-day retention. Your $150.00/mo minimum counts 100% toward eligible usage. Default spend cap $450.00/mo, editable.",
    );
    expect(
      screen.getByRole("columnheader", { name: "Team ($29.00/mo)" }),
    ).toBeInTheDocument();
    expect(
      screen.getByRole("columnheader", { name: "Business ($150.00/mo)" }),
    ).toBeInTheDocument();

    // Toggle Annual billing ON: cards, minimum summaries, and comparison headers update together
    fireEvent.click(
      within(screen.getByTestId("annual-billing-toggle")).getByRole("checkbox"),
    );

    expect(teamCard).toHaveTextContent("$26.00");
    expect(teamCard).toHaveTextContent("Billed yearly: $312.00/yr");
    expect(teamCard).toHaveTextContent(
      "3 workspaces, 100 concurrent sandboxes, 30-day retention. Your $26.00/mo annual minimum ($312.00/yr) counts 100% toward eligible usage. Default spend cap $87.00/mo, editable.",
    );
    expect(businessCard).toHaveTextContent("$135.00");
    expect(businessCard).toHaveTextContent("Billed yearly: $1620.00/yr");
    expect(businessCard).toHaveTextContent(
      "10 workspaces, 1,000 concurrent sandboxes, 90-day retention. Your $135.00/mo annual minimum ($1620.00/yr) counts 100% toward eligible usage. Default spend cap $450.00/mo, editable.",
    );

    expect(
      screen.getByRole("columnheader", {
        name: "Team ($26.00/mo · $312.00/yr)",
      }),
    ).toBeInTheDocument();
    expect(
      screen.getByRole("columnheader", {
        name: "Business ($135.00/mo · $1620.00/yr)",
      }),
    ).toBeInTheDocument();
    expect(
      screen.queryByRole("columnheader", { name: "Team ($29.00/mo)" }),
    ).not.toBeInTheDocument();
    expect(
      screen.queryByRole("columnheader", { name: "Business ($150.00/mo)" }),
    ).not.toBeInTheDocument();
  });

  it("states sign-up and card-verification credit scope and expiry on the Developer card without removing the card-verification grant", async () => {
    renderPricingPage();

    const devCard = await screen.findByTestId("v2-plan-card-developer");
    expect(devCard).toHaveTextContent(
      "$10 sign-up + $10 card-verification credits",
    );
    expect(devCard).toHaveTextContent(
      "Observe, Evals, Sandboxes, Deployments, Memory, AI Gateway, and RL Environments",
    );
    expect(devCard).toHaveTextContent(
      "One-time credits with no expiration date and no monthly reset.",
    );

    const customTerms = resolveOneTimeCreditTerms({
      one_time_credits: {
        signup_usd: 10,
        card_verified_usd: 10,
        recurring: false,
        applies_to: "all_platform_usage",
        expires_in_days: 90,
      },
    });
    expect(customTerms.expiryLabel).toBe(
      "One-time credits expire 90 days after grant with no monthly reset.",
    );
  });

  it("keeps resolveMatrixPlans synced for both monthly and annual intervals", () => {
    const plansData = Object.fromEntries(
      PRICING_V2_CATALOG.plans.map((p) => [p.key, p]),
    );
    expect(
      resolveMatrixPlans(plansData, { isAnnual: false }).map((c) => c.label),
    ).toEqual([
      "Developer ($0/mo)",
      "Team ($29.00/mo)",
      "Business ($150.00/mo)",
      "Enterprise",
    ]);
    expect(
      resolveMatrixPlans(plansData, { isAnnual: true }).map((c) => c.label),
    ).toEqual([
      "Developer ($0/mo)",
      "Team ($26.00/mo · $312.00/yr)",
      "Business ($135.00/mo · $1620.00/yr)",
      "Enterprise",
    ]);
  });

  it("never promises 0% for RL environments on the rate card and separates direct AI Gateway from RL sandbox compute + model credits", async () => {
    renderPricingPage();

    const rateTable = await screen.findByTestId("platform-rate-card-table");
    const rlRow = within(rateTable)
      .getByText("RL Environments & Simulate")
      .closest("tr");
    expect(rlRow).not.toBeNull();
    expect(rlRow.textContent).toContain(
      "Active sandbox compute + model credits + Evals",
    );
    expect(rlRow.textContent).not.toMatch(/0(\.0)?%|zero markup|\$0\s*model/i);
  });
});
