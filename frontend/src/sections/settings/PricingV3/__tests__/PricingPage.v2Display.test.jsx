import { describe, it, expect, vi, beforeEach } from "vitest";
import {
  render,
  screen,
  waitFor,
  fireEvent,
  within,
} from "src/utils/test-utils";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { V2_INCLUDED_ALL_PLANS_SUMMARY } from "../constants";

// Pricing V2 display on the Plans page, fed the reply shapes ee sends:
// billing_v2_views._v2_plans_and_addons_catalog (tiers / addons / pricing)
// and pricing_v2.CatalogV2.public_dict (pricing_v2), with the billing.yaml
// values for Developer / Team / Business / Enterprise.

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
    auth: { ssoProviders: "/saml2_auth/idp-uploads/" },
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

vi.mock("src/utils/format-number", () => ({
  fCurrency: (val, compact) => `$${Number(val || 0).toFixed(compact ? 4 : 2)}`,
}));

vi.mock("notistack", () => ({
  enqueueSnackbar: vi.fn(),
}));

const SECURITY_PACK_FEATURES = [
  "saml_sso",
  "hipaa_baa",
  "audit_logs",
  "data_masking",
  "custom_roles",
  "ip_allowlist",
  "zdr_attestation",
  "siem_export",
];

const CATALOG_PLANS = [
  {
    key: "developer",
    display_name: "Developer",
    rank: 0,
    self_serve: true,
    monthly_usd: 0,
    annual_usd: 0,
    annual_monthly_equivalent_usd: null,
    default_hard_cap_usd: null,
    usage_minimum_usd: 0,
    workspaces: 1,
    sandbox_concurrency: 20,
    sandbox_elastic_concurrency: 20,
    gpu_concurrency: 1,
    max_session_hours: 1,
    gateway_rpm: 500,
    mcp_servers_limit: 5,
    intervals: [],
    retention: { included_days: 14, windows: [14], contract: false },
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
    usage_minimum_usd: 29,
    workspaces: 3,
    sandbox_concurrency: 100,
    sandbox_elastic_concurrency: 250,
    gpu_concurrency: 8,
    max_session_hours: 8,
    gateway_rpm: 2500,
    mcp_servers_limit: 25,
    intervals: ["annual", "monthly"],
    retention: { included_days: 30, windows: [30, 90], contract: false },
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
    usage_minimum_usd: 150,
    workspaces: 10,
    sandbox_concurrency: 1000,
    sandbox_elastic_concurrency: 2500,
    gpu_concurrency: 32,
    max_session_hours: 24,
    gateway_rpm: 10000,
    mcp_servers_limit: -1,
    intervals: ["annual", "monthly"],
    retention: { included_days: 90, windows: [90, 180, 365], contract: false },
  },
  {
    key: "enterprise",
    display_name: "Enterprise",
    rank: 3,
    self_serve: false,
    monthly_usd: null,
    annual_usd: null,
    annual_monthly_equivalent_usd: null,
    contract_floor_annual_usd: 30000,
    default_hard_cap_usd: null,
    usage_minimum_usd: 0,
    workspaces: -1,
    sandbox_concurrency: 10000,
    sandbox_elastic_concurrency: null,
    gpu_concurrency: -1,
    max_session_hours: -1,
    gateway_rpm: -1,
    mcp_servers_limit: -1,
    intervals: [],
    retention: { included_days: 365, windows: [], contract: true },
  },
];

const PRICING_V2 = {
  version: 2,
  currency: "usd",
  plans: CATALOG_PLANS,
  burst_pack_sandboxes: 50,
  warm_pool_microvms_per_pack: 50,
  addons: [
    {
      key: "security_pack",
      display_name: "Security Pack",
      monthly_usd: 250,
      eligible_plans: ["business"],
      included_plans: ["enterprise"],
      max_quantity: 1,
      sandboxes_per_pack: null,
      warm_pool_microvms_per_pack: null,
      sku_role: null,
      features: SECURITY_PACK_FEATURES,
      enterprise_only_features: ["scim", "audit_logs_1yr"],
      scim_implemented: false,
    },
    {
      key: "sandbox_burst",
      display_name: "Dedicated Warm Pool",
      monthly_usd: 200,
      eligible_plans: ["team", "business"],
      included_plans: ["enterprise"],
      max_quantity: 20,
      sandboxes_per_pack: 50,
      warm_pool_microvms_per_pack: 50,
      sku_role: "warm_pool",
      features: [],
      enterprise_only_features: [],
      scim_implemented: null,
    },
  ],
};

