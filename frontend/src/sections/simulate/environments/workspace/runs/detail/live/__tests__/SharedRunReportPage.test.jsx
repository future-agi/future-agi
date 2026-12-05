import React from "react";
import { HelmetProvider } from "react-helmet-async";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { http, HttpResponse } from "msw";
import { setupServer } from "msw/node";
import {
  afterAll,
  afterEach,
  beforeAll,
  beforeEach,
  describe,
  expect,
  it,
} from "vitest";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { fireEvent, render, screen } from "@testing-library/react";
import { userEvent } from "@testing-library/user-event";
import { palette } from "src/theme/palette";
import { analyticsUrl } from "src/utils/analytics-url";
import {
  LIVE_VIEW_FIXTURES,
  LIVE_VIEW_IDS,
} from "src/api/simulate-environments/__mocks__/liveView";
import SharedRunReportPage from "../SharedRunReportPage";
import { RUN_SHARE_COPY } from "../runShare.constants";

const server = setupServer();
const testTheme = createTheme({ palette: palette("light") });

const RICH_SHARED_REPORT = {
  ...LIVE_VIEW_FIXTURES.sharedRunReport,
  trials: [
    ...LIVE_VIEW_FIXTURES.sharedRunReport.trials,
    {
      call_execution_id: LIVE_VIEW_IDS.callExecutionFailedId,
      scenario_id: "55555555-5555-4555-8555-555555555552",
      scenario_key: "billing-refund-ineligible__t1",
      scenario_name: "Ineligible refund after 90 days",
      persona_label: "Frustrated customer",
      trial_index: 1,
      critical: false,
      state: "done",
      verdict: "failed",
      ended_reason: {
        code: "agent_policy_violation",
        domain: "agent",
        text: "Promised a refund outside the 30-day window.",
      },
      started_at: "2026-12-04T10:13:15.000Z",
      ended_at: "2026-12-04T10:14:20.000Z",
      turn_count: 8,
    },
    {
      call_execution_id: LIVE_VIEW_IDS.callExecutionRunningId,
      scenario_id: "55555555-5555-4555-8555-555555555553",
      scenario_key: "cancel-subscription__t1",
      scenario_name: "Cancel annual subscription",
      persona_label: "Impatient executive",
      trial_index: 1,
      critical: true,
      state: "interrupted",
      verdict: null,
      ended_reason: {
        code: "user_canceled",
        domain: "infrastructure",
        text: "Stopped before the call finished.",
      },
      started_at: "2026-12-04T10:14:25.000Z",
      ended_at: "2026-12-04T10:16:45.000Z",
      turn_count: 3,
    },
    {
      call_execution_id: LIVE_VIEW_IDS.callExecutionQueuedId,
      scenario_id: "55555555-5555-4555-8555-555555555554",
      scenario_key: "address-change__t1",
      scenario_name: "Update shipping address",
      persona_label: "Polite caller",
      trial_index: 1,
      critical: false,
      state: "not_started",
      verdict: null,
      ended_reason: {
        code: "user_canceled",
        domain: "infrastructure",
        text: "Didn't start — the run was stopped.",
      },
      started_at: null,
      ended_at: null,
      turn_count: 0,
    },
  ],
};

function renderReportRoute(initialUrl) {
  const queryClient = new QueryClient({
    defaultOptions: {
      queries: { retry: false },
    },
  });

  return render(
    <HelmetProvider>
      <ThemeProvider theme={testTheme}>
        <QueryClientProvider client={queryClient}>
          <MemoryRouter initialEntries={[initialUrl]}>
            <Routes>
              <Route
                path="/shared-runs/:token"
                element={<SharedRunReportPage />}
              />
              <Route
                path="/shared/runs/:token"
                element={<SharedRunReportPage />}
              />
            </Routes>
          </MemoryRouter>
        </QueryClientProvider>
      </ThemeProvider>
    </HelmetProvider>,
  );
}

