import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { HelmetProvider } from "react-helmet-async";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { fireEvent, render, screen, within } from "@testing-library/react";

import { palette } from "src/theme/palette";
import { typography } from "src/theme/typography";

import RunDetailSection from "../RunDetailSection";
import { runsApi } from "../testing/runsApi";

// A run is stopped and resumed on its own page, also when it has called no tool.

vi.mock("ag-grid-react", () => import("../../logs/__tests__/fakeAgGrid"));

const state = vi.hoisted(() => ({ level: 8, get: vi.fn(), post: vi.fn() }));
vi.mock("src/contexts/OrganizationContext", () => ({
  useOrganization: () => ({ orgLevel: state.level }),
}));
vi.mock("src/utils/axios", async (importOriginal) => {
  const actual = await importOriginal();
  return {
    ...actual,
    default: { ...actual.default, get: state.get, post: state.post },
  };
});
vi.mock("../RunsLoggingNotice", () => ({ default: () => null }));
vi.mock("../../logs/RequestDetailDrawer", () => ({ default: () => null }));
vi.mock("../../shell/page-status", async (importOriginal) => ({
  ...(await importOriginal()),
  isGatewayPageHidden: () => false,
}));

const RUN = "run-1";
const GUARD = `/agentcc/mcp/runs/${RUN}/guard/`;
const DAY = 24 * 60 * 60 * 1000;

const guard = (stopped) => ({
  org_id: "org-1",
  run_id: RUN,
  stopped,
  stop_reason: "",
  calls: 0,
  max_calls: null,
  on_breach: "",
  paused: false,
});

const modelCall = (ageMs) => ({
  id: "a",
  request_id: "req-a",
  model: "gpt-4o-mini",
  provider: "openai",
  status_code: 200,
  is_error: false,
  latency_ms: 10,
  cost: "0.000042",
  total_tokens: 14,
  agent_id: "support-agent",
  agent_run_id: RUN,
  agent_step: "plan",
  started_at: new Date(Date.now() - ageMs).toISOString(),
});

function openRun(ageMs) {
  const runs = runsApi([modelCall(ageMs)]);
  state.get.mockImplementation(async (url, ...rest) =>
    url === GUARD
      ? { data: { status: true, result: guard(false) } }
      : runs(url, ...rest),
  );
  render(
    <HelmetProvider>
      <QueryClientProvider
        client={
          new QueryClient({ defaultOptions: { queries: { retry: false } } })
        }
      >
        <ThemeProvider
          theme={createTheme({ palette: palette("light"), typography })}
        >
          <MemoryRouter initialEntries={[`/dashboard/gateway/runs/${RUN}`]}>
            <Routes>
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

const guardReads = () =>
  state.get.mock.calls.filter(([url]) => url === GUARD).length;

beforeEach(() => {
  state.level = 8;
  state.get.mockReset();
  state.post.mockReset();
});

describe("stopping a run on its page", () => {
  it("stops and resumes a run that has called only models", async () => {
    state.post.mockImplementation(async (url) => ({
      data: { status: true, result: guard(url.endsWith("/stop/")) },
    }));
    openRun(60_000);
    const section = await screen.findByRole("region", { name: "Run guard" });
    expect(await within(section).findByText("Running")).toBeInTheDocument();
    fireEvent.click(within(section).getByRole("button", { name: "Stop run" }));
    const dialog = await screen.findByRole("dialog");
    fireEvent.click(within(dialog).getByRole("button", { name: "Stop run" }));
    expect(await within(section).findByText("Stopped")).toBeInTheDocument();
    expect(state.post.mock.calls[0][0]).toBe(`/agentcc/mcp/runs/${RUN}/stop/`);
    fireEvent.click(
      within(section).getByRole("button", { name: "Resume run", hidden: true }),
    );
    expect(await within(section).findByText("Running")).toBeInTheDocument();
    expect(state.post.mock.calls[1][0]).toBe(
      `/agentcc/mcp/runs/${RUN}/resume/`,
    );
  });

  it.each([
    ["a run without a request for more than seven days", 8 * DAY, 8],
    ["a member of the organization", 60_000, 3],
  ])("has no stop for %s", async (_name, ageMs, level) => {
    state.level = level;
    openRun(ageMs);
    expect(
      await screen.findByRole("list", { name: "Run timeline" }),
    ).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Stop run" })).toBeNull();
    expect(guardReads()).toBe(0);
  });
});
