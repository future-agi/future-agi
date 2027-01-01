import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  MemoryRouter,
  Route,
  Routes,
  useLocation,
  useNavigate,
} from "react-router-dom";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { HelmetProvider } from "react-helmet-async";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import {
  act,
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import userEvent from "@testing-library/user-event";

import { palette } from "src/theme/palette";
import { typography } from "src/theme/typography";

import AnalyticsDashboardSection from "../AnalyticsDashboardSection";
import { grid } from "../../logs/__tests__/fakeAgGrid";
import {
  cutHeaders,
  gridBudget1440,
  minimumGridWidth,
} from "../../logs/__tests__/gridFit";

vi.mock("ag-grid-react", () => import("../../logs/__tests__/fakeAgGrid"));
vi.mock("react-apexcharts", () => ({
  default: (props) => <div data-testid={`chart-${props.type}`} />,
}));
vi.mock("../../context/useGatewayContext", () => ({
  useGatewayContext: () => ({ gatewayId: "gw-1" }),
}));

const { mockGet, gatewayReport } = vi.hoisted(() => ({
  mockGet: vi.fn(),
  gatewayReport: { data: {} },
}));
vi.mock("../../providers/hooks/useGatewayConfig", () => ({
  useGatewayConfig: () => gatewayReport,
}));
vi.mock("src/utils/axios", () => ({
  default: { get: (...args) => mockGet(...args) },
  endpoints: {
    gateway: {
      analyticsOverview: "/agentcc/analytics/overview/",
      analyticsUsage: "/agentcc/analytics/usage-timeseries/",
      analyticsCost: "/agentcc/analytics/cost-breakdown/",
      analyticsLatency: "/agentcc/analytics/latency-stats/",
      analyticsErrors: "/agentcc/analytics/error-breakdown/",
      analyticsModels: "/agentcc/analytics/model-comparison/",
    },
  },
}));

// The local demo stack's answers (2026-10-20), trimmed.
const OVERVIEW = {
  total_requests: { value: 603, trend: null },
  total_tokens: { value: 11708, trend: null },
  total_cost: { value: "0.087701", trend: null },
  avg_latency_ms: { value: 114.0, trend: null },
  error_rate: { value: 12.6, trend: null },
  cache_hit_rate: { value: 42.45, trend: null },
  p95_latency_ms: { value: 837.0, trend: null },
  active_models: { value: 19, trend: null },
};
const MODELS = {
  models: [
    {
      model: "gpt-4o-mini",
      provider: "openai",
      request_count: 289,
      total_tokens: 2758,
      total_cost: "0.006646",
      avg_cost_per_request: "0.000023",
      avg_latency_ms: 13.1,
      p95_latency_ms: 59.0,
      error_rate: 14.53,
      cache_hit_rate: 52.94,
      tokens_per_second: 728.3,
    },
    {
      model: "gpt-4o",
      provider: "flaky-upstream",
      request_count: 160,
      total_tokens: 5799,
      total_cost: "0.048327",
      avg_cost_per_request: "0.000302",
      avg_latency_ms: 251.53,
      p95_latency_ms: 1502.0,
      error_rate: 7.5,
      cache_hit_rate: 53.75,
      tokens_per_second: 144.1,
    },
  ],
};
const ERRORS = {
  group_by: "status_code",
  total_requests: 603,
  total_errors: 76,
  overall_error_rate: 12.6,
  breakdown: [
    {
      name: "403",
      error_count: 42,
      percentage_of_errors: 55.26,
      error_rate: 6.97,
      last_seen: "2026-10-20T09:30:45.621Z",
      sample_error_message: "Request blocked by guardrail: keyword-blocklist",
    },
  ],
  error_timeseries: [],
};

function answer(url) {
  const result = {
    "/agentcc/analytics/overview/": OVERVIEW,
    "/agentcc/analytics/usage-timeseries/": {
      granularity: "hour",
      series: [],
    },
    "/agentcc/analytics/cost-breakdown/": { total_cost: "0", breakdown: [] },
    "/agentcc/analytics/latency-stats/": { summary: {}, timeseries: [] },
    "/agentcc/analytics/error-breakdown/": ERRORS,
    "/agentcc/analytics/model-comparison/": MODELS,
  }[url];
  return Promise.resolve({ data: { status: true, result } });
}

function HistoryControls() {
  const location = useLocation();
  const navigate = useNavigate();
  return (
    <>
      <output aria-label="Current URL">
        {location.pathname}
        {location.search}
      </output>
      <button onClick={() => navigate(-1)}>Back</button>
      <button onClick={() => navigate(1)}>Forward</button>
    </>
  );
}

function renderAt(
  url,
  client = new QueryClient({ defaultOptions: { queries: { retry: false } } }),
) {
  return render(
    <HelmetProvider>
      <QueryClientProvider client={client}>
        <ThemeProvider
          theme={createTheme({ palette: palette("light"), typography })}
        >
          <MemoryRouter initialEntries={[url]}>
            <HistoryControls />
            <Routes>
              <Route
                path="/dashboard/gateway/analytics"
                element={<AnalyticsDashboardSection />}
              />
              <Route
                path="/dashboard/gateway/analytics/:tab"
                element={<AnalyticsDashboardSection />}
              />
            </Routes>
          </MemoryRouter>
        </ThemeProvider>
      </QueryClientProvider>
    </HelmetProvider>,
  );
}

const callsTo = (url) =>
  mockGet.mock.calls
    .filter(([u]) => u === url)
    .map(([, cfg]) => cfg?.params || {});

const NOW = new Date(2026, 11, 20, 12, 0, 0);

beforeEach(() => {
  vi.useFakeTimers({ toFake: ["Date"] });
  vi.setSystemTime(NOW);
  gatewayReport.data = {};
  mockGet.mockReset();
  mockGet.mockImplementation(answer);
});

afterEach(() => vi.useRealTimers());

const A = new Date(2026, 10, 20, 10, 0, 0);
const B = new Date(2026, 10, 21, 10, 0, 0);

describe("Analytics window and times (G2)", () => {
  it("states the window as ruled <time> elements, never raw ISO", async () => {
    renderAt(
      `/dashboard/gateway/analytics?start=${encodeURIComponent(A.toISOString())}&end=${encodeURIComponent(B.toISOString())}`,
    );
    await screen.findByRole("heading", { level: 1, name: "Analytics" });
    const line = (await screen.findByText(/Fixed snapshot/)).closest(
      "p,div,span",
    );
    expect(line.textContent).not.toMatch(/\d{4}-\d{2}-\d{2}T\d{2}:/);
    const times = [...document.querySelectorAll("time")].filter(
      (t) =>
        t.getAttribute("dateTime") === A.toISOString() ||
        t.getAttribute("dateTime") === B.toISOString(),
    );
    expect(times.map((t) => t.getAttribute("dateTime"))).toEqual([
      A.toISOString(),
      B.toISOString(),
    ]);
    times.forEach((t) => {
      expect(t.getAttribute("title")).toMatch(/2026/);
      expect(t.textContent).toMatch(/^Nov 2[01], \d{2}:\d{2} (AM|PM)$/);
    });
  });

  it("shows an error group's Last seen as a ruled <time>", async () => {
    const ERR_SEEN = new Date(2026, 10, 20, 9, 30, 45);
    mockGet.mockImplementation((url) =>
      url === "/agentcc/analytics/error-breakdown/"
        ? Promise.resolve({
            data: {
              status: true,
              result: {
                ...ERRORS,
                breakdown: [
                  { ...ERRORS.breakdown[0], last_seen: ERR_SEEN.toISOString() },
                ],
              },
            },
          })
        : answer(url),
    );
    renderAt(
      `/dashboard/gateway/analytics/errors?start=${encodeURIComponent(A.toISOString())}&end=${encodeURIComponent(B.toISOString())}`,
    );
    // the row itself is on screen (harness check)
    expect(
      await screen.findByText(/Nov 20 09:30:45|Nov 20, 09:30 AM/),
    ).toBeInTheDocument();
    await waitFor(() =>
      expect(
        [...document.querySelectorAll("time")].some(
          (t) => t.getAttribute("dateTime") === ERR_SEEN.toISOString(),
        ),
      ).toBe(true),
    );
    const t = [...document.querySelectorAll("time")].find(
      (x) => x.getAttribute("dateTime") === ERR_SEEN.toISOString(),
    );
    expect(t).toHaveTextContent("Nov 20, 09:30 AM");
  });
});
