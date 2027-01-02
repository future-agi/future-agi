import { describe, it, expect, vi, beforeEach, afterEach } from "vitest";
import { act, render, screen, waitFor, fireEvent } from "src/utils/test-utils";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";

// ── Mocks ────────────────────────────────────────────────────────────────────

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
        downgradeToFree: "/usage/v2/downgrade-to-free/",
        reinstateAddon: "/usage/v2/reinstate-addon/",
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

vi.mock("src/pages/dashboard/settings/stripeVariables", () => ({
  stripePromise: Promise.resolve({
    confirmCardSetup: vi
      .fn()
      .mockResolvedValue({ setupIntent: { status: "succeeded" } }),
  }),
}));

const MOCK_PLANS_RESPONSE = {
  data: {
    result: {
      current_plan: "payg",
      billing_interval: "monthly",
      tiers: [
        {
          key: "free",
          display_name: "Free",
          platform_fee_monthly: 0,
          features: {
            monitors: 3,
            has_knowledge_base: false,
            has_review_workflow: false,
            has_scim: false,
            has_audit_logs: false,
            has_data_masking: false,
            has_optimization: false,
            has_agentic_eval: false,
            retention_traces_days: 30,
          },
        },
        {
          key: "payg",
          display_name: "Pay-as-you-go",
          platform_fee_monthly: 0,
          features: {
            monitors: 3,
            has_knowledge_base: false,
            has_review_workflow: false,
            has_scim: false,
            has_audit_logs: false,
            has_data_masking: false,
            has_optimization: false,
            has_agentic_eval: false,
            retention_traces_days: 30,
          },
        },
      ],
      addons: [
        {
          key: "boost",
          display_name: "Boost",
          platform_fee_monthly: 250,
          features: {
            monitors: 15,
            has_knowledge_base: true,
            has_review_workflow: true,
            has_scim: false,
            has_audit_logs: true,
            has_data_masking: false,
            has_optimization: false,
            has_agentic_eval: true,
            retention_traces_days: 90,
          },
        },
        {
          key: "scale",
          display_name: "Scale",
          platform_fee_monthly: 750,
          features: {
            monitors: -1,
            has_knowledge_base: true,
            has_review_workflow: true,
            has_scim: true,
            has_audit_logs: true,
            has_data_masking: false,
            has_optimization: true,
            has_agentic_eval: true,
            retention_traces_days: 365,
          },
        },
        {
          key: "enterprise",
          display_name: "Enterprise",
          platform_fee_monthly: 2000,
          features: {
            monitors: -1,
            has_knowledge_base: true,
            has_review_workflow: true,
            has_scim: true,
            has_audit_logs: true,
            has_data_masking: true,
            has_optimization: true,
            has_agentic_eval: true,
            retention_traces_days: 2555,
          },
        },
      ],
      pricing: {
        storage: {
          display_name: "Storage",
          display_unit: "GB",
          tiers: [
            { up_to: 50, price_per_unit: 0 },
            { up_to: 500, price_per_unit: 2 },
            { up_to: null, price_per_unit: 1.5 },
          ],
        },
      },
    },
  },
};

function renderWithQuery(ui) {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(<QueryClientProvider client={qc}>{ui}</QueryClientProvider>);
}

// ── Tests ─────────────────────────────────────────────────────────────────────

