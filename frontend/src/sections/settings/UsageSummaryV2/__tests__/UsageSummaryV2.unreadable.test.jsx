import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, render, screen } from "src/utils/test-utils";

import UsageChart from "../UsageChart";
import UsageSummaryV2 from "../UsageSummaryV2";
import WorkspaceBreakdown from "../WorkspaceBreakdown";

const mocks = vi.hoisted(() => ({ get: vi.fn() }));
vi.mock("src/utils/axios", async (importOriginal) => ({
  ...(await importOriginal()),
  default: { get: (...args) => mocks.get(...args) },
}));
vi.mock("react-apexcharts", () => ({ default: () => null }));
vi.mock("../SimulationRunLimitCard", () => ({ default: () => null }));

const OVERVIEW = {
  plan: "team",
  plan_display_name: "Team",
  total_with_platform: 54.35,
  total_estimated_cost: 99.35,
  dimensions: [],
};
const NOTICE = { id: "payment-unpaid", type: "error", message: "Unpaid" };

let overview;
const show = (ui) =>
  render(
    <QueryClientProvider
      client={
        new QueryClient({ defaultOptions: { queries: { retry: false } } })
      }
    >
      {ui}
    </QueryClientProvider>,
  );

beforeEach(() => {
  mocks.get.mockReset();
  mocks.get.mockImplementation(async (url) => {
    if (url.includes("notifications"))
      return { data: { result: { banners: [NOTICE] } } };
    if (url.includes("usage-overview") && overview)
      return { data: { result: overview } };
    // The shared client rejects with the response body itself.
    throw { statusCode: 500 };
  });
});

describe("UsageSummaryV2 when usage can't be read", () => {
  it.each([
    ["the read fails", null],
    [
      "the server could not work the amounts out",
      { ...OVERVIEW, plan: "payg", amounts_unavailable: true },
    ],
  ])(
    "shows no amount and keeps the notices when %s",
    async (_label, answer) => {
      overview = answer;
      show(<UsageSummaryV2 />);
      expect(
        await screen.findByText("Usage couldn't be loaded"),
      ).toBeInTheDocument();
      expect(await screen.findByText("Unpaid")).toBeInTheDocument();
      expect(screen.queryByText(/\$|Pay-as-you-go|No usage data/)).toBeNull();

      overview = OVERVIEW;
      fireEvent.click(screen.getByRole("button", { name: "Retry" }));
      expect(await screen.findByText("Team")).toBeInTheDocument();
      expect(screen.queryByText("Usage couldn't be loaded")).toBeNull();
    },
  );

  it.each([
    [["2026-09", "2026-11"], "September 2026, November 2026"],
    [undefined, null],
  ])(
    "names the months that the amounts leave out: %s",
    async (months, named) => {
      overview = { ...OVERVIEW, kept_data_not_measured: months };
      show(<UsageSummaryV2 />);
      expect(await screen.findByText("Team")).toBeInTheDocument();
      const notice = screen.queryByText(/^The amounts below don't include/);
      if (named) expect(notice).toHaveTextContent(`for ${named}: its volume`);
      else expect(notice).toBeNull();
    },
  );

  it.each([
    [UsageChart, "The usage chart couldn't be loaded"],
    [WorkspaceBreakdown, "The workspace breakdown couldn't be loaded"],
  ])("says so for a part of the page", async (Part, title) => {
    show(<Part dimension="storage" period="2026-12" />);
    expect(await screen.findByText(title)).toBeInTheDocument();
    expect(screen.queryByText(/No usage data|No workspace/)).toBeNull();
  });
});
