import React from "react";
import { beforeEach, expect, it, vi } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, render, screen, waitFor } from "src/utils/test-utils";
import CreditBalance from "../CreditBalance";
import UsageSummaryV2 from "../UsageSummaryV2";
import { readOverview } from "../usage-overview";

const mocks = vi.hoisted(() => ({ get: vi.fn() }));

vi.mock("src/utils/axios", async (importOriginal) => ({
  ...(await importOriginal()),
  default: { get: mocks.get },
}));
vi.mock("../UsageChart", () => ({ default: () => null }));
vi.mock("../WorkspaceBreakdown", () => ({ default: () => null }));
vi.mock("../SimulationRunLimitCard", () => ({ default: () => null }));

// 150 calls in one month, 100 of them free, and two months without any.
const CALLS = {
  key: "mcp_managed_calls",
  display_name: "Managed MCP Calls",
  display_unit: "call",
  current_usage: 150,
  current_usage_raw: 150,
  projected_usage: 150,
  free_allowance: 100,
  estimated_cost: 5,
};
const rows = (free, billed, each) => [
  {
    range: `First 100 call (included)${each}`,
    rate: "$0.00",
    usage: free,
    cost: 0,
  },
  {
    range: `Above 0 call${each}`,
    rate: "$0.10",
    usage: billed,
    cost: billed / 10,
  },
];

let ranged;

beforeEach(() => {
  ranged = { ...CALLS, tier_breakdown: rows(100, 50, " each month") };
  mocks.get.mockImplementation(async (url, config) => {
    if (!url.includes("usage-overview")) return { data: { result: {} } };
    const dimension = config.params.period_end
      ? ranged
      : { ...CALLS, tier_breakdown: rows(100, 50, "") };
    return {
      data: {
        result: {
          plan: "team",
          plan_display_name: "Team",
          billing_period_start: "2026-03-01",
          billing_period_end: "2099-03-31",
          total_estimated_cost: 5,
          dimensions: [dimension],
        },
      },
    };
  });
});

const show = () =>
  render(
    <QueryClientProvider client={new QueryClient()}>
      <UsageSummaryV2 />
    </QueryClientProvider>,
  );

const SPLIT = /\(100 free \+ 50 billed\)/;

it("does not count the free amount of months without use", async () => {
  show();
  expect(await screen.findByText(SPLIT)).toBeInTheDocument();
  expect(screen.getByText("$10.00")).toBeInTheDocument();

  fireEvent.click(screen.getByRole("button", { name: "3M" }));

  expect(await screen.findByText("last 3 months")).toBeInTheDocument();
  expect(await screen.findByText(SPLIT)).toBeInTheDocument();
  expect(screen.getByText("Over free tier")).toBeInTheDocument();
  expect(screen.getByText("$10.00")).toBeInTheDocument();
});

it("adds up what was free in each month with use", async () => {
  ranged = {
    ...CALLS,
    current_usage: 230,
    current_usage_raw: 230,
    tier_breakdown: rows(180, 50, " each month"),
  };
  show();
  fireEvent.click(await screen.findByRole("button", { name: "3M" }));

  expect(
    await screen.findByText(/\(180 free \+ 50 billed\)/),
  ).toBeInTheDocument();
  expect(screen.getByText("$18.00")).toBeInTheDocument();
});

// Answers of the server once the two months before are closed: their invoices do not
// name what cost nothing, so its total has only the 26,000 calls of this month.
const closedMonths = (included) => ({
  ...CALLS,
  current_usage: 26000,
  current_usage_raw: 26000,
  projected_usage: 26000,
  free_allowance: 25000,
  estimated_cost: 1.5,
  tier_breakdown: [
    ["Included each month", "$0.00", included, 0],
    ["First 25000 call (included) each month", "$0.00", 25000, 0],
    ["Above 25000 call each month", "$0.0015", 1000, 1.5],
  ].map(([range, rate, usage, cost]) => ({ range, rate, usage, cost })),
});

it.each([
  [20000, "46,000", /\(45,000 free \+ 1,000 billed\)/, "46.0K calls total"],
  [45000, "71,000", /\(70,000 free \+ 1,000 billed\)/, "71.0K calls total"],
])(
  "counts the %i free calls of closed months as used",
  async (included, used, split, total) => {
    ranged = closedMonths(included);
    show();
    fireEvent.click(await screen.findByRole("button", { name: "3M" }));

    const line = await screen.findByText(split);
    expect(line.textContent.startsWith(used)).toBe(true);
    expect(screen.getByText("Over free tier")).toBeInTheDocument();
    expect(screen.queryByText(/projected/)).not.toBeInTheDocument();
    expect(document.body).toHaveTextContent(total);
  },
);

const read = (dim) =>
  readOverview({ data: { result: { dimensions: [dim] } } }).dimensions[0];

it("does not project less than was used in closed months", () => {
  expect(read(closedMonths(20000))).toMatchObject({
    current_usage: 46000,
    current_usage_raw: 46000,
    projected_usage: 46000,
  });
});

it("keeps the total of the server where its rows differ only by their rounding", () => {
  const hours = {
    ...CALLS,
    display_unit: "hour",
    current_usage: 10.1234564,
    current_usage_raw: 10.1234564,
    tier_breakdown: rows(10, 0.123457, ""),
  };
  expect(read(hours)).toBe(hours);
});

