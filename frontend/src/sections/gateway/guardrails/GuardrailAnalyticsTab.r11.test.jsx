import React, { forwardRef } from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { screen, within } from "@testing-library/react";

import {
  DEMO_OVERVIEW,
  DEMO_RULE_STATS,
  MockAgGrid,
  fixedHeaders,
  renderPage,
} from "./__tests__/helpers";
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

// The API cut these days in the viewer's zone (it took `tz`).
const TRENDS = {
  granularity: "day",
  time_zone: Intl.DateTimeFormat().resolvedOptions().timeZone,
  series: [
    { timestamp: "2026-10-19T00:00:00+00:00", trigger_count: 0 },
    { timestamp: "2026-10-20T00:00:00+00:00", trigger_count: 43 },
  ],
};

const pipeline = vi.hoisted(() => ({ off: false }));
vi.mock("./hooks/useGuardrailsOff", () => ({
  useGuardrailsOff: () => pipeline.off,
}));

let fail;
let failPanel;
let ruleStats;
function answer(url) {
  if (fail || (failPanel && url.includes(failPanel)))
    return Promise.reject(new Error("down"));
  if (url.includes("guardrail-overview")) {
    return Promise.resolve({ data: { result: DEMO_OVERVIEW } });
  }
  if (url.includes("guardrail-rules")) {
    return Promise.resolve({ data: { result: ruleStats } });
  }
  if (url.includes("guardrail-trends")) {
    return Promise.resolve({ data: { result: TRENDS } });
  }
  return Promise.reject(new Error(`unexpected ${url}`));
}

// The Rules and Logs tabs name a custom check by words ("Secrets detection")
// and a gateway id by its catalog name; the analytics table does the same.
describe("Guardrails > Analytics rule names (r11)", () => {
  beforeEach(() => {
    fail = false;
    failPanel = null;
    pipeline.off = false;
    ruleStats = {
      rules: [
        {
          rule: "secrets-detection",
          trigger_count: 4,
          block_count: 0,
          warn_count: 0,
        },
        {
          rule: "pii-detector",
          trigger_count: 3,
          block_count: 3,
          warn_count: 0,
        },
      ],
    };
    get.mockReset();
    get.mockImplementation(answer);
  });

  it("names a custom check and a gateway rule id as the Rules tab does", async () => {
    renderPage(<GuardrailAnalyticsTab gatewayId="gw-1" />);
    const custom = await screen.findByTestId("row-secrets-detection");
    expect(within(custom).getByText("Secrets detection")).toBeInTheDocument();
    expect(
      within(screen.getByTestId("row-pii-detector")).getByText("PII detection"),
    ).toBeInTheDocument();
    expect(screen.queryByText("secrets-detection")).toBeNull();
  });
});
