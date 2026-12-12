import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { MemoryRouter, Route, Routes, useLocation } from "react-router-dom";
import { AuthContext } from "src/auth/context/jwt/auth-context";
import { palette } from "src/theme/palette";
import { typography } from "src/theme/typography";

const mocks = vi.hoisted(() => ({ readQuery: vi.fn(), post: vi.fn() }));

vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("src/utils/axios", () => ({
  default: {
    get: vi.fn(),
    post: (...args) => mocks.post(...args),
    patch: vi.fn(),
    delete: vi.fn(),
  },
  readQuery: (...args) => mocks.readQuery(...args),
  endpoints: {
    project: {
      insightsConfigs: () => "/tracer/insights/configs/",
      insightsConfig: (id) => `/tracer/insights/configs/${id}/`,
      insightsDraft: () => "/tracer/insights/draft/",
      insightsPreview: () => "/tracer/insights/preview/",
      insightsRuns: () => "/tracer/insights/runs/",
      insightsRun: (id) => `/tracer/insights/runs/${id}/`,
      insightsRunUnits: (id) => `/tracer/insights/runs/${id}/units/`,
      insightsRunAsk: (id) => `/tracer/insights/runs/${id}/ask/`,
      insightsEstimate: () => "/tracer/insights/estimate/",
    },
  },
}));
vi.mock("src/sections/projects/LLMTracing/TraceFilterPanel", () => ({
  default: () => null,
}));

import { setInsightsHubOverride } from "src/sections/insights-hub/insightsHubFlag";
import { setWhyExplainerOverride } from "src/sections/insights-hub/why/whyExplainerFlag";
import { reportSeed } from "src/sections/insights-hub/why/whyApi";
import {
  MODEL_EVENT,
  explanation,
} from "src/sections/insights-hub/why/__tests__/whyFixtures";
import NewReport from "../NewReport";

const AFTER = ["2026-11-24T22:00:00.000Z", "2026-12-02T00:00:00.000Z"];
const ok = (result) => Promise.resolve({ data: { status: true, result } });

// Where Back lands.
function Landed() {
  const { pathname } = useLocation();
  return <div data-testid="landed">{pathname}</div>;
}

function renderReport(seed) {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  const theme = createTheme({ palette: palette("light"), typography });
  return render(
    <AuthContext.Provider
      value={{ authenticated: true, user: {}, role: "workspace_member" }}
    >
      <QueryClientProvider client={client}>
        <ThemeProvider theme={theme}>
          <MemoryRouter initialEntries={["/new"]}>
            <Routes>
              <Route
                path="/new"
                element={
                  <NewReport
                    projectId="p1"
                    seed={seed}
                    configs={[]}
                    onCancel={() => {}}
                    onStarted={() => {}}
                  />
                }
              />
              <Route path="*" element={<Landed />} />
            </Routes>
          </MemoryRouter>
        </ThemeProvider>
      </QueryClientProvider>
    </AuthContext.Provider>,
  );
}

const flags = (on) => {
  setInsightsHubOverride(on);
  setWhyExplainerOverride(on);
};
const banner = () => screen.queryByTestId("from-explanation");
// The scopes the report counted.
const countedScopes = () =>
  mocks.post.mock.calls
    .filter(([url, body]) => url === "/tracer/insights/estimate/" && body?.scope)
    .map(([, body]) => body.scope);

beforeEach(() => {
  window.matchMedia = vi.fn(() => ({
    matches: true,
    addListener: () => {},
    removeListener: () => {},
    addEventListener: () => {},
    removeEventListener: () => {},
  }));
  mocks.readQuery.mockImplementation(() => ok({ configs: [] }));
  mocks.post.mockImplementation((url, body) =>
    url === "/tracer/insights/estimate/" && !body?.action
      ? ok({ population: 240, population_is_lower_bound: false })
      : url === "/tracer/insights/estimate/"
        ? ok({ credits_estimate: null })
        : Promise.reject(new Error(`unexpected ${url}`)),
  );
});

afterEach(() => {
  setInsightsHubOverride(null);
  setWhyExplainerOverride(null);
  vi.clearAllMocks();
});

describe("a new report from a change explanation", () => {
  it("names the explanation and starts from its question", () => {
    flags(true);
    renderReport(reportSeed(explanation()));
    expect(banner()).toHaveTextContent("From Why did Task completion drop?");
    expect(screen.getByRole("textbox", { name: /^Question/ })).toHaveValue(
      "What do traces with Prompt v2.4 do differently from other versions?",
    );
  });

  it("goes back to the explanation", () => {
    flags(true);
    renderReport(reportSeed(explanation()));
    fireEvent.click(screen.getByRole("button", { name: "Back" }));
    expect(screen.getByTestId("landed")).toHaveTextContent(
      "/dashboard/insights/p1/reports/why/e1",
    );
  });

  it("reads the traffic after the change", async () => {
    flags(true);
    renderReport(reportSeed(explanation()));
    await waitFor(() => expect(countedScopes().length).toBeGreaterThan(0));
    const [filter] = countedScopes().at(-1).filters;
    expect(filter.column_id).toBe("created_at");
    expect(filter.filter_config.filter_value).toEqual(AFTER);
  });

  it("reads the model's traffic after the change when a model leads", async () => {
    flags(true);
    const leads = explanation({ result: { cause_event_id: MODEL_EVENT } });
    renderReport(reportSeed(leads));
    expect(screen.getByRole("textbox", { name: /^Question/ })).toHaveValue(
      "What do traces with claude-haiku-5-5 do differently from other models?",
    );
    await waitFor(() => expect(countedScopes().length).toBeGreaterThan(0));
    const { filters } = countedScopes().at(-1);
    expect(filters[0]).toMatchObject({
      column_id: "model",
      filter_config: { filter_op: "in", filter_value: ["claude-haiku-5-5"] },
    });
    expect(filters[1].filter_config.filter_value).toEqual(AFTER);
  });

  it("keeps the plain hand-off line with the explainer flag off", () => {
    flags(false);
    renderReport(reportSeed(explanation()));
    expect(banner()).toBeNull();
    expect(screen.queryByRole("button", { name: "Back" })).toBeNull();
    expect(
      screen.getByText(/From Change explanation · Whole project · Nov 24 – Dec 1/),
    ).toBeInTheDocument();
  });

  it("keeps the plain hand-off line for a seed from anywhere else", () => {
    flags(true);
    renderReport({
      unit: "traces",
      question: "What do these have in common?",
      source: "Instant eval: Was it resolved?",
      label: "Past 7D",
    });
    expect(banner()).toBeNull();
    expect(
      screen.getByText(/From Instant eval: Was it resolved\? · Past 7D/),
    ).toBeInTheDocument();
  });
});
