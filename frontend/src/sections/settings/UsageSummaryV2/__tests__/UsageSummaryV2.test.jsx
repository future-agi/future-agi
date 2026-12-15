import React from "react";
import { describe, it, expect, vi, beforeEach } from "vitest";
import { render, screen, userEvent, within } from "src/utils/test-utils";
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
    stripe: {
      getBillingDetails: "/usage/get-billing-details/",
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

const TEAM_OVERVIEW = {
  ...BASE_OVERVIEW,
  plan: "team",
  plan_display_name: "Team",
  billing_period_start: "2099-12-01",
  billing_period_end: "2099-12-31",
  platform_fee: 0,
  total_with_platform: 41,
  total_estimated_cost: 41,
};

const TRACING = {
  key: "tracing_events",
  display_name: "Tracing Events",
  display_unit: "events",
  current_usage: 700,
  current_usage_raw: 700,
  free_allowance: 10000,
  projected_usage: 700,
  estimated_cost: 0,
  tier_breakdown: [{ range: "0 to 10,000 events", rate: "$0.00", cost: 0 }],
};

function emptyOtherGets(url) {
  if (url === "/usage/v2/notifications/") {
    return Promise.resolve({ data: { result: { banners: [] } } });
  }
  if (url === "/usage/v2/usage-time-series/") {
    return Promise.resolve({ data: { result: { series: [] } } });
  }
  if (url === "/usage/v2/usage-workspace-breakdown/") {
    return Promise.resolve({ data: { result: { workspaces: [] } } });
  }
  return Promise.resolve({ data: { result: {} } });
}

function mockApi({ overview, billing = {}, workspaces = {} } = {}) {
  mockGet.mockImplementation((url, config) => {
    if (url === "/usage/v2/usage-overview/") {
      return Promise.resolve({ data: { result: overview } });
    }
    if (url === "/usage/v2/notifications/") {
      return Promise.resolve({ data: { result: { banners: [] } } });
    }
    if (url === "/usage/get-billing-details/") {
      return Promise.resolve({ data: { result: billing } });
    }
    if (url === "/usage/v2/usage-workspace-breakdown/") {
      const rows = workspaces[config?.params?.dimension] || [];
      return Promise.resolve({ data: { result: { workspaces: rows } } });
    }
    return Promise.resolve({ data: { result: {} } });
  });
}

async function renderUsage(props) {
  const { default: UsageSummaryV2 } = await import("../UsageSummaryV2");
  return renderWithQuery(<UsageSummaryV2 {...props} />);
}

const findTitle = () =>
  screen.findByRole("heading", { level: 1, name: "Usage" });

describe("UsageSummaryV2", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    mockApi({ overview: BASE_OVERVIEW });
  });

  it("should be importable", async () => {
    const module = await import("../UsageSummaryV2");
    expect(module.default).toBeDefined();
  });

  it("says No usage data when there is none", async () => {
    await renderUsage();

    expect(await screen.findByText("No usage data")).toBeInTheDocument();
    expect(screen.queryByText(/No usage data yet/)).toBeNull();
  });

  it("titles the page Usage and shows no countdown for the lifetime free plan", async () => {
    await renderUsage();

    expect(await findTitle()).toBeInTheDocument();
    expect(screen.getByText("Developer plan")).toBeInTheDocument();
    expect(screen.queryByText("Usage & Billing")).not.toBeInTheDocument();
    expect(screen.queryByText(/days left/i)).not.toBeInTheDocument();
  });

  it("says the cycle dates, days left and plan in the subtitle, and nothing else", async () => {
    mockApi({ overview: TEAM_OVERVIEW });
    await renderUsage();

    await findTitle();
    expect(
      screen.getByText(/^Dec 1–31 · \d+ days left · Team plan$/),
    ).toBeInTheDocument();
    expect(screen.queryByText(/\$0\s*\/\s*seat/)).not.toBeInTheDocument();
    expect(screen.queryByText(/Unified V2 pillars/)).not.toBeInTheDocument();
    expect(screen.queryByText(/\/mo min/)).not.toBeInTheDocument();
  });

  it("keeps pricing notes out of the plan name in the subtitle", async () => {
    mockApi({
      overview: { ...TEAM_OVERVIEW, plan_display_name: "Team ($29/mo min)" },
    });
    await renderUsage();

    await findTitle();
    expect(screen.getByText(/· Team plan$/)).toBeInTheDocument();
    expect(screen.queryByText(/\$29/)).not.toBeInTheDocument();
  });

  it("has a period dropdown and Export CSV, and no refresh button", async () => {
    await renderUsage();

    await findTitle();
    expect(screen.getByRole("combobox", { name: "Period" })).toHaveTextContent(
      "This cycle",
    );
    expect(
      screen.getByRole("button", { name: "Export CSV" }),
    ).toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: /refresh/i }),
    ).not.toBeInTheDocument();
  });

  it("shows no vanity tiles, gateway markup card or simulation limit", async () => {
    mockApi({ overview: TEAM_OVERVIEW });
    await renderUsage();

    await findTitle();
    expect(screen.queryByText(/savings/i)).not.toBeInTheDocument();
    expect(screen.queryByText(/Direct model spend/)).not.toBeInTheDocument();
    expect(screen.queryByText(/markup/i)).not.toBeInTheDocument();
    expect(screen.queryByText(/Simulation limits/)).not.toBeInTheDocument();
    expect(screen.queryByText(/Max credits per run/)).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Cumulative" })).toBeNull();
    expect(screen.queryByText(/per-dimension/)).not.toBeInTheDocument();
  });

  it("shows spend this cycle with no limit bar and no invented $87 when no limit is set", async () => {
    mockApi({ overview: TEAM_OVERVIEW, billing: {} });
    await renderUsage();

    const spend = await screen.findByTestId("usage-spend");
    expect(within(spend).getByText("Spend this cycle")).toBeInTheDocument();
    expect(within(spend).getByText("$41.00")).toBeInTheDocument();
    expect(
      await within(spend).findByText("No spend limit set"),
    ).toBeInTheDocument();
    expect(screen.queryByText(/\$87/)).not.toBeInTheDocument();
    expect(screen.queryByText(/spend limit$/)).not.toBeInTheDocument();
    expect(screen.queryByRole("progressbar")).not.toBeInTheDocument();
  });

  it("shows the real spend limit as a thin bar with an Edit limit link to Billing", async () => {
    mockApi({ overview: TEAM_OVERVIEW, billing: { hard_cap_usd: 200 } });
    await renderUsage();

    expect(
      await screen.findByText("$41.00 of $200.00 spend limit"),
    ).toBeInTheDocument();
    expect(screen.getByRole("progressbar")).toHaveAttribute(
      "aria-valuenow",
      "21",
    );
    expect(screen.getByRole("link", { name: "Edit limit" })).toHaveAttribute(
      "href",
      "/dashboard/settings/billing",
    );
  });

  it("projects cycle spend from billable usage", async () => {
    mockApi({
      overview: {
        ...TEAM_OVERVIEW,
        total_with_platform: 13.6,
        total_estimated_cost: 13.6,
        dimensions: [
          {
            key: "observe_ingestion",
            display_name: "Observe & Gateway Logs",
            display_unit: "GB",
            current_usage: 14.6,
            current_usage_raw: 14.6,
            free_allowance: 1,
            projected_usage: 28.2,
            estimated_cost: 13.6,
            tier_breakdown: [],
          },
        ],
      },
    });
    await renderUsage();

    expect(
      await screen.findByText("Projected $27.20 by Dec 31"),
    ).toBeInTheDocument();
  });

  it("shows the credit balance with Add credits only when the page is given one", async () => {
    await renderUsage({ credits: { enabled: true, available_usd: 42.5 } });

    const block = await screen.findByTestId("usage-credit-balance");
    expect(within(block).getByText("Credit balance")).toBeInTheDocument();
    expect(within(block).getByText("$42.50")).toBeInTheDocument();
    expect(
      within(block).getByRole("link", { name: "Add credits" }),
    ).toHaveAttribute("href", "/dashboard/settings/billing#ai-gateway-credits");
  });

  it("omits the credit balance when there is none to show", async () => {
    await renderUsage({ credits: null });

    await findTitle();
    expect(screen.queryByText("Credit balance")).not.toBeInTheDocument();
    expect(screen.queryByText("Add credits")).not.toBeInTheDocument();
  });

  it("omits the credit balance when the ledger sends no amount", async () => {
    await renderUsage({ credits: { enabled: true } });

    await findTitle();
    expect(screen.queryByText("Credit balance")).not.toBeInTheDocument();
  });

  it("shows exact discrete usage and billable amount on dimension rows", async () => {
    mockApi({
      overview: {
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
      },
    });

    await renderUsage();

    expect(await screen.findByText("30,531 events")).toBeInTheDocument();
    expect(
      screen.getByText(
        (content) =>
          content.includes("10,000 free") && content.includes("20,531 billed"),
      ),
    ).toBeInTheDocument();
    // The tier table ("How this was billed") stays; rate chips and
    // Metered/Included badges are gone.
    expect(screen.getByText("Above 10,000 events")).toBeInTheDocument();
    expect(screen.queryByText("Metered")).not.toBeInTheDocument();
    expect(screen.queryByText("Included")).not.toBeInTheDocument();
    expect(screen.queryByText("$1.00/GB")).not.toBeInTheDocument();
  });

  it("rounds projected usage for all discrete units", async () => {
    mockApi({
      overview: {
        ...BASE_OVERVIEW,
        dimensions: [
          { ...TRACING, projected_usage: 704.4 },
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
      },
    });

    await renderUsage();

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
    mockApi({
      overview: {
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
      },
    });

    await renderUsage();

    expect(await screen.findByText("0.1 GB")).toBeInTheDocument();
    expect(screen.queryByText(/91\.6M GB/)).not.toBeInTheDocument();
  });

  it("scales the free allowance with the selected period", async () => {
    mockApi({ overview: { ...BASE_OVERVIEW, dimensions: [TRACING] } });
    await renderUsage();

    expect(
      await screen.findByText("of 10,000 events free"),
    ).toBeInTheDocument();

    for (const [label, free] of [
      ["Last 3 months", "30,000"],
      ["Last 6 months", "60,000"],
      ["Last 12 months", "120,000"],
    ]) {
      await userEvent.click(screen.getByRole("combobox", { name: "Period" }));
      await userEvent.click(await screen.findByRole("option", { name: label }));
      expect(
        await screen.findByText(`of ${free} events free`),
      ).toBeInTheDocument();
    }
  });

  it("relabels spend and drops the limit bar outside the current cycle", async () => {
    mockApi({ overview: TEAM_OVERVIEW, billing: { hard_cap_usd: 200 } });
    await renderUsage();

    expect(
      await screen.findByText("$41.00 of $200.00 spend limit"),
    ).toBeInTheDocument();
    await userEvent.click(screen.getByRole("combobox", { name: "Period" }));
    await userEvent.click(
      await screen.findByRole("option", { name: "Last 3 months" }),
    );
    expect(await screen.findByText("Spend, last 3 months")).toBeInTheDocument();
    expect(screen.queryByText(/spend limit/)).not.toBeInTheDocument();
    expect(screen.queryByRole("progressbar")).not.toBeInTheDocument();
  });

  it("groups items by product with cost and share, and expands a group", async () => {
    mockApi({
      overview: {
        ...TEAM_OVERVIEW,
        platform_fee: 0,
        total_with_platform: 40,
        total_estimated_cost: 40,
        dimensions: [
          {
            key: "sandbox_compute",
            display_name: "Sandboxes & Deployments",
            display_unit: "vCPU-h",
            current_usage: 600,
            free_allowance: 0,
            projected_usage: 600,
            estimated_cost: 30,
            tier_breakdown: [],
          },
          {
            key: "ai_credits",
            display_name: "AI Credits",
            display_unit: "credits",
            current_usage: 10,
            free_allowance: 0,
            projected_usage: 10,
            estimated_cost: 10,
            tier_breakdown: [],
          },
          {
            key: "living_memory",
            display_name: "Living Memory",
            display_unit: "GB",
            current_usage: 0,
            free_allowance: 0,
            projected_usage: 0,
            estimated_cost: 0,
            tier_breakdown: [],
          },
        ],
      },
    });
    await renderUsage();

    const table = await screen.findByTestId("usage-breakdown-table");
    const header = within(table).getAllByRole("columnheader");
    expect(header.map((th) => th.textContent)).toEqual([
      "Product",
      "Usage",
      "Cost",
      "% of total",
    ]);

    const models = screen.getByTestId("usage-group-models");
    expect(within(models).getByText("Models & AI Gateway")).toBeInTheDocument();
    expect(within(models).getByText("$10.00")).toBeInTheDocument();
    expect(within(models).getByText("25%")).toBeInTheDocument();

    const sandboxes = screen.getByTestId("usage-group-sandboxes");
    expect(within(sandboxes).getByText("$30.00")).toBeInTheDocument();
    expect(within(sandboxes).getByText("75%")).toBeInTheDocument();

    // Storage & Memory has no usage or cost, so it is left out.
    expect(screen.queryByTestId("usage-group-storage")).not.toBeInTheDocument();

    // The group's items stay mounted while it is closed.
    expect(screen.getByTestId("metering-row-ai_credits")).toBeInTheDocument();
    const toggle = within(models).getByRole("button", {
      name: "Show Models & AI Gateway details",
    });
    expect(toggle).toHaveAttribute("aria-expanded", "false");
    await userEvent.click(toggle);
    expect(
      within(models).getByRole("button", {
        name: "Hide Models & AI Gateway details",
      }),
    ).toHaveAttribute("aria-expanded", "true");
  });

  it("reconciles the table to the headline total even without platform_fee", async () => {
    mockApi({
      overview: {
        ...TEAM_OVERVIEW,
        platform_fee: undefined,
        total_with_platform: 29,
        total_estimated_cost: 0.76,
        dimensions: [{ ...TRACING, estimated_cost: 0.76 }],
      },
    });
    await renderUsage();

    const fees = (await screen.findByText("Plan & add-on fees")).closest("tr");
    expect(within(fees).getByText("$28.24")).toBeInTheDocument();
  });

  it("adds plan fees as their own row so shares add up to the total", async () => {
    mockApi({
      overview: {
        ...TEAM_OVERVIEW,
        platform_fee: 30,
        total_with_platform: 40,
        total_estimated_cost: 10,
        dimensions: [
          {
            key: "ai_credits",
            display_name: "AI Credits",
            display_unit: "credits",
            current_usage: 10,
            free_allowance: 0,
            projected_usage: 10,
            estimated_cost: 10,
            tier_breakdown: [],
          },
        ],
      },
    });
    await renderUsage();

    const fees = (await screen.findByText("Plan & add-on fees")).closest("tr");
    expect(within(fees).getByText("$30.00")).toBeInTheDocument();
    expect(within(fees).getByText("75%")).toBeInTheDocument();
    expect(
      within(screen.getByTestId("usage-group-models")).getByText("25%"),
    ).toBeInTheDocument();
  });

  it("groups spend by workspace when Workspace is chosen", async () => {
    mockApi({
      overview: {
        ...TEAM_OVERVIEW,
        total_with_platform: 100,
        total_estimated_cost: 100,
        dimensions: [
          {
            key: "observe_ingestion",
            display_name: "Observe & Gateway Logs",
            display_unit: "GB",
            current_usage: 100,
            free_allowance: 0,
            projected_usage: 100,
            estimated_cost: 100,
            tier_breakdown: [],
          },
        ],
      },
      workspaces: {
        observe_ingestion: [
          { workspace_id: "w1", workspace_name: "Production", usage: 75 },
          { workspace_id: "w2", workspace_name: "Staging", usage: 25 },
        ],
      },
    });
    await renderUsage();

    await screen.findByTestId("usage-breakdown-table");
    await userEvent.click(screen.getByRole("button", { name: "Workspace" }));

    const table = await screen.findByTestId("workspace-spend-attribution");
    const production = (await within(table).findByText("Production")).closest(
      "tr",
    );
    expect(within(production).getByText("$75.00")).toBeInTheDocument();
    expect(within(production).getByText("75%")).toBeInTheDocument();
    expect(
      screen.queryByTestId("usage-breakdown-table"),
    ).not.toBeInTheDocument();
  });
});

