import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { createElement } from "react";
import PropTypes from "prop-types";
import {
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { createTheme, ThemeProvider } from "@mui/material/styles";
import { palette } from "src/theme/palette";
import { typography } from "src/theme/typography";
import {
  LIVE_RUN_STATUS,
  LIVE_TRIAL_STATE,
  LIVE_TRIAL_VERDICT,
} from "src/api/simulate-environments/liveRun";
import {
  LIVE_VIEW_FIXTURES,
  LIVE_VIEW_IDS,
} from "src/api/simulate-environments/__mocks__/liveView";
import { RUN_COST_STATE } from "src/api/simulate-environments/runCost";
import { RUN_STOP_CONFIRMED_BY, RUN_STOP_KIND } from "../liveStop.constants";
import { RUN_STOP_STATUS } from "src/api/simulate-environments/runLifecycle";
import RunResultsHeader from "../RunResultsHeader";

vi.mock("src/utils/axios", async (importOriginal) => {
  const actual = await importOriginal();
  return {
    ...actual,
    default: {
      get: vi.fn(),
    },
  };
});

const axios = (await import("src/utils/axios")).default;
const clone = (value) => JSON.parse(JSON.stringify(value));
const theme = createTheme({ palette: palette("light"), typography });

function renderHeader(props, queryClient) {
  function Wrapper({ children }) {
    return createElement(
      QueryClientProvider,
      { client: queryClient },
      createElement(ThemeProvider, { theme }, children),
    );
  }
  Wrapper.propTypes = { children: PropTypes.node };

  return render(createElement(RunResultsHeader, props), { wrapper: Wrapper });
}

function buildRun(overrides = {}) {
  return {
    ...clone(LIVE_VIEW_FIXTURES.snapshotRunning.run),
    status: LIVE_RUN_STATUS.COMPLETED,
    ended_at: "2026-12-04T10:17:15.000Z",
    counts: {
      total: 52,
      queued: 0,
      running: 0,
      grading: 0,
      done: 52,
      passed: 33,
      failed: 18,
      not_scored: 1,
      interrupted: 0,
      not_started: 0,
    },
    ...overrides,
  };
}

describe("RunResultsHeader (F18, D5, T20, T22)", () => {
  let queryClient;

  beforeEach(() => {
    axios.get.mockReset();
    queryClient = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });
  });

  afterEach(() => {
    queryClient.clear();
  });

  it.each([
    [LIVE_RUN_STATUS.COMPLETED, "Completed"],
    [LIVE_RUN_STATUS.STOPPED, "Stopped"],
    [LIVE_RUN_STATUS.STOP_UNCONFIRMED, "Stop not confirmed"],
    [LIVE_RUN_STATUS.CLEANUP_FAILED, "Cleanup failed"],
    [LIVE_RUN_STATUS.FAILED, "Failed"],
    [LIVE_RUN_STATUS.INTERRUPTED, "Interrupted"],
  ])(
    "renders derived terminal status chip for %s as %s",
    (status, expectedLabel) => {
      renderHeader(
        {
          run: buildRun({ status }),
          cost: clone(LIVE_VIEW_FIXTURES.costProvisional),
        },
        queryClient,
      );

      const statusChip = screen.getByTestId("run-results-status-chip");
      expect(statusChip).toHaveTextContent(expectedLabel);
      if (
        status === LIVE_RUN_STATUS.STOP_UNCONFIRMED ||
        status === LIVE_RUN_STATUS.CLEANUP_FAILED
      ) {
        expect(statusChip.textContent).not.toBe("Stopped");
      }
    },
  );

  it("renders pass rate, evaluated of requested, and provisional credits button that opens RunCostDrawer", () => {
    const cost = clone(LIVE_VIEW_FIXTURES.costProvisional);
    renderHeader(
      {
        run: buildRun(),
        cost,
        envName: "Customer Support Line",
      },
      queryClient,
    );

    expect(screen.getByText("Run 3")).toBeInTheDocument();
    expect(screen.getByTestId("run-results-status-chip")).toHaveTextContent(
      "Completed",
    );
    expect(screen.getByTestId("run-results-pass-rate")).toHaveTextContent(
      "65% passed",
    );
    expect(
      screen.getByTestId("run-results-evaluated-requested"),
    ).toHaveTextContent("52 evaluated of 52 requested");

    const costButton = screen.getByTestId("run-results-cost-button");
    expect(costButton).toHaveTextContent("14.5 credits · provisional");

    fireEvent.click(costButton);

    expect(screen.getByTestId("run-cost-drawer")).toBeInTheDocument();
    expect(screen.getByTestId("run-cost-drawer-total")).toHaveTextContent(
      "14.5 credits",
    );
    expect(screen.getByTestId("run-cost-state-badge")).toHaveTextContent(
      "Provisional",
    );
  });

  it("T20: stopped run shows only finished trials in pass rate and evaluated count while unfinished stay interrupted/not started", () => {
    const stoppedRun = buildRun({
      status: LIVE_RUN_STATUS.STOPPED,
      counts: {
        total: 43,
        queued: 0,
        running: 0,
        grading: 0,
        done: 16,
        passed: 12,
        failed: 2,
        not_scored: 2,
        interrupted: 12,
        not_started: 15,
      },
      stop: {
        status: "confirmed",
        kind: "sandbox",
        provider: null,
        requested_at: "2026-12-04T10:16:00.000Z",
        confirmed_at: "2026-12-04T10:16:20.000Z",
        confirmed_by: "sandbox_deleted",
        reason: null,
        check_window_minutes: 5,
        cleanup_grace_minutes: 10,
      },
    });
    const finalCost = {
      ...clone(LIVE_VIEW_FIXTURES.costProvisional),
      credits_total: 314,
      state: RUN_COST_STATE.FINAL,
      final_reason: "Usage sealed.",
    };

    renderHeader({ run: stoppedRun, cost: finalCost }, queryClient);

    expect(screen.getByTestId("run-results-status-chip")).toHaveTextContent(
      "Stopped",
    );
    // 12 / (12 + 2) = 86% — unfinished 27 trials are NOT counted as failed
    expect(screen.getByTestId("run-results-pass-rate")).toHaveTextContent(
      "86% passed",
    );
    expect(
      screen.getByTestId("run-results-evaluated-requested"),
    ).toHaveTextContent("16 evaluated of 43 requested");
    expect(screen.getByTestId("run-results-cost-button")).toHaveTextContent(
      "314 credits · final",
    );
    expect(screen.getByTestId("run-results-subline")).toHaveTextContent(
      "12 interrupted · 15 not started",
    );
  });

  it("does not render cost button or fetch cost while the run is still active (non-terminal)", () => {
    renderHeader(
      {
        executionId: LIVE_VIEW_IDS.testExecutionId,
        run: buildRun({ status: LIVE_RUN_STATUS.RUNNING }),
      },
      queryClient,
    );

    expect(axios.get).not.toHaveBeenCalled();
    expect(screen.queryByTestId("run-results-cost-button")).toBeNull();
  });

  it("fetches cost via useRunCost when terminal and no cost prop is passed", async () => {
    axios.get.mockResolvedValueOnce({
      data: clone(LIVE_VIEW_FIXTURES.costProvisional),
    });

    renderHeader(
      {
        executionId: LIVE_VIEW_IDS.testExecutionId,
        run: buildRun({ status: LIVE_RUN_STATUS.COMPLETED }),
      },
      queryClient,
    );

    await waitFor(() =>
      expect(screen.getByTestId("run-results-cost-button")).toHaveTextContent(
        "14.5 credits · provisional",
      ),
    );
  });

  it("supports custom shareSlot for LV-F14 and default onShare button", () => {
    const onShare = vi.fn();
    const { rerender } = renderHeader(
      {
        run: buildRun(),
        cost: clone(LIVE_VIEW_FIXTURES.costProvisional),
        onShare,
      },
      queryClient,
    );

    fireEvent.click(screen.getByTestId("run-results-header-share-button"));
    expect(onShare).toHaveBeenCalledTimes(1);

    rerender(
      createElement(RunResultsHeader, {
        run: buildRun(),
        cost: clone(LIVE_VIEW_FIXTURES.costProvisional),
        shareSlot: createElement(
          "button",
          { type: "button" },
          "Custom Share LV-F14",
        ),
      }),
    );

    expect(
      screen.getByTestId("run-results-header-share-slot"),
    ).toHaveTextContent("Custom Share LV-F14");
  });

  it("renders Cost unavailable when cost fails and delegates drawer control when renderCostDrawer is false", () => {
    const onOpenCost = vi.fn();
    const { rerender } = renderHeader(
      {
        run: buildRun(),
        cost: null,
        costError: true,
      },
      queryClient,
    );
    expect(
      screen.getByTestId("run-results-cost-unavailable"),
    ).toHaveTextContent("Cost unavailable");

    rerender(
      createElement(RunResultsHeader, {
        run: buildRun(),
        cost: clone(LIVE_VIEW_FIXTURES.costProvisional),
        onOpenCost,
        renderCostDrawer: false,
      }),
    );
    fireEvent.click(screen.getByTestId("run-results-cost-button"));
    expect(onOpenCost).toHaveBeenCalledTimes(1);
    expect(screen.queryByTestId("run-cost-drawer")).toBeNull();
  });

  it("uses neutral Run title fallback when ordinal is missing, keeps strictly 2 lines with no stop history row, and renders compact reliabilitySlot", () => {
    renderHeader(
      {
        run: buildRun({ ordinal: null, status: LIVE_RUN_STATUS.FAILED }),
        cost: clone(LIVE_VIEW_FIXTURES.costProvisional),
        reliabilitySlot: createElement(
          "span",
          { "data-testid": "compact-reliability-slot" },
          "i",
        ),
      },
      queryClient,
    );

    expect(screen.getByText("Run")).toBeInTheDocument();
    expect(screen.queryByText("Run complete")).toBeNull();
    expect(screen.queryByTestId("run-results-stop-history-slot")).toBeNull();
    expect(screen.queryByTestId("run-stop-history-line")).toBeNull();
    expect(screen.getByTestId("run-results-primary-line")).toBeInTheDocument();
    expect(screen.getByTestId("run-results-subline")).toBeInTheDocument();
    expect(screen.getByTestId("compact-reliability-slot")).toBeInTheDocument();
  });

  it("puts retried count and full newest-first stop history inside the status chip tooltip with no extra header text", async () => {
    const user = userEvent.setup();
    const earlierStop = {
      status: RUN_STOP_STATUS.UNCONFIRMED,
      kind: RUN_STOP_KIND.PROVIDER,
      provider: "Retell",
      requested_at: "2026-12-04T10:12:00.000Z",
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

    renderHeader(
      {
        run: buildRun({
          status: LIVE_RUN_STATUS.COMPLETED,
          stop: newestStop,
          stops: [earlierStop, newestStop],
          resume: { retried_count: 3 },
        }),
        cost: clone(LIVE_VIEW_FIXTURES.costProvisional),
      },
      queryClient,
    );

    const header = screen.getByTestId("run-results-header");
    expect(header).not.toHaveTextContent(/retried/i);
    expect(screen.queryByTestId("run-stop-history-line")).toBeNull();

    await user.hover(screen.getByTestId("run-results-status-chip"));
    const tooltip = await screen.findByRole("tooltip");
    const tooltipText = tooltip.textContent || "";
    expect(tooltipText).toContain("3 retried after the stop · Stopped at");
    expect(tooltipText.indexOf("sandbox verified gone")).toBeGreaterThan(-1);
    expect(tooltipText.indexOf("Retell didn't confirm")).toBeGreaterThan(
      tooltipText.indexOf("sandbox verified gone"),
    );
  });

  it("shows No scored trials instead of 0% passed when all evaluated trials are unmeasured", () => {
    const trials = [
      {
        call_execution_id: "c1",
        state: LIVE_TRIAL_STATE.DONE,
        verdict: LIVE_TRIAL_VERDICT.UNMEASURED,
      },
      {
        call_execution_id: "c2",
        state: LIVE_TRIAL_STATE.INTERRUPTED,
        verdict: null,
      },
    ];

    renderHeader(
      {
        run: buildRun({ status: LIVE_RUN_STATUS.INTERRUPTED, counts: null }),
        trials,
        cost: clone(LIVE_VIEW_FIXTURES.costProvisional),
      },
      queryClient,
    );

    expect(screen.getByTestId("run-results-pass-rate")).toHaveTextContent(
      "No scored trials",
    );
    expect(
      screen.getByTestId("run-results-evaluated-requested"),
    ).toHaveTextContent("1 evaluated of 2 requested");
  });

  it("renders 'Stop requested' chip on run-results-status-chip for settled endpoint stops", () => {
    renderHeader(
      {
        run: buildRun({
          status: LIVE_RUN_STATUS.STOP_UNCONFIRMED,
          stop: {
            status: "requested",
            kind: "endpoint",
            provider: null,
            requested_at: "2026-12-05T02:02:00Z",
            confirmed_at: null,
            confirmed_by: null,
          },
        }),
        cost: clone(LIVE_VIEW_FIXTURES.costProvisional),
      },
      queryClient,
    );

    const statusChip = screen.getByTestId("run-results-status-chip");
    expect(statusChip).toHaveTextContent("Stop requested");
    expect(statusChip).not.toHaveTextContent("Stop not confirmed");
  });

  it("keeps evaluated count non-shrinking on line 1, lets runLabel shrink, and isolates envName truncation on line 2", () => {
    renderHeader(
      {
        run: buildRun({
          counts: {
            total: 4,
            done: 4,
            passed: 3,
            failed: 1,
            not_scored: 0,
            interrupted: 0,
            not_started: 0,
          },
        }),
        runLabel: "Run 12 · Very Long Custom Simulation Run Title",
        envName: "e2e-lv-chat_code_agent_happy-very-long-environment-name-0001",
        cost: clone(LIVE_VIEW_FIXTURES.costProvisional),
      },
      queryClient,
    );

    const runLabelEl = screen.getByTestId("run-results-run-label");
    expect(runLabelEl).toHaveStyle({ minWidth: "0" });
    expect(runLabelEl).not.toHaveStyle({ flexShrink: "0" });

    const evaluatedEl = screen.getByTestId("run-results-evaluated-requested");
    expect(evaluatedEl).toHaveStyle({
      whiteSpace: "nowrap",
      flexShrink: "0",
    });

    const sublineEnv = screen.getByTestId("run-results-subline-env");
    expect(sublineEnv).toHaveTextContent(
      "e2e-lv-chat_code_agent_happy-very-long-environment-name-0001",
    );
    expect(sublineEnv).toHaveStyle({ minWidth: "0" });

    const sublineTrailing = screen.getByTestId("run-results-subline-trailing");
    expect(sublineTrailing).toHaveStyle({ flexShrink: "0" });
  });

  // jsdom has no layout, so this pins the rules that keep the buttons off the
  // run's details.
  it("moves the buttons to a row of their own when they don't fit beside the run's details", () => {
    renderHeader(
      {
        run: buildRun(),
        cost: clone(LIVE_VIEW_FIXTURES.costProvisional),
        onBack: vi.fn(),
        actions: createElement("button", { type: "button" }, "Run evals"),
      },
      queryClient,
    );

    const header = screen.getByTestId("run-results-header");
    const identity = screen.getByTestId("run-results-header-identity");
    const actions = screen.getByTestId("run-results-header-actions");
    expect(Array.from(header.children)).toEqual([identity, actions]);
    expect(header).toHaveStyle({ flexWrap: "wrap" });
    // Sized by its first line; a basis of 0 would let the buttons stay and cover it.
    expect(identity).toHaveStyle({ flexBasis: "auto", maxWidth: "100%" });
    // Too narrow even alone, the line wraps instead of cutting the run's name.
    expect(screen.getByTestId("run-results-primary-line")).toHaveStyle({
      flexWrap: "wrap",
    });
    expect(actions).toHaveStyle({ flexWrap: "wrap" });
    expect(within(actions).getByText("Run evals")).toBeInTheDocument();
  });

  it("uses reliability.scenario_pass_rate on multi-trial runs when scenario_result_counts is present and falls back to trial pass rate when absent", async () => {
    const user = userEvent.setup();
    const multiTrialRun = buildRun({
      counts: {
        total: 12,
        queued: 0,
        running: 0,
        grading: 0,
        done: 12,
        passed: 9,
        failed: 3,
        not_scored: 0,
        interrupted: 0,
        not_started: 0,
      },
    });
    const reliability = {
      k: 3,
      scenario_pass_rate: 50,
      scenario_result_counts: {
        passed: 2,
        failed: 1,
        flaky: 1,
        not_scored: 0,
        scored: 4,
      },
      trials_passed: 9,
      trials_evaluated: 12,
    };

    const { rerender } = renderHeader(
      {
        run: multiTrialRun,
        cost: clone(LIVE_VIEW_FIXTURES.costProvisional),
        reliability,
      },
      queryClient,
    );

    // 9/12 trials passed (75%), but only 2/4 scenarios passed all 3 trials (50%).
    const passRateChip = screen.getByTestId("run-results-pass-rate");
    expect(passRateChip).toHaveTextContent("50% passed");
    await user.hover(passRateChip);
    const tooltip = await screen.findByRole("tooltip");
    expect(tooltip).toHaveTextContent(
      "2 of 4 scenarios passed all 3 trials · 1 scenario failed · 1 flaky",
    );
    expect(tooltip).not.toHaveTextContent("9 passed");
    expect(tooltip).not.toHaveTextContent("3 failed");

    // Without scenario_result_counts, falls back to trial-level pass rate (75%).
    rerender(
      createElement(RunResultsHeader, {
        run: multiTrialRun,
        cost: clone(LIVE_VIEW_FIXTURES.costProvisional),
        reliability: {
          k: 3,
          scenario_pass_rate: null,
          scenario_result_counts: null,
        },
      }),
    );
    expect(screen.getByTestId("run-results-pass-rate")).toHaveTextContent(
      "75% passed",
    );
  });

  it("hides the pass-rate chip while reliability is pending on a multi-trial run so trial rate does not flash before scenario rate settles", () => {
    const multiTrialRun = buildRun({
      counts: {
        total: 12,
        queued: 0,
        running: 0,
        grading: 0,
        done: 12,
        passed: 9,
        failed: 3,
        not_scored: 0,
        interrupted: 0,
        not_started: 0,
      },
    });
    const settledReliability = {
      k: 3,
      scenario_pass_rate: 50,
      scenario_result_counts: {
        passed: 2,
        failed: 1,
        flaky: 1,
        not_scored: 0,
        scored: 4,
      },
      trials_passed: 9,
      trials_evaluated: 12,
    };

    const { rerender } = renderHeader(
      {
        run: multiTrialRun,
        cost: clone(LIVE_VIEW_FIXTURES.costProvisional),
        reliability: null,
        reliabilityPending: true,
      },
      queryClient,
    );

    expect(screen.queryByTestId("run-results-pass-rate")).toBeNull();
    expect(screen.queryByText("75% passed")).toBeNull();
    expect(screen.queryByText("No scored trials")).toBeNull();

    rerender(
      createElement(RunResultsHeader, {
        run: multiTrialRun,
        cost: clone(LIVE_VIEW_FIXTURES.costProvisional),
        reliability: settledReliability,
        reliabilityPending: false,
      }),
    );
    expect(screen.getByTestId("run-results-pass-rate")).toHaveTextContent(
      "50% passed",
    );

    rerender(
      createElement(RunResultsHeader, {
        run: multiTrialRun,
        cost: clone(LIVE_VIEW_FIXTURES.costProvisional),
        reliability: null,
        reliabilityPending: false,
      }),
    );
    expect(screen.getByTestId("run-results-pass-rate")).toHaveTextContent(
      "75% passed",
    );
  });
});
