import { describe, expect, it, vi } from "vitest";
import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { createTheme, ThemeProvider } from "@mui/material/styles";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { palette } from "src/theme/palette";
import { typography } from "src/theme/typography";
import { LIVE_RUN_STATUS } from "src/api/simulate-environments/liveRun.constants";
import { RUN_STOP_CONFIRMED_BY, RUN_STOP_KIND } from "../liveStop.constants";
import { RUN_STOP_STATUS } from "src/api/simulate-environments/runLifecycle";
import LiveRunHeader from "../LiveRunHeader";

vi.mock("src/sections/common/simulation/hooks/useCancelExecution", () => ({
  useCancelExecution: () => ({ mutate: vi.fn(), isPending: false }),
}));

vi.mock("../../../../../hooks/useSimulationAccess", () => ({
  default: () => ({ canEdit: true, canRun: true }),
}));

const theme = createTheme({ palette: palette("light"), typography });

function renderLiveRunHeader(props) {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  return render(
    <QueryClientProvider client={queryClient}>
      <ThemeProvider theme={theme}>
        <LiveRunHeader executionId="exec-1" envName="Support Line" {...props} />
      </ThemeProvider>
    </QueryClientProvider>,
  );
}

function buildLiveRun(overrides = {}) {
  return {
    test_execution_id: "exec-1",
    ordinal: 4,
    status: LIVE_RUN_STATUS.RUNNING,
    counts: {
      total: 10,
      queued: 3,
      running: 1,
      grading: 0,
      done: 6,
      passed: 5,
      failed: 1,
      not_scored: 0,
      interrupted: 0,
      not_started: 0,
    },
    versions: {
      agent_label: "v2",
      environment_label: "v1",
      suite_label: "v3",
    },
    stop: null,
    stops: [],
    resume: null,
    ...overrides,
  };
}

describe("LiveRunHeader summary", () => {
  it("leaves no empty gap when the run has no time to show", () => {
    renderLiveRunHeader({ run: buildLiveRun() });
    expect(screen.getByTestId("live-header-summary")).toHaveTextContent(
      "1 failed · 0 not scored · Support Line · environment v1",
    );
  });
});

describe("LiveRunHeader status chip tooltip", () => {
  it("puts retried count and original stop history in the status chip tooltip with no extra header text", async () => {
    const user = userEvent.setup();
    const originalStop = {
      status: RUN_STOP_STATUS.CONFIRMED,
      kind: RUN_STOP_KIND.SANDBOX,
      provider: null,
      requested_at: "2026-12-04T10:16:00.000Z",
      confirmed_at: "2026-12-04T10:16:20.000Z",
      confirmed_by: RUN_STOP_CONFIRMED_BY.SANDBOX_ABSENT,
    };

    renderLiveRunHeader({
      run: buildLiveRun({
        status: LIVE_RUN_STATUS.RUNNING,
        stop: originalStop,
        stops: [originalStop],
        resume: { retried_count: 3 },
      }),
    });

    const header = screen.getByTestId("live-run-header");
    expect(header).not.toHaveTextContent(/retried/i);

    const statusChip = screen.getByTestId("live-run-status-chip");
    expect(statusChip).toHaveTextContent("Running");

    await user.hover(statusChip);
    const tooltip = await screen.findByRole("tooltip");
    expect(tooltip).toHaveTextContent(
      /^3 retried after the stop · Stopped at .+ \(sandbox verified gone at .+\)$/,
    );
  });

  it("lists multiple historical stops newest first in the status chip tooltip", async () => {
    const user = userEvent.setup();
    const earlierStop = {
      status: RUN_STOP_STATUS.UNCONFIRMED,
      kind: RUN_STOP_KIND.PROVIDER,
      provider: "Vapi",
      requested_at: "2026-12-04T10:10:00.000Z",
      confirmed_at: null,
      confirmed_by: RUN_STOP_CONFIRMED_BY.PROVIDER_CALL_OPEN,
    };
    const newestStop = {
      status: RUN_STOP_STATUS.CONFIRMED,
      kind: RUN_STOP_KIND.SANDBOX,
      provider: null,
      requested_at: "2026-12-04T10:45:00.000Z",
      confirmed_at: "2026-12-04T10:45:20.000Z",
      confirmed_by: RUN_STOP_CONFIRMED_BY.SANDBOX_ABSENT,
    };

    renderLiveRunHeader({
      run: buildLiveRun({
        status: LIVE_RUN_STATUS.RUNNING,
        stop: newestStop,
        // Intentionally pass oldest-first to verify newest-first normalization.
        stops: [earlierStop, newestStop],
        resume: { retried_count: 2 },
      }),
    });

    await user.hover(screen.getByTestId("live-run-status-chip"));
    const tooltip = await screen.findByRole("tooltip");
    const tooltipText = tooltip.textContent || "";
    const newestIndex = tooltipText.indexOf("sandbox verified gone");
    const earlierIndex = tooltipText.indexOf("Vapi didn't confirm");
    expect(tooltipText).toContain("2 retried after the stop");
    expect(newestIndex).toBeGreaterThan(-1);
    expect(earlierIndex).toBeGreaterThan(newestIndex);
  });

  it("renders no stop tooltip on a fresh running run with no stops or retries", async () => {
    const user = userEvent.setup();
    renderLiveRunHeader({
      run: buildLiveRun(),
    });

    await user.hover(screen.getByTestId("live-run-status-chip"));
    expect(screen.queryByRole("tooltip")).toBeNull();
  });
});