describe("UsageSummaryV2 when /usage/v2 fails", () => {
  beforeEach(() => vi.clearAllMocks());

  it("shows Usage couldn't be loaded with Retry, and no $0 or 0 of 0 defaults", async () => {
    let calls = 0;
    let fail = true;
    mockGet.mockImplementation((url) => {
      if (url === "/usage/v2/usage-overview/") {
        calls += 1;
        return fail
          ? Promise.reject(
              Object.assign(new Error("Not found"), { statusCode: 404 }),
            )
          : Promise.resolve({ data: { result: BASE_OVERVIEW } });
      }
      return Promise.reject(new Error("Not found"));
    });

    await renderUsage();

    expect(
      await screen.findByText("Usage couldn't be loaded"),
    ).toBeInTheDocument();
    expect(
      screen.queryByRole("heading", { level: 1, name: "Usage" }),
    ).not.toBeInTheDocument();
    expect(screen.queryByText("$0.00")).not.toBeInTheDocument();
    expect(screen.queryByText(/0 of 0/)).not.toBeInTheDocument();
    expect(screen.queryByText(/Free/)).not.toBeInTheDocument();

    const before = calls;
    fail = false;
    await userEvent.click(screen.getByRole("button", { name: "Retry" }));
    expect(await findTitle()).toBeInTheDocument();
    expect(calls).toBe(before + 1);
    expect(
      screen.queryByText("Usage couldn't be loaded"),
    ).not.toBeInTheDocument();
  });

  it("renders server-authoritative projected_total_usd, plural addon_fees_usd, and Plan & add-on fees row without hardcoded client math", async () => {
    mockGet.mockImplementation((url) => {
      if (url === "/usage/v2/usage-overview/") {
        return Promise.resolve({
          data: {
            result: {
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
            },
          },
        });
      }
      return emptyOtherGets(url);
    });

    await renderUsage();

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
    mockGet.mockImplementation((url) => {
      if (url === "/usage/v2/usage-overview/") {
        return Promise.resolve({
          data: {
            result: {
              ...BASE_OVERVIEW,
              plan: "",
              total_with_platform: undefined,
            },
          },
        });
      }
      return emptyOtherGets(url);
    });
    await renderUsage();
    expect((await screen.findAllByText("—")).length).toBeGreaterThan(0);
    expect(screen.queryByText(/Developer/)).not.toBeInTheDocument();
  });

  it("opens the tier breakdown by default for a meter that billed", async () => {
    mockGet.mockImplementation((url) => {
      if (url === "/usage/v2/usage-overview/") {
        return Promise.resolve({
          data: {
            result: {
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
            },
          },
        });
      }
      return emptyOtherGets(url);
    });
    const user = userEvent.setup();
    await renderUsage();
    await user.click(
      await screen.findByRole("button", { name: /Show Observe & Evaluations details/i }),
    );
    expect(screen.getByText("1 to 26 GB")).toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: /How this was billed/i }),
    ).toHaveAttribute("aria-expanded", "true");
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
      return emptyOtherGets(url);
    });

    const user = userEvent.setup();
    await renderUsage();
    await user.click(
      await screen.findByRole("button", { name: /Show Observe & Evaluations details/i }),
    );
    expect(screen.getByText("Observe Trace Ingest")).toBeInTheDocument();
    expect(screen.getByText("1 to 26 GB")).toBeInTheDocument();
    expect(screen.queryByText(/Developer/)).not.toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: /How this was billed/i }),
    ).toHaveAttribute("aria-expanded", "true");
  });
});

describe("UsageSummaryV2 loading placeholder at phone width", () => {
  beforeEach(() => vi.clearAllMocks());

  it("wraps its header columns and caps each bar at its column", async () => {
    mockGet.mockImplementation(() => new Promise(() => {}));
    const { container } = await renderUsage();

    const firstBar = container.querySelector(".MuiSkeleton-root");
    expect(firstBar).not.toBeNull();
    const header = firstBar.parentElement.parentElement;
    expect(getComputedStyle(header).flexWrap).toBe("wrap");

    const columns = Array.from(header.children);
    expect(columns).toHaveLength(2);
    const bars = header.querySelectorAll(".MuiSkeleton-root");
    expect(bars).toHaveLength(4);
    for (const column of columns) {
      expect(getComputedStyle(column).maxWidth).toBe("100%");
    }
    for (const bar of bars) {
      expect(getComputedStyle(bar).maxWidth).toBe("100%");
    }
  });


});
