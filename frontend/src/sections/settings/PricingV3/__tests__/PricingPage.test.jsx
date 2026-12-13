import { describe, it, expect, vi, beforeEach } from "vitest";
import { render, screen, waitFor, fireEvent } from "src/utils/test-utils";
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
        downgradeToFree: "/usage/v2/downgrade-to-free/",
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

  it("toggles annual billing and shows save badge", async () => {
    const { default: PricingPage } = await import("../PricingPage");
    renderWithQuery(<PricingPage />);

    await waitFor(() => screen.getByText("Save 20%"));

    // Toggle should exist
    const toggle = screen.getByRole("checkbox");
    expect(toggle).not.toBeChecked();

    fireEvent.click(toggle);
    expect(toggle).toBeChecked();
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
    // Each of the three storage tiers shows its rate per GB ingested per month.
    expect(screen.getAllByText("per GB/mo")).toHaveLength(3);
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

  it("renders RL Environments & Simulate pricing without markup multipliers and keeps 0.0% markup scoped to AI Gateway", async () => {
    const { default: PricingPage } = await import("../PricingPage");
    renderWithQuery(<PricingPage />);

    const rateTable = await screen.findByTestId("platform-rate-card-table");
    expect(rateTable).toHaveTextContent("RL Environments & Simulate");
    expect(rateTable).toHaveTextContent(
      "Active sandbox compute + model credits + Evals",
    );
    expect(rateTable).toHaveTextContent("AI Gateway (Direct Model Usage)");
    expect(rateTable).toHaveTextContent("0.0% markup (1.0×)");
    expect(rateTable.textContent).not.toMatch(/1\.2[×x]/i);
    expect(document.body.textContent).not.toMatch(/1\.2[×x]/i);

    fireEvent.click(screen.getByRole("button", { name: /All usage rates/i }));
    await waitFor(() => {
      expect(screen.getByLabelText("Close usage rates")).toBeInTheDocument();
    });
    expect(document.body.textContent).not.toMatch(/1\.2[×x]/i);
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
    expect(mockPost).toHaveBeenCalledWith(
      "/usage/v2/plan/preview/",
      {
        plan: "payg",
        billing_interval: "monthly",
      },
      expect.objectContaining({ signal: expect.any(AbortSignal) }),
    );
    expect(previewBox).toHaveTextContent("$19.65");
    expect(previewBox).toHaveTextContent("2027-01-01");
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

  it("shows downgrade preview with removed add-ons and effective dates when switching to Free/Developer", async () => {
    mockGet.mockResolvedValue({
      data: {
        result: {
          ...MOCK_PLANS_RESPONSE.data.result,
          current_plan: "boost",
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
    expect(mockPost).toHaveBeenCalledWith(
      "/usage/v2/plan/preview/",
      {
        plan: "developer",
        billing_interval: "monthly",
      },
      expect.objectContaining({ signal: expect.any(AbortSignal) }),
    );
    expect(details).toHaveTextContent("2027-01-01");
    expect(screen.getByTestId("downgrade-removed-addons")).toHaveTextContent(
      "Security Pack",
    );
    expect(screen.getByTestId("downgrade-lost-features")).toHaveTextContent(
      "Workspaces: 10 -> 1",
    );
  });

  it("shows additional-organization copy on Developer/Free card when signup_credit_eligible is false and omits unimplemented SCIM", async () => {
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
      await screen.findByText(/Additional organization — one-time sign-up credits/i),
    ).toBeInTheDocument();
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

  it("renders pre-purchase AddonSpendLimitWarning from exact ee#320 plans_and_addons payload (OME-1822)", async () => {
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
      await screen.findByTestId("addon-spend-limit-warning"),
    ).toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: "Raise limit to $600" }),
    ).toBeInTheDocument();
  });

  it("falls back to GET /usage/v2/spend-limit/ when plans_and_addons omits hard_cap_usd (OME-1822)", async () => {
    mockGet.mockImplementation((url) => {
      if (url === "/usage/v2/spend-limit/") {
        return Promise.resolve({
          data: {
            result: {
              hard_cap_usd: 450,
              alert_thresholds: [50, 80, 100],
            },
          },
        });
      }
      return Promise.resolve({
        data: {
          result: {
            ...MOCK_PLANS_RESPONSE.data.result,
            current_plan: "payg",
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
    });

    const { default: PricingPage } = await import("../PricingPage");
    renderWithQuery(<PricingPage />);

    const addBtn = await screen.findByText("Add Security Pack");
    fireEvent.click(addBtn);

    expect(
      await screen.findByTestId("addon-spend-limit-warning"),
    ).toBeInTheDocument();
    expect(mockGet).toHaveBeenCalledWith("/usage/v2/spend-limit/");
    expect(
      screen.getByRole("button", { name: "Raise limit to $600" }),
    ).toBeInTheDocument();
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
    expect(drawerBody).toHaveTextContent("$0.50 / GB");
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

    const allMatrixFeatures = getFeatureGroups((v) => String(v)).flatMap(
      (g) => g.features,
    );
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
    window.history.replaceState({}, "", "/pricing?upgrade=success&session_id=cs_pending_123");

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
    expect(screen.getByRole("button", { name: "Upgrade to PAYG" })).toBeEnabled();
    expect(screen.queryByText("Included in your plan")).not.toBeInTheDocument();
    expect(screen.queryByText("Remove add-on")).not.toBeInTheDocument();
    expect(screen.queryByText(/Current: Enterprise/i)).not.toBeInTheDocument();
  });

  it("disables Confirm upgrade when proration preview fails", async () => {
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
        return Promise.reject(new Error("Stripe preview unavailable"));
      }
      return Promise.resolve({ data: { result: {} } });
    });

    const { default: PricingPage } = await import("../PricingPage");
    renderWithQuery(<PricingPage />);

    const upgradeBtn = await screen.findByRole("button", {
      name: /Upgrade to PAYG/i,
    });
    fireEvent.click(upgradeBtn);

    const errAlert = await screen.findByTestId("upgrade-preview-error");
    expect(errAlert).toHaveTextContent("Stripe preview unavailable");
    expect(
      screen.getByRole("button", { name: /Confirm upgrade/i }),
    ).toBeDisabled();
  });

  it("uses Switch to Developer label and disables Downgrade Plan when preview fails", async () => {
    mockGet.mockResolvedValue({
      data: {
        result: {
          ...MOCK_PLANS_RESPONSE.data.result,
          current_plan: "payg",
        },
      },
    });
    mockPost.mockImplementation((url) => {
      if (url === "/usage/v2/plan/preview/") {
        return Promise.reject(new Error("Preview service unavailable"));
      }
      return Promise.resolve({ data: { result: {} } });
    });

    const { default: PricingPage } = await import("../PricingPage");
    renderWithQuery(<PricingPage />);

    expect(
      screen.queryByRole("button", { name: /Switch to Free/i }),
    ).not.toBeInTheDocument();
    const switchBtn = await screen.findByRole("button", {
      name: /Switch to Developer/i,
    });
    fireEvent.click(switchBtn);

    const errAlert = await screen.findByTestId("downgrade-preview-error");
    expect(errAlert).toHaveTextContent("Preview service unavailable");
    expect(
      screen.getByRole("button", { name: /Downgrade Plan/i }),
    ).toBeDisabled();
  });

  it("displays remove-addon preview dates and disables Remove when preview fails", async () => {
    mockGet.mockResolvedValue({
      data: {
        result: {
          ...MOCK_PLANS_RESPONSE.data.result,
          current_plan: "boost",
        },
      },
    });
    mockPost.mockImplementation((url) => {
      if (url === "/usage/v2/plan/preview/") {
        return Promise.resolve({
          data: {
            result: {
              current_plan: "boost",
              target_plan: "payg",
              estimated_charge_today_usd: 0.0,
              effective_date: "2027-01-01",
              next_renewal_date: "2027-01-01",
              proration_note: "No charge today ($0.00).",
              removed_addons: [
                {
                  addon: "boost",
                  display_name: "Boost",
                  effective_date: "2027-01-01",
                  reason: "Scheduled for removal at period end",
                },
              ],
            },
          },
        });
      }
      return Promise.resolve({ data: { result: {} } });
    });

    const { default: PricingPage } = await import("../PricingPage");
    renderWithQuery(<PricingPage />);

    await waitFor(() => screen.getByText("Remove add-on"));
    fireEvent.click(screen.getByText("Remove add-on"));

    const removePreview = await screen.findByTestId("addon-remove-preview");
    expect(removePreview).toHaveTextContent("2027-01-01");
    expect(screen.getByTestId("addon-remove-preview-items")).toHaveTextContent(
      "Boost — ends 2027-01-01",
    );
    expect(screen.getByRole("button", { name: /^Remove$/i })).not.toBeDisabled();
  });

  it("allows upgrade confirmation with Stripe pricing notice when plan preview returns 404 (axios statusCode shape)", async () => {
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
        return Promise.reject({
          status: false,
          detail: "Not found.",
          statusCode: 404,
          transportCode: "ERR_BAD_REQUEST",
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

    const fallbackAlert = await screen.findByTestId("upgrade-preview-fallback");
    expect(fallbackAlert).toHaveTextContent(
      /exact amount, including any proration, is shown by Stripe before you pay/i,
    );
    const confirmBtn = screen.getByRole("button", { name: /Confirm upgrade/i });
    expect(confirmBtn).not.toBeDisabled();

    fireEvent.click(confirmBtn);
    await waitFor(() => {
      expect(mockPost).toHaveBeenCalledWith("/usage/v2/upgrade-to-payg/", {
        plan: "team",
        billing_interval: "monthly",
      });
    });
  });

  it("allows Switch to Developer confirmation when plan preview returns 404 or 501", async () => {
    mockGet.mockResolvedValue({
      data: {
        result: {
          ...MOCK_PLANS_RESPONSE.data.result,
          current_plan: "boost",
        },
      },
    });
    mockPost.mockImplementation((url) => {
      if (url === "/usage/v2/plan/preview/") {
        const err = new Error("Request failed with status code 404");
        err.response = { status: 404, data: { detail: "Not found." } };
        return Promise.reject(err);
      }
      return Promise.resolve({ data: { result: {} } });
    });

    const { default: PricingPage } = await import("../PricingPage");
    renderWithQuery(<PricingPage />);

    fireEvent.click(
      await screen.findByRole("button", { name: /Switch to Developer/i }),
    );
    const fallbackAlert = await screen.findByTestId("downgrade-preview-fallback");
    expect(fallbackAlert).toHaveTextContent(/confirmed by Stripe/i);

    const confirmBtn = screen.getByRole("button", { name: /Downgrade Plan/i });
    expect(confirmBtn).not.toBeDisabled();
    fireEvent.click(confirmBtn);
    await waitFor(() => {
      expect(mockPost).toHaveBeenCalledWith("/usage/v2/remove-addon/", {
        plan: "boost",
      });
    });
  });

  it("allows Switch to Developer downgrade from PAYG when plan preview returns 501", async () => {
    mockGet.mockResolvedValue({
      data: {
        result: {
          ...MOCK_PLANS_RESPONSE.data.result,
          current_plan: "payg",
        },
      },
    });
    mockPost.mockImplementation((url) => {
      if (url === "/usage/v2/plan/preview/") {
        return Promise.reject({
          detail: "Not implemented.",
          statusCode: 501,
        });
      }
      return Promise.resolve({ data: { result: {} } });
    });

    const { default: PricingPage } = await import("../PricingPage");
    renderWithQuery(<PricingPage />);

    fireEvent.click(
      await screen.findByRole("button", { name: /Switch to Developer/i }),
    );
    const fallbackAlert = await screen.findByTestId("downgrade-preview-fallback");
    expect(fallbackAlert).toHaveTextContent(/confirmed by Stripe/i);

    const confirmBtn = screen.getByRole("button", { name: /Downgrade Plan/i });
    expect(confirmBtn).not.toBeDisabled();
    fireEvent.click(confirmBtn);
    await waitFor(() => {
      expect(mockPost).toHaveBeenCalledWith("/usage/v2/downgrade-to-free/", {});
    });
  });

  it("allows add-on add and remove confirmation when plan preview returns 501/404 and keeps blocking on 500/400", async () => {
    mockGet.mockResolvedValue({
      data: {
        result: {
          ...MOCK_PLANS_RESPONSE.data.result,
          current_plan: "payg",
        },
      },
    });
    let previewStatus = 501;
    mockPost.mockImplementation((url) => {
      if (url === "/usage/v2/plan/preview/") {
        return Promise.reject({
          result:
            previewStatus === 400
              ? "Plan change not eligible"
              : "Preview backend error",
          statusCode: previewStatus,
        });
      }
      return Promise.resolve({ data: { result: { plan: "boost" } } });
    });

    const { default: PricingPage } = await import("../PricingPage");
    renderWithQuery(<PricingPage />);

    fireEvent.click(await screen.findByText("Add Boost"));
    const fallbackAlert = await screen.findByTestId("addon-preview-fallback");
    expect(fallbackAlert).toHaveTextContent(/shown by Stripe before you pay/i);
    const confirmAddBtn = screen.getByRole("button", { name: /Add for/i });
    expect(confirmAddBtn).not.toBeDisabled();
    fireEvent.click(confirmAddBtn);
    await waitFor(() => {
      expect(mockPost).toHaveBeenCalledWith("/usage/v2/add-addon/", {
        plan: "boost",
      });
    });

    previewStatus = 500;
    fireEvent.click(await screen.findByText("Add Scale"));
    const errAlert = await screen.findByTestId("addon-preview-error");
    expect(errAlert).toHaveTextContent("Preview backend error");
    expect(screen.getByRole("button", { name: /Add for/i })).toBeDisabled();
    fireEvent.click(screen.getByRole("button", { name: /Cancel/i }));

    previewStatus = 400;
    fireEvent.click(await screen.findByText("Add Scale"));
    const badReqAlert = await screen.findByTestId("addon-preview-error");
    expect(badReqAlert).toHaveTextContent("Plan change not eligible");
    expect(screen.getByRole("button", { name: /Add for/i })).toBeDisabled();
  });

  it("allows remove add-on confirmation when plan preview returns 404", async () => {
    mockGet.mockResolvedValue({
      data: {
        result: {
          ...MOCK_PLANS_RESPONSE.data.result,
          current_plan: "boost",
        },
      },
    });
    mockPost.mockImplementation((url) => {
      if (url === "/usage/v2/plan/preview/") {
        return Promise.reject({
          detail: "Not found.",
          statusCode: 404,
        });
      }
      return Promise.resolve({ data: { result: {} } });
    });

    const { default: PricingPage } = await import("../PricingPage");
    renderWithQuery(<PricingPage />);

    await waitFor(() => screen.getByText("Remove add-on"));
    fireEvent.click(screen.getByText("Remove add-on"));

    const fallbackAlert = await screen.findByTestId(
      "addon-remove-preview-fallback",
    );
    expect(fallbackAlert).toHaveTextContent(/confirmed by Stripe/i);
    const removeBtn = screen.getByRole("button", { name: /^Remove$/i });
    expect(removeBtn).not.toBeDisabled();
    fireEvent.click(removeBtn);
    await waitFor(() => {
      expect(mockPost).toHaveBeenCalledWith("/usage/v2/remove-addon/", {
        plan: "boost",
      });
    });
  });

  it("aborts in-flight plan preview on dialog close and ignores stale preview responses", async () => {
    mockGet.mockResolvedValue({
      data: {
        result: {
          ...MOCK_PLANS_RESPONSE.data.result,
          current_plan: "payg",
        },
      },
    });
    let resolveFirstPreview;
    const previewSignals = [];
    let previewCallIndex = 0;
    mockPost.mockImplementation((url, _body, config) => {
      if (url === "/usage/v2/plan/preview/") {
        previewSignals.push(config?.signal);
        previewCallIndex += 1;
        if (previewCallIndex === 1) {
          return new Promise((resolve) => {
            resolveFirstPreview = resolve;
          });
        }
        return Promise.resolve({
          data: {
            result: {
              current_plan: "payg",
              target_plan: "scale",
              estimated_charge_today_usd: 750.0,
              next_renewal_date: "2027-02-01",
              proration_note: "Scale proration.",
            },
          },
        });
      }
      return Promise.resolve({ data: { result: {} } });
    });

    const { default: PricingPage } = await import("../PricingPage");
    renderWithQuery(<PricingPage />);

    fireEvent.click(await screen.findByText("Add Boost"));
    await waitFor(() => {
      expect(previewSignals.length).toBe(1);
    });
    expect(previewSignals[0]?.aborted).toBe(false);

    fireEvent.click(screen.getByRole("button", { name: /Cancel/i }));
    expect(previewSignals[0]?.aborted).toBe(true);

    fireEvent.click(await screen.findByText("Add Scale"));
    const scalePreview = await screen.findByTestId("addon-proration-preview");
    expect(scalePreview).toHaveTextContent("$750.00");

    resolveFirstPreview({
      data: {
        result: {
          current_plan: "payg",
          target_plan: "boost",
          estimated_charge_today_usd: 250.0,
          next_renewal_date: "2027-02-01",
          proration_note: "Stale Boost proration.",
        },
      },
    });
    await waitFor(() => {
      expect(screen.getByTestId("addon-proration-preview")).toHaveTextContent(
        "$750.00",
      );
      expect(screen.getByTestId("addon-proration-preview")).not.toHaveTextContent(
        "$250.00",
      );
    });
  });

  it("handles real axiosInstance interceptor errors for 404 (unblocked) and 500 (blocked)", async () => {
    const [{ default: realAxios }, { loadOpenApiContract }] = await Promise.all([
      vi.importActual("src/utils/axios"),
      vi.importActual("src/api/contracts/openapi-contract-lazy"),
    ]);
    await loadOpenApiContract();
    let previewHttpStatus = 404;
    let previewBody = { status: false, detail: "Not found." };

    mockGet.mockResolvedValue({
      data: {
        result: {
          ...MOCK_PLANS_RESPONSE.data.result,
          current_plan: "free",
        },
      },
    });
    mockPost.mockImplementation((url, data, config) => {
      if (url === "/usage/v2/plan/preview/") {
        return realAxios.post(url, data, {
          ...config,
          adapter: async (cfg) => {
            const err = new Error(
              `Request failed with status code ${previewHttpStatus}`,
            );
            err.isAxiosError = true;
            err.code = "ERR_BAD_REQUEST";
            err.config = cfg;
            err.response = {
              status: previewHttpStatus,
              statusText: previewHttpStatus === 404 ? "Not Found" : "Server Error",
              headers: {},
              config: cfg,
              data: previewBody,
            };
            throw err;
          },
        });
      }
      return Promise.resolve({
        data: { result: { checkout_url: "https://checkout.stripe.test/s" } },
      });
    });

    const { default: PricingPage } = await import("../PricingPage");
    renderWithQuery(<PricingPage />);

    // Real axiosInstance 404 with boolean status: false -> falls back cleanly & unblocks Confirm
    fireEvent.click(
      await screen.findByRole("button", { name: /Upgrade to PAYG/i }),
    );
    const fallbackAlert = await screen.findByTestId("upgrade-preview-fallback");
    expect(fallbackAlert).toHaveTextContent(
      /exact amount, including any proration, is shown by Stripe before you pay/i,
    );
    expect(
      screen.getByRole("button", { name: /Confirm upgrade/i }),
    ).not.toBeDisabled();
    fireEvent.click(screen.getByRole("button", { name: /Cancel/i }));

    // Real axiosInstance 500 with { status: false, result: ... } -> blocks Confirm & shows message
    previewHttpStatus = 500;
    previewBody = { status: false, result: "Stripe unreachable" };
    fireEvent.click(
      await screen.findByRole("button", { name: /Upgrade to PAYG/i }),
    );
    const errAlert = await screen.findByTestId("upgrade-preview-error");
    expect(errAlert).toHaveTextContent("Stripe unreachable");
    expect(
      screen.getByRole("button", { name: /Confirm upgrade/i }),
    ).toBeDisabled();
  });
});
