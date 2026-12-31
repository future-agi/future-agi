import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, render, screen, within } from "src/utils/test-utils";
import UsageSummaryV2, { buildUsageCSV } from "../UsageSummaryV2";
import { CATALOG_DIMENSIONS, catalogMeter } from "./price-catalog.fixture";

const mocks = vi.hoisted(() => ({ get: vi.fn() }));
const auth = vi.hoisted(() => ({ user: { organization_role: "Owner" } }));
vi.mock("src/utils/axios", async (importOriginal) => ({
  ...(await importOriginal()),
  default: { get: (...args) => mocks.get(...args) },
}));
vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => auth,
  useSafeAuthContext: () => auth,
}));
vi.mock("src/auth/hooks/use-auth-context", () => ({
  useAuthContext: () => auth,
  useSafeAuthContext: () => auth,
}));
vi.mock("react-apexcharts", () => ({ default: () => null }));
vi.mock("../SimulationRunLimitCard", () => ({ default: () => null }));

const TEAM = {
  plan: "team",
  plan_display_name: "Team",
  is_pricing_v2: true,
  period: "2026-12",
  billing_period_start: "2026-12-01",
  billing_period_end: "2026-12-31",
  plan_minimum_usd: 29,
  unconsumed_minimum_usd: 25.7,
  platform_fee: 25.7,
  eligible_usage_usd: 3.3,
  passthrough_usage_usd: 4.2,
  credits_applied: 0,
  total_estimated_cost: 7.5,
  total_with_platform: 33.2,
  projected_total_usd: 40,
  dimensions: [],
};
const RETIRED = new Set([
  "tracing_events",
  "voice_sim_minutes",
  "sandbox_minutes",
]);
// Every priced meter without use, as the server sends them.
const allMeters = (used = {}) =>
  CATALOG_DIMENSIONS.map(([id]) => id)
    .filter((id) => !RETIRED.has(id))
    .map((id) => catalogMeter(id, used[id]));

let month;
let range;
beforeEach(() => {
  auth.user = { organization_role: "Owner" };
  vi.useFakeTimers({ toFake: ["Date"], now: new Date("2026-12-15T12:00:00") });
  month = TEAM;
  range = TEAM;
  mocks.get.mockReset();
  mocks.get.mockImplementation(async (url, config) => ({
    data: {
      result: url.includes("usage-overview")
        ? config?.params?.period_end
          ? range
          : month
        : {},
    },
  }));
});
afterEach(() => vi.useRealTimers());

const show = (props) =>
  render(
    <QueryClientProvider
      client={
        new QueryClient({ defaultOptions: { queries: { retry: false } } })
      }
    >
      <UsageSummaryV2 {...props} />
    </QueryClientProvider>,
  );
const threeMonths = async () => {
  await screen.findByText("Current period total");
  fireEvent.click(screen.getByRole("button", { name: "3M" }));
};

