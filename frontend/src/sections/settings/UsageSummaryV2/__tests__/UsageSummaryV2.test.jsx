import { describe, it, expect, vi, beforeEach } from "vitest";
import { render, screen, userEvent } from "src/utils/test-utils";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";

const mockGet = vi.fn();

vi.mock("src/utils/axios", () => ({
  default: { get: (...args) => mockGet(...args) },
  endpoints: {
    settings: {
      v2: {
        usageOverview: "/usage/v2/usage-overview/",
        usageTimeSeries: "/usage/v2/usage-time-series/",
        usageWorkspaceBreakdown: "/usage/v2/usage-workspace-breakdown/",
        notifications: "/usage/v2/notifications/",
      },
    },
  },
}));

vi.mock("src/utils/format-number", () => ({
  fCurrency: (val) => `$${Number(val || 0).toFixed(2)}`,
  fUsage: (val, unit) => `${Number(val || 0).toLocaleString()} ${unit}`,
}));

vi.mock("react-apexcharts", () => ({
  default: () => null,
}));

vi.mock("../UsageChart", () => ({
  default: () => null,
}));

vi.mock("../WorkspaceBreakdown", () => ({
  default: () => null,
}));

function renderWithQuery(ui) {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(<QueryClientProvider client={qc}>{ui}</QueryClientProvider>);
}

const BASE_OVERVIEW = {
  plan: "free",
  billing_period_start: "2026-05-01",
  billing_period_end: "2099-05-31",
  total_with_platform: 0,
  total_estimated_cost: 0,
  dimensions: [],
};

function mockUsageOverview(overview) {
  mockGet.mockImplementation((url) => {
    if (url === "/usage/v2/usage-overview/") {
      return Promise.resolve({ data: { result: overview } });
    }
    if (url === "/usage/v2/notifications/") {
      return Promise.resolve({ data: { result: { banners: [] } } });
    }
    return Promise.resolve({ data: { result: {} } });
  });
}

