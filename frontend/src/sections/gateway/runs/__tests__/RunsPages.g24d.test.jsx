import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { HelmetProvider } from "react-helmet-async";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { render, screen } from "@testing-library/react";

import { palette } from "src/theme/palette";
import { typography } from "src/theme/typography";

import RunsSection from "../RunsSection";
import RunDetailSection from "../RunDetailSection";
import { readRun } from "../runModel";
import { runsApi, serverRuns } from "../testing/runsApi";

// g24d: float-noise costs and card durations.
// Dates A13/X-3: the runs list's Last call and the run page's Started /
// Earliest loaded call are ruled event times: absolute, in a <time> with the
// full timestamp as its title. No age, no raw millisecond string.

vi.mock("ag-grid-react", () => import("../../logs/__tests__/fakeAgGrid"));

const { mockGet } = vi.hoisted(() => ({ mockGet: vi.fn() }));
vi.mock("src/utils/axios", () => ({
  default: { get: (...args) => mockGet(...args) },
  endpoints: {
    gateway: {
      requestLogs: "/agentcc/request-logs/",
      agentRuns: "/agentcc/agent-runs/",
      agentRunSummary: "/agentcc/agent-runs/summary/",
    },
  },
}));
vi.mock("../RunsLoggingNotice", () => ({ default: () => null }));
vi.mock("../../logs/RequestDetailDrawer", () => ({ default: () => null }));
vi.mock("../../shell/page-status", async (importOriginal) => ({
  ...(await importOriginal()),
  isGatewayPageHidden: () => false,
}));

// "Today" is 2026-11-24 12:00 local.
const NOW = new Date(2026, 10, 24, 12, 0, 0);

const row = (over) => ({
  request_id: `req-${over.id}`,
  model: "gpt-4o-mini",
  provider: "openai",
  status_code: 200,
  is_error: false,
  latency_ms: 10,
  cost: 0.04,
  total_tokens: 14,
  agent_id: "support-agent",
  agent_run_id: "run-1",
  ...over,
});

// Per-call costs that are already float noise on the wire.
const ROWS = [
  row({
    id: "a",
    started_at: new Date(2026, 10, 22, 3, 37).toISOString(),
    agent_step: "plan",
    cost: 0.026000000000000002,
  }),
  row({
    id: "b",
    started_at: new Date(2026, 10, 22, 3, 38).toISOString(),
    agent_step: "plan",
    cost: 0.018000000000000002,
  }),
  row({
    id: "c",
    started_at: new Date(2026, 10, 24, 3, 50).toISOString(),
    agent_step: "final",
    cost: 0.07600000000000001,
    latency_ms: 173580300,
  }),
];

function renderAt(url) {
  return render(
    <HelmetProvider>
      <QueryClientProvider
        client={
          new QueryClient({ defaultOptions: { queries: { retry: false } } })
        }
      >
        <ThemeProvider
          theme={createTheme({ palette: palette("light"), typography })}
        >
          <MemoryRouter initialEntries={[url]}>
            <Routes>
              <Route path="/dashboard/gateway/runs" element={<RunsSection />} />
              <Route
                path="/dashboard/gateway/runs/:runId"
                element={<RunDetailSection />}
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
  vi.useFakeTimers({ toFake: ["Date"] });
  vi.setSystemTime(NOW);
});
afterEach(() => vi.useRealTimers());

describe("Runs numbers (g24d)", () => {
  it("run detail prints no float noise in KPI, timeline or steps", async () => {
    mockGet.mockImplementation(runsApi(ROWS));
    const { container } = renderAt("/dashboard/gateway/runs/run-1");
    await screen.findByRole("group", { name: "Summary" });
    await screen.findByRole("list", { name: "Run timeline" });
    expect(container.textContent).not.toMatch(/\d{9,}/);
    expect(container.textContent).toContain("$0.026");
    expect(container.textContent).toContain("$0.018");
    expect(container.textContent).toContain("$0.12");
  });

  it("run cards print a rounded spend and a human duration", async () => {
    const { default: RunCards } = await import("../RunCards");
    const runs = serverRuns(ROWS).map(readRun);
    const { container } = render(
      <MemoryRouter>
        <ThemeProvider
          theme={createTheme({ palette: palette("light"), typography })}
        >
          <RunCards rows={runs} onOpen={() => {}} />
        </ThemeProvider>
      </MemoryRouter>,
    );
    expect(container.textContent).toContain("$0.12");
    expect(container.textContent).not.toMatch(/0000000|\d{9,}/);
    expect(container.textContent).not.toMatch(/\d+\.\d\d s/);
    expect(container.textContent).toMatch(/\d+ h \d+ m/);
  });

  it("the runs grid prints the rounded spend", async () => {
    mockGet.mockImplementation(runsApi(ROWS));
    renderAt("/dashboard/gateway/runs");
    await screen.findAllByRole("link", { name: "Open run" });
    expect(screen.getByTestId("ag-grid").textContent).toContain("$0.12");
    expect(screen.getByTestId("ag-grid").textContent).not.toMatch(/0000000/);
  });
});
