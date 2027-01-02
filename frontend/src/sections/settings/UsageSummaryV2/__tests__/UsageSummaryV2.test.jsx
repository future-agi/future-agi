import { describe, it, expect, vi, afterEach, beforeEach } from "vitest";
import { render, screen, userEvent, waitFor } from "src/utils/test-utils";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { enqueueSnackbar } from "notistack";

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

vi.mock("src/utils/format-number", async () => {
  const actual = await vi.importActual("src/utils/format-number");
  return {
    ...actual,
    fCurrency: (val) => `$${Number(val || 0).toFixed(2)}`,
  };
});

vi.mock("src/api/simulate-environments/runPolicy", () => ({
  runPolicyKey: ["simulation-run-policy"],
  useSimulationRunPolicy: () => ({
    isLoading: false,
    isError: false,
    data: { billing_active: true, can_edit: true, max_run_credits: null },
  }),
  useUpdateSimulationRunPolicy: () => ({
    isPending: false,
    mutate: vi.fn(),
  }),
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

vi.mock("notistack", async (importOriginal) => ({
  ...(await importOriginal()),
  enqueueSnackbar: vi.fn(),
}));

describe("UsageSummaryV2", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    mockUsageOverview(BASE_OVERVIEW);
  });

  afterEach(() => {
    vi.useRealTimers();
  });

  it("should be importable", async () => {
    const module = await import("../UsageSummaryV2");
    expect(module.default).toBeDefined();
  });

  it("shows the credit that is left, with the way to its place on Billing", async () => {
    const { default: UsageSummaryV2 } = await import("../UsageSummaryV2");
    renderWithQuery(
      <UsageSummaryV2 credits={{ available_usd: "12.500000" }} />,
    );

    const link = await screen.findByRole("link", { name: "$12.50 available" });
    expect(link).toHaveAttribute(
      "href",
      "/dashboard/settings/billing#ai-gateway-credits",
    );
    expect(screen.getByTestId("usage-credit-balance")).toHaveTextContent(
      "Credit balance: $12.50 available",
    );
  });

  it("shows a used-up credit as zero", async () => {
    const { default: UsageSummaryV2 } = await import("../UsageSummaryV2");
    renderWithQuery(
      <UsageSummaryV2 credits={{ available_usd: "0", granted_usd: "10" }} />,
    );

    expect(
      await screen.findByRole("link", { name: /^\$0(\.00)? available$/ }),
    ).toBeInTheDocument();
  });

  it.each([
    ["the balance is not known", { enabled: true, available_usd: null }],
    ["there never was any credit", { available_usd: "0", granted_usd: "0" }],
    ["the credit was not read", null],
  ])("shows no credit line when %s", async (_, credits) => {
    const { default: UsageSummaryV2 } = await import("../UsageSummaryV2");
    renderWithQuery(<UsageSummaryV2 credits={credits} />);

    expect(await screen.findByText("Usage & Billing")).toBeInTheDocument();
    expect(screen.queryByTestId("usage-credit-balance")).toBeNull();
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

      expect(await screen.findByText("Active products")).toBeInTheDocument();
      expect(screen.queryByText(/days left/i)).not.toBeInTheDocument();
      expect(screen.queryByText(/31 Oct 2025/)).not.toBeInTheDocument();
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
    expect(await screen.findByText(/May 31, 2099/)).toBeInTheDocument();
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

  it("counts one day as a day", async () => {
    vi.useFakeTimers({
      toFake: ["Date"],
      now: new Date("2026-12-30T06:00:00Z"),
    });
    mockUsageOverview({
      ...BASE_OVERVIEW,
      plan: "team",
      billing_period_start: "2026-12-01",
      billing_period_end: "2026-12-31",
    });
    const { default: UsageSummaryV2 } = await import("../UsageSummaryV2");
    renderWithQuery(<UsageSummaryV2 />);

    expect(await screen.findByText("1 day left")).toBeInTheDocument();
  });

  it("exports units in words, and no projection below what is used", async () => {
    const { buildUsageCSV } = await import("../UsageSummaryV2");
    const rows = buildUsageCSV(
      [
        ["Compute", 3.5, "vcpu_hour", 0],
        ["Memory", 2, "gib_hour", 4],
        ["Storage", 1, "gb_month", null],
        ["Models", 0, "usd", 0],
      ].map(([name, used, unit, projected]) => ({
        display_name: name,
        current_usage: used,
        display_unit: unit,
        projected_usage: projected,
        estimated_cost: 0,
      })),
      { period: "2026-12" },
    ).split("\n");

    expect(rows.slice(1)).toEqual([
      '"2026-12","Compute","3.5","vCPU-hours","","3.5","0","",""',
      '"2026-12","Memory","2","GiB-hours","","4","0","",""',
      '"2026-12","Storage","1","GB-months","","","0","",""',
      '"2026-12","Models","0","USD","","0","0","",""',
    ]);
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
      await screen.findByText(/^Your Team plan stays active until/),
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
      await screen.findByText(/^Your Boost add-on stays active until/),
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

    expect(await screen.findByText("0.1")).toBeInTheDocument();
    expect(screen.getByText(/of 50 GB free/)).toBeInTheDocument();
    expect(screen.queryByText(/0\.1 GB of 50 GB free/)).not.toBeInTheDocument();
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
          estimated_cost: 0.007,
          tier_breakdown: [
            {
              range: "First 10 vcpu_hour (included)",
              rate: "$0.00",
              usage: 10,
              cost: 0,
            },
            {
              range: "Above 10 vcpu_hour",
              rate: "$0.0014",
              usage: 5,
              cost: 0.007,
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

    expect(await screen.findByText("15 vCPU-hr")).toBeInTheDocument();
    expect(screen.getByText("~20 vCPU-hr projected")).toBeInTheDocument();
    expect(screen.getByText("15 vCPU-hr total")).toBeInTheDocument();
    expect(screen.getByText("Range (vCPU-hr)")).toBeInTheDocument();
    expect(
      screen.getByText("First 10 vCPU-hr (included)"),
    ).toBeInTheDocument();
    expect(screen.getByText("Above 10 vCPU-hr")).toBeInTheDocument();
    expect(screen.getByText("5 vCPU-hr")).toBeInTheDocument();
    expect(screen.getByText("$0/vCPU-hr")).toBeInTheDocument();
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
        estimated_cost: 0.014,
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
      total_estimated_cost: 3.024,
      total_with_platform: 3.024,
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
  it("renders human-readable non-duplicated units and consistent Daily usage total", async () => {
    const { default: UsageSummaryV2 } = await import("../UsageSummaryV2");
    mockUsageOverview({
      ...BASE_OVERVIEW,
      dimensions: [
        {
          key: "sandbox_vcpu_hours",
          display_name: "Sandbox Compute",
          display_unit: "vcpu_hour",
          current_usage: 0,
          projected_usage: 0,
          free_allowance: 10,
          estimated_cost: 0,
          tier_breakdown: [
            { range: "Above 10 vcpu_hour", rate: "$0.05", cost: 0 },
          ],
        },
        {
          key: "observe_ingest_gb",
          display_name: "Observe Trace Ingest",
          display_unit: "GB",
          current_usage: 0,
          projected_usage: 0,
          free_allowance: 1,
          estimated_cost: 0,
          tier_breakdown: [],
        },
        {
          key: "mcp_tool_calls",
          display_name: "MCP Tool Calls",
          display_unit: "calls",
          current_usage: 1,
          projected_usage: 1,
          free_allowance: 0,
          estimated_cost: 0,
          tier_breakdown: [],
        },
      ],
    });

    renderWithQuery(<UsageSummaryV2 />);

    expect(await screen.findByText(/of 10 vCPU-hr free/)).toBeInTheDocument();
    expect(screen.getByText(/of 1 GB free/)).toBeInTheDocument();
    expect(screen.getByText("1 call")).toBeInTheDocument();
    expect(screen.getByText("0 vCPU-hr total")).toBeInTheDocument();
    expect(screen.getByText("Above 10 vCPU-hr")).toBeInTheDocument();
    expect(screen.queryByText(/vcpu_hour/)).not.toBeInTheDocument();
  });

  it("assigns fitting icons to current dimensions and uses primary contrast tokens for selected chips", async () => {
    const { default: UsageSummaryV2, DIMENSION_CONFIG } = await import(
      "../UsageSummaryV2"
    );
    mockUsageOverview({
      ...BASE_OVERVIEW,
      dimensions: [
        {
          key: "sandbox_vcpu_hours",
          display_name: "Sandbox vCPU",
          display_unit: "vCPU-hours",
          current_usage: 2,
          projected_usage: 2,
          free_allowance: 10,
          estimated_cost: 0,
          tier_breakdown: [],
        },
        {
          key: "eval_runs",
          display_name: "Eval Runs",
          display_unit: "runs",
          current_usage: 5,
          projected_usage: 5,
          free_allowance: 100,
          estimated_cost: 0,
          tier_breakdown: [],
        },
        {
          key: "mcp_tool_calls",
          display_name: "MCP Tool Calls",
          display_unit: "calls",
          current_usage: 3,
          projected_usage: 3,
          free_allowance: 100,
          estimated_cost: 0,
          tier_breakdown: [],
        },
      ],
    });

    renderWithQuery(<UsageSummaryV2 />);

    const sandboxChip = await screen.findByTestId(
      "dimension-chip-sandbox_vcpu_hours",
    );
    const evalChip = screen.getByTestId("dimension-chip-eval_runs");
    const mcpChip = screen.getByTestId("dimension-chip-mcp_tool_calls");

    expect(sandboxChip).toHaveAttribute("data-icon", "solar:cpu-linear");
    expect(evalChip).toHaveAttribute("data-icon", "solar:check-circle-linear");
    expect(mcpChip).toHaveAttribute("data-icon", "solar:plug-circle-linear");
    expect(DIMENSION_CONFIG.protect_ai_checks.icon).toBe(
      "solar:shield-check-linear",
    );
    expect(DIMENSION_CONFIG.observe_ingest_gb.icon).toBe(
      "solar:chart-2-linear",
    );

    // Selected chip uses filled variant and switches cleanly when another product is clicked.
    expect(sandboxChip.className).toContain("MuiChip-filled");
    await userEvent.click(evalChip);
    expect(evalChip.className).toContain("MuiChip-filled");
    expect(sandboxChip.className).toContain("MuiChip-outlined");
  });

  it("formats billing period naturally, labels current range This month, preserves unsaved input during range switch, and shows Refresh feedback", async () => {
    // The range is counted back from today, and a period that has ended is not
    // shown, so the page is read within December.
    vi.useFakeTimers({ toFake: ["Date"], now: new Date("2026-12-15T12:00:00") });
    const { default: UsageSummaryV2, formatBillingPeriodRange } = await import(
      "../UsageSummaryV2"
    );

    expect(formatBillingPeriodRange("2026-12-01", "2026-12-31")).toBe(
      "Dec 1 – 31, 2026",
    );
    expect(formatBillingPeriodRange("2026-10-01", "2026-12-31")).toBe(
      "Oct 1 – Dec 31, 2026",
    );
    expect(formatBillingPeriodRange("2025-12-01", "2026-01-31")).toBe(
      "Dec 1, 2025 – Jan 31, 2026",
    );

    let resolveRangeSwitch;
    let shouldFailRefresh = false;

    mockGet.mockImplementation((url, config) => {
      if (url === "/usage/v2/usage-overview/") {
        if (shouldFailRefresh) {
          return Promise.reject(new Error("Network unavailable"));
        }
        if (config?.params?.period_end) {
          return new Promise((resolve) => {
            resolveRangeSwitch = () =>
              resolve({
                data: {
                  result: {
                    ...BASE_OVERVIEW,
                    billing_period_start: "2026-10-01",
                    billing_period_end: "2026-12-31",
                    total_estimated_cost: 42,
                    total_with_platform: 42,
                  },
                },
              });
          });
        }
        return Promise.resolve({
          data: {
            result: {
              ...BASE_OVERVIEW,
              billing_period_start: "2026-12-01",
              billing_period_end: "2026-12-31",
            },
          },
        });
      }
      if (url === "/usage/v2/notifications/") {
        return Promise.resolve({ data: { result: { banners: [] } } });
      }
      return Promise.resolve({ data: { result: {} } });
    });

    renderWithQuery(<UsageSummaryV2 />);

    expect(await screen.findByText("Dec 1 – 31, 2026")).toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: "This month" }),
    ).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "MTD" })).not.toBeInTheDocument();

    // Type an unsaved value in SimulationRunLimitCard before switching ranges.
    const creditInput = await screen.findByTestId(
      "run-policy-max-credits-input",
    );
    await userEvent.type(creditInput, "250");
    expect(creditInput).toHaveValue("250");

    // Switch to 3M while the request is still in flight: page must NOT blank or lose input.
    await userEvent.click(screen.getByRole("button", { name: "3M" }));
    expect(screen.getByText("Usage & Billing")).toBeInTheDocument();
    expect(screen.getByText("Oct 1 – Dec 31, 2026")).not.toBeVisible();
    expect(screen.queryByText("Updated just now")).not.toBeInTheDocument();
    expect(screen.getByTestId("run-policy-max-credits-input")).toHaveValue(
      "250",
    );

    // Resolve 3M fetch and verify updated dates + preserved input.
    resolveRangeSwitch();
    await waitFor(() =>
      expect(screen.getByText("Oct 1 – Dec 31, 2026")).toBeVisible(),
    );
    expect(await screen.findByText("Updated just now")).toBeInTheDocument();
    expect(screen.getByTestId("run-policy-max-credits-input")).toHaveValue(
      "250",
    );

    // Switch back to This month and test Refresh success -> "Updated just now".
    await userEvent.click(screen.getByRole("button", { name: "This month" }));
    expect(await screen.findByText("Dec 1 – 31, 2026")).toBeInTheDocument();

    const refreshBtn = screen.getByRole("button", {
      name: "Refresh usage data",
    });
    await userEvent.click(refreshBtn);
    expect(await screen.findByText("Updated just now")).toBeInTheDocument();

    shouldFailRefresh = true;
    await userEvent.click(refreshBtn);
    await waitFor(() =>
      expect(enqueueSnackbar).toHaveBeenCalledWith(
        "Couldn't refresh the usage data. Try again.",
        { variant: "error" },
      ),
    );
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
      expect(screen.getByText("0 to 10,000,000 tokens")).toBeInTheDocument();
      expect(screen.getByText("5.0K tokens")).toBeInTheDocument();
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

  it("derives full multi-month billing period end and scales CSV export for 3M/6M/12M", async () => {
    const {
      default: UsageSummaryV2,
      resolveEffectiveBillingPeriodEnd,
      buildUsageCSV,
      buildUsageCSVFilename,
      formatBillingPeriodRange,
    } = await import("../UsageSummaryV2");

    // Helper unit assertions: when API returns only the start month's end date,
    // extend to the last calendar day of period_end (including leap years).
    expect(resolveEffectiveBillingPeriodEnd("2026-10-31", "2026-12")).toBe(
      "2026-12-31",
    );
    expect(resolveEffectiveBillingPeriodEnd("2026-01-31", "2026-12")).toBe(
      "2026-12-31",
    );
    expect(resolveEffectiveBillingPeriodEnd("2024-01-31", "2024-02")).toBe(
      "2024-02-29",
    );
    expect(resolveEffectiveBillingPeriodEnd("2026-12-31", undefined)).toBe(
      "2026-12-31",
    );
    expect(resolveEffectiveBillingPeriodEnd("2026-12-31", "2026-12")).toBe(
      "2026-12-31",
    );

    // CSV filename reflects multi-month ranges while preserving single-month naming.
    expect(buildUsageCSVFilename("2026-12", undefined)).toBe(
      "usage-2026-12.csv",
    );
    expect(buildUsageCSVFilename("2026-10", "2026-12")).toBe(
      "usage-2026-10-to-2026-12.csv",
    );
    expect(buildUsageCSVFilename("2026-01", "2026-12")).toBe(
      "usage-2026-01-to-2026-12.csv",
    );

    // CSV rows include Period column and scale Free Allowance by periodMonthCount,
    // making 3M and 12M exports distinct even when usage is zero.
    const sampleDims = [
      {
        display_name: "Simulations",
        current_usage: 0,
        display_unit: "runs",
        free_allowance: 10,
        projected_usage: 0,
        estimated_cost: 0,
      },
    ];
    const csv3m = buildUsageCSV(sampleDims, {
      period: "2026-10",
      periodEnd: "2026-12",
      periodMonthCount: 3,
      billingPeriodStart: "2026-10-01",
      billingPeriodEnd: "2026-12-31",
    });
    const csv12m = buildUsageCSV(sampleDims, {
      period: "2026-01",
      periodEnd: "2026-12",
      periodMonthCount: 12,
      billingPeriodStart: "2026-01-01",
      billingPeriodEnd: "2026-12-31",
    });
    expect(csv3m).not.toBe(csv12m);
    expect(csv3m).toContain(
      '"Period","Dimension","Current Usage","Unit","Free Allowance","Projected","Estimated Cost","Group","Shared Allowance"',
    );
    expect(csv3m).toContain(
      '"2026-10-01 to 2026-12-31","Simulations","0","runs","30","0","0"',
    );
    expect(csv12m).toContain(
      '"2026-01-01 to 2026-12-31","Simulations","0","runs","120","0","0"',
    );

    // Rendered component test: when API returns only start-month billing_period_end
    // on 3M, UI still renders the full 3M range and non-zero days remaining.
    const now = new Date();
    const curYear = now.getFullYear();
    const curMonth = now.getMonth() + 1;
    const endYYYYMM = `${curYear}-${String(curMonth).padStart(2, "0")}`;
    const startDate = new Date(curYear, now.getMonth() - 2, 1);
    const startYear = startDate.getFullYear();
    const startMonth = startDate.getMonth() + 1;
    const startLastDay = new Date(startYear, startMonth, 0).getDate();
    const startFirstIso = `${startYear}-${String(startMonth).padStart(2, "0")}-01`;
    const startLastIso = `${startYear}-${String(startMonth).padStart(2, "0")}-${String(startLastDay).padStart(2, "0")}`;
    const expectedEndIso = resolveEffectiveBillingPeriodEnd(
      startLastIso,
      endYYYYMM,
    );
    const expectedRangeText = formatBillingPeriodRange(
      startFirstIso,
      expectedEndIso,
    );

    mockGet.mockImplementation((url, config) => {
      if (url === "/usage/v2/usage-overview/") {
        if (config?.params?.period_end) {
          return Promise.resolve({
            data: {
              result: {
                ...BASE_OVERVIEW,
                plan: "payg",
                plan_display_name: "Pay-as-you-go",
                period: config.params.period,
                billing_period_start: startFirstIso,
                billing_period_end: startLastIso,
              },
            },
          });
        }
        return Promise.resolve({
          data: {
            result: {
              ...BASE_OVERVIEW,
              plan: "payg",
              plan_display_name: "Pay-as-you-go",
            },
          },
        });
      }
      return Promise.resolve({
        data: { result: { banners: [], series: [], workspaces: [] } },
      });
    });

    renderWithQuery(<UsageSummaryV2 />);
    await userEvent.click(await screen.findByRole("button", { name: "3M" }));

    expect(await screen.findByText(expectedRangeText)).toBeInTheDocument();
  });
});
