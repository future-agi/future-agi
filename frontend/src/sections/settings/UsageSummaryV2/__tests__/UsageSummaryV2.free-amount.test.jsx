import React from "react";
import { beforeEach, expect, it, vi } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, render, screen } from "src/utils/test-utils";
import CreditBalance from "../CreditBalance";
import UsageSummaryV2 from "../UsageSummaryV2";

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
  expect(screen.getByText("$10")).toBeInTheDocument();

  fireEvent.click(screen.getByRole("button", { name: "3M" }));

  expect(await screen.findByText("last 3 months")).toBeInTheDocument();
  expect(await screen.findByText(SPLIT)).toBeInTheDocument();
  expect(screen.getByText("Over free tier")).toBeInTheDocument();
  expect(screen.getByText("$10")).toBeInTheDocument();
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
  expect(screen.getByText("$18")).toBeInTheDocument();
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
