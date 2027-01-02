import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { MemoryRouter, Route, Routes, useLocation } from "react-router-dom";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { HelmetProvider } from "react-helmet-async";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";

import { palette } from "src/theme/palette";
import { typography } from "src/theme/typography";

import AnalyticsDashboardSection from "./AnalyticsDashboardSection";
import { zoneNote } from "../utils/timeZone";

vi.mock("ag-grid-react", () => import("../logs/__tests__/fakeAgGrid"));
vi.mock("react-apexcharts", () => ({
  default: (props) => <div data-testid={`chart-${props.type}`} />,
}));
const role = vi.hoisted(() => ({ canEdit: true }));
vi.mock("../hooks/useGatewayAdmin", () => ({
  useGatewayAdmin: () => ({ canEdit: role.canEdit }),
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
      mcpStatus: (id) => `/agentcc/gateways/${id}/mcp/status/`,
    },
  },
}));

const DENIED_ROW = {
  status_code: 0,
  error_category: "denied",
  provider: "mcp",
  model: "",
  is_error: true,
};

const OVERVIEW = {
  total_requests: { value: 8, trend: null },
  total_tokens: { value: 1200, trend: null },
  total_cost: { value: "0.004200", trend: null },
  avg_latency_ms: { value: 114.0, trend: null },
  error_rate: { value: 75.0, trend: null },
  cache_hit_rate: { value: 0, trend: null },
  p95_latency_ms: { value: 420.0, trend: null },
  active_models: { value: 1, trend: null },
};

const ERRORS = {
  group_by: "status_code",
  total_requests: 8,
  total_errors: 6,
  overall_error_rate: 75.0,
  breakdown: [
    {
      name: String(DENIED_ROW.status_code),
      error_count: 6,
      percentage_of_errors: 100.0,
      error_rate: 75.0,
      last_seen: "2026-10-20T09:30:45.621Z",
      sample_error_message: "Tool denied by policy",
      error_category: DENIED_ROW.error_category,
      provider: DENIED_ROW.provider,
      model: DENIED_ROW.model,
    },
  ],
  error_timeseries: [],
};

const MCP_STATUS_URL = "/agentcc/gateways/gw-1/mcp/status/";
let mcpStatusResult = { enabled: true, features: { tool_call_explorer: true } };

function answer(url) {
  if (url === MCP_STATUS_URL) {
    return Promise.resolve({ data: { status: true, result: mcpStatusResult } });
  }
  const result = {
    "/agentcc/analytics/overview/": OVERVIEW,
    "/agentcc/analytics/usage-timeseries/": { granularity: "hour", series: [] },
    "/agentcc/analytics/cost-breakdown/": { total_cost: "0", breakdown: [] },
    "/agentcc/analytics/latency-stats/": { summary: {}, timeseries: [] },
    "/agentcc/analytics/error-breakdown/": ERRORS,
    "/agentcc/analytics/model-comparison/": { models: [] },
  }[url];
  return Promise.resolve({ data: { status: true, result } });
}

const originalMatchMedia = window.matchMedia;

function LocationProbe() {
  const location = useLocation();
  return (
    <output aria-label="Current URL">
      {location.pathname}
      {location.search}
    </output>
  );
}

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
            <LocationProbe />
            <Routes>
              <Route
                path="/dashboard/gateway/analytics"
                element={<AnalyticsDashboardSection />}
              />
              <Route
                path="/dashboard/gateway/analytics/:tab"
                element={<AnalyticsDashboardSection />}
              />
              <Route
                path="/dashboard/gateway/mcp"
                element={<div>MCP tool calls destination</div>}
              />
            </Routes>
          </MemoryRouter>
        </ThemeProvider>
      </QueryClientProvider>
    </HelmetProvider>,
  );
}

beforeEach(() => {
  mcpStatusResult = { enabled: true, features: { tool_call_explorer: true } };
  window.matchMedia = (query) => ({
    matches: false,
    media: query,
    onchange: null,
    addListener: () => {},
    removeListener: () => {},
    addEventListener: () => {},
    removeEventListener: () => {},
    dispatchEvent: () => false,
  });
  mockGet.mockReset();
  mockGet.mockImplementation(answer);
});

afterEach(() => {
  window.matchMedia = originalMatchMedia;
  vi.restoreAllMocks();
});