function v2Tier(plan, currentPlan, securityPackOn) {
  const sec =
    plan.key === "enterprise" || (plan.key === "business" && securityPackOn);
  return {
    key: plan.key,
    display_name: plan.display_name,
    platform_fee_monthly: Number(plan.monthly_usd || 0),
    is_current: plan.key === currentPlan,
    features: {
      workspaces: plan.workspaces,
      sandbox_concurrency: plan.sandbox_concurrency,
      sandbox_elastic_concurrency:
        plan.sandbox_elastic_concurrency ?? plan.sandbox_concurrency,
      gpu_concurrency: plan.gpu_concurrency,
      max_session_hours: plan.max_session_hours,
      gateway_rpm: plan.gateway_rpm,
      mcp_servers_limit: plan.mcp_servers_limit,
      retention_included_days: plan.retention.included_days,
      has_saml_sso: sec,
      has_scim: plan.key === "enterprise",
      has_audit_logs: sec,
      has_data_masking: sec,
      has_custom_roles: sec,
      has_hipaa_baa: sec,
    },
  };
}

function v2Reply({
  plan = "business",
  securityPack = false,
  warmPools = 0,
  interval = "monthly",
} = {}) {
  return {
    data: {
      result: {
        current_plan: plan,
        plan_v2: plan,
        billing_interval: interval,
        security_pack_enabled: securityPack,
        burst_packs: warmPools,
        warm_pools: warmPools,
        allow_self_serve_addons: true,
        allow_plan_change: true,
        signup_credit_eligible: true,
        hard_cap_usd: 450,
        plan_minimum_usd: 150,
        addon_fees_usd: securityPack ? 250 : 0,
        pricing_v2: PRICING_V2,
        tiers: CATALOG_PLANS.map((p) => v2Tier(p, plan, securityPack)),
        addons: [
          {
            key: "security_pack",
            display_name: "Security Pack",
            platform_fee_monthly: 250,
            is_current: securityPack,
            features: {
              eligible_plans: ["business"],
              included_plans: ["enterprise"],
              max_quantity: 1,
              sku_role: null,
              warm_pool_microvms_per_pack: null,
              purchase_enabled: true,
              included_features: SECURITY_PACK_FEATURES,
              enterprise_only_features: ["scim", "audit_logs_1yr"],
              scim_implemented: false,
            },
          },
          {
            key: "sandbox_burst",
            display_name: "Dedicated Warm Pool",
            platform_fee_monthly: 200,
            is_current: warmPools > 0,
            features: {
              eligible_plans: ["team", "business"],
              included_plans: ["enterprise"],
              max_quantity: 20,
              sku_role: "warm_pool",
              warm_pool_microvms_per_pack: 50,
              purchase_enabled: true,
              included_features: [],
              enterprise_only_features: [],
              scim_implemented: null,
            },
          },
        ],
        pricing: {
          deployment_edge_requests: {
            display_name: "Deployment Edge Requests",
            display_unit: "request",
            free_allowance: 10000000,
            free_by_plan: { developer: 100000, team: 1000000, business: 10000000 },
            free_pool: null,
            plan_usd: {},
            tiers: [{ up_to: null, price_per_unit: 0.00000025 }],
          },
          memory_dreaming_tokens: {
            display_name: "Memory Dreaming Tokens",
            display_unit: "token",
            free_allowance: 0,
            free_by_plan: {},
            free_pool: null,
            plan_usd: {},
            tiers: [{ up_to: null, price_per_unit: 0.0000005 }],
          },
          kv_commands: {
            display_name: "KV Commands",
            display_unit: "command",
            free_allowance: 0,
            free_by_plan: {},
            free_pool: null,
            plan_usd: {},
            tiers: [{ up_to: null, price_per_unit: 0.0000008 }],
          },
        },
      },
    },
  };
}

function renderWithQuery(ui) {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(<QueryClientProvider client={qc}>{ui}</QueryClientProvider>);
}

async function renderPage(reply, { isSignOnInUse = false } = {}) {
  const providers = isSignOnInUse ? [{ is_enabled: true }] : [];
  mockGet.mockImplementation(async (url) =>
    url === "/saml2_auth/idp-uploads/"
      ? { data: { result: { results: providers } } }
      : reply,
  );
  const { default: PricingPage } = await import("../PricingPage");
  renderWithQuery(<PricingPage />);
  await screen.findByText("Choose your tier");
}

