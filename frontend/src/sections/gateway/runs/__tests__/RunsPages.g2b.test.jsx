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

// Dates A13/X-3: the runs list's Last call and the run page's Started /
// Earliest loaded call are ruled event times: absolute, in a <time> with the
// full timestamp as its title. No age, no raw millisecond string.

vi.mock("ag-grid-react", () => import("../../logs/__tests__/fakeAgGrid"));

const { mockGet } = vi.hoisted(() => ({ mockGet: vi.fn() }));
vi.mock("src/utils/axios", () => ({
  default: { get: (...args) => mockGet(...args) },
  endpoints: { gateway: { requestLogs: "/agentcc/request-logs/" } },
}));
vi.mock("../../logs/RequestDetailDrawer", () => ({ default: () => null }));
vi.mock("../../context/useGatewayContext", () => ({
  useGatewayContext: () => ({ gatewayId: "" }),
}));
vi.mock("../../shell/page-status", async (importOriginal) => ({
  ...(await importOriginal()),
  isGatewayPageHidden: () => false,
}));

// "Today" is 2026-11-24 12:00 local.
const NOW = new Date(2026, 10, 24, 12, 0, 0);
const FIRST = new Date(2026, 10, 20, 10, 0, 12, 345);
const LAST = new Date(2026, 10, 24, 6, 41, 30, 678);
const OLD = new Date(2025, 11, 31, 23, 59, 8, 111);

const row = (over) => ({
  request_id: `req-${over.id}`,
  model: "gpt-4o-mini",
  provider: "openai",
  status_code: 200,
  is_error: false,
  latency_ms: 10,
  cost: "0.000042",
  total_tokens: 14,
  agent_id: "support-agent",
  agent_run_id: "run-1",
  ...over,
});

const RUN_ROWS = [
  row({ id: "b", started_at: LAST.toISOString(), agent_step: "final" }),
  row({ id: "a", started_at: FIRST.toISOString(), agent_step: "plan" }),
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

const timeFor = (scope, date) =>
  scope.querySelector(`time[datetime="${date.toISOString()}"]`);

describe("Runs times (G2b)", () => {
  it("the runs list's Last call is a ruled <time>", async () => {
    mockGet.mockResolvedValue({ data: { count: 2, results: RUN_ROWS } });
    renderAt("/dashboard/gateway/runs");
    await screen.findAllByRole("link", { name: "Open run" });
    const grid = screen.getByTestId("ag-grid");
    const time = timeFor(grid, LAST);
    expect(time).not.toBeNull();
    expect(time.textContent).toBe("06:41 AM");
    expect(time.getAttribute("title")).toMatch(/Nov 24, 2026, 06:41:30 AM/);
    expect(grid.textContent).not.toMatch(/\bago\b|just now|:30\.678/i);
  });

  it("Last call carries the year when the call is not from this year", async () => {
    mockGet.mockResolvedValue({
      data: {
        count: 1,
        results: [
          row({ id: "o", started_at: OLD.toISOString() }),
          row({ id: "p", started_at: OLD.toISOString() }),
        ],
      },
    });
    renderAt("/dashboard/gateway/runs");
    await screen.findAllByRole("link", { name: "Open run" });
    const time = timeFor(screen.getByTestId("ag-grid"), OLD);
    expect(time.textContent).toBe("Dec 31, 2025, 11:59 PM");
    expect(time.getAttribute("title")).toMatch(/Dec 31, 2025, 11:59:08 PM/);
  });

  it("the run page's Started is a ruled <time>", async () => {
    mockGet.mockResolvedValue({
      data: { count: 2, results: [RUN_ROWS[1], RUN_ROWS[0]] },
    });
    renderAt("/dashboard/gateway/runs/run-1");
    const summary = within(
      await screen.findByRole("group", { name: "Summary" }),
    );
    const started = summary.getByText("Started").parentElement;
    const time = timeFor(started, FIRST);
    expect(time).not.toBeNull();
    expect(time.textContent).toBe("Nov 20, 10:00 AM");
    expect(time.getAttribute("title")).toMatch(/Nov 20, 2026, 10:00:12 AM/);
    expect(started.textContent).not.toMatch(/\bago\b|:12\.345/);
  });

  it("the partial run page's Earliest loaded call is a ruled <time>", async () => {
    mockGet.mockResolvedValue({
      data: { count: 700, results: [RUN_ROWS[1], RUN_ROWS[0]] },
    });
    renderAt("/dashboard/gateway/runs/run-1");
    const summary = within(
      await screen.findByRole("group", { name: "Summary" }),
    );
    const item = summary.getByText("Earliest loaded call").parentElement;
    expect(timeFor(item, FIRST)).not.toBeNull();
  });
});