describe("the total of the period", () => {
  it("hides custom contract totals from a non-admin member", async () => {
    auth.user = { organization_role: "Member" };
    month = {
      ...TEAM,
      plan: "enterprise",
      plan_display_name: "Enterprise",
      total_estimated_cost: 47.72,
      total_with_platform: 5037.72,
      projected_total_usd: 5041.01,
      platform_fee: 5000,
      eligible_usage_usd: 22.72,
      passthrough_usage_usd: 25,
      custom_contract: {
        active: true,
        contract_price_usd: 5000,
        price_in_total_usd: 5000,
      },
      is_billing_admin: false,
    };
    show();
    expect(
      await screen.findByTestId("contract-billing-admin-note"),
    ).toHaveTextContent("Contract billing totals visible to billing admins only");
    expect(document.body.textContent).not.toContain("$5,000.00");
    expect(document.body.textContent).not.toContain("Includes $5,000.00");
  });

  it("is written to the cent, with no word of tax or of a plan minimum", async () => {
    month = { ...TEAM, free_tier_savings_usd: 80.08000000000001 };
    show();
    expect(await screen.findByText("$80.08")).toBeInTheDocument();
    expect(screen.getAllByText("$33.20")).toHaveLength(2);
    expect(screen.getByTestId("statement-total-due")).toHaveTextContent(
      "Estimated current period total$33.20",
    );
    expect(document.body.textContent).not.toMatch(
      /before tax|plan minimum|eligible usage|\.\d{3,}/i,
    );
  });

  it("says each fee once under the total", async () => {
    month = {
      ...TEAM,
      plan: "business",
      plan_minimum_usd: 150,
      unconsumed_minimum_usd: 50,
      addon_fees_usd: 250,
      platform_fee: 300,
      eligible_usage_usd: 100,
      passthrough_usage_usd: 0,
      total_with_platform: 400,
      addons: [
        {
          key: "security_pack",
          display_name: "Security Pack",
          monthly_usd: 250,
        },
      ],
    };
    show();
    expect(await screen.findByTestId("usage-platform-fee")).toHaveTextContent(
      "Includes $50.00 left of your $150.00 monthly commitment",
    );
    expect(screen.getByTestId("usage-addon-fee")).toHaveTextContent(
      "Includes $250.00 add-on fees",
    );
    expect(document.body.textContent).not.toContain("$300");
    // The statement holds the same lines, so they are not listed twice.
    expect(screen.queryByTestId("usage-plan-and-addon-fees-row")).toBeNull();
  });

  it.each([
    [
      false,
      { date: "2027-01-01", amount_usd: 312 },
      "Your first yearly payment of $312.00 is due Jan 1, 2027",
    ],
    [false, null, null],
    [null, null, null],
  ])(
    "yearly_fee_paid %s with %o is not called paid",
    async (paid, payment, text) => {
      month = {
        ...TEAM,
        billing_interval: "annual",
        plan_minimum_usd: 26,
        yearly_fee_paid: paid,
        first_yearly_payment: payment,
      };
      show();
      await screen.findByTestId("statement-total-due");

      expect(document.body.textContent).not.toMatch(/already paid/i);
      const line = screen.queryByTestId("usage-yearly-plan");
      expect(line?.textContent ?? null).toBe(text);
    },
  );

  it("does not ask a yearly customer for a month that is paid", async () => {
    month = {
      ...TEAM,
      billing_interval: "annual",
      plan_minimum_usd: 26,
      eligible_usage_usd: 10,
      passthrough_usage_usd: 0,
      unconsumed_minimum_usd: 16,
      platform_fee: 16,
      total_with_platform: 26,
      projected_total_usd: 26,
    };
    show();
    expect(await screen.findByTestId("usage-yearly-plan")).toHaveTextContent(
      "Your yearly plan is already paid. It covers $26.00 of platform usage each month",
    );
    expect(screen.getByTestId("statement-total-due")).toHaveTextContent(
      "$0.00",
    );
    expect(screen.getByTestId("statement-total-covered")).toHaveTextContent(
      "-$10.00",
    );
    expect(screen.getByTestId("usage-projected-total")).toHaveTextContent(
      "$0.00",
    );
    expect(screen.queryByTestId("usage-platform-fee")).toBeNull();
  });
});

describe("a range of months", () => {
  it("shows only the usage where the server counted plan and credits once", async () => {
    range = {
      ...TEAM,
      eligible_usage_usd: 2400,
      total_estimated_cost: 2400,
      credits_applied: 1000,
      scoped_credits_applied_usd: 1000,
      scoped_credits: { month: "2026-12", left_in_month_usd: 0 },
      total_with_platform: 1400,
    };
    show({ credits: { enabled: true, available_usd: "50" } });
    await threeMonths();
    expect(
      await screen.findByText("Usage charges, Oct – Dec 2026"),
    ).toBeInTheDocument();
    expect(await screen.findAllByText("$2,400.00")).not.toHaveLength(0);
    expect(screen.getByText("Oct 1 – Dec 31, 2026")).toBeInTheDocument();
    expect(screen.getByTestId("usage-range-note")).toHaveTextContent(
      "Before credits. Plan, add-ons and credits are billed month by month: see your invoices",
    );
    expect(document.body.textContent).not.toMatch(/\$1,400|\$1,000|days left/);
    [
      "statement-totals",
      "usage-projected-total",
      "usage-monthly-credits",
      "usage-credit-balance",
      "usage-platform-fee",
    ].forEach((id) => expect(screen.queryByTestId(id)).toBeNull());
    expect(screen.queryByText("Days remaining")).toBeNull();
  });

  it("shows the total of the months that the server worked out one by one", async () => {
    range = {
      ...TEAM,
      is_multi_month_range: true,
      eligible_usage_usd: 30,
      passthrough_usage_usd: 0,
      plan_minimum_usd: 87,
      unconsumed_minimum_usd: 57,
      platform_fee: 57,
      total_estimated_cost: 30,
      total_with_platform: 87,
      projected_total_usd: 87,
    };
    show();
    await threeMonths();
    // Under the title, and as the last line of the statement.
    expect(await screen.findAllByText("Total, Oct – Dec 2026")).toHaveLength(2);
    const due = await screen.findByTestId("statement-total-due");
    expect(due).toHaveTextContent("Total, Oct – Dec 2026$87.00");
    expect(screen.getByTestId("statement-total-commitment")).toHaveTextContent(
      "$57.00",
    );
    expect(document.body.textContent).not.toMatch(/a month|\$87\.00 monthly/);
    expect(screen.queryByTestId("usage-projected-total")).toBeNull();
  });
});