const sandboxHours = (used, free, billed, allowance = 10) => ({
  key: "sandbox_vcpu_hours",
  display_name: "Sandbox Compute",
  display_unit: "vcpu_hour",
  current_usage: used,
  current_usage_raw: used,
  projected_usage: used,
  free_allowance: allowance,
  estimated_cost: billed * 0.0014,
  tier_breakdown: [
    { range: "First 10 vcpu_hour", rate: "$0.00", usage: free, cost: 0 },
    { range: "Above 10 vcpu_hour", rate: "$0.0014", usage: billed, cost: billed * 0.0014 },
  ].filter((row) => row.usage > 0),
});

const answerWith = (plan, dimension) =>
  mocks.get.mockImplementation(async (url) => ({
    data: {
      result: url.includes("usage-overview")
        ? { plan, plan_display_name: plan, dimensions: [dimension] }
        : {},
    },
  }));

const savings = () =>
  screen.getByText("Free tier savings").parentElement.textContent;

it.each([
  [65.555549, 55.555549, "(10 free + 55.5555 billed)"],
  [16.121729, 6.121729, "(10 free + 6.1217 billed)"],
  [16.185497, 6.185497, "(10 free + 6.1855 billed)"],
])(
  "shows round savings where %d hours were used this month",
  async (used, billed, split) => {
    answerWith("developer", sandboxHours(used, 10, billed));
    show();

    expect(await screen.findByText("Over free tier")).toBeInTheDocument();
    expect(document.body).toHaveTextContent(split);
    expect(savings()).toMatch(/\$0\.01(?!\d)/);
  },
);

// An invoice keeps four decimals of a quantity and the rows keep six.
it("takes the free hours of closed months from the rows, not from the rounded total", async () => {
  answerWith("developer", sandboxHours(264.666549, 30, 234.666639));
  show();
  fireEvent.click(await screen.findByRole("button", { name: "3M" }));

  expect(await screen.findByText("last 3 months")).toBeInTheDocument();
  expect(document.body).toHaveTextContent("(30 free + 234.6666 billed)");
  expect(savings()).toMatch(/\$0\.04(?!\d)/);
});

it.each([0.00007, -0.00007])(
  "saves nothing without a free amount where the total is %d off its rows",
  async (off) => {
    answerWith(
      "enterprise",
      sandboxHours(Number((78.999185 + off).toFixed(6)), 0, 78.999185, 0),
    );
    show();

    await screen.findAllByText("Sandbox Compute");
    expect(savings()).toMatch(/\$0\.00/);
  },
);

// Storage has no price on the plan of today; the rows are the months on the plan before.
it("saves only what the rows name where the plan of today has no free amount", async () => {
  answerWith("developer", {
    key: "storage",
    display_name: "Storage",
    display_unit: "GB",
    current_usage: 156,
    current_usage_raw: 156,
    projected_usage: 156,
    free_allowance: 0,
    estimated_cost: 80,
    tier_breakdown: [
      { range: "First 50 GB", rate: "$0.00", usage: 86, cost: 0 },
      { range: "Above 50 GB", rate: "$2.00", usage: 40, cost: 80 },
    ],
  });
  show();

  await screen.findAllByText("Storage");
  expect(savings()).toMatch(/\$172\.00/);
});

it("counts the free calls of closed months also while nothing is billed", async () => {
  ranged = { ...closedMonths(20000), current_usage: 10000, estimated_cost: 0 };
  ranged.current_usage_raw = 10000;
  ranged.tier_breakdown = [
    { ...ranged.tier_breakdown[0] },
    { ...ranged.tier_breakdown[1], usage: 10000 },
  ];
  show();
  fireEvent.click(await screen.findByRole("button", { name: "3M" }));

  expect(await screen.findByText("last 3 months")).toBeInTheDocument();
  await waitFor(() =>
    expect(document.body).toHaveTextContent("30,000 of 75,000 calls free"),
  );
});

it("bills only what the rows charge where they do not name all that was used", async () => {
  ranged = { ...CALLS, tier_breakdown: rows(60, 40, " each month") };
  show();
  fireEvent.click(await screen.findByRole("button", { name: "3M" }));

  const line = await screen.findByText(/\(110 free \+ 40 billed\)/);
  expect(line).toHaveTextContent(/^150 calls/);
});

it("keeps the free amount of the plan where the rows name only what is charged", async () => {
  const [, charged] = rows(100, 50, "");
  ranged = { ...CALLS, tier_breakdown: [charged] };
  mocks.get.mockImplementation(async (url) => ({
    data: {
      result: url.includes("usage-overview")
        ? { plan: "team", plan_display_name: "Team", dimensions: [ranged] }
        : {},
    },
  }));
  show();

  expect(await screen.findByText(SPLIT)).toBeInTheDocument();
  expect(screen.getByText("Over free tier")).toBeInTheDocument();
});

it("shows a balance below zero also where no credit is left on record", () => {
  render(
    <CreditBalance
      summary={{ available_usd: "-4.000000", granted_usd: "0.000000" }}
    />,
  );

  expect(screen.getByTestId("usage-credit-balance")).toHaveTextContent(
    /-\$4\.00/,
  );
});
