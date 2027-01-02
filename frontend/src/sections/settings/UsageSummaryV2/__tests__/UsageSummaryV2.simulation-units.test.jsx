import React from "react";
import { expect, it, vi } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen } from "src/utils/test-utils";
import UsageSummaryV2 from "../UsageSummaryV2";

const mocks = vi.hoisted(() => ({ get: vi.fn() }));

vi.mock("src/utils/axios", async (importOriginal) => ({
  ...(await importOriginal()),
  default: { get: mocks.get },
}));
vi.mock("../UsageChart", () => ({ default: () => null }));
vi.mock("../WorkspaceBreakdown", () => ({ default: () => null }));
vi.mock("../SimulationRunLimitCard", () => ({ default: () => null }));

const kind = (key, unit, usage, billed, rate) => ({
  key,
  display_name: key,
  display_unit: unit,
  current_usage: usage,
  projected_usage: usage,
  free_allowance: usage - billed,
  estimated_cost: 2,
  tier_breakdown: [
    { range: `Free ${key}`, rate: "$0.00", usage: usage - billed, cost: 0 },
    { range: `Paid ${key}`, rate, usage: billed, cost: 2 },
  ],
});

it("counts each kind of simulation in its own unit", async () => {
  mocks.get.mockImplementation(async (url) => ({
    data: {
      result: url.includes("usage-overview")
        ? {
            plan: "team",
            plan_display_name: "Team",
            billing_period_start: "2026-03-01",
            billing_period_end: "2099-03-31",
            dimensions: [
              kind(
                "simulate_text_tokens",
                "token",
                3000000,
                2000000,
                "$0.000001",
              ),
              kind("voice_sim_minutes", "minute", 60, 25, "$0.08"),
            ],
          }
        : {},
    },
  }));
  render(
    <QueryClientProvider client={new QueryClient()}>
      <UsageSummaryV2 />
    </QueryClientProvider>,
  );

  const row = (text) => screen.getByText(text).parentElement;
  expect(await screen.findByText("Range")).toBeInTheDocument();
  expect(row("Paid simulate_text_tokens")).toHaveTextContent(/2(\.0)?M tokens/);
  expect(row("Paid simulate_text_tokens")).toHaveTextContent("/token");
  expect(row("Paid voice_sim_minutes")).toHaveTextContent("25 minutes");
  expect(row("Paid voice_sim_minutes")).toHaveTextContent("/minute");
  expect(row("Paid voice_sim_minutes")).not.toHaveTextContent("USD");
  // Tokens are no free amount in dollars.
  expect(document.body).not.toHaveTextContent(/free \+/);
});