describe("Analytics scope note and error-rate wording", () => {
  it("reads requests in the error-rate headline and shows one link to the Call log when the explorer is on", async () => {
    const user = userEvent.setup();
    renderAt("/dashboard/gateway/analytics/errors");

    const headline = (await screen.findByText("6 errors")).closest("p");
    expect(headline.textContent).toBe("6 errors in 8 requests (75.0%)");

    const link = await screen.findByRole("link", { name: "Call log" });
    const description = screen
      .getByText(
        /^Requests through the gateway \(model requests and refused tool calls\):/,
      )
      .closest("p");
    expect(description.textContent).toBe(
      `Requests through the gateway (model requests and refused tool calls): cost, latency and errors over time, by model and provider. Every tool call is in the Call log. ${zoneNote()}`,
    );

    const toolLinks = screen.getAllByRole("link", {
      name: "Call log",
    });
    expect(toolLinks).toHaveLength(1);
    expect(link).toHaveAttribute(
      "href",
      "/dashboard/gateway/mcp?tab=calls&sub=log",
    );

    await user.click(link);
    expect(screen.getByLabelText("Current URL")).toHaveTextContent(
      "/dashboard/gateway/mcp?tab=calls&sub=log",
    );
    expect(screen.getByText("MCP tool calls destination")).toBeInTheDocument();
  });

  it("promises a Member only their own tool calls", async () => {
    role.canEdit = false;
    try {
      renderAt("/dashboard/gateway/analytics/errors");
      const link = await screen.findByRole("link", { name: "Call log" });
      const description = link.closest("p");
      expect(description).toHaveTextContent(
        "Your own tool calls are in the Call log.",
      );
      expect(description).not.toHaveTextContent("Every tool call");
    } finally {
      role.canEdit = true;
    }
  });

  it("keeps the Requests KPI label and a single Call log link on the page", async () => {
    renderAt("/dashboard/gateway/analytics");

    const kpis = within(
      await screen.findByRole("group", { name: "Key metrics" }),
    );
    await waitFor(() =>
      expect(kpis.getByText("Requests").nextSibling).toHaveTextContent(/^8—$/),
    );
    expect(kpis.getByText("Models used").nextSibling).toHaveTextContent(/^1—$/);
    expect(kpis.queryByRole("link")).toBeNull();
    expect(
      await screen.findAllByRole("link", { name: "Call log" }),
    ).toHaveLength(1);
  });

  it("omits the Call log link when the explorer is off", async () => {
    mcpStatusResult = {
      enabled: true,
      features: { tool_call_explorer: false },
    };
    renderAt("/dashboard/gateway/analytics/errors");

    const headline = (await screen.findByText("6 errors")).closest("p");
    expect(headline.textContent).toBe("6 errors in 8 requests (75.0%)");
    await waitFor(() =>
      expect(mockGet).toHaveBeenCalledWith(MCP_STATUS_URL, expect.anything()),
    );
    // Let the status reply resolve and render before checking the link.
    await Promise.all(
      mockGet.mock.results.map((r) => Promise.resolve(r.value).catch(() => {})),
    );
    await new Promise((resolve) => setTimeout(resolve, 50));

    expect(screen.queryByRole("link", { name: "Call log" })).toBeNull();
    const description = screen
      .getByText(
        /^Requests through the gateway \(model requests and refused tool calls\):/,
      )
      .closest("p");
    expect(description.textContent).toBe(
      `Requests through the gateway (model requests and refused tool calls): cost, latency and errors over time, by model and provider. ${zoneNote()}`,
    );
  });

  it("omits the Call log link when MCP runtime is off", async () => {
    mcpStatusResult = {
      enabled: false,
      reason: "gateway_mcp_disabled",
      features: { tool_call_explorer: true },
    };
    renderAt("/dashboard/gateway/analytics/errors");

    await screen.findByText("6 errors");
    await waitFor(() =>
      expect(mockGet).toHaveBeenCalledWith(MCP_STATUS_URL, expect.anything()),
    );
    // Let the status reply resolve and render before checking the link.
    await Promise.all(
      mockGet.mock.results.map((r) => Promise.resolve(r.value).catch(() => {})),
    );
    await new Promise((resolve) => setTimeout(resolve, 50));

    expect(screen.queryByRole("link", { name: "Call log" })).toBeNull();
    const description = screen
      .getByText(
        /^Requests through the gateway \(model requests and refused tool calls\):/,
      )
      .closest("p");
    expect(description.textContent).toBe(
      `Requests through the gateway (model requests and refused tool calls): cost, latency and errors over time, by model and provider. ${zoneNote()}`,
    );
  });
});