describe("UsageSummaryV2", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    mockUsageOverview(BASE_OVERVIEW);
  });

  it("should be importable", async () => {
    const module = await import("../UsageSummaryV2");
    expect(module.default).toBeDefined();
  });

  it("does not show countdown chip for lifetime free plan", async () => {
    const { default: UsageSummaryV2 } = await import("../UsageSummaryV2");
    renderWithQuery(<UsageSummaryV2 />);

    expect(await screen.findByText("Usage & Billing")).toBeInTheDocument();
    expect(screen.queryByText(/days left/i)).not.toBeInTheDocument();
  });

  // usage_overview_v2_overlay names a free organization "developer". Without a
  // stored billing period usage_overview dates the first month of the range.
  it.each([
    ["Developer", { plan: "developer", plan_display_name: "Developer" }],
    [
      "Team in its first month",
      { plan: "team", plan_display_name: "Team", is_v2_subscription: true },
    ],
  ])(
    "shows no days left and no period for %s when the dated month is over",
    async (_name, plan) => {
      const { default: UsageSummaryV2 } = await import("../UsageSummaryV2");
      mockUsageOverview({
        ...BASE_OVERVIEW,
        ...plan,
        billing_period_start: "2025-10-01",
        billing_period_end: "2025-10-31",
      });
      renderWithQuery(<UsageSummaryV2 />);

      expect(await screen.findByText("Days remaining")).toBeInTheDocument();
      expect(screen.queryByText(/days left/i)).not.toBeInTheDocument();
      expect(screen.queryByText(/2025-10-31/)).not.toBeInTheDocument();
    },
  );

  it("shows no days left on Developer, which has no billing period, and keeps them on Team", async () => {
    const { default: UsageSummaryV2 } = await import("../UsageSummaryV2");
    mockUsageOverview({
      ...BASE_OVERVIEW,
      plan: "developer",
      plan_display_name: "Developer",
    });
    const { unmount } = renderWithQuery(<UsageSummaryV2 />);
    expect(await screen.findByText(/2099-05-31/)).toBeInTheDocument();
    expect(screen.queryByText(/days left/i)).not.toBeInTheDocument();
    unmount();

    mockUsageOverview({
      ...BASE_OVERVIEW,
      plan: "team",
      plan_display_name: "Team",
      is_v2_subscription: true,
    });
    renderWithQuery(<UsageSummaryV2 />);
    expect(await screen.findByText(/^\d+ days left$/)).toBeInTheDocument();
  });

  it("says a Team or Business plan is being cancelled, and an add-on only on the older plans", async () => {
    const { default: UsageSummaryV2 } = await import("../UsageSummaryV2");
    mockUsageOverview({
      ...BASE_OVERVIEW,
      plan: "team",
      plan_display_name: "Team",
      is_v2_subscription: true,
      pending_cancel: true,
      cancel_at: null,
    });
    const { unmount } = renderWithQuery(<UsageSummaryV2 />);
    expect(
      await screen.findByText(/requested to cancel your plan\./),
    ).toBeInTheDocument();
    unmount();

    mockUsageOverview({
      ...BASE_OVERVIEW,
      plan: "boost",
      plan_display_name: "Boost",
      pending_cancel: true,
      cancel_at: null,
    });
    renderWithQuery(<UsageSummaryV2 />);
    expect(
      await screen.findByText(/requested to cancel your add-on\./),
    ).toBeInTheDocument();
  });

  it("says usage couldn't be loaded instead of showing $0 when the read fails", async () => {
    const { default: UsageSummaryV2 } = await import("../UsageSummaryV2");
    mockGet.mockRejectedValue({ statusCode: 400 });
    renderWithQuery(<UsageSummaryV2 />);
    expect(
      await screen.findByText("Usage couldn't be loaded"),
    ).toBeInTheDocument();
    expect(screen.queryByText("No usage data yet")).toBeNull();
    expect(screen.queryByText(/\$0/)).toBeNull();
  });

  it("shows exact discrete usage and billable amount on dimension cards", async () => {
    const { default: UsageSummaryV2 } = await import("../UsageSummaryV2");
    mockUsageOverview({
      ...BASE_OVERVIEW,
      dimensions: [
        {
          key: "tracing_events",
          display_name: "Tracing Events",
          display_unit: "events",
          current_usage: 30531,
          current_usage_raw: 30531,
          free_allowance: 10000,
          projected_usage: 30531,
          estimated_cost: 13.14,
          tier_breakdown: [
            { range: "0 to 10,000 events", rate: "$0.00", cost: 0 },
            { range: "Above 10,000 events", rate: "$0.00064", cost: 13.14 },
          ],
        },
      ],
    });

    renderWithQuery(<UsageSummaryV2 />);

    expect(await screen.findByText("30,531 events")).toBeInTheDocument();
    expect(
      screen.getByText(
        (content) =>
          content.includes("10,000 free") && content.includes("20,531 billed"),
      ),
    ).toBeInTheDocument();
  });

  it("rounds projected usage for all discrete units", async () => {
    const { default: UsageSummaryV2 } = await import("../UsageSummaryV2");
    mockUsageOverview({
      ...BASE_OVERVIEW,
      dimensions: [
        {
          key: "tracing_events",
          display_name: "Tracing Events",
          display_unit: "events",
          current_usage: 700,
          current_usage_raw: 700,
          free_allowance: 10000,
          projected_usage: 704.4,
          estimated_cost: 0,
          tier_breakdown: [
            { range: "0 to 10,000 events", rate: "$0.00", cost: 0 },
          ],
        },
        {
          key: "gateway_requests",
          display_name: "Gateway Requests",
          display_unit: "requests",
          current_usage: 100,
          current_usage_raw: 100,
          free_allowance: 0,
          projected_usage: 101.6,
          estimated_cost: 0,
          tier_breakdown: [],
        },
        {
          key: "gateway_cache_hits",
          display_name: "Gateway Cache Hits",
          display_unit: "hits",
          current_usage: 200,
          current_usage_raw: 200,
          free_allowance: 0,
          projected_usage: 200.5,
          estimated_cost: 0,
          tier_breakdown: [],
        },
        {
          key: "text_sim_tokens",
          display_name: "Text Simulation",
          display_unit: "tokens",
          current_usage: 990,
          current_usage_raw: 990,
          free_allowance: 0,
          projected_usage: 999.4,
          estimated_cost: 0,
          tier_breakdown: [],
        },
      ],
    });

    renderWithQuery(<UsageSummaryV2 />);

    expect(
      await screen.findByText(/~704 events projected/),
    ).toBeInTheDocument();
    expect(screen.getByText(/~102 requests projected/)).toBeInTheDocument();
    expect(screen.getByText(/~201 hits projected/)).toBeInTheDocument();
    expect(screen.getByText(/~999 tokens projected/)).toBeInTheDocument();
    expect(
      screen.queryByText(/704\.4 events projected/),
    ).not.toBeInTheDocument();
    expect(
      screen.queryByText(/101\.6 requests projected/),
    ).not.toBeInTheDocument();
    expect(screen.queryByText(/200\.5 hits projected/)).not.toBeInTheDocument();
    expect(
      screen.queryByText(/999\.4 tokens projected/),
    ).not.toBeInTheDocument();
  });

  it("does not display raw storage bytes as GB", async () => {
    const { default: UsageSummaryV2 } = await import("../UsageSummaryV2");
    mockUsageOverview({
      ...BASE_OVERVIEW,
      dimensions: [
        {
          key: "storage",
          display_name: "Storage",
          display_unit: "GB",
          current_usage: 0.0853,
          current_usage_raw: 91583729,
          free_allowance: 50,
          projected_usage: 0.1,
          estimated_cost: 0,
          tier_breakdown: [{ range: "0 to 50 GB", rate: "$0.00", cost: 0 }],
        },
      ],
    });

    renderWithQuery(<UsageSummaryV2 />);

    expect(await screen.findByText("0.1 GB")).toBeInTheDocument();
    expect(screen.queryByText(/91\.6M GB/)).not.toBeInTheDocument();
  });

  it("scales free tier savings with the selected period", async () => {
    const { default: UsageSummaryV2 } = await import("../UsageSummaryV2");
    mockUsageOverview({
      ...BASE_OVERVIEW,
      dimensions: [
        {
          key: "tracing_events",
          display_name: "Tracing Events",
          display_unit: "events",
          current_usage: 150000,
          current_usage_raw: 150000,
          free_allowance: 10000,
          projected_usage: 150000,
          estimated_cost: 0,
          tier_breakdown: [
            { range: "0 to 10,000 events", rate: "$0.00", cost: 0 },
            { range: "Above 10,000 events", rate: "$0.00064", cost: 12.8 },
          ],
        },
      ],
    });

    renderWithQuery(<UsageSummaryV2 />);

    expect(await screen.findByText("$6.40")).toBeInTheDocument();

    await userEvent.click(screen.getByRole("button", { name: "3M" }));

    expect(await screen.findByText("$19.20")).toBeInTheDocument();

    await userEvent.click(screen.getByRole("button", { name: "6M" }));

    expect(await screen.findByText("$38.40")).toBeInTheDocument();

    await userEvent.click(screen.getByRole("button", { name: "12M" }));

    expect(await screen.findByText("$76.80")).toBeInTheDocument();
  });

  it("renders server-authoritative projected_total_usd, plural addon_fees_usd, and Plan & add-on fees row without hardcoded client math", async () => {
    const { default: UsageSummaryV2 } = await import("../UsageSummaryV2");

    // Uses non-default catalog add-on fees ($275 Security Pack + $225 Warm Pool = $500)
    // matching exact ee#320 usage_overview_v2_overlay plural addon_fees_usd shape.
    mockUsageOverview({
      ...BASE_OVERVIEW,
      plan: "business",
      plan_display_name: "Business",
      is_pricing_v2: true,
      plan_minimum_usd: 150,
      security_pack_enabled: true,
      warm_pool_packs: 1,
      total_estimated_cost: 42,
      total_with_platform: 650,
      projected_total_usd: 715.5,
      addon_fees_usd: 500,
      platform_fee: 608,
      addons: [
        {
          key: "security_pack",
          display_name: "Security Pack",
          quantity: 1,
          monthly_usd: 275,
        },
        {
          key: "dedicated_warm_pool",
          display_name: "Dedicated Warm Pool",
          quantity: 1,
          monthly_usd: 225,
        },
      ],
      dimensions: [],
    });

    renderWithQuery(<UsageSummaryV2 />);

    expect(await screen.findByText("$650.00")).toBeInTheDocument();
    expect(screen.getByTestId("usage-projected-total")).toHaveTextContent(
      "Projected $715.50",
    );
    expect(screen.getByTestId("usage-addon-fee")).toHaveTextContent(
      "Includes $500.00 add-on fees",
    );
    const feeRow = screen.getByTestId("usage-plan-and-addon-fees-row");
    expect(feeRow).toHaveTextContent("Plan & add-on fees");
    expect(feeRow).toHaveTextContent("$608.00");
    expect(feeRow).toHaveTextContent("Security Pack ($275.00)");
    expect(feeRow).toHaveTextContent("Dedicated Warm Pool ($225.00)");
  });

  it("shows an em dash when plan and total are missing", async () => {
    mockUsageOverview({
      ...BASE_OVERVIEW,
      plan: "",
      total_with_platform: undefined,
    });
    const { default: UsageSummaryV2 } = await import("../UsageSummaryV2");
    renderWithQuery(<UsageSummaryV2 />);
    expect((await screen.findAllByText("—")).length).toBeGreaterThan(0);
    expect(screen.queryByText(/Developer/)).not.toBeInTheDocument();
  });

  it("opens the tier breakdown by default for a meter that billed", async () => {
    mockUsageOverview({
      ...BASE_OVERVIEW,
      plan: "payg",
      total_with_platform: 12.5,
      total_estimated_cost: 12.5,
      dimensions: [
        {
          key: "observe_ingest_gb",
          display_name: "Observe Trace Ingest",
          display_unit: "GB",
          current_usage: 26,
          projected_usage: 30,
          free_allowance: 1,
          estimated_cost: 12.5,
          tier_breakdown: [
            { range: "0 to 1 GB", rate: "$0.00", cost: 0 },
            { range: "1 to 26 GB", rate: "$0.50", cost: 12.5 },
          ],
        },
      ],
    });
    const { default: UsageSummaryV2 } = await import("../UsageSummaryV2");
    renderWithQuery(<UsageSummaryV2 />);
    expect(await screen.findByText("1 to 26 GB")).toBeInTheDocument();
    expect(screen.getByText(/Hide pricing tiers/)).toBeInTheDocument();
  });

  it("names the units of the price list on the cards and in the tiers", async () => {
    const { default: UsageSummaryV2 } = await import("../UsageSummaryV2");
    mockUsageOverview({
      ...BASE_OVERVIEW,
      plan: "team",
      dimensions: [
        {
          key: "sandbox_vcpu_hours",
          display_name: "Sandbox Compute",
          display_unit: "vcpu_hour",
          current_usage: 15,
          current_usage_raw: 15,
          free_allowance: 10,
          projected_usage: 20,
          estimated_cost: 0.24,
          tier_breakdown: [
            {
              range: "First 10 vcpu_hour (included)",
              rate: "$0.00",
              usage: 10,
              cost: 0,
            },
            {
              range: "Above 10 vcpu_hour",
              rate: "$0.048",
              usage: 5,
              cost: 0.24,
            },
          ],
        },
        {
          key: "retention_extended_gb_month",
          display_name: "Extended Retention",
          display_unit: "gb_month",
          current_usage: 3,
          current_usage_raw: 3,
          free_allowance: 0,
          projected_usage: 3,
          estimated_cost: 0.45,
          tier_breakdown: [
            {
              range: "Extended retention (gb_month)",
              rate: "$0.15",
              usage: 3,
              cost: 0.45,
            },
          ],
        },
        {
          key: "memory_storage_gb_month",
          display_name: "Living Memory Storage",
          display_unit: "gb_month",
          current_usage: 0,
          current_usage_raw: 0,
          free_allowance: 1,
          projected_usage: 0,
          estimated_cost: 0,
          tier_breakdown: [],
        },
      ],
    });

    const { container } = renderWithQuery(<UsageSummaryV2 />);

    expect(await screen.findByText("15 vCPU hours")).toBeInTheDocument();
    expect(screen.getByText("~20 vCPU hours projected")).toBeInTheDocument();
    expect(screen.getByText("15 vCPU hours total")).toBeInTheDocument();
    expect(screen.getByText("Range (vCPU hours)")).toBeInTheDocument();
    expect(
      screen.getByText("First 10 vCPU hours (included)"),
    ).toBeInTheDocument();
    expect(screen.getByText("Above 10 vCPU hours")).toBeInTheDocument();
    expect(screen.getByText("5 vCPU hours")).toBeInTheDocument();
    expect(screen.getByText("$0/vCPU hour")).toBeInTheDocument();
    expect(
      screen.getByText("Extended retention (GB-months)"),
    ).toBeInTheDocument();
    expect(screen.getByText("of 1 GB-month free")).toBeInTheDocument();
    expect(container).not.toHaveTextContent(/vcpu_hour|gb_month/);
  });

  it("folds simulation dimensions by USD cost without summing heterogeneous units and preserves sub-dimension drill-down", async () => {
    const { fireEvent } = await import("@testing-library/react");
    const { default: UsageSummaryV2, foldSimulationDimensions } = await import(
      "../UsageSummaryV2"
    );
    const dims = [
      {
        key: "sandbox_vcpu_hours",
        display_name: "Sandbox Compute",
        display_unit: "vCPU-hours",
        current_usage: 20,
        projected_usage: 25,
        free_allowance: 10,
        estimated_cost: 0.48,
        tier_breakdown: [],
      },
      {
        key: "rl_environment_model_usd",
        display_name: "RL environment model credits",
        display_unit: "USD",
        current_usage: 2.5,
        current_usage_raw: 2.5,
        projected_usage: 3.0,
        free_allowance: 0,
        estimated_cost: 3.0,
        tier_breakdown: [],
      },
      {
        key: "text_sim_tokens",
        display_name: "Text Simulation",
        display_unit: "tokens",
        current_usage: 5000,
        current_usage_raw: 5000,
        projected_usage: 6000,
        free_allowance: 0,
        estimated_cost: 0.01,
        tier_breakdown: [],
      },
      {
        key: "voice_sim_minutes",
        display_name: "Voice Simulation",
        display_unit: "minutes",
        current_usage: 12,
        current_usage_raw: 12,
        projected_usage: 15,
        free_allowance: 0,
        estimated_cost: 0,
        tier_breakdown: [],
      },
    ];

    const folded = foldSimulationDimensions(dims);
    expect(folded.map((d) => d.key)).toEqual([
      "sandbox_vcpu_hours",
      "simulation",
    ]);
    expect(folded[1].display_name).toBe("Simulation");
    expect(folded[1].display_unit).toBe("USD");
    expect(folded[1].estimated_cost).toBeCloseTo(3.01, 6);
    // Must fold by USD cost, NEVER sum heterogeneous tokens + minutes + USD (5014.5).
    expect(folded[1].current_usage).toBeCloseTo(3.01, 6);
    expect(folded[1].source_dimensions.map((d) => d.key)).toEqual([
      "rl_environment_model_usd",
      "text_sim_tokens",
      "voice_sim_minutes",
    ]);

    mockUsageOverview({
      ...BASE_OVERVIEW,
      total_estimated_cost: 3.49,
      total_with_platform: 3.49,
      dimensions: dims,
    });

    renderWithQuery(<UsageSummaryV2 />);

    expect((await screen.findAllByText("Simulation")).length).toBeGreaterThan(
      0,
    );
    expect(screen.queryByText("Text Simulation")).not.toBeInTheDocument();
    expect(screen.queryByText("Voice Simulation")).not.toBeInTheDocument();
    expect(
      screen.getByTestId("simulation-unified-usage-summary"),
    ).toHaveTextContent("Text: 5,000 tokens");
    expect(
      screen.getByTestId("simulation-unified-usage-summary"),
    ).toHaveTextContent("Voice: 12 minutes");

    // Select Simulation tab in Usage details and verify drill-down into Voice sub-dimension.
    const simChips = screen.getAllByText("Simulation");
    fireEvent.click(simChips[simChips.length - 1]);
    expect(
      await screen.findByTestId("simulation-source-selector"),
    ).toBeInTheDocument();
    expect(
      screen.getByText("Daily usage — Simulation (Model credits)"),
    ).toBeInTheDocument();

    fireEvent.click(screen.getByTestId("simulation-source-chip-voice_sim_minutes"));
    expect(
      await screen.findByText("Daily usage — Simulation (Voice)"),
    ).toBeInTheDocument();
    expect(
      screen.getByText("Usage by workspace — Simulation (Voice)"),
    ).toBeInTheDocument();
  });

  describe("simulation on an older plan", () => {
    // What the server sends for the old meters: allowances of 1,000,000 tokens
    // and 60 minutes, and the price steps once something was used.
    const textSim = {
      key: "text_sim_tokens",
      display_name: "Text Simulation",
      display_unit: "tokens",
      current_usage: 200000,
      current_usage_raw: 200000,
      projected_usage: 200000,
      free_allowance: 1000000,
      estimated_cost: 0,
      tier_breakdown: [
        {
          range: "0 to 1,000,000 tokens",
          rate: "$0.00",
          usage: 200000,
          cost: 0,
        },
      ],
    };
    const voiceSim = {
      key: "voice_sim_minutes",
      display_name: "Voice Simulation",
      display_unit: "minutes",
      current_usage: 95,
      current_usage_raw: 95,
      projected_usage: 95,
      free_allowance: 60,
      estimated_cost: 2.8,
      tier_breakdown: [
        { range: "0 to 60 minutes", rate: "$0.00", usage: 60, cost: 0 },
        { range: "60 to 1,000 minutes", rate: "$0.08", usage: 35, cost: 2.8 },
      ],
    };

    it("shows a paying customer the allowance and price steps of each meter", async () => {
      const { default: UsageSummaryV2 } = await import("../UsageSummaryV2");
      mockUsageOverview({
        ...BASE_OVERVIEW,
        plan: "payg",
        dimensions: [textSim, voiceSim],
      });
      renderWithQuery(<UsageSummaryV2 />);

      // One card and one tab in the details for each meter.
      expect(await screen.findAllByText("Text Simulation")).toHaveLength(2);
      expect(screen.getAllByText("Voice Simulation")).toHaveLength(2);
      expect(
        screen.queryByTestId("simulation-unified-usage-summary"),
      ).not.toBeInTheDocument();
      expect(
        screen.getByText(/^20\s*% of free tier used$/),
      ).toBeInTheDocument();
      expect(screen.getByText("Over free tier")).toBeInTheDocument();
      expect(screen.getByText("(60 free + 35 billed)")).toBeInTheDocument();
      expect(screen.getByText("Range (tokens)")).toBeInTheDocument();
      expect(screen.getByText("Range (minutes)")).toBeInTheDocument();
      expect(screen.getByText("35 minutes")).toBeInTheDocument();
      expect(screen.getByText("$0.08/minute")).toBeInTheDocument();
      expect(screen.queryByText(/USD/)).not.toBeInTheDocument();
    });

    it("shows a free organization how much of each allowance is left", async () => {
      const { default: UsageSummaryV2 } = await import("../UsageSummaryV2");
      mockUsageOverview({
        ...BASE_OVERVIEW,
        plan: "developer",
        plan_v2: "developer",
        dimensions: [
          { ...textSim, current_usage: 0, current_usage_raw: 0 },
          {
            ...voiceSim,
            current_usage: 54,
            current_usage_raw: 54,
            projected_usage: 54,
            estimated_cost: 0,
          },
        ].map((dim) => ({ ...dim, tier_breakdown: [] })),
      });
      renderWithQuery(<UsageSummaryV2 />);

      expect(await screen.findAllByText("Voice Simulation")).toHaveLength(2);
      expect(
        screen.getByText(/^90\s*% of free tier used$/),
      ).toBeInTheDocument();
      expect(screen.getByText("of 60 minutes free")).toBeInTheDocument();
      expect(screen.getByText("of 1,000,000 tokens free")).toBeInTheDocument();
    });

    it("keeps one card on a new plan and names tokens as tokens in its price steps", async () => {
      const { default: UsageSummaryV2 } = await import("../UsageSummaryV2");
      mockUsageOverview({
        ...BASE_OVERVIEW,
        plan: "team",
        dimensions: [
          {
            key: "rl_environment_model_usd",
            display_name: "RL environment model credits",
            display_unit: "credit",
            current_usage: 3,
            current_usage_raw: 3,
            projected_usage: 3,
            free_allowance: 0,
            estimated_cost: 3,
            tier_breakdown: [],
          },
          {
            key: "simulate_text_tokens",
            display_name: "Text Simulation",
            display_unit: "token",
            current_usage: 5000,
            current_usage_raw: 5000,
            projected_usage: 5000,
            free_allowance: 0,
            estimated_cost: 0.01,
            tier_breakdown: [
              {
                range: "0 to 10000000 token",
                rate: "$0.000002",
                usage: 5000,
                cost: 0.01,
              },
            ],
          },
          {
            ...voiceSim,
            free_allowance: 0,
            estimated_cost: 0,
            tier_breakdown: [],
          },
        ],
      });
      renderWithQuery(<UsageSummaryV2 />);

      expect(
        await screen.findByTestId("simulation-unified-usage-summary"),
      ).toHaveTextContent("Voice: 95 minutes");
      expect(screen.queryByText("Voice Simulation")).not.toBeInTheDocument();
      expect(screen.getByText("Range (tokens)")).toBeInTheDocument();
      expect(screen.getByText("0 to 10000000 tokens")).toBeInTheDocument();
      expect(screen.getByText("5,000 tokens")).toBeInTheDocument();
      expect(screen.getByText(/\/token$/)).toBeInTheDocument();
      expect(screen.queryByText(/USD/)).not.toBeInTheDocument();
    });
  });
});