describe("PricingPage with the Pricing V2 reply", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    mockPost.mockResolvedValue({ data: { result: {} } });
  });

  it("states the catalog's ~10% annual saving on the plans and never discounts add-ons", async () => {
    await renderPage(v2Reply({ plan: "team" }));

    const toggleBox = screen.getByTestId("annual-billing-toggle");
    expect(within(screen.getByTestId("pricing-tiers")).getByTestId(
      "annual-billing-toggle",
    )).toBe(toggleBox);
    // 1 - 312 / (29 x 12) = 10.3%; 1 - 1620 / (150 x 12) = 10%.
    expect(within(toggleBox).getByText("Save ~10%")).toBeInTheDocument();
    expect(toggleBox).toHaveTextContent(
      "Billed yearly: Team $312.00/yr, Business $1620.00/yr. Add-ons stay monthly.",
    );
    expect(screen.queryByText(/Save 20%/)).not.toBeInTheDocument();
    // The switch no longer sits in the Add-ons header.
    expect(
      within(screen.getByTestId("plans-addons")).queryByRole("checkbox"),
    ).not.toBeInTheDocument();

    const team = screen.getByTestId("v2-plan-card-team");
    const business = screen.getByTestId("v2-plan-card-business");
    const securityCard = screen.getByTestId("addon-card-security_pack");
    const warmPoolCard = screen.getByTestId("addon-card-sandbox_burst");
    expect(team).toHaveTextContent("$29.00/mo minimum");
    expect(business).toHaveTextContent("$150.00/mo minimum");
    expect(securityCard).toHaveTextContent("$250.00/mo");
    expect(warmPoolCard).toHaveTextContent("$200.00/mo per pack");

    fireEvent.click(within(toggleBox).getByRole("checkbox"));

    expect(team).toHaveTextContent("$26.00/mo minimum");
    expect(team).toHaveTextContent("Billed yearly: $312.00/yr");
    expect(business).toHaveTextContent("$135.00/mo minimum");
    expect(business).toHaveTextContent("Billed yearly: $1620.00/yr");
    // Add-ons have one monthly price: no 20% (or any) annual cut.
    expect(securityCard).toHaveTextContent("$250.00/mo");
    expect(securityCard).not.toHaveTextContent("$200.00");
    expect(warmPoolCard).toHaveTextContent("$200.00/mo per pack");
    expect(warmPoolCard).not.toHaveTextContent("$160.00");
    expect(screen.queryByText(/billed annually/i)).not.toBeInTheDocument();
  });

  it("asks for the Security Pack amount, not plan/preview, and confirms with it", async () => {
    mockPost.mockImplementation((url) => {
      if (url === "/usage/v2/plan/preview/") {
        return Promise.reject({
          response: { status: 400, data: { result: "Invalid plan." } },
        });
      }
      if (url === "/usage/v2/addon/preview/") {
        return Promise.resolve({
          data: {
            result: {
              addon: "security_pack",
              estimated_charge_today_usd: 3,
              amount_due_cents: 300,
              currency: "usd",
              proration_date: 1797000000,
              preview_source: "stripe",
            },
          },
        });
      }
      return Promise.resolve({
        data: { result: { plan: "security_pack" } },
      });
    });
    await renderPage(v2Reply({ plan: "business" }));

    fireEvent.click(
      within(screen.getByTestId("annual-billing-toggle")).getByRole("checkbox"),
    );
    fireEvent.click(screen.getByRole("button", { name: "Add Security Pack" }));

    expect(await screen.findByTestId("exact-charge")).toBeInTheDocument();
    const confirmBtn = screen.getByRole("button", { name: "Add for $250.00/mo" });
    expect(confirmBtn).toBeEnabled();
    expect(mockPost).not.toHaveBeenCalledWith(
      "/usage/v2/plan/preview/",
      expect.anything(),
    );

    fireEvent.click(confirmBtn);
    await waitFor(() => {
      expect(mockPost).toHaveBeenCalledWith("/usage/v2/add-addon/", {
        plan: "security_pack",
        agreed_amount_cents: 300,
        agreed_currency: "usd",
        proration_date: 1797000000,
      });
    });
  });

  it("skips plan/preview for Dedicated Warm Pool and keeps confirm enabled", async () => {
    mockPost.mockImplementation((url) => {
      if (url === "/usage/v2/plan/preview/") {
        return Promise.reject({
          response: { status: 400, data: { result: "Invalid plan." } },
        });
      }
      return Promise.resolve({
        data: { result: { plan: "sandbox_burst" } },
      });
    });
    await renderPage(v2Reply({ plan: "business" }));

    fireEvent.click(
      screen.getByRole("button", { name: "Add Dedicated Warm Pool" }),
    );

    expect(await screen.findByTestId("addon-preview-fallback")).toBeInTheDocument();
    const confirmBtn = screen.getByRole("button", { name: "Add for $200.00/mo" });
    expect(confirmBtn).toBeEnabled();
    expect(mockPost).not.toHaveBeenCalledWith(
      "/usage/v2/plan/preview/",
      expect.anything(),
    );

    fireEvent.click(confirmBtn);
    await waitFor(() => {
      // One pack, and only while there is none yet.
      expect(mockPost).toHaveBeenCalledWith("/usage/v2/add-addon/", {
        addon: "sandbox_burst",
        quantity: 1,
        expected_current: 0,
      });
    });
  });

  it("gives back every pack of the Dedicated Warm Pool when it is removed", async () => {
    await renderPage(v2Reply({ plan: "business", warmPools: 3 }));

    fireEvent.click(
      within(screen.getByTestId("addon-card-sandbox_burst")).getByRole("button", {
        name: "Remove add-on",
      }),
    );
    const dialog = await screen.findByRole("dialog");
    fireEvent.click(
      within(dialog).getByRole("button", { name: /^(Confirm )?Remove/ }),
    );
    await waitFor(() => {
      expect(mockPost).toHaveBeenCalledWith("/usage/v2/remove-addon/", {
        addon: "sandbox_burst",
        target: 0,
      });
    });
  });

  it("calls plan/preview for a Developer -> Team upgrade and disables confirm on HTTP 400", async () => {
    mockPost.mockImplementation((url) => {
      if (url === "/usage/v2/plan/preview/") {
        return Promise.reject({
          response: { status: 400, data: { result: "Invalid plan transition." } },
        });
      }
      return Promise.resolve({ data: { result: {} } });
    });
    await renderPage(v2Reply({ plan: "developer" }));

    const teamCard = screen.getByTestId("v2-plan-card-team");
    fireEvent.click(within(teamCard).getByRole("button", { name: "Upgrade to Team" }));

    await waitFor(() => {
      expect(mockPost).toHaveBeenCalledWith("/usage/v2/plan/preview/", {
        plan: "team",
        billing_interval: "monthly",
      });
    });
    expect(await screen.findByText("Invalid plan transition.")).toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: "Confirm upgrade" }),
    ).toBeDisabled();
  });

  it("previews a Team -> Business upgrade at the annual interval when Annual billing is on", async () => {
    await renderPage(v2Reply({ plan: "team" }));

    fireEvent.click(
      within(screen.getByTestId("annual-billing-toggle")).getByRole("checkbox"),
    );
    fireEvent.click(screen.getByRole("button", { name: "Upgrade to Business" }));

    await waitFor(() => {
      expect(mockPost).toHaveBeenCalledWith("/usage/v2/plan/preview/", {
        plan: "business",
        billing_interval: "annual",
      });
    });
  });

  it("renders the V2 plans with their minimums, caps and actions instead of Free/PAYG copy", async () => {
    await renderPage(v2Reply({ plan: "team" }));

    expect(
      screen.getByText(
        "Start on Developer for $0, or move to Team, Business or Enterprise. Add the Security Pack or a Dedicated Warm Pool when you need them.",
      ),
    ).toBeInTheDocument();
    expect(screen.queryByText(/Add Boost, Scale, or Enterprise/)).not.toBeInTheDocument();
    expect(screen.queryByText(/no usage caps/i)).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /Upgrade to PAYG/i })).not.toBeInTheDocument();

    const developer = screen.getByTestId("v2-plan-card-developer");
    expect(within(developer).getByRole("button", { name: "Switch to Developer" })).toBeEnabled();

    const team = screen.getByTestId("v2-plan-card-team");
    expect(within(team).getByText("Current")).toBeInTheDocument();
    expect(within(team).getByRole("button", { name: "Current plan" })).toBeDisabled();
    expect(team).toHaveTextContent("Default spend cap $87.00/mo, editable.");

    const business = screen.getByTestId("v2-plan-card-business");
    expect(business).toHaveTextContent("10 workspaces, 1,000 concurrent sandboxes, 90-day retention.");
    expect(business).toHaveTextContent("The $150.00/mo minimum counts 100% toward eligible usage.");
    expect(business).toHaveTextContent("Default spend cap $450.00/mo, editable.");
    expect(within(business).getByRole("button", { name: "Upgrade to Business" })).toBeEnabled();

    // Enterprise is not self-serve: its contract floor and a sales link,
    // never the upgrade dialog.
    expect(screen.queryByTestId("v2-plan-card-enterprise")).not.toBeInTheDocument();
    const enterprise = screen.getByTestId("sales-plan-card-enterprise");
    expect(enterprise).toHaveTextContent("Custom");
    // fCurrency is mocked above as $<value>.00.
    expect(enterprise).toHaveTextContent("From $30000.00/yr");
    const sales = within(enterprise).getByRole("link", { name: "Talk to sales" });
    expect(sales).toHaveAttribute(
      "href",
      "https://futureagi.com/talk-to-human/?topic=Enterprise+pricing",
    );
    expect(within(enterprise).queryByRole("button", { name: /Upgrade/ })).not.toBeInTheDocument();

    // The banner names the plan, not "Pay-as-you-go".
    expect(screen.getByText(/Current:\s*Team/)).toBeInTheDocument();
    expect(screen.queryByText(/Current:\s*Pay-as-you-go/)).not.toBeInTheDocument();
  });

  it("shows the yearly price in the Current banner for a plan billed annually", async () => {
    await renderPage(v2Reply({ plan: "team", interval: "annual" }));

    const banner = screen.getByText(/Current:\s*Team/);
    expect(banner).toHaveTextContent("$312.00/yr");
    expect(banner).not.toHaveTextContent("$29.00/mo");
    expect(screen.getByText(/Billed annual/)).toBeInTheDocument();
  });

  it("keeps legacy Free/PAYG cards and add-ons truthful when the reply also carries the V2 catalog", async () => {
    // ee sends pricing_v2 to every org; legacy orgs keep their own tiers.
    await renderPage({
      data: {
        result: {
          current_plan: "free",
          plan_v2: "developer",
          billing_interval: "monthly",
          pricing_v2: PRICING_V2,
          tiers: [
            { key: "free", display_name: "Free", platform_fee_monthly: 0, features: {} },
            { key: "payg", display_name: "Pay-as-you-go", platform_fee_monthly: 0, features: {} },
          ],
          addons: [
            { key: "boost", display_name: "Boost", platform_fee_monthly: 250, features: {} },
          ],
        },
      },
    });

    // The older tier's button names the plan that it buys.
    expect(screen.getByRole("button", { name: "Upgrade to Team" })).toBeEnabled();
    expect(screen.queryByText("Upgrade to PAYG")).toBeNull();
    expect(screen.queryByTestId("v2-plan-card-team")).not.toBeInTheDocument();
    // The switch states the catalog's saving for the plan an upgrade lands on.
    expect(
      within(screen.getByTestId("annual-billing-toggle")).getByText("Save ~10%"),
    ).toBeInTheDocument();
    fireEvent.click(
      within(screen.getByTestId("annual-billing-toggle")).getByRole("checkbox"),
    );
    // Add-ons keep their monthly price.
    expect(screen.getByTestId("addon-card-boost")).toHaveTextContent("$250.00/mo");
    // The matrix reads the catalog's limits; nothing renders as "not included"
    // for a missing key.
    const workspaces = screen
      .getAllByRole("row")
      .find((row) => row.firstChild?.textContent === "Workspaces");
    expect(
      within(workspaces)
        .getAllByRole("cell")
        .slice(1)
        .map((c) => c.textContent),
    ).toEqual(["1", "3", "10", "Unlimited"]);

    fireEvent.click(screen.getByRole("button", { name: "Upgrade to Team" }));
    await waitFor(() => {
      expect(mockPost).toHaveBeenCalledWith("/usage/v2/plan/preview/", {
        plan: "payg",
        billing_interval: "annual",
      });
    });
  });

  it("offers Team as a switch, not an upgrade, to a Business org and names Business in the banner with the pack on", async () => {
    await renderPage(v2Reply({ plan: "business", securityPack: true }));

    const team = screen.getByTestId("v2-plan-card-team");
    expect(within(team).getByRole("button", { name: "Switch to Team" })).toBeEnabled();
    expect(screen.getByText(/Current:\s*Business/)).toBeInTheDocument();
    expect(screen.queryByText(/Current:\s*Security Pack/)).not.toBeInTheDocument();
  });

  it.each([
    [
      "what comes back for the plan of now",
      [138.3, 26.7, 0, 111.6],
      "Business for the rest of this period$138.30Unused time on Team-$26.70",
    ],
    [
      "the rest, so that the parts make the sum",
      [24.14, 4.64, -0.45, 19.05],
      "Business for the rest of this period$24.14Unused time on Team-$4.64Earlier changes, account credit, discounts and tax-$0.45",
    ],
    ["no parts of a first purchase", [4.8, 0, 0, 4.8], null],
    [
      "a credit that pays a part of a first purchase",
      [4.8, 0, -1, 3.8],
      "Business for the rest of this period$4.80Earlier changes, account credit, discounts and tax-$1.00",
    ],
  ])("shows today's amount to the cent and %s", async (_n, amounts, parts) => {
    const [now, back, other, today] = amounts;
    mockPost.mockResolvedValue({
      data: {
        result: {
          current_plan_display_name: "Team",
          target_plan_display_name: "Business",
          estimated_charge_today_usd: today,
          unused_plan_usd: back,
          new_plan_today_usd: now,
          other_today_usd: other,
          recurring_usd: 150,
          billing_interval: "monthly",
        },
      },
    });
    await renderPage(v2Reply({ plan: "team" }));
    fireEvent.click(screen.getByRole("button", { name: "Upgrade to Business" }));

    const preview = await screen.findByTestId("upgrade-proration-preview");
    expect(preview).toHaveTextContent(`$${today.toFixed(2)}`);
    const shown = screen.queryByTestId("upgrade-charge-parts");
    expect(shown?.textContent ?? null).toBe(parts);
  });

  it("calls a lower plan a switch in the window as well", async () => {
    mockPost.mockResolvedValue({
      data: {
        result: {
          target_plan_display_name: "Team",
          estimated_charge_today_usd: 0,
          recurring_usd: 7,
          billing_interval: "monthly",
          proration_note: "No charge today.",
        },
      },
    });
    await renderPage(v2Reply({ plan: "business" }));
    fireEvent.click(screen.getByRole("button", { name: "Switch to Team" }));

    const dialog = await screen.findByRole("dialog");
    expect(await within(dialog).findByText("No charge today.")).toBeInTheDocument();
    expect(dialog).toHaveTextContent("Switch to Team");
    expect(dialog).not.toHaveTextContent(/upgrade/i);

    fireEvent.click(within(dialog).getByRole("button", { name: "Confirm switch" }));
    await waitFor(() => {
      expect(mockPost).toHaveBeenCalledWith("/usage/v2/upgrade-to-payg/", {
        plan: "team",
        billing_interval: "monthly",
      });
    });
  });

  it("lists every Security Pack feature that turns off when removing it, without raw keys or SCIM", async () => {
    await renderPage(v2Reply({ plan: "business", securityPack: true }));

    const securityCard = screen.getByTestId("addon-card-security_pack");
    fireEvent.click(within(securityCard).getByRole("button", { name: "Remove add-on" }));

    const notice = await screen.findByTestId("addon-remove-timing-notice");
    expect(notice).toHaveTextContent(
      "Removing Security Pack turns off SAML SSO, HIPAA BAA, audit-log export, PII masking and custom roles immediately. Unused time is prorated on your next invoice.",
    );
    expect(notice.textContent).not.toMatch(/SCIM/i);
    expect(screen.queryByText("purchase_enabled")).not.toBeInTheDocument();
    expect(
      screen.queryByText(/at the end of your billing period/i),
    ).not.toBeInTheDocument();
  });

  it.each([
    ["ends for this organization", [], true],
    ["stays, because it was there before", ["saml_sso"], false],
  ])(
    "says in the window for Team that single sign-on %s",
    async (_name, staying, isNamed) => {
      mockPost.mockResolvedValue({
        data: {
          result: {
            target_plan_display_name: "Team",
            estimated_charge_today_usd: 0,
            recurring_usd: 7,
            billing_interval: "monthly",
            removed_addons: [
              {
                addon: "security_pack",
                display_name: "Security Pack",
                effective_date: "2026-12-26",
              },
            ],
            lost_features: [
              "Included data retention: 90d -> 30d",
              "Security Pack add-on removed (Not part of Team)",
            ],
          },
        },
      });
      const reply = v2Reply({ plan: "business", securityPack: true });
      reply.data.result.security_pack_rights_that_stay = staying;
      await renderPage(reply, { isSignOnInUse: true });
      fireEvent.click(screen.getByRole("button", { name: "Switch to Team" }));

      await screen.findByTestId("upgrade-removed-addons");
      expect(screen.getAllByText(/Security Pack.*removed/)).toHaveLength(1);
      expect(screen.getByTestId("upgrade-lost-features")).toHaveTextContent(
        /:• Included data retention: 90d -> 30d$/,
      );
      expect(screen.queryByTestId("security-pack-keeps")?.textContent).toBe(
        isNamed ? undefined : "Your organization keeps SAML SSO.",
      );
      if (isNamed) {
        expect(
          await screen.findByTestId("single-sign-on-ends"),
        ).toHaveTextContent("until January 8, 2027 (UTC)");
      } else {
        await waitFor(() => expect(mockPost).toHaveBeenCalled());
        expect(
          screen.queryByTestId("single-sign-on-ends"),
        ).not.toBeInTheDocument();
      }
    },
  );

  it("falls back to the full Security Pack list when the reply omits included_features", async () => {
    const reply = v2Reply({ plan: "business", securityPack: true });
    const result = reply.data.result;
    result.addons = result.addons.map((a) =>
      a.key === "security_pack" ? { ...a, features: { has_saml_sso: true } } : a,
    );
    result.pricing_v2 = { ...PRICING_V2, addons: [] };
    await renderPage(reply);

    fireEvent.click(
      within(screen.getByTestId("addon-card-security_pack")).getByRole("button", {
        name: "Remove add-on",
      }),
    );
    const notice = await screen.findByTestId("addon-remove-timing-notice");
    for (const label of [
      "SAML SSO",
      "HIPAA BAA",
      "audit-log export",
      "PII masking",
      "custom roles",
    ]) {
      expect(notice).toHaveTextContent(label);
    }
    expect(notice.textContent).not.toMatch(
      /allow-list|ZDR|SIEM|siem|zdr/,
    );
  });

  it("shows what each V2 add-on contains on its card and in the add dialog", async () => {
    await renderPage(v2Reply({ plan: "business" }));

    const securityCard = screen.getByTestId("addon-card-security_pack");
    expect(securityCard).toHaveTextContent("HIPAA BAA");
    expect(securityCard).not.toHaveTextContent(/scim|ZDR|SIEM|allow-list/i);
    expect(screen.getByTestId("addon-card-sandbox_burst")).toHaveTextContent(
      "Reserves 50 always-warm microVMs per pack",
    );

    fireEvent.click(within(securityCard).getByRole("button", { name: "Add Security Pack" }));
    const contents = await screen.findByTestId("security-pack-contents");
    expect(contents).toHaveTextContent(
      "Turns on SAML SSO, HIPAA BAA, audit-log export, PII masking and custom roles.",
    );
    expect(screen.queryByText("purchase_enabled")).not.toBeInTheDocument();
  });

  it("compares the V2 plans on the limits ee sends, never reading a missing key as not included", async () => {
    await renderPage(v2Reply({ plan: "business" }));

    // Matrix rows by their first cell (labels such as "HIPAA BAA" also
    // appear on the add-on cards and in the rate table).
    const matrixRow = (label) =>
      screen
        .getAllByRole("row")
        .find((row) => row.firstChild?.textContent === label);
    const rowCells = (label) =>
      within(matrixRow(label))
        .getAllByRole("cell")
        .slice(1)
        .map((c) => c.textContent);

    expect(rowCells("Workspaces")).toEqual(["1", "3", "10", "Unlimited"]);
    expect(rowCells("Concurrent sandboxes")).toEqual([
      "20",
      "100 (burst 250)",
      "1,000 (burst 2,500)",
      "10,000",
    ]);
    expect(rowCells("Concurrent GPUs")).toEqual(["1", "8", "32", "Custom"]);
    expect(rowCells("Max session length")).toEqual(["1 h", "8 h", "24 h", "Unlimited"]);
    expect(rowCells("AI Gateway rate limit")).toEqual([
      "500 RPM",
      "2,500 RPM",
      "10,000 RPM",
      "Custom",
    ]);
    expect(rowCells("MCP servers")).toEqual(["5", "25", "Unlimited", "Unlimited"]);
    expect(rowCells("Included retention")).toEqual([
      "14 days",
      "30 days",
      "90 days",
      "1 year+",
    ]);
    // Business gets the Security Pack as an add-on; Enterprise includes it.
    expect(rowCells("HIPAA BAA")[2]).toBe("Security Pack");
    // Legacy rows keyed on legacy entitlements are gone for V2 plans.
    expect(screen.queryByText("Trace Retention")).not.toBeInTheDocument();
    expect(screen.queryByText("Max Concurrency")).not.toBeInTheDocument();
    expect(
      screen.getByTestId("v2-included-all-plans-summary"),
    ).toHaveTextContent(
      "Text & Voice Simulation",
    );
    expect(matrixRow("Voice Simulation")).toBeUndefined();
  });

  it("moves the Team price on the plan card and the Compare plans header together when the catalog price changes", async () => {
    const reply = v2Reply({ plan: "developer" });
    // Only the catalog changes; the tiers still carry the old $29 fee.
    reply.data.result.pricing_v2 = {
      ...PRICING_V2,
      plans: CATALOG_PLANS.map((p) =>
        p.key === "team" ? { ...p, monthly_usd: 49, usage_minimum_usd: 49 } : p,
      ),
    };
    await renderPage(reply);

    const team = screen.getByTestId("v2-plan-card-team");
    expect(team).toHaveTextContent("$49.00/mo minimum");
    expect(team).not.toHaveTextContent("$29.00");
    expect(screen.getByText("Team ($49.00/mo)")).toBeInTheDocument();
    expect(screen.queryByText("Team ($29.00/mo)")).not.toBeInTheDocument();
  });

  it("shows which V2 plans get monitors and alerts, RBAC, SSO and audit logs", async () => {
    await renderPage(v2Reply({ plan: "team" }));

    const matrixRow = (label) =>
      screen
        .getAllByRole("row")
        .find((row) => row.firstChild?.textContent === label);
    const planCells = (label) =>
      within(matrixRow(label)).getAllByRole("cell").slice(1);

    // Universal capabilities are summarized in one line above the matrix
    // instead of repeating identical all-check rows across every column.
    expect(
      screen.getByTestId("v2-included-all-plans-summary"),
    ).toHaveTextContent(V2_INCLUDED_ALL_PLANS_SUMMARY);
    // None of them may go missing from the page with its row.
    [
      "Traces & dashboards",
      "Evaluations & Agentic Evaluation",
      "Voice Simulation",
      "Synthetic Data Generation",
      "Knowledge Bases",
      "Review Workflow",
      "Optimization",
      "Monitors & alerts",
      "Project RBAC",
      "OAuth SSO",
    ].forEach((name) => {
      expect(V2_INCLUDED_ALL_PLANS_SUMMARY).toContain(name);
    });
    ["Monitors & alerts", "Project RBAC", "OAuth SSO"].forEach((label) => {
      expect(matrixRow(label)).toBeUndefined();
    });
    // Security Pack features: an add-on on Business, included on Enterprise.
    ["SAML SSO", "Audit Logs"].forEach((label) => {
      const cells = planCells(label);
      expect(cells.map((c) => c.textContent)).toEqual([
        "",
        "",
        "Security Pack",
        "",
      ]);
    });
    // The legacy numeric rows keyed on monitors / alerts are not shown.
    expect(matrixRow("Alert Rules")).toBeUndefined();
  });

  it("shows sub-micro usage rates in the All usage rates drawer instead of $0.00", async () => {
    await renderPage(v2Reply({ plan: "team" }));

    fireEvent.click(screen.getByRole("button", { name: /All usage rates/i }));
    const drawer = await screen.findByTestId("usage-rates-drawer-body");
    expect(drawer).toHaveTextContent("$0.25 per 1M requests");
    expect(drawer).toHaveTextContent("$0.50 per 1M tokens");
    expect(drawer).toHaveTextContent("$0.80 per 1M commands");
    expect(drawer).not.toHaveTextContent("$0.00 per");
  });

  describe("the drawer of all usage rates", () => {
    const meter = (display_name, display_unit, prices, more = {}) => ({
      display_name,
      display_unit,
      free_allowance: 0,
      tiers: prices.map(([up_to, price_per_unit]) => ({
        up_to,
        price_per_unit,
      })),
      ...more,
    });
    const openDrawer = async (plan) => {
      const reply = v2Reply({ plan });
      const free_period = plan === "developer" ? "once" : "month";
      reply.data.result.pricing = {
        text_sim_tokens: meter("Text simulation", "token", [
          [1e8, 0.000002],
          [1e9, 0.0000015],
          [null, 0.000001],
        ]),
        eval_judge_runs: meter("Judge runs", "run", [
          [1e6, 0.001],
          [null, 0.00075],
        ]),
        observe_ingest_gb: meter("Observe ingest", "gb", [
          [1024, 1],
          [10240, 0.75],
          [null, 0.5],
        ]),
        protect_checks: meter("Protect checks", "check", [
          [1e6, 0.0006],
          [null, 0.0004],
        ]),
        mcp_byo_calls: meter("MCP calls", "call", [[null, 0.00024]], {
          free_allowance: 20000,
          free_period,
        }),
        gateway_logs_gb: meter("Gateway logs", "gb", [[null, 0.5]]),
        retention_extended_gb_month:
          plan === "developer"
            ? {
                display_name: "Extended retention",
                display_unit: "gb_month",
                available: false,
                tiers: [],
                plan_rates: { team: 0.1 },
              }
            : meter("Extended retention", "gb_month", [[null, 0.1]]),
      };
      await renderPage(reply);
      fireEvent.click(screen.getByRole("button", { name: "All usage rates" }));
      const drawer = await screen.findByTestId("usage-rates-drawer-body");
      return within(drawer)
        .getAllByRole("row")
        .map((row) =>
          [...row.querySelectorAll("td")].map((cell) => cell.textContent),
        );
    };

    it.each(["developer", "team"])(
      "prices every volume tier and every way to keep logs on %s",
      async (plan) => {
        const rows = await openDrawer(plan);
        [
          ["Text simulation", "0 – 100M tokens", "$2.00 per 1M tokens"],
          ["100M – 1B tokens", "$1.50 per 1M tokens"],
          ["Above 1B tokens", "$1.00 per 1M tokens"],
          // One quantity for all the tiers of a meter.
          ["Judge runs", "0 – 1M runs", "$1.00 per 1K runs"],
          ["Above 1M runs", "$0.75 per 1K runs"],
          ["Observe ingest", "0 – 1,024 GB", "$1.00 per GB"],
          ["1,024 – 10,240 GB", "$0.75 per GB"],
          ["Above 10,240 GB", "$0.50 per GB"],
          ["Protect checks", "0 – 1M checks", "$0.60 per 1K checks"],
          ["Above 1M checks", "$0.40 per 1K checks"],
          ["Gateway logs", "Logs off (default)", "$0.00 per GB"],
          ["Raw logs", "$0.50 per GB"],
          ["Full traces, where already on", "$1.00 per GB"],
        ].forEach((row) => expect(rows).toContainEqual(row));
        expect(JSON.stringify(rows)).not.toMatch(/volume tiers/);
      },
    );

    it("says once of a Developer allowance, and what longer retention costs", async () => {
      const rows = await openDrawer("developer");
      expect(rows).toContainEqual([
        "MCP calls",
        "First 20,000 calls, once",
        "Free",
      ]);
      expect(rows).toContainEqual([
        "Extended retention",
        "Not included on Developer",
        "Upgrade to Team or Business: $0.10 per GB-month",
      ]);
    });

    it("says each month of a Team allowance", async () => {
      const rows = await openDrawer("team");
      expect(rows).toContainEqual([
        "MCP calls",
        "First 20,000 calls each month",
        "Free",
      ]);
      expect(rows).toContainEqual([
        "Extended retention",
        "All usage",
        "$0.10 per GB-month",
      ]);
    });
  });
});