describe("SharedRunReportPage (T18, E2E-15)", () => {
  beforeAll(() => {
    server.listen({ onUnhandledRequest: "error" });
  });

  beforeEach(() => {
    server.use(
      http.get("*/simulate/v3/shared-runs/:token/", ({ params }) => {
        if (params.token !== LIVE_VIEW_IDS.shareToken) {
          return HttpResponse.json(
            {
              status: false,
              code: "not_found",
              detail: "Shared run link revoked or expired.",
            },
            { status: 404 },
          );
        }
        return HttpResponse.json(RICH_SHARED_REPORT);
      }),
    );
  });

  afterEach(() => {
    server.resetHandlers();
  });

  afterAll(() => {
    server.close();
  });

  it("renders finished run results cleanly on /shared-runs/:token with zero Stop, Run again, or Listen live controls", async () => {
    renderReportRoute(`/shared-runs/${LIVE_VIEW_IDS.shareToken}`);

    expect(
      await screen.findByRole(
        "heading",
        { name: "Customer Support Line" },
        { timeout: 10000 },
      ),
    ).toBeInTheDocument();
    expect(screen.getByText("Run 3")).toBeInTheDocument();
    expect(screen.getByText("Read-only")).toBeInTheDocument();
    expect(screen.getByText("50% passed")).toBeInTheDocument();
    expect(
      screen.getByText(/agent v4 · env v2 · suite v7/),
    ).toBeInTheDocument();
    expect(screen.getByText(/2 of 4 evaluated/)).toBeInTheDocument();

    // Critical bar
    expect(screen.getByText("Critical scenarios")).toBeInTheDocument();
    expect(screen.getByText("1/2 passed")).toBeInTheDocument();
    expect(screen.getByText("0 failed")).toBeInTheDocument();

    // Stop history
    expect(screen.getByText("Stop history")).toBeInTheDocument();
    expect(
      screen.getByText(/Stopped: Vapi confirmed every call ended/),
    ).toBeInTheDocument();

    // Trials table rows and plain-English ended_reason
    expect(screen.getByText("Eligible refund request")).toBeInTheDocument();
    expect(
      screen.getByText("Ineligible refund after 90 days"),
    ).toBeInTheDocument();
    expect(
      screen.getByText("Promised a refund outside the 30-day window."),
    ).toBeInTheDocument();
    expect(
      screen.getByText("Didn't start — the run was stopped."),
    ).toBeInTheDocument();

    // T18 strict read-only invariant: zero mutating or live-monitoring controls
    expect(
      screen.queryByRole("button", { name: /stop/i }),
    ).not.toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: /run again|retry|resume|re-run/i }),
    ).not.toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: /listen/i }),
    ).not.toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: /add evals|debug failures|share/i }),
    ).not.toBeInTheDocument();
    expect(screen.queryByRole("checkbox")).not.toBeInTheDocument();
  });

  it("also renders via the backend-generated /shared/runs/:token path", async () => {
    renderReportRoute(`/shared/runs/${LIVE_VIEW_IDS.shareToken}`);

    expect(
      await screen.findByRole(
        "heading",
        { name: "Customer Support Line" },
        { timeout: 10000 },
      ),
    ).toBeInTheDocument();
    expect(screen.getByText("Eligible refund request")).toBeInTheDocument();
  });

  it("filters and searches trials read-only and restores rows with Clear filters", async () => {
    renderReportRoute(`/shared-runs/${LIVE_VIEW_IDS.shareToken}`);

    await screen.findByText("Eligible refund request", {}, { timeout: 10000 });
    const user = userEvent.setup();

    await user.click(screen.getByRole("button", { name: /^Failed/i }));
    expect(
      screen.getByText("Ineligible refund after 90 days"),
    ).toBeInTheDocument();
    expect(
      screen.queryByText("Eligible refund request"),
    ).not.toBeInTheDocument();

    fireEvent.change(
      screen.getByPlaceholderText(
        RUN_SHARE_COPY.report.trials.searchPlaceholder,
      ),
      { target: { value: "nonexistent-scenario" } },
    );
    expect(
      screen.getByText(RUN_SHARE_COPY.report.trials.noMatchTitle),
    ).toBeInTheDocument();

    await user.click(
      screen.getByRole("button", {
        name: RUN_SHARE_COPY.report.trials.clearFilters,
      }),
    );
    expect(screen.getByText("Eligible refund request")).toBeInTheDocument();
    expect(
      screen.getByText("Ineligible refund after 90 days"),
    ).toBeInTheDocument();
  });

  it("renders a clean revoked/expired 404 state without leaking backend text", async () => {
    renderReportRoute("/shared-runs/shr_revoked_token");

    expect(
      await screen.findByRole("heading", {
        name: RUN_SHARE_COPY.report.notFoundTitle,
      }),
    ).toBeInTheDocument();
    expect(
      screen.getByText(RUN_SHARE_COPY.report.notFoundDescription),
    ).toBeInTheDocument();
    expect(
      screen.queryByText(/Shared run link revoked or expired/i),
    ).not.toBeInTheDocument();
    expect(
      screen.queryByRole("button", {
        name: RUN_SHARE_COPY.report.retryButton,
      }),
    ).not.toBeInTheDocument();
  });

  it("renders a recoverable error state with Try again on 500", async () => {
    let attempts = 0;
    server.use(
      http.get("*/simulate/v3/shared-runs/:token/", () => {
        attempts += 1;
        if (attempts === 1) {
          return HttpResponse.json(
            { detail: "Internal server error" },
            { status: 500 },
          );
        }
        return HttpResponse.json(RICH_SHARED_REPORT);
      }),
    );

    renderReportRoute(`/shared-runs/${LIVE_VIEW_IDS.shareToken}`);

    expect(
      await screen.findByRole("heading", {
        name: RUN_SHARE_COPY.report.loadErrorTitle,
      }),
    ).toBeInTheDocument();

    const user = userEvent.setup();
    await user.click(
      screen.getByRole("button", { name: RUN_SHARE_COPY.report.retryButton }),
    );

    expect(
      await screen.findByRole(
        "heading",
        { name: "Customer Support Line" },
        { timeout: 10000 },
      ),
    ).toBeInTheDocument();
  });

  it("never renders listen_url even if a malformed payload includes extra fields", async () => {
    server.use(
      http.get("*/simulate/v3/shared-runs/:token/", () =>
        HttpResponse.json({
          ...RICH_SHARED_REPORT,
          listen_live: {
            available: true,
            url: "wss://secret.vapi.example/listen",
          },
          listen_url: "wss://secret.vapi.example/listen",
        }),
      ),
    );

    renderReportRoute(`/shared-runs/${LIVE_VIEW_IDS.shareToken}`);

    await screen.findByRole(
      "heading",
      { name: "Customer Support Line" },
      { timeout: 10000 },
    );
    expect(document.body.textContent).not.toContain("secret.vapi.example");
    expect(
      screen.queryByRole("button", { name: /listen/i }),
    ).not.toBeInTheDocument();
  });

  it("paginates large 500-trial shared reports instead of rendering all rows at once", async () => {
    const manyTrials = Array.from({ length: 500 }, (_, index) => ({
      call_execution_id: `44444444-4444-4444-8444-${String(index + 1).padStart(12, "0")}`,
      scenario_id: `55555555-5555-4555-8555-${String(index + 1).padStart(12, "0")}`,
      scenario_key: `scenario-${index + 1}__t1`,
      scenario_name: `Scenario #${index + 1}`,
      persona_label: "Standard caller",
      trial_index: 1,
      critical: false,
      state: "done",
      verdict: "passed",
      ended_reason: null,
      started_at: "2026-12-04T10:12:04.000Z",
      ended_at: "2026-12-04T10:13:04.000Z",
      turn_count: 4,
    }));
    server.use(
      http.get("*/simulate/v3/shared-runs/:token/", () =>
        HttpResponse.json({
          ...RICH_SHARED_REPORT,
          counts: {
            total: 500,
            queued: 0,
            running: 0,
            grading: 0,
            done: 500,
            passed: 500,
            failed: 0,
            not_scored: 0,
            interrupted: 0,
            not_started: 0,
          },
          trials: manyTrials,
        }),
      ),
    );

    renderReportRoute(`/shared-runs/${LIVE_VIEW_IDS.shareToken}`);

    expect(
      await screen.findByText("Scenario #1", {}, { timeout: 10000 }),
    ).toBeInTheDocument();
    expect(screen.getByText("Scenario #25")).toBeInTheDocument();
    expect(screen.queryByText("Scenario #26")).not.toBeInTheDocument();
    expect(screen.getByText(/1–25 of 500|1-25 of 500/)).toBeInTheDocument();
  });

  it("formats real trial duration_ms and duration_s values instead of 0s", async () => {
    server.use(
      http.get("*/simulate/v3/shared-runs/:token/", () =>
        HttpResponse.json({
          ...RICH_SHARED_REPORT,
          trials: [
            {
              call_execution_id: "55555555-5555-4555-8555-555555555601",
              scenario_id: "55555555-5555-4555-8555-555555555701",
              scenario_key: "dur-ms",
              scenario_name: "Duration from duration_ms",
              persona_label: "Caller 1",
              trial_index: 1,
              critical: false,
              state: "done",
              verdict: "passed",
              ended_reason: null,
              started_at: "2026-12-04T10:12:00.000Z",
              ended_at: "2026-12-04T10:12:00.000Z",
              duration_ms: 4200,
              turn_count: 2,
            },
            {
              call_execution_id: "55555555-5555-4555-8555-555555555602",
              scenario_id: "55555555-5555-4555-8555-555555555702",
              scenario_key: "dur-subsec",
              scenario_name: "Subsecond duration_ms",
              persona_label: "Caller 2",
              trial_index: 1,
              critical: false,
              state: "done",
              verdict: "passed",
              ended_reason: null,
              started_at: "2026-12-04T10:12:00.000Z",
              ended_at: "2026-12-04T10:12:00.000Z",
              duration_ms: 450,
              turn_count: 2,
            },
            {
              call_execution_id: "55555555-5555-4555-8555-555555555603",
              scenario_id: "55555555-5555-4555-8555-555555555703",
              scenario_key: "dur-s",
              scenario_name: "Duration from duration_s",
              persona_label: "Caller 3",
              trial_index: 1,
              critical: false,
              state: "done",
              verdict: "passed",
              ended_reason: null,
              started_at: null,
              ended_at: null,
              duration_s: 65,
              turn_count: 4,
            },
          ],
        }),
      ),
    );

    renderReportRoute(`/shared-runs/${LIVE_VIEW_IDS.shareToken}`);
    expect(
      await screen.findByText("Duration from duration_ms"),
    ).toBeInTheDocument();
    expect(screen.getByText("4s")).toBeInTheDocument();
    expect(screen.getByText("0.5s")).toBeInTheDocument();
    expect(screen.getByText("1m 5s")).toBeInTheDocument();
  });

  it("redacts run share tokens from analytics URLs on both public route patterns", () => {
    expect(analyticsUrl(`/shared-runs/${LIVE_VIEW_IDS.shareToken}`)).toBe(
      "/shared-runs/:token",
    );
    expect(analyticsUrl(`/shared/runs/${LIVE_VIEW_IDS.shareToken}`)).toBe(
      "/shared/runs/:token",
    );
  });
});