describe("the count of billed families", () => {
  const USED = {
    observe_ingest_gb: { current_usage: 3, estimated_cost: 2 },
    error_feed_traces: { current_usage: 40, estimated_cost: 0.8 },
    eval_judge_runs: { current_usage: 500, estimated_cost: 0.5 },
    model_passthrough_usd: { current_usage: 4.2, estimated_cost: 4.2 },
  };
  const badge = () => screen.getByText("Active products").closest("div");
  const rows = () => screen.queryAllByTestId(/^statement-family-/);
  const toggle = () => screen.getByRole("checkbox", { name: /^Show unused/ });

  it.each([
    ["all of them", allMeters(USED), 9],
    [
      "a server that sends few unused meters",
      allMeters(USED).filter(
        (dim) => USED[dim.key] || dim.key === "sandbox_vcpu_hours",
      ),
      4,
    ],
  ])(
    "is that of the rows on the page, with %s",
    async (_name, dimensions, all) => {
      month = { ...TEAM, dimensions };
      show();
      await screen.findByTestId("statement-families");
      expect(badge()).toHaveTextContent(`3of ${all} billed families`);
      expect(rows()).toHaveLength(3);
      expect(screen.getByTestId("statement-counts")).toHaveTextContent(
        `Showing 3 of ${all} billed families, 4 of ${dimensions.filter((d) => d.key !== "managed_spend").length} meters`,
      );
      const hidden = Number(
        /\((\d+)\)$/.exec(toggle().closest("label").textContent)[1],
      );

      fireEvent.click(toggle());
      expect(rows()).toHaveLength(all);
      expect(badge()).toHaveTextContent(`3of ${all} billed families`);
      rows().forEach((row) => fireEvent.click(row));
      expect(screen.getAllByTestId(/^statement-meter-/)).toHaveLength(
        4 + hidden,
      );
    },
  );

  it("counts a meter that this build does not know, in the family the server names", async () => {
    month = {
      ...TEAM,
      dimensions: [
        { key: "a_new_gpu", family: "gpu_compute", estimated_cost: 1 },
        { key: "something_else", estimated_cost: 2 },
      ],
    };
    show();
    await screen.findByTestId("statement-families");
    expect(rows().map((row) => row.dataset.testid)).toEqual([
      "statement-family-gpu_compute",
      "statement-family-unrecognized",
    ]);
    expect(badge()).toHaveTextContent("2of 2 billed families");
  });

  it("puts the unused meters of a kept free plan behind the switch", async () => {
    month = {
      ...TEAM,
      plan: "free",
      dimensions: [
        catalogMeter("storage", {
          display_name: "Storage",
          display_unit: "GB",
          free_allowance: 50,
        }),
        ...allMeters(),
      ],
    };
    show();
    await screen.findByText("Products");
    expect(
      screen.queryByTestId("dimension-chip-sandbox_gpu_h100_hours"),
    ).toBeNull();
    fireEvent.click(toggle());
    expect(
      screen.getByTestId("dimension-chip-sandbox_gpu_h100_hours"),
    ).toBeInTheDocument();
  });

  it("has no price per dollar for what is passed on", async () => {
    month = {
      ...TEAM,
      dimensions: ["model_passthrough_usd", "ai_feature_usd"].map((id) =>
        catalogMeter(id, {
          display_unit: "usd",
          current_usage: 4.2,
          estimated_cost: 4.2,
          tier_breakdown: [
            { range: "All usage (usd)", rate: "$1.00", usage: 4.2, cost: 4.2 },
          ],
        }),
      ),
    };
    show();
    await screen.findByTestId("statement-families");
    rows().forEach((row) => fireEvent.click(row));
    expect(
      screen.getByTestId("meter-rates-model_passthrough_usd"),
    ).toHaveTextContent(/^Billed at upstream cost \(0% markup\)$/);
    expect(screen.getByTestId("meter-rates-ai_feature_usd")).toHaveTextContent(
      /^Billed in dollars, as used$/,
    );
    expect(
      within(screen.getByTestId("statement-families")).queryByText(
        /\$1\/USD|\(usd\)/,
      ),
    ).toBeNull();
  });
});

describe("the CSV", () => {
  it("ends with the lines that lead to the total", () => {
    const csv = buildUsageCSV(
      [
        {
          key: "sandbox_vcpu_hours",
          display_name: "Sandbox Compute",
          current_usage: 1,
        },
      ],
      { period: "2026-12", totals: TEAM },
    ).split("\n");
    expect(csv[1]).toContain(
      '"Compute","Shared by sandbox and deployment compute"',
    );
    expect(csv.at(-1)).toContain('"Estimated current period total"');
    expect(csv.at(-1)).toContain('"33.20"');
  });
});
