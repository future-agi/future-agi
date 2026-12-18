import React, { forwardRef } from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { screen, within } from "@testing-library/react";

import { MockAgGrid, renderPage } from "./__tests__/helpers";
import GuardrailAnalyticsTab from "./GuardrailAnalyticsTab";

const { get, chart } = vi.hoisted(() => ({
  get: vi.fn(),
  chart: { props: null },
}));
vi.mock("src/utils/axios", async (importOriginal) => {
  const actual = await importOriginal();
  return { ...actual, default: { ...actual.default, get } };
});
vi.mock("react-apexcharts", () => ({
  default: (props) => {
    chart.props = props;
    return <div data-testid="chart" />;
  },
}));
vi.mock("ag-grid-react", () => ({
  AgGridReact: forwardRef(function Grid(props, _ref) {
    return <MockAgGrid {...props} />;
  }),
}));
vi.mock("./hooks/useGuardrailsOff", () => ({
  useGuardrailsOff: () => false,
}));

// An overview whose block and warn totals do not come from the same results
// as the per-rule table and the chart (no requests, no matches reported).
const OVERVIEW = {
  block_count: 90,
  warn_count: 70,
  block_rate: 9,
  warn_rate: 7,
};
const RULES = {
  rules: [
    { rule: "pii-detection", trigger_count: 0, block_count: 0, warn_count: 0 },
    {
      rule: "keyword-blocklist",
      trigger_count: 0,
      block_count: 0,
      warn_count: 0,
    },
  ],
};
const TRENDS = {
  granularity: "day",
  time_zone: Intl.DateTimeFormat().resolvedOptions().timeZone,
  series: [
    { timestamp: "2026-11-19T00:00:00+00:00", trigger_count: 0 },
    { timestamp: "2026-11-20T00:00:00+00:00", trigger_count: 0 },
  ],
};

function answer(url) {
  if (url.includes("guardrail-overview"))
    return Promise.resolve({ data: { result: OVERVIEW } });
  if (url.includes("guardrail-rules"))
    return Promise.resolve({ data: { result: RULES } });
  if (url.includes("guardrail-trends"))
    return Promise.resolve({ data: { result: TRENDS } });
  return Promise.reject(new Error(`unexpected ${url}`));
}

// The text of one strip cell: its label and what sits under it.
const cell = (strip, label) => within(strip).getByText(label).parentElement;

describe("Guardrails analytics: one set of numbers", () => {
  beforeEach(() => {
    get.mockReset();
    get.mockImplementation(answer);
  });

  it("counts rule blocks and rule warnings from the same rule results as the table", async () => {
    renderPage(<GuardrailAnalyticsTab gatewayId="gw-1" />);
    await screen.findByTestId("row-pii-detection");
    const strip = screen.getByRole("group", { name: "Last 7 days" });
    expect(cell(strip, "Rule blocks").textContent).toMatch(/^Rule blocks0/);
    expect(cell(strip, "Rule warnings").textContent).toMatch(/^Rule warnings0/);
    expect(screen.queryByText("90")).toBeNull();
    expect(screen.queryByText("70")).toBeNull();
  });

  it("counts matched requests from the same series as the chart when the overview has none", async () => {
    renderPage(<GuardrailAnalyticsTab gatewayId="gw-1" />);
    await screen.findByTestId("chart");
    await screen.findByTestId("row-pii-detection");
    const strip = screen.getByRole("group", { name: "Last 7 days" });
    expect(cell(strip, "Matched").textContent).toMatch(/^Matched0/);
  });

  it("says why a total is missing rather than a bare dash", async () => {
    renderPage(<GuardrailAnalyticsTab gatewayId="gw-1" />);
    await screen.findByTestId("row-pii-detection");
    const strip = screen.getByRole("group", { name: "Last 7 days" });
    expect(cell(strip, "Requests").textContent).toContain("Not reported");
  });

  it("says what each number counts", async () => {
    renderPage(<GuardrailAnalyticsTab gatewayId="gw-1" />);
    await screen.findByTestId("row-pii-detection");
    expect(
      screen.getByText(
        "Matched counts requests, as the chart does. Rule blocks and rule warnings count rule results, as the table does: one request can match more than one rule, so they are counts, not a share of requests.",
      ),
    ).toBeInTheDocument();
  });
});
