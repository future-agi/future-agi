// Amounts the Usage page computes itself. fCurrency keeps every digit it gets
// ($0.30000000000000004), so this file uses the real formatters: a stand-in
// that rounds hides the fault.
import React from "react";
import { describe, expect, it, vi } from "vitest";
import { render, screen } from "src/utils/test-utils";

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
vi.mock("react-apexcharts", () => ({ default: () => null }));
vi.mock("../UsageChart", () => ({ default: () => null }));
vi.mock("../WorkspaceBreakdown", () => ({ default: () => null }));

import UsageSummaryV2 from "../UsageSummaryV2";

describe("Free tier savings", () => {
  it("are a price to the cent", async () => {
    mockGet.mockImplementation((url) =>
      Promise.resolve({
        data: {
          result:
            url === "/usage/v2/usage-overview/"
              ? {
                  plan: "free",
                  billing_period_start: "2026-12-01",
                  billing_period_end: "2099-12-31",
                  total_with_platform: 0,
                  total_estimated_cost: 0,
                  dimensions: [
                    {
                      key: "storage",
                      display_name: "Storage",
                      display_unit: "GB",
                      current_usage: 3,
                      current_usage_raw: 3221225472,
                      free_allowance: 50,
                      projected_usage: 4,
                      estimated_cost: 0,
                      tier_breakdown: [
                        { range: "0 to 50 GB", rate: "$0.00", cost: 0 },
                        { range: "Above 50 GB", rate: "$0.10", cost: 0 },
                      ],
                    },
                  ],
                }
              : { banners: [] },
        },
      }),
    );
    render(<UsageSummaryV2 />);

    expect(await screen.findByText("Free tier savings")).toBeInTheDocument();
    expect(await screen.findByText("$0.30")).toBeInTheDocument();
    expect(document.body).not.toHaveTextContent("$0.3000");
  });
});

// The Simulation card adds up the costs of its meters in the page. The cards
// are the ones billing_v2_views.py appends for a Team organization with 1.1
// model credits and 1,100,000 text tokens: each cost in whole cents.
describe("Simulation card of several meters", () => {
  it("shows the sum of their costs as a price to the cent", async () => {
    mockGet.mockImplementation((url) =>
      Promise.resolve({
        data: {
          result:
            url === "/usage/v2/usage-overview/"
              ? {
                  plan: "team",
                  billing_period_start: "2026-12-01",
                  billing_period_end: "2099-12-31",
                  total_with_platform: 29,
                  total_estimated_cost: 3.3,
                  dimensions: [
                    {
                      key: "rl_environment_model_usd",
                      display_name: "RL environment model credits",
                      display_unit: "credit",
                      current_usage: 1.1,
                      current_usage_raw: 1.1,
                      free_allowance: 0,
                      projected_usage: 1.1,
                      estimated_cost: 1.1,
                      tier_breakdown: [],
                      usage_pct: 0,
                    },
                    {
                      key: "simulate_text_tokens",
                      display_name: "Text Simulation",
                      display_unit: "token",
                      current_usage: 1100000,
                      current_usage_raw: 1100000,
                      free_allowance: 0,
                      projected_usage: 1100000,
                      estimated_cost: 2.2,
                      tier_breakdown: [
                        {
                          range: "0 to 10000000 token",
                          rate: "$0.000002",
                          usage: 1100000,
                          cost: 2.2,
                        },
                      ],
                      usage_pct: 0,
                    },
                  ],
                }
              : { banners: [] },
        },
      }),
    );
    render(<UsageSummaryV2 />);

    expect(
      await screen.findByTestId("simulation-unified-usage-summary"),
    ).toHaveTextContent("Text: 1,100,000 tokens");
    expect(document.body).toHaveTextContent(/Simulation\$3\.30?month to date/);
    expect(document.body).not.toHaveTextContent("$3.3000");
  });
});
