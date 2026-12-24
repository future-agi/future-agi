import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { HelmetProvider } from "react-helmet-async";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";

import { palette } from "src/theme/palette";
import { typography } from "src/theme/typography";

import AnalyticsDashboardSection from "./AnalyticsDashboardSection";

vi.mock("ag-grid-react", () => import("../logs/__tests__/fakeAgGrid"));
vi.mock("react-apexcharts", () => ({
  default: (props) => <div data-testid={`chart-${props.type}`} />,
}));
vi.mock("../context/useGatewayContext", () => ({
  useGatewayContext: () => ({ gatewayId: "gw-1" }),
}));

const { mockGet } = vi.hoisted(() => ({ mockGet: vi.fn() }));
vi.mock("../providers/hooks/useGatewayConfig", () => ({
  useGatewayConfig: () => ({ data: {} }),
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

function answer(url) {
  const result = {
    "/agentcc/analytics/overview/": OVERVIEW,
    "/agentcc/analytics/usage-timeseries/": { granularity: "hour", series: [] },
  }[url];
  return Promise.resolve({ data: { status: true, result } });
}

// What axios rejects with when the request never reaches the gateway.
const networkError = () =>
  Promise.reject(
    Object.assign(new Error("Network Error"), { code: "ERR_NETWORK" }),
  );

function renderAt(url) {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  return render(
    <HelmetProvider>
      <QueryClientProvider client={client}>
        <ThemeProvider
          theme={createTheme({ palette: palette("light"), typography })}
        >
          <MemoryRouter initialEntries={[url]}>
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

beforeEach(() => {
  mockGet.mockReset();
  mockGet.mockImplementation(answer);
});

describe("Analytics window label", () => {
  it("names the day of both ends of a 30-day window, each in a <time> with its full title", async () => {
    const end = new Date();
    const start = new Date(end.getTime() - 30 * 24 * 60 * 60 * 1000);
    renderAt(
      `/dashboard/gateway/analytics?start=${start.toISOString()}&end=${end.toISOString()}`,
    );
    const label = await screen.findByText(/Refresh keeps these bounds/);
    // The same line ends with the overview's last read time: leave it out.
    const times = [...label.querySelectorAll("time")].filter(
      (t) => !t.closest('[aria-label="Overview freshness"]'),
    );
    expect(times).toHaveLength(2);
    const day = /^[A-Z][a-z]{2} \d{1,2}, (\d{4}, )?\d{2}:\d{2} [AP]M$/;
    times.forEach((t) => {
      expect(t.textContent).toMatch(day);
      expect(t.getAttribute("title")).toMatch(/\d{4}/);
    });
    expect(label.textContent).toMatch(
      /^[A-Z][a-z]{2} \d{1,2}, .* to [A-Z][a-z]{2} \d{1,2}, /,
    );
  });
});

describe("Analytics load error", () => {
  it("asks for a shorter time range when the query took too long", async () => {
    const message = "This took too long. Choose a shorter time range.";
    mockGet.mockImplementation(() =>
      Promise.reject({ statusCode: 400, code: "query_timeout", message }),
    );
    renderAt("/dashboard/gateway/analytics");
    expect(await screen.findByText(message)).toBeInTheDocument();
    expect(screen.queryByText(/did not answer/)).not.toBeInTheDocument();
  });

  it("shows one error block with a plain reason and one Try again when the gateway cannot be reached", async () => {
    const user = userEvent.setup();
    mockGet.mockImplementation(networkError);
    renderAt("/dashboard/gateway/analytics");
    expect(
      await screen.findByText("Analytics could not be loaded"),
    ).toBeInTheDocument();
    // Let the usage panel's read fail too.
    await waitFor(() =>
      expect(
        mockGet.mock.calls.some(
          ([u]) => u === "/agentcc/analytics/usage-timeseries/",
        ),
      ).toBe(true),
    );
    await new Promise((r) => setTimeout(r, 50));
    expect(screen.getAllByRole("button", { name: "Try again" })).toHaveLength(
      1,
    );
    expect(
      screen.queryByText("Usage could not be loaded"),
    ).not.toBeInTheDocument();
    expect(screen.queryByText(/Network Error/)).not.toBeInTheDocument();

    mockGet.mockImplementation(answer);
    await user.click(screen.getByRole("button", { name: "Try again" }));
    const kpis = within(
      await screen.findByRole("group", { name: "Key metrics" }),
    );
    expect(await kpis.findByText("603")).toBeInTheDocument();
    await waitFor(() =>
      expect(
        screen.queryByRole("button", { name: "Try again" }),
      ).not.toBeInTheDocument(),
    );
  });
});
