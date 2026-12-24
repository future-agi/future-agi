import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { HelmetProvider } from "react-helmet-async";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { render, screen, within } from "@testing-library/react";

import { palette } from "src/theme/palette";
import { typography } from "src/theme/typography";

import RunsSection from "../RunsSection";
import RunDetailSection from "../RunDetailSection";
import { runsApi } from "../testing/runsApi";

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
const FIRST = new Date(2026, 10, 20, 10, 0, 12, 345);
const LAST = new Date(2026, 10, 24, 6, 41, 30, 678);

const row = (over) => ({
  request_id: `req-${over.id}`,
  model: "gpt-4o-mini",
  provider: "openai",
  status_code: 200,
  is_error: false,
  latency_ms: 10,
  cost: 0.1,
  total_tokens: 14,
  agent_id: "support-agent",
  agent_run_id: "run-1",
  ...over,
});

const RUN_ROWS = [
  row({ id: "b", started_at: LAST.toISOString(), agent_step: "final" }),
  row({
    id: "a",
    started_at: FIRST.toISOString(),
    agent_step: "plan",
    cost: 0.2,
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

beforeEach(() => {
  mockGet.mockReset();
  vi.useFakeTimers({ toFake: ["Date"] });
  vi.setSystemTime(NOW);
});
afterEach(() => vi.useRealTimers());

describe("Runs words (g24c)", () => {
  it("run detail shows a rounded spend, a human duration and a non-wrapping offset", async () => {
    mockGet.mockImplementation(runsApi([RUN_ROWS[1], RUN_ROWS[0]]));
    renderAt("/dashboard/gateway/runs/run-1");
    const summary = within(
      await screen.findByRole("group", { name: "Summary" }),
    );
    expect(summary.getByText("Cost").parentElement).toHaveTextContent("$0.30");
    expect(summary.getByText("Cost").parentElement.textContent).not.toMatch(
      /0000000/,
    );
    const duration = summary.getByText("Duration").parentElement.textContent;
    expect(duration).toMatch(/\d+ h \d+ m/);
    expect(duration).not.toMatch(/\d{4,} s|\.\d\d s/);
    const offset = await screen.findByText(/^\+\d+ h \d+ m( \d+ s)?$/);
    expect(getComputedStyle(offset).whiteSpace).toBe("nowrap");
  });

  it("the runs list shows the duration in hours and minutes", async () => {
    mockGet.mockImplementation(runsApi(RUN_ROWS));
    renderAt("/dashboard/gateway/runs");
    await screen.findAllByRole("link", { name: "Open run" });
    const grid = screen.getByTestId("ag-grid");
    expect(grid.textContent).toMatch(/\d+ h \d+ m/);
    expect(grid.textContent).not.toMatch(/\d{4,} s/);
    expect(grid.textContent).toContain("$0.30");
  });
});