describe("PricingPage", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    mockGet.mockResolvedValue(MOCK_PLANS_RESPONSE);
    mockPost.mockResolvedValue({ data: { result: {} } });
  });

  it("should be importable", async () => {
    const module = await import("../PricingPage");
    expect(module.default).toBeDefined();
  });

  it("renders 2 tiers and 3 addons from API data", async () => {
    const { default: PricingPage } = await import("../PricingPage");
    renderWithQuery(<PricingPage />);

    // Wait for data to load — use findByText for async rendering
    expect(await screen.findByText("Choose your tier")).toBeInTheDocument();

    // Tier names rendered
    expect(screen.getAllByText("Free").length).toBeGreaterThan(0);
    expect(screen.getAllByText("Pay-as-you-go").length).toBeGreaterThan(0);

    // Addon names rendered
    expect(screen.getAllByText("Boost").length).toBeGreaterThan(0);
    expect(screen.getAllByText("Scale").length).toBeGreaterThan(0);
    expect(screen.getAllByText("Enterprise").length).toBeGreaterThan(0);
  });

  it("shows Current chip on active plan", async () => {
    const { default: PricingPage } = await import("../PricingPage");
    renderWithQuery(<PricingPage />);

    await waitFor(() => {
      expect(screen.getByText("Current")).toBeInTheDocument();
    });
  });

  it("shows add-addon confirmation dialog before calling API", async () => {
    const { default: PricingPage } = await import("../PricingPage");
    renderWithQuery(<PricingPage />);

    await waitFor(() => screen.getByText("Boost"));

    // Click "Add Boost" button
    const addBtn = screen.getByText("Add Boost");
    fireEvent.click(addBtn);

    // Should show confirmation dialog
    await waitFor(() => {
      expect(screen.getByText(/Add Boost Add-on/i)).toBeInTheDocument();
    });
  });

  it("shows remove-addon warning dialog with plan parameter", async () => {
    // Switch to boost plan to see remove button
    mockGet.mockResolvedValue({
      data: {
        result: {
          ...MOCK_PLANS_RESPONSE.data.result,
          current_plan: "boost",
        },
      },
    });

    const { default: PricingPage } = await import("../PricingPage");
    renderWithQuery(<PricingPage />);

    await waitFor(() => screen.getByText("Remove add-on"));

    fireEvent.click(screen.getByText("Remove add-on"));

    // Should show warning dialog
    await waitFor(() => {
      expect(screen.getByText(/Remove Boost/i)).toBeInTheDocument();
    });
  });

  it("renders Enterprise Add button", async () => {
    const { default: PricingPage } = await import("../PricingPage");
    renderWithQuery(<PricingPage />);

    await waitFor(() => {
      expect(screen.getByText("Enterprise")).toBeInTheDocument();
    });

    // Enterprise card should have "Add Enterprise" button (same as other addons)
    expect(screen.getByText(/Add Enterprise/i)).toBeInTheDocument();
  });

  it("renders feature comparison matrix with API data for boolean features", async () => {
    const { default: PricingPage } = await import("../PricingPage");
    renderWithQuery(<PricingPage />);

    await waitFor(() => {
      expect(screen.getByText("Feature comparison")).toBeInTheDocument();
    });

    // Feature group headers
    expect(screen.getByText("Observability")).toBeInTheDocument();
    expect(screen.getByText("Advanced Features")).toBeInTheDocument();
    expect(screen.getByText("Data Retention")).toBeInTheDocument();
  });

  it("shows no annual saving or annual switch when the reply carries no catalog annual prices", async () => {
    const { default: PricingPage } = await import("../PricingPage");
    renderWithQuery(<PricingPage />);

    expect(await screen.findByText("Choose your tier")).toBeInTheDocument();
    // No hard-coded discount: without pricing_v2 annual prices there is
    // nothing to state, so neither the switch nor a "Save" chip renders.
    expect(
      screen.queryByTestId("annual-billing-toggle"),
    ).not.toBeInTheDocument();
    expect(screen.queryByText(/Save \d+%/)).not.toBeInTheDocument();
    expect(screen.queryByText(/billed annually/i)).not.toBeInTheDocument();
    // Add-on cards keep their monthly price.
    expect(screen.getByTestId("addon-card-boost")).toHaveTextContent("$250.00");
  });

  it("renders usage-based pricing tiers from API", async () => {
    const { default: PricingPage } = await import("../PricingPage");
    renderWithQuery(<PricingPage />);

    await waitFor(() => {
      expect(screen.getByText("Storage")).toBeInTheDocument();
    });
  });

  it("states that storage is billed monthly on the data ingested", async () => {
    const { default: PricingPage } = await import("../PricingPage");
    renderWithQuery(<PricingPage />);

    // The amount pattern accepts the real "$2" and this file's mocked "$2.0000".
    expect(
      await screen.findByText(
        /^Storage is billed monthly on the data ingested\. The first 50 GB each month are included; above that, tiered rates start at \$2(\.0+)? per GB\.$/,
      ),
    ).toBeInTheDocument();
    // The free tier has no rate; the two paid ones are per GB ingested a month.
    expect(screen.getByText("First 50 GB")).toBeInTheDocument();
    expect(screen.getAllByText(/^\$[\d.]+ per GB\/mo$/)).toHaveLength(2);
    expect(screen.queryByText("per GB")).not.toBeInTheDocument();
  });

  it("renders custom pricing from the v2 camelCase contract", async () => {
    mockGet.mockResolvedValue({
      data: {
        result: {
          ...MOCK_PLANS_RESPONSE.data.result,
          current_plan: "custom",
          isCustomPricing: true,
          customDetails: {
            platform_fee: 12000,
            platform_fee_billing_cycle: 12,
            per_charge_amount: 12000,
            contract_end_date: "2026-12-31",
            features: {
              has_scim: true,
              monitors: 100,
            },
            pricing: {
              storage: {
                display_name: "Storage",
                display_unit: "GB",
                tiers: [{ start: 0, end: 500, rate: 1.25 }],
              },
            },
          },
        },
      },
    });

    const { default: PricingPage } = await import("../PricingPage");
    renderWithQuery(<PricingPage />);

    expect(await screen.findByText("Custom Pricing")).toBeInTheDocument();
    expect(screen.getByText("Your plan features")).toBeInTheDocument();
    expect(screen.getByText("Your pricing tiers")).toBeInTheDocument();
    expect(screen.queryByText("Choose your tier")).not.toBeInTheDocument();
    // As above: the real "$1.25" or this file's mocked "$1.2500".
    expect(screen.getByText(/per GB\/mo/)).toHaveTextContent(
      /^\$1\.25(0+)? per GB\/mo$/,
    );
  });

  // The only rate factor on the page is the AI Gateway's "1.0×"; RL
  // Environments & Simulate are priced in credits, with no "<n>×" / "<n.n>x".
  const expectOnlyGatewayRateFactor = (text) => {
    const factors = (text.match(/\d+(?:\.\d+)?\s*×|\b\d+\.\d+x\b/gi) || []).map(
      (m) => m.replace(/\s+/g, "").toLowerCase(),
    );
    expect(factors.filter((f) => f !== "1.0×")).toEqual([]);
  };

  it("renders RL Environments & Simulate pricing in credits and the AI Gateway row at 1.0×", async () => {
    mockGet.mockResolvedValue({
      data: {
        result: {
          ...MOCK_PLANS_RESPONSE.data.result,
          current_plan: "developer",
          plan_v2: "developer",
        },
      },
    });
    const { default: PricingPage } = await import("../PricingPage");
    renderWithQuery(<PricingPage />);

    const rateTable = await screen.findByTestId("platform-rate-card-table");
    expect(rateTable).toHaveTextContent("RL Environments & Simulate");
    expect(rateTable).toHaveTextContent("$0.0014/vCPU-hr + $0.0011/GiB-hr");
    expect(rateTable).toHaveTextContent("$0.0045/vCPU-hr + $0.0020/GiB-hr");
    expect(rateTable).toHaveTextContent("$0.03/vCPU-hr + $0.008/GiB-hr");
    expect(rateTable).toHaveTextContent(
      "Active sandbox compute + model credits + Evals",
    );
    const rlRow = screen.getByText("RL Environments & Simulate").closest("tr");
    expect(rlRow).toHaveTextContent(
      "Active sandbox time ($0.0014/vCPU-hr + $0.0011/GiB-hr) + model credits + Evals",
    );
    expect(rlRow).toHaveTextContent(
      "Text simulation is also priced per token, voice has no extra fee",
    );
    expect(rateTable).not.toHaveTextContent("$0.25/min");
    expect(rateTable).not.toHaveTextContent("$0.20/min");
    expect(rlRow?.textContent || "").not.toMatch(/\$0\s*model fee|on BYOK/i);
    expect(rateTable).toHaveTextContent("AI Gateway (Direct Model Usage)");
    expect(rateTable).toHaveTextContent("0.0% markup (1.0×)");
    expectOnlyGatewayRateFactor(rateTable.textContent);
    expectOnlyGatewayRateFactor(document.body.textContent);

    fireEvent.click(screen.getByRole("button", { name: /All usage rates/i }));
    await waitFor(() => {
      expect(screen.getByLabelText("Close usage rates")).toBeInTheDocument();
    });
    expectOnlyGatewayRateFactor(document.body.textContent);
  });

  it("discloses exact prorated amount charged today and next renewal date before confirming upgrade (OME-1622)", async () => {
    mockGet.mockResolvedValue({
      data: {
        result: {
          ...MOCK_PLANS_RESPONSE.data.result,
          current_plan: "free",
        },
      },
    });
    mockPost.mockImplementation((url) => {
      if (url === "/usage/v2/plan/preview/") {
        return Promise.resolve({
          data: {
            result: {
              current_plan: "developer",
              target_plan: "team",
              target_plan_display_name: "Team",
              billing_interval: "monthly",
              direction: "upgrade",
              estimated_charge_today_usd: 19.65,
              recurring_usd: 29.0,
              prorated: true,
              days_remaining: 21,
              days_in_month: 31,
              service_period_start: "2026-12-11",
              service_period_end: "2026-12-31",
              next_renewal_date: "2027-01-01",
              proration_note:
                "Estimated prorated charge today: $19.65 for 21 of 31 days remaining this month; $29.00/mo recurs on the 1st.",
            },
          },
        });
      }
      return Promise.resolve({
        data: { result: { checkout_url: "https://checkout.stripe.test/s" } },
      });
    });

    const { default: PricingPage } = await import("../PricingPage");
    renderWithQuery(<PricingPage />);

    const upgradeBtn = await screen.findByRole("button", {
      name: /Upgrade to PAYG/i,
    });
    fireEvent.click(upgradeBtn);

    const previewBox = await screen.findByTestId("upgrade-proration-preview");
    expect(mockPost).toHaveBeenCalledWith("/usage/v2/plan/preview/", {
      plan: "payg",
      billing_interval: "monthly",
    });
    expect(previewBox).toHaveTextContent("$19.65");
    expect(previewBox).toHaveTextContent("Jan 1, 2027");
    expect(previewBox).toHaveTextContent("$29.00/mo");
    expect(mockPost).not.toHaveBeenCalledWith("/usage/v2/upgrade-to-payg/", {});

    fireEvent.click(screen.getByRole("button", { name: /Confirm upgrade/i }));
    await waitFor(() => {
      expect(mockPost).toHaveBeenCalledWith("/usage/v2/upgrade-to-payg/", {
        plan: "team",
        billing_interval: "monthly",
      });
    });
  });

  it.each([
    ["with the amount so far", true],
    ["not where nothing is left to charge", false],
  ])(
    "tells a Pay-as-you-go customer about the usage still to be charged, %s",
    async (_name, owed) => {
      const note =
        "Your Pay-as-you-go usage up to this change is charged on 2027-01-01, on its own invoice, at Pay-as-you-go rates. It is $780.00 so far.";
      mockGet.mockResolvedValue({
        data: {
          result: {
            ...MOCK_PLANS_RESPONSE.data.result,
            current_plan: "free",
          },
        },
      });
      mockPost.mockImplementation((url) =>
        Promise.resolve({
          data: {
            result:
              url === "/usage/v2/plan/preview/"
                ? {
                    target_plan: "team",
                    target_plan_display_name: "Team",
                    billing_interval: "monthly",
                    direction: "upgrade",
                    estimated_charge_today_usd: 3.74,
                    recurring_usd: 29.0,
                    next_renewal_date: "2027-01-01",
                    ...(owed && {
                      earlier_usage: {
                        amount_usd: 780.0,
                        billed_on: "2027-01-01",
                        note,
                      },
                    }),
                  }
                : { checkout_url: "https://checkout.stripe.test/s" },
          },
        }),
      );
      const { default: PricingPage } = await import("../PricingPage");
      renderWithQuery(<PricingPage />);

      fireEvent.click(
        await screen.findByRole("button", { name: /Upgrade to PAYG/i }),
      );

      expect(
        await screen.findByTestId("upgrade-proration-preview"),
      ).toHaveTextContent("$3.74");
      const told = screen.queryByTestId("upgrade-earlier-usage");
      if (owed) expect(told).toHaveTextContent(note);
      else expect(told).toBeNull();
    },
  );

  it("shows downgrade preview with removed add-ons and effective dates when switching to Free/Developer", async () => {
    mockGet.mockResolvedValue({
      data: {
        result: {
          current_plan: "business",
          plan_v2: "business",
          billing_interval: "monthly",
          tiers: [
            { key: "developer", display_name: "Developer", is_current: false },
            { key: "business", display_name: "Business", is_current: true },
          ],
          addons: [
            {
              key: "security_pack",
              display_name: "Security Pack",
              platform_fee_monthly: 250,
              is_current: true,
              features: { eligible_plans: ["business"] },
            },
          ],
        },
      },
    });
    mockPost.mockImplementation((url) => {
      if (url === "/usage/v2/plan/preview/") {
        return Promise.resolve({
          data: {
            result: {
              current_plan: "business",
              target_plan: "developer",
              target_plan_display_name: "Developer",
              billing_interval: "monthly",
              direction: "downgrade",
              estimated_charge_today_usd: 0.0,
              recurring_usd: 0.0,
              effective_date: "2027-01-01",
              next_renewal_date: "2027-01-01",
              proration_note: "No charge today ($0.00).",
              removed_addons: [
                {
                  addon: "security_pack",
                  display_name: "Security Pack",
                  monthly_usd: 250.0,
                  effective_date: "2027-01-01",
                  reason: "Security Pack is only available on Business.",
                },
              ],
              lost_features: ["Workspaces: 10 -> 1"],
            },
          },
        });
      }
      return Promise.resolve({ data: { result: {} } });
    });

    const { default: PricingPage } = await import("../PricingPage");
    renderWithQuery(<PricingPage />);

    fireEvent.click(
      await screen.findByRole("button", { name: /Switch to Developer/i }),
    );
    const details = await screen.findByTestId("downgrade-preview-details");
    expect(mockPost).toHaveBeenCalledWith("/usage/v2/plan/preview/", {
      plan: "developer",
      billing_interval: "monthly",
    });
    expect(details).toHaveTextContent("Jan 1, 2027");
    expect(screen.getByTestId("downgrade-removed-addons")).toHaveTextContent(
      "Security Pack",
    );
    expect(screen.getByTestId("downgrade-lost-features")).toHaveTextContent(
      "Workspaces: 10 -> 1",
    );
  });

  it("uses Developer wording, never 'Free', from the switch button to the success toast (OME-1622)", async () => {
    const { enqueueSnackbar } = await import("notistack");
    mockPost.mockImplementation((url) => {
      if (url === "/usage/v2/plan/preview/") {
        return Promise.resolve({
          data: {
            result: {
              target_plan: "developer",
              billing_interval: "monthly",
              direction: "downgrade",
              estimated_charge_today_usd: 0.0,
              recurring_usd: 0.0,
              effective_date: "2027-01-01",
              next_renewal_date: "2027-01-01",
              removed_addons: [],
              lost_features: [],
            },
          },
        });
      }
      return Promise.resolve({ data: { result: {} } });
    });

    const { default: PricingPage } = await import("../PricingPage");
    renderWithQuery(<PricingPage />);

    expect(await screen.findByText("Choose your tier")).toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: /Switch to Free/i }),
    ).not.toBeInTheDocument();
    fireEvent.click(
      await screen.findByRole("button", { name: /Switch to Developer/i }),
    );
    await screen.findByTestId("downgrade-preview-details");
    expect(screen.getByText("Switch to Developer plan?")).toBeInTheDocument();
    expect(screen.queryByText(/downgrade to free/i)).not.toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: /Downgrade Plan/i }));
    await waitFor(() =>
      expect(mockPost).toHaveBeenCalledWith("/usage/v2/downgrade-to-free/", {}),
    );
    await waitFor(() =>
      expect(enqueueSnackbar).toHaveBeenCalledWith(
        "Downgraded to Developer plan",
        { variant: "success" },
      ),
    );
    expect(enqueueSnackbar).not.toHaveBeenCalledWith(
      "Downgraded to Free plan",
      expect.anything(),
    );
  });

  it("promises no sign-up credit on the Developer/Free card when signup_credit_eligible is false and omits unimplemented SCIM", async () => {
    mockGet.mockResolvedValue({
      data: {
        result: {
          ...MOCK_PLANS_RESPONSE.data.result,
          current_plan: "free",
          signup_credit_eligible: false,
        },
      },
    });

    const { default: PricingPage } = await import("../PricingPage");
    renderWithQuery(<PricingPage />);

    expect(
      await screen.findByText(
        /One-time sign-up credits are for a new customer's first organization only/i,
      ),
    ).toBeInTheDocument();
    expect(
      screen.queryByText(/\$\d+ sign-up \+ \$\d+ card-verification/i),
    ).not.toBeInTheDocument();
    expect(screen.queryByText(/SCIM Provisioning/i)).not.toBeInTheDocument();
  });

  it("matches canonical EE deployment tier limits for Team and Business", async () => {
    const { DEPLOYMENT_TIER_LIMITS } = await import("../constants");
    expect(DEPLOYMENT_TIER_LIMITS.team).toMatchObject({
      maxConcurrentRuns: 100,
      maxRunDurationHours: 8,
      minReplicas: 0,
      maxReplicas: 10,
      haMultiAz: false,
    });
    expect(DEPLOYMENT_TIER_LIMITS.business).toMatchObject({
      maxConcurrentRuns: 1000,
      maxRunDurationHours: 24,
      minReplicas: 1,
      maxReplicas: 50,
      haMultiAz: true,
    });
  });

  it("does not hold add-on fees against the spend limit, which counts usage only", async () => {
    mockGet.mockResolvedValue({
      data: {
        result: {
          ...MOCK_PLANS_RESPONSE.data.result,
          current_plan: "payg",
          plan_v2: "business",
          hard_cap_usd: 450,
          plan_minimum_usd: 150,
          addon_fees_usd: 200,
          addons: [
            {
              key: "security_pack",
              display_name: "Security Pack",
              platform_fee_monthly: 250,
              features: { has_audit_logs: true },
            },
          ],
        },
      },
    });

    const { default: PricingPage } = await import("../PricingPage");
    renderWithQuery(<PricingPage />);

    const addBtn = await screen.findByText("Add Security Pack");
    fireEvent.click(addBtn);

    expect(
      await screen.findByTestId("exact-charge-problem"),
    ).toBeInTheDocument();
    expect(
      screen.queryByTestId("addon-spend-limit-warning"),
    ).not.toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: /Raise limit/ }),
    ).not.toBeInTheDocument();
  });

  it("renders V2 plan columns in Compare plans and catalog-driven usage rates without $0-only rows", async () => {
    mockGet.mockResolvedValue({
      data: {
        result: {
          current_plan: "developer",
          billing_mode: "storage",
          tiers: [
            {
              key: "developer",
              display_name: "Developer",
              platform_fee_monthly: 0,
              features: { has_audit_logs: false, max_concurrency: 5 },
            },
            {
              key: "team",
              display_name: "Team",
              platform_fee_monthly: 29,
              features: { has_audit_logs: false, max_concurrency: 20 },
            },
          ],
          addons: [
            {
              key: "business",
              display_name: "Business",
              platform_fee_monthly: 150,
              features: { has_audit_logs: true, max_concurrency: 100 },
            },
            {
              key: "enterprise",
              display_name: "Enterprise",
              platform_fee_monthly: null,
              features: { has_audit_logs: true, max_concurrency: -1 },
            },
          ],
          pricing: {
            seat_fee: {
              display_name: "Seat fee",
              display_unit: "seat",
              tiers: [{ up_to: null, price_per_unit: 0 }],
            },
            free_only_meter: {
              display_name: "Free Only Meter",
              display_unit: "events",
              tiers: [{ up_to: 1000, price_per_unit: 0 }],
            },
            observe_ingest_gb: {
              display_name: "Observe Trace Ingest",
              display_unit: "GB",
              tiers: [
                { up_to: 1, price_per_unit: 0 },
                { up_to: null, price_per_unit: 0.5 },
              ],
            },
          },
        },
      },
    });

    const PricingPage = (await import("../PricingPage")).default;
    renderWithQuery(<PricingPage />);

    expect(await screen.findByText("Developer ($0/mo)")).toBeInTheDocument();
    expect(screen.getByText("Team ($29.00/mo)")).toBeInTheDocument();
    expect(screen.getByText("Business ($150.00/mo)")).toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: /All usage rates/i }));
    const drawerBody = await screen.findByTestId("usage-rates-drawer-body");
    expect(drawerBody).toHaveTextContent("Observe Trace Ingest");
    expect(drawerBody).toHaveTextContent("$0.50 per GB");
    expect(drawerBody).not.toHaveTextContent("Seat fee");
    expect(drawerBody).not.toHaveTextContent("Free Only Meter");
  });

  it("does not advertise unshipped SCIM provisioning in add-on copy or comparison matrix", async () => {
    const { ADDON_DESCRIPTIONS, getFeatureGroups } = await import(
      "../constants"
    );

    const allAddonItems = Object.values(ADDON_DESCRIPTIONS).flat();
    expect(
      allAddonItems.some((item) => item.toLowerCase().includes("scim")),
    ).toBe(false);

    const { getV2FeatureGroups } = await import("../constants");
    const allMatrixFeatures = [
      ...getFeatureGroups((v) => String(v)),
      ...getV2FeatureGroups(),
    ].flatMap((g) => g.features);
    expect(allMatrixFeatures.some((f) => f.key === "has_scim")).toBe(false);
    expect(
      allMatrixFeatures.some((f) =>
        (f.label || "").toLowerCase().includes("scim"),
      ),
    ).toBe(false);
  });

  it("polls plans-and-addons after 202/pending upgrade confirmation until plan_v2 becomes team", async () => {
    vi.useFakeTimers();
    const { enqueueSnackbar } = await import("notistack");
    const originalUrl = window.location.href;
    window.history.replaceState(
      {},
      "",
      "/pricing?upgrade=success&session_id=cs_pending_123",
    );

    mockPut.mockResolvedValueOnce({
      status: 202,
      data: { result: { status: "pending", message: "Activating..." } },
    });

    let pollCount = 0;
    mockGet.mockImplementation((url) => {
      if (url === "/usage/v2/plans-and-addons/") {
        pollCount += 1;
        return Promise.resolve({
          data: {
            result: {
              ...MOCK_PLANS_RESPONSE.data.result,
              current_plan: pollCount >= 4 ? "payg" : "free",
              plan_v2: pollCount >= 4 ? "team" : "developer",
            },
          },
        });
      }
      return Promise.resolve(MOCK_PLANS_RESPONSE);
    });

    try {
      const { default: PricingPage } = await import("../PricingPage");
      renderWithQuery(<PricingPage />);

      await vi.advanceTimersByTimeAsync(100);
      expect(mockPut).toHaveBeenCalledWith("/usage/v2/upgrade-to-payg/", {
        session_id: "cs_pending_123",
      });
      expect(enqueueSnackbar).toHaveBeenCalledWith(
        "Activating...",
        expect.objectContaining({ variant: "info" }),
      );

      // First poll still returns developer -> must keep polling
      await vi.advanceTimersByTimeAsync(2000);
      expect(pollCount).toBeGreaterThanOrEqual(2);
      expect(enqueueSnackbar).not.toHaveBeenCalledWith(
        "Plan upgraded successfully!",
        expect.anything(),
      );

      // Next poll sees plan_v2 === "team" -> emits success and stops polling
      await vi.advanceTimersByTimeAsync(4000);
      expect(enqueueSnackbar).toHaveBeenCalledWith(
        "Plan upgraded successfully!",
        expect.objectContaining({ variant: "success" }),
      );
      const countAfterUpgrade = pollCount;
      await vi.advanceTimersByTimeAsync(6000);
      expect(pollCount).toBe(countAfterUpgrade);
    } finally {
      window.history.replaceState({}, "", originalUrl);
      vi.useRealTimers();
    }
  });

  it("honors V2 is_current on expired Enterprise so Pay-as-you-go is not Current and self-serve plans stay selectable", async () => {
    mockGet.mockResolvedValue({
      data: {
        result: {
          ...MOCK_PLANS_RESPONSE.data.result,
          current_plan: "enterprise",
          plan_v2: "developer",
          custom_contract: {
            active: false,
            expired: true,
            status: "expired",
          },
          tiers: [
            {
              ...MOCK_PLANS_RESPONSE.data.result.tiers[0],
              is_current: true,
            },
            {
              ...MOCK_PLANS_RESPONSE.data.result.tiers[1],
              is_current: false,
            },
          ],
          addons: [
            {
              key: "team",
              display_name: "Team",
              platform_fee_monthly: 29,
              is_current: false,
              features: { monitors: 15 },
            },
            {
              key: "business",
              display_name: "Business",
              platform_fee_monthly: 150,
              is_current: false,
              features: { monitors: -1 },
            },
            {
              key: "enterprise",
              display_name: "Enterprise",
              platform_fee_monthly: 2000,
              is_current: false,
              features: { monitors: -1 },
            },
          ],
        },
      },
    });

    const { default: PricingPage } = await import("../PricingPage");
    renderWithQuery(<PricingPage />);

    expect(await screen.findByText("Choose your tier")).toBeInTheDocument();
    // Expired Enterprise must NOT mark Pay-as-you-go as Current plan or mark Team/Business as Included
    expect(
      screen.getByRole("button", { name: "Upgrade to PAYG" }),
    ).toBeEnabled();
    expect(screen.queryByText("Included in your plan")).not.toBeInTheDocument();
    expect(screen.queryByText("Remove add-on")).not.toBeInTheDocument();
    expect(screen.queryByText(/Current: Enterprise/i)).not.toBeInTheDocument();
    expect(
      screen.queryByText(/Current:\s*Pay-as-you-go/i),
    ).not.toBeInTheDocument();
  });

  it("shows immediate-removal and proration copy when removing Security Pack instead of end-of-period text", async () => {
    const { enqueueSnackbar } = await import("notistack");
    const { UNIFIED_PLANS, SECURITY_PACK_ADDON } = await import(
      "../hostedSandboxPricing"
    );
    const staticText = JSON.stringify({ UNIFIED_PLANS, SECURITY_PACK_ADDON });
    expect(staticText).not.toMatch(/\bSCIM\b/i);

    mockGet.mockResolvedValue({
      data: {
        result: {
          ...MOCK_PLANS_RESPONSE.data.result,
          current_plan: "business",
          plan_v2: "business",
          addons: [
            {
              key: "security_pack",
              display_name: "Security Pack",
              platform_fee_monthly: 250,
              is_current: true,
              features: {
                has_saml_sso: true,
                has_custom_roles: true,
                has_audit_logs: true,
              },
            },
          ],
        },
      },
    });
    mockPost.mockResolvedValueOnce({
      data: { result: { action: "updated", plan: "security_pack" } },
    });

    const { default: PricingPage } = await import("../PricingPage");
    renderWithQuery(<PricingPage />);

    const removeBtn = await screen.findByRole("button", {
      name: /Remove add-on/i,
    });
    fireEvent.click(removeBtn);

    const notice = await screen.findByTestId("addon-remove-timing-notice");
    expect(notice).toHaveTextContent(/turns off.*immediately/i);
    expect(notice).toHaveTextContent(/prorated on your next invoice/i);
    expect(notice.textContent).not.toMatch(
      /remain active until the end of the current billing period/i,
    );

    const confirmBtn = screen.getByRole("button", { name: /^Remove$/i });
    fireEvent.click(confirmBtn);

    await waitFor(() => {
      expect(enqueueSnackbar).toHaveBeenCalledWith(
        "Security Pack removed immediately. Prorated credit will appear on your next invoice.",
        expect.objectContaining({ variant: "info" }),
      );
    });
  });
  it("never renders Current: Pay-as-you-go status alert when plan is developer and reflects dynamic team monthly_usd (OME-1818 / OME-1618)", async () => {
    mockGet.mockResolvedValue({
      data: {
        result: {
          ...MOCK_PLANS_RESPONSE.data.result,
          current_plan: "developer",
          plan_v2: "developer",
          pricing_v2: {
            plans: {
              developer: {
                display_name: "Developer",
                monthly_usd: 0,
                features: {},
              },
              team: {
                display_name: "Team",
                monthly_usd: 49,
                features: {},
              },
            },
          },
        },
      },
    });

    const { default: PricingPage } = await import("../PricingPage");
    renderWithQuery(<PricingPage />);
    expect(
      await screen.findByText(/Team \(\$49\.00\/mo\)/),
    ).toBeInTheDocument();
    expect(
      screen.queryByText(/Current:\s*Pay-as-you-go/i),
    ).not.toBeInTheDocument();
  });

  it("allows upgrade confirmation when plan-change preview endpoint returns 404 or 501 (PR #9895)", async () => {
    mockGet.mockResolvedValue({
      data: {
        result: {
          ...MOCK_PLANS_RESPONSE.data.result,
          current_plan: "free",
        },
      },
    });
    mockPost.mockImplementation((url) => {
      if (String(url).includes("preview")) {
        // Real frontend/src/utils/axios.js interceptor rejects with { statusCode, ...errData }
        return Promise.reject({
          statusCode: 404,
          result: "Not Found",
          transportCode: "ERR_BAD_REQUEST",
        });
      }
      return Promise.resolve({
        data: { result: { checkout_url: "https://checkout.stripe.com/test" } },
      });
    });

    const { default: PricingPage } = await import("../PricingPage");
    renderWithQuery(<PricingPage />);

    const upgradeBtn = await screen.findByRole("button", {
      name: /Upgrade to PAYG/i,
    });
    fireEvent.click(upgradeBtn);

    const confirmBtn = await screen.findByRole("button", {
      name: /Confirm upgrade/i,
    });
    await waitFor(() => {
      expect(confirmBtn).toBeEnabled();
    });
    expect(
      screen.getByText(
        /The exact amount cannot be shown here right now\. If you have a saved payment method, it is charged as soon as you confirm\./i,
      ),
    ).toBeInTheDocument();
  });

  it("allows upgrade confirmation when preview endpoint rejects with axios interceptor { statusCode: 501 }", async () => {
    mockGet.mockResolvedValue({
      data: {
        result: {
          ...MOCK_PLANS_RESPONSE.data.result,
          current_plan: "free",
        },
      },
    });
    mockPost.mockImplementation((url) => {
      if (String(url).includes("preview")) {
        return Promise.reject({
          statusCode: 501,
          result: "Not Implemented",
        });
      }
      return Promise.resolve({
        data: { result: { checkout_url: "https://checkout.stripe.com/test" } },
      });
    });

    const { default: PricingPage } = await import("../PricingPage");
    renderWithQuery(<PricingPage />);

    const upgradeBtn = await screen.findByRole("button", {
      name: /Upgrade to PAYG/i,
    });
    fireEvent.click(upgradeBtn);

    const confirmBtn = await screen.findByRole("button", {
      name: /Confirm upgrade/i,
    });
    await waitFor(() => {
      expect(confirmBtn).toBeEnabled();
    });
  });

  describe("plan changes from each current plan", () => {
    const CATALOG = {
      plans: [
        {
          key: "developer",
          display_name: "Developer",
          rank: 0,
          self_serve: true,
          monthly_usd: 0,
        },
        {
          key: "team",
          display_name: "Team",
          rank: 1,
          self_serve: true,
          monthly_usd: 29,
          annual_usd: 312,
        },
        {
          key: "business",
          display_name: "Business",
          rank: 2,
          self_serve: true,
          monthly_usd: 150,
          annual_usd: 1620,
        },
        {
          key: "enterprise",
          display_name: "Enterprise",
          rank: 3,
          self_serve: false,
          monthly_usd: null,
        },
      ],
    };
    const SECURITY_PACK = {
      key: "security_pack",
      display_name: "Security Pack",
      platform_fee_monthly: 250,
      is_current: false,
      features: { eligible_plans: ["business"], purchase_enabled: true },
    };

    // The reply for an org on a new plan.
    const newPlanReply = (plan, overrides = {}) => ({
      data: {
        result: {
          current_plan: plan,
          plan_v2: plan,
          billing_interval: "monthly",
          pricing_v2: CATALOG,
          tiers: CATALOG.plans.map((p) => ({
            key: p.key,
            display_name: p.display_name,
            platform_fee_monthly: p.monthly_usd || 0,
            is_current: p.key === plan,
            features: {},
          })),
          addons: [SECURITY_PACK],
          ...overrides,
        },
      },
    });

    // The reply for an org on an old plan: its own tiers and add-ons, beside
    // the catalog of the new plans.
    const oldPlanReply = (plan, overrides = {}) => {
      const { tiers, addons } = MOCK_PLANS_RESPONSE.data.result;
      const flag = (item) => ({ ...item, is_current: item.key === plan });
      return {
        data: {
          result: {
            ...MOCK_PLANS_RESPONSE.data.result,
            current_plan: plan,
            plan_v2: plan === "payg" ? "team" : "business",
            pricing_v2: CATALOG,
            tiers: tiers.map(flag),
            addons: addons.map(flag),
            ...overrides,
          },
        },
      };
    };

    const DEVELOPER_PREVIEW = {
      target_plan: "developer",
      target_plan_display_name: "Developer",
      direction: "downgrade",
      estimated_charge_today_usd: 0,
      recurring_usd: 0,
      effective_date: "2027-11-01",
      next_renewal_date: null,
      removed_addons: [],
      lost_features: [],
    };

    const SECURITY_PACK_PREVIEW = {
      addon: "security_pack",
      preview_source: "stripe",
      estimated_charge_today_usd: 45.67,
      amount_due_cents: 4567,
      currency: "usd",
      proration_date: 1797000000,
      recurring_usd: 250,
      billing_interval: "monthly",
    };

    const renderPlans = async (reply) => {
      mockGet.mockResolvedValue(reply);
      const { default: PricingPage } = await import("../PricingPage");
      renderWithQuery(<PricingPage />);
      await screen.findByText("Choose your tier");
      return (await import("notistack")).enqueueSnackbar;
    };

    it.each([
      ["Team", newPlanReply("team")],
      ["Business", newPlanReply("business")],
      [
        "Business with the Security Pack",
        newPlanReply("business", {
          addons: [{ ...SECURITY_PACK, is_current: true }],
        }),
      ],
    ])(
      "cancels %s at the end of the paid period and leaves add-ons alone",
      async (_name, reply) => {
        mockPost.mockImplementation((url) =>
          Promise.resolve({
            data: {
              result:
                url === "/usage/v2/plan/preview/"
                  ? DEVELOPER_PREVIEW
                  : {
                      plan: "developer",
                      action: "cancel_scheduled",
                      cancel_at: Date.UTC(2027, 10, 1) / 1000,
                    },
            },
          }),
        );
        const enqueueSnackbar = await renderPlans(reply);

        fireEvent.click(
          screen.getByRole("button", { name: "Switch to Developer" }),
        );
        await screen.findByTestId("downgrade-preview-details");
        fireEvent.click(screen.getByRole("button", { name: "Downgrade Plan" }));

        await waitFor(() =>
          expect(mockPost).toHaveBeenCalledWith("/usage/v2/upgrade-to-payg/", {
            plan: "developer",
          }),
        );
        expect(mockPost).not.toHaveBeenCalledWith(
          "/usage/v2/remove-addon/",
          expect.anything(),
        );
        await waitFor(() =>
          expect(enqueueSnackbar).toHaveBeenCalledWith(
            "Your plan stays active until Nov 1, 2027 and does not renew. You then move to Developer.",
            { variant: "info" },
          ),
        );
      },
    );

    it("shows when a cancelled plan ends and lets the customer keep it", async () => {
      mockPut.mockResolvedValue({ data: { result: { message: "ok" } } });
      const enqueueSnackbar = await renderPlans(
        newPlanReply("team", {
          pending_cancel: true,
          cancel_at: "2027-01-01T00:00:00+00:00",
        }),
      );

      expect(screen.getByTestId("plan-ending-notice")).toHaveTextContent(
        "Ends on Jan 1, 2027. You then move to Developer.",
      );
      fireEvent.click(screen.getByRole("button", { name: "Keep my plan" }));
      await waitFor(() =>
        expect(mockPut).toHaveBeenCalledWith("/usage/v2/reinstate-addon/"),
      );
      await waitFor(() =>
        expect(enqueueSnackbar).toHaveBeenCalledWith(
          "Your plan stays active and renews as before.",
          { variant: "success" },
        ),
      );
    });

    it.each(["boost", "scale", "enterprise"])(
      "never offers a %s organization a purchase that ends its add-on",
      async (plan) => {
        await renderPlans(oldPlanReply(plan));

        expect(
          screen.queryByRole("button", { name: /^Upgrade to / }),
        ).not.toBeInTheDocument();
        expect(
          screen.queryByTestId("annual-billing-toggle"),
        ).not.toBeInTheDocument();
        const offer = screen.getByTestId("new-plans-after-addon");
        expect(offer).toHaveTextContent(
          "Team ($29.00/mo) and Business ($150.00/mo)",
        );
        expect(offer).toHaveTextContent(/remove the \w+ add-on first/);
      },
    );

    it.each([
      ["boost", "Boost"],
      ["scale", "Scale"],
      ["enterprise", "Enterprise"],
    ])(
      "sends a %s organization that wants Developer to the removal of its add-on",
      async (plan, name) => {
        // The server previews no plan change while an old add-on is active.
        mockPost.mockImplementation((url) =>
          url === "/usage/v2/plan/preview/"
            ? Promise.reject({
                statusCode: 400,
                result: `Your ${name} add-on cannot be changed to another plan directly.`,
              })
            : Promise.resolve({
                data: { result: { plan, action: "cancel_scheduled" } },
              }),
        );
        await renderPlans(oldPlanReply(plan));

        fireEvent.click(
          screen.getByRole("button", { name: "Switch to Developer" }),
        );
        expect(await screen.findByText(`Remove ${name}?`)).toBeInTheDocument();
        expect(
          screen.getByTestId("addon-remove-timing-notice"),
        ).toHaveTextContent(
          "until the end of the current billing period. You then move to Pay-as-you-go and can switch to Developer",
        );
        fireEvent.click(screen.getByRole("button", { name: "Remove" }));

        await waitFor(() =>
          expect(mockPost).toHaveBeenCalledWith("/usage/v2/remove-addon/", {
            plan,
          }),
        );
        expect(mockPost).toHaveBeenCalledTimes(1);
      },
    );

    it("does not tell a cancelled old Enterprise add-on that it ends on Developer", async () => {
      await renderPlans(
        oldPlanReply("enterprise", {
          pending_cancel: true,
          cancel_at: "2027-01-01T00:00:00+00:00",
        }),
      );
      expect(
        screen.queryByTestId("plan-ending-notice"),
      ).not.toBeInTheDocument();
      expect(
        screen.getByRole("button", { name: "Reinstate add-on" }),
      ).toBeInTheDocument();
      // Both places name the server's day, and nobody is asked to remove twice.
      expect(screen.getByText("Inactive on Jan 1, 2027")).toBeInTheDocument();
      const offer = screen.getByTestId("new-plans-after-addon");
      expect(offer).toHaveTextContent(
        "Your Enterprise add-on ends on Jan 1, 2027. You then move to Pay-as-you-go",
      );
      expect(offer).not.toHaveTextContent(/remove the/);
    });

    it("never prices the chosen plan with a slower answer for another one", async () => {
      const answer = {};
      mockPost.mockImplementation(
        (_url, { plan }) =>
          new Promise((resolve) => {
            answer[plan] = (usd) =>
              resolve({
                data: {
                  result: {
                    target_plan: plan,
                    estimated_charge_today_usd: usd,
                    recurring_usd: usd,
                  },
                },
              });
          }),
      );
      await renderPlans(newPlanReply("team"));

      fireEvent.click(
        screen.getByRole("button", { name: "Switch to Developer" }),
      );
      fireEvent.click(
        await screen.findByRole("button", { name: "Keep my current plan" }),
      );
      fireEvent.click(
        screen.getByRole("button", {
          name: "Upgrade to Business",
          hidden: true,
        }),
      );
      await act(async () => answer.business(121));
      expect(
        await screen.findByTestId("upgrade-proration-preview"),
      ).toHaveTextContent("$121.00");

      await act(async () => answer.developer(0));
      expect(screen.getByTestId("upgrade-proration-preview")).toHaveTextContent(
        "$121.00",
      );

      // Nor does the first window take the price along once it has faded out.
      await waitFor(() =>
        expect(
          screen.queryByRole("button", {
            name: "Keep my current plan",
            hidden: true,
          }),
        ).not.toBeInTheDocument(),
      );
      expect(screen.getByTestId("upgrade-proration-preview")).toHaveTextContent(
        "$121.00",
      );
      expect(
        screen.getByRole("button", { name: "Confirm upgrade", hidden: true }),
      ).toBeEnabled();
    });

    it("sells Team and Business by name to a Pay-as-you-go organization", async () => {
      mockPost.mockImplementation((url) =>
        Promise.resolve({
          data: {
            result:
              url === "/usage/v2/plan/preview/"
                ? {
                    target_plan: "business",
                    target_plan_display_name: "Business",
                    direction: "upgrade",
                    preview_source: "stripe",
                    estimated_charge_today_usd: 43.55,
                    recurring_usd: 150,
                    prorated: true,
                    next_renewal_date: "2027-01-01",
                  }
                : { plan: "business", action: "upgraded" },
          },
        }),
      );
      await renderPlans(oldPlanReply("payg"));

      expect(screen.getByTestId("v2-plan-card-team")).toHaveTextContent(
        "$29.00/mo minimum",
      );
      fireEvent.click(
        screen.getByRole("button", { name: "Upgrade to Business" }),
      );
      expect(
        await screen.findByTestId("upgrade-proration-preview"),
      ).toHaveTextContent("$43.55");
      fireEvent.click(screen.getByRole("button", { name: "Confirm upgrade" }));
      await waitFor(() =>
        expect(mockPost).toHaveBeenCalledWith("/usage/v2/upgrade-to-payg/", {
          plan: "business",
          billing_interval: "monthly",
        }),
      );
    });

    it.each(["Boost", "Scale", "Enterprise"])(
      "asks for no plan price when adding the old %s add-on",
      async (name) => {
        await renderPlans(oldPlanReply("payg"));

        fireEvent.click(screen.getByRole("button", { name: `Add ${name}` }));
        expect(
          await screen.findByTestId("addon-preview-fallback"),
        ).toHaveTextContent(
          /Your saved payment method is charged as soon as you confirm\./,
        );
        expect(
          screen.queryByText(/Estimated charge today/),
        ).not.toBeInTheDocument();
        expect(mockPost).not.toHaveBeenCalled();
      },
    );

    it("shows the server's reason when an add-on is refused", async () => {
      mockPost.mockImplementation((url) =>
        url === "/usage/v2/addon/preview/"
          ? Promise.resolve({ data: { result: SECURITY_PACK_PREVIEW } })
          : Promise.reject({
              statusCode: 402,
              result: "Add a payment method before adding an add-on.",
            }),
      );
      const enqueueSnackbar = await renderPlans(newPlanReply("business"));

      fireEvent.click(
        screen.getByRole("button", { name: "Add Security Pack" }),
      );
      await screen.findByTestId("exact-charge");
      fireEvent.click(
        screen.getByRole("button", { name: "Add for $250.00/mo" }),
      );
      expect(
        await screen.findByTestId("card-problem-notice"),
      ).toHaveTextContent("Add a payment method before adding an add-on.");
      expect(enqueueSnackbar).not.toHaveBeenCalled();
    });

    it("does not call an add-on active while the bank waits for a confirmation", async () => {
      mockPost.mockImplementation((url) =>
        Promise.resolve({
          data: {
            result:
              url === "/usage/v2/addon/preview/"
                ? SECURITY_PACK_PREVIEW
                : {
                    requires_action: true,
                    plan: "business",
                    message: "Your bank needs you to confirm this payment.",
                  },
          },
        }),
      );
      const enqueueSnackbar = await renderPlans(newPlanReply("business"));

      fireEvent.click(
        screen.getByRole("button", { name: "Add Security Pack" }),
      );
      await screen.findByTestId("exact-charge");
      fireEvent.click(
        screen.getByRole("button", { name: "Add for $250.00/mo" }),
      );
      await waitFor(() =>
        expect(enqueueSnackbar).toHaveBeenCalledWith(
          "Your bank needs you to confirm this payment.",
          { variant: "warning" },
        ),
      );
      expect(enqueueSnackbar).not.toHaveBeenCalledWith(
        expect.stringContaining("activated"),
        expect.anything(),
      );
    });

    it("names the add-on, not the plan under it, once it is active", async () => {
      mockPost.mockImplementation((url) =>
        Promise.resolve({
          data: {
            result:
              url === "/usage/v2/addon/preview/"
                ? SECURITY_PACK_PREVIEW
                : { action: "added", plan: "business" },
          },
        }),
      );
      const enqueueSnackbar = await renderPlans(newPlanReply("business"));

      fireEvent.click(
        screen.getByRole("button", { name: "Add Security Pack" }),
      );
      await screen.findByTestId("exact-charge");
      fireEvent.click(
        screen.getByRole("button", { name: "Add for $250.00/mo" }),
      );
      await waitFor(() =>
        expect(enqueueSnackbar).toHaveBeenCalledWith(
          "Security Pack added. Charged today: $45.67.",
          { variant: "success" },
        ),
      );
    });

    describe("on return from the card page", () => {
      let originalUrl;
      beforeEach(() => {
        originalUrl = window.location.href;
        window.history.replaceState(
          {},
          "",
          "/pricing?upgrade=success&session_id=cs_1",
        );
      });
      afterEach(() => {
        window.history.replaceState({}, "", originalUrl);
        vi.useRealTimers();
      });

      it("does not report success while the bank waits for a confirmation", async () => {
        mockPut.mockResolvedValue({
          status: 200,
          data: {
            result: {
              requires_action: true,
              plan: "team",
              message: "Your bank needs you to confirm this payment.",
            },
          },
        });
        const enqueueSnackbar = await renderPlans(newPlanReply("developer"));

        await waitFor(() =>
          expect(enqueueSnackbar).toHaveBeenCalledWith(
            "Your bank needs you to confirm this payment.",
            { variant: "warning" },
          ),
        );
        expect(enqueueSnackbar).not.toHaveBeenCalledWith(
          "Plan upgraded successfully!",
          expect.anything(),
        );
      });

      it("shows why the purchase was refused", async () => {
        const reason =
          "This plan is not available for purchase right now. Contact support.";
        mockPut.mockRejectedValue({ statusCode: 400, result: reason });
        const enqueueSnackbar = await renderPlans(newPlanReply("developer"));

        await waitFor(() =>
          expect(enqueueSnackbar).toHaveBeenCalledWith(reason, {
            variant: "error",
          }),
        );
      });

      it("waits for Business when Business was bought", async () => {
        vi.useFakeTimers();
        const { enqueueSnackbar } = await import("notistack");
        mockPut.mockResolvedValue({
          status: 202,
          data: {
            result: {
              status: "pending",
              plan: "business",
              message: "Activating...",
            },
          },
        });
        let reads = 0;
        mockGet.mockImplementation((url) => {
          if (url !== "/usage/v2/plans-and-addons/") {
            return Promise.resolve({ data: { result: {} } });
          }
          reads += 1;
          return Promise.resolve(
            newPlanReply(reads >= 4 ? "business" : "developer"),
          );
        });
        const { default: PricingPage } = await import("../PricingPage");
        renderWithQuery(<PricingPage />);

        await vi.advanceTimersByTimeAsync(100);
        expect(enqueueSnackbar).not.toHaveBeenCalledWith(
          "Plan upgraded successfully!",
          expect.anything(),
        );
        await vi.advanceTimersByTimeAsync(8000);
        expect(enqueueSnackbar).toHaveBeenCalledWith(
          "Plan upgraded successfully!",
          expect.objectContaining({ variant: "success" }),
        );
      });
    });
  });

  describe("Dedicated Warm Pool purchase gate (OME-1592)", () => {
    const UNAVAILABLE =
      "Dedicated Warm Pool reservations are temporarily unavailable. Elastic burst concurrency is included on your plan ($0 slot fee).";

    const warmPoolReply = (warmPool, extraAddons = []) => ({
      data: {
        result: {
          ...MOCK_PLANS_RESPONSE.data.result,
          current_plan: "payg",
          plan_v2: "team",
          addons: [
            {
              key: "sandbox_burst",
              display_name: "Dedicated Warm Pool",
              platform_fee_monthly: 200,
              ...warmPool,
            },
            ...extraAddons,
          ],
        },
      },
    });

    it("disables the Add button with honest copy when the API turns purchase off", async () => {
      mockGet.mockResolvedValue(
        warmPoolReply({
          features: {
            eligible_plans: ["team", "business"],
            purchase_enabled: false,
          },
        }),
      );
      const { default: PricingPage } = await import("../PricingPage");
      renderWithQuery(<PricingPage />);

      const note = await screen.findByTestId("addon-unavailable-sandbox_burst");
      expect(note).toHaveTextContent(UNAVAILABLE);
      expect(
        screen.getByRole("button", { name: "Temporarily unavailable" }),
      ).toBeDisabled();
      expect(
        screen.queryByText("Add Dedicated Warm Pool"),
      ).not.toBeInTheDocument();
      expect(mockPost).not.toHaveBeenCalled();
    });

    it("fails closed when the API sends no purchase flag for the warm pool", async () => {
      mockGet.mockResolvedValue(warmPoolReply({ features: {} }));
      const { default: PricingPage } = await import("../PricingPage");
      renderWithQuery(<PricingPage />);

      expect(
        await screen.findByTestId("addon-unavailable-sandbox_burst"),
      ).toHaveTextContent(UNAVAILABLE);
      expect(
        screen.queryByText("Add Dedicated Warm Pool"),
      ).not.toBeInTheDocument();
    });

    it("sells the warm pool only when the API says purchase is enabled", async () => {
      mockGet.mockResolvedValue(
        warmPoolReply({ features: { purchase_enabled: true } }),
      );
      const { default: PricingPage } = await import("../PricingPage");
      renderWithQuery(<PricingPage />);

      fireEvent.click(await screen.findByText("Add Dedicated Warm Pool"));
      await waitFor(() => {
        expect(
          screen.getByText(/Add Dedicated Warm Pool Add-on/i),
        ).toBeInTheDocument();
      });
      expect(
        screen.queryByTestId("addon-unavailable-sandbox_burst"),
      ).not.toBeInTheDocument();
    });

    it("keeps Remove working for an active warm pool while purchase is off", async () => {
      mockGet.mockResolvedValue(
        warmPoolReply({
          is_current: true,
          features: { purchase_enabled: false },
        }),
      );
      const { default: PricingPage } = await import("../PricingPage");
      renderWithQuery(<PricingPage />);

      fireEvent.click(await screen.findByText("Remove add-on"));
      await waitFor(() => {
        expect(
          screen.getByText(/Remove Dedicated Warm Pool/i),
        ).toBeInTheDocument();
      });
    });

    it("leaves other add-ons purchasable unless the API sends purchase_enabled: false", async () => {
      mockGet.mockResolvedValue(
        warmPoolReply({ features: { purchase_enabled: false } }, [
          {
            key: "security_pack",
            display_name: "Security Pack",
            platform_fee_monthly: 250,
            features: { has_audit_logs: true },
          },
          {
            key: "boost",
            display_name: "Boost",
            platform_fee_monthly: 250,
            features: { purchase_enabled: false },
          },
        ]),
      );
      const { default: PricingPage } = await import("../PricingPage");
      renderWithQuery(<PricingPage />);

      expect(await screen.findByText("Add Security Pack")).toBeEnabled();
      expect(screen.getByTestId("addon-unavailable-boost")).toHaveTextContent(
        "This add-on is temporarily unavailable.",
      );
      expect(screen.queryByText("Add Boost")).not.toBeInTheDocument();
    });
  });
});