describe("WorkspaceBreakdown", () => {
  it("should be importable", async () => {
    const module = await import("../WorkspaceBreakdown");
    expect(module.default).toBeDefined();
  });


  it("shows em-dash when plan is missing and auto-expands tier breakdown for paid usage", async () => {
    mockGet.mockImplementation((url) => {
      if (url === "/usage/v2/usage-overview/") {
        return Promise.resolve({
          data: {
            result: {
              plan: "",
              plan_display_name: "",
              period: "2026-12",
              total_estimated_cost: 12.5,
              dimensions: [
                {
                  key: "observe_ingest_gb",
                  display_name: "Observe Trace Ingest",
                  display_unit: "GB",
                  current_usage: 26,
                  projected_usage: 30,
                  free_allowance: 1,
                  estimated_cost: 12.5,
                  tier_breakdown: [
                    { range: "0 to 1 GB", rate: "$0.00", cost: 0 },
                    { range: "1 to 26 GB", rate: "$0.50", cost: 12.5 },
                  ],
                },
              ],
            },
          },
        });
      }
      return Promise.resolve({ data: { result: { banners: [], series: [], workspaces: [] } } });
    });

    const UsageSummaryV2 = (await import("../UsageSummaryV2")).default;
    renderWithQuery(<UsageSummaryV2 />);

    expect((await screen.findAllByText("Observe Trace Ingest")).length).toBeGreaterThan(0);
    expect(screen.getByText("1 to 26 GB")).toBeInTheDocument();
    expect(screen.getByText("Hide pricing tiers")).toBeInTheDocument();
  });
});
