import React from "react";
import { describe, expect, it, vi, beforeEach } from "vitest";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { HelmetProvider } from "react-helmet-async";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { render, screen, within } from "@testing-library/react";

import { palette } from "src/theme/palette";
import { typography } from "src/theme/typography";

import RunDetailSection from "../RunDetailSection";
import { runsApi } from "../testing/runsApi";

// A run's timeline lists its denied MCP tool calls among its requests (the
// gateway projects each one into the Logs). The timeline reads each row's
// status through statusOf, so a denied call reads "Denied", never "0".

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

const ANSWERED = {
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
  agent_run_id: "run-1",
  agent_step: "plan",
  started_at: "2026-11-20T10:00:00Z",
};

const DENIED = {
  id: "d",
  request_id: "mcp_evt_01",
  model: "",
  provider: "mcp",
  status_code: 0,
  is_error: true,
  error_code: "agent_run_stopped",
  error_source: "gateway",
  error_category: "denied",
  error_message: "",
  latency_ms: 2,
  cost: "0",
  total_tokens: 0,
  agent_id: "support-agent",
  agent_run_id: "run-1",
  started_at: "2026-11-20T10:00:05Z",
  metadata: {
    mcp_tool_call_id: "evt_01",
    mcp_tool: "support-tools__lookup_order",
    denied_by: "run_guard",
    request_kind: "mcp_tool_call",
  },
};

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
  mockGet.mockImplementation(runsApi([DENIED, ANSWERED]));
});

describe("a run's timeline with a denied tool call", () => {
  it("reads Denied for the denied call", async () => {
    renderAt("/dashboard/gateway/runs/run-1");
    const timeline = await screen.findByRole("list", { name: "Run timeline" });
    const denied = within(timeline).getByRole("button", {
      name: "Open request mcp_evt_01",
    });
    expect(within(denied).getByText("Denied")).toBeInTheDocument();
    expect(within(denied).queryByText(/^0$/)).toBeNull();
  });

  it("keeps the answered call's status", async () => {
    renderAt("/dashboard/gateway/runs/run-1");
    const timeline = await screen.findByRole("list", { name: "Run timeline" });
    const answered = within(timeline).getByRole("button", {
      name: "Open request req-a",
    });
    expect(within(answered).getByText("200")).toBeInTheDocument();
    expect(within(answered).queryByText("Denied")).toBeNull();
  });
});
