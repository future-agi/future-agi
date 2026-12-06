import { describe, expect, it, vi } from "vitest";
import { render, screen, within } from "@testing-library/react";
import { ThemeProvider, createTheme } from "@mui/material/styles";

import { palette } from "src/theme/palette";
import { LIVE_TRIAL_STATE } from "src/api/simulate-environments/liveRun.constants";
import { LIVE_STAGE_TYPE } from "../stageRegistry.constants";
import {
  LIVE_EVAL_KIND,
  LIVE_EVAL_STATUS,
  LIVE_SUBGOAL_RESULT,
} from "../liveRunView.constants";
import LiveRunRightPane from "../LiveRunRightPane";

const theme = createTheme({ palette: palette("light") });

function renderRightPane(props) {
  return render(
    <ThemeProvider theme={theme}>
      <LiveRunRightPane {...props} />
    </ThemeProvider>,
  );
}

const PENDING_EVIDENCE = {
  turns: [],
  subgoals: [
    {
      name: "Verify account ownership",
      passed: null,
      result: LIVE_SUBGOAL_RESULT.PENDING,
      reason: null,
      judged: false,
    },
    {
      name: "Confirm refund policy",
      passed: null,
      result: LIVE_SUBGOAL_RESULT.PENDING,
      reason: null,
      judged: false,
    },
  ],
  evals: [
    {
      id: "eval-1",
      name: "Policy adherence",
      kind: LIVE_EVAL_KIND.EVALUATION,
      score: null,
      passed: null,
      reason: null,
      status: LIVE_EVAL_STATUS.PENDING,
      required: true,
    },
    {
      id: "eval-2",
      name: "Tone & empathy",
      kind: LIVE_EVAL_KIND.METRIC,
      score: null,
      passed: null,
      reason: null,
      status: LIVE_EVAL_STATUS.PENDING,
      required: false,
    },
  ],
  recording: null,
  listen: null,
  final: false,
};

describe("LiveRunRightPane", () => {
  it("renders populated pending sub-goals and configured evals with loading indicators while a voice call is running", () => {
    renderRightPane({
      trial: {
        call_execution_id: "call-running-1",
        state: LIVE_TRIAL_STATE.RUNNING,
      },
      evidence: PENDING_EVIDENCE,
      stageType: LIVE_STAGE_TYPE.CALL,
    });

    const subgoalsSection = screen.getByTestId("live-subgoals-section");
    expect(subgoalsSection).toHaveTextContent("Sub-goals · 0 of 2");
    expect(subgoalsSection).toHaveTextContent("Verify account ownership");
    expect(subgoalsSection).toHaveTextContent("Confirm refund policy");
    expect(
      within(subgoalsSection).queryByText(
        "Sub-goals update as the scenario progresses.",
      ),
    ).toBeNull();

    const subgoalRows =
      within(subgoalsSection).getAllByTestId("live-subgoal-row");
    expect(subgoalRows).toHaveLength(2);
    subgoalRows.forEach((row) => {
      expect(row).toHaveAttribute("data-status", "loading");
      expect(row).toHaveTextContent("in progress");
      expect(
        within(row).getByTestId("live-subgoal-loading-indicator"),
      ).toBeInTheDocument();
    });

    const evalsSection = screen.getByTestId("live-evals-section");
    expect(evalsSection).toHaveTextContent("Policy adherence");
    expect(evalsSection).toHaveTextContent("Required");
    expect(evalsSection).toHaveTextContent("Tone & empathy");
    expect(
      within(evalsSection).queryByText(
        "Evaluations score once the scenario finishes.",
      ),
    ).toBeNull();

    const evalRows = within(evalsSection).getAllByTestId("live-eval-row");
    expect(evalRows).toHaveLength(2);
    evalRows.forEach((row) => {
      expect(row).toHaveAttribute("data-status", "loading");
      expect(row).toHaveTextContent("After the call");
      expect(
        within(row).getByTestId("live-eval-loading-indicator"),
      ).toBeInTheDocument();
    });
  });

  it("shows stage-appropriate waiting labels for chat and tool-log runs and switches to Grading… / Scoring… while grading", () => {
    const { rerender } = renderRightPane({
      trial: {
        call_execution_id: "call-chat-1",
        state: LIVE_TRIAL_STATE.RUNNING,
      },
      evidence: PENDING_EVIDENCE,
      stageType: LIVE_STAGE_TYPE.CHAT,
    });

    const evalsSection = screen.getByTestId("live-evals-section");
    within(evalsSection)
      .getAllByTestId("live-eval-row")
      .forEach((row) => {
        expect(row).toHaveTextContent("After the conversation");
      });

    rerender(
      <ThemeProvider theme={theme}>
        <LiveRunRightPane
          trial={{
            call_execution_id: "call-chat-1",
            state: LIVE_TRIAL_STATE.GRADING,
          }}
          evidence={PENDING_EVIDENCE}
          stageType={LIVE_STAGE_TYPE.CHAT}
        />
      </ThemeProvider>,
    );

    within(screen.getByTestId("live-subgoals-section"))
      .getAllByTestId("live-subgoal-row")
      .forEach((row) => {
        expect(row).toHaveAttribute("data-status", "loading");
        expect(row).toHaveTextContent("Grading…");
      });

    within(screen.getByTestId("live-evals-section"))
      .getAllByTestId("live-eval-row")
      .forEach((row) => {
        expect(row).toHaveAttribute("data-status", "loading");
        expect(row).toHaveTextContent("Scoring…");
      });
  });

  it("renders queued sub-goals and evals cleanly without active spinners", () => {
    renderRightPane({
      trial: {
        call_execution_id: "call-queued-1",
        state: LIVE_TRIAL_STATE.QUEUED,
      },
      evidence: PENDING_EVIDENCE,
      stageType: LIVE_STAGE_TYPE.CALL,
    });

    const subgoalRows = screen.getAllByTestId("live-subgoal-row");
    expect(subgoalRows).toHaveLength(2);
    subgoalRows.forEach((row) => {
      expect(row).toHaveAttribute("data-status", "queued");
      expect(row).toHaveTextContent("—");
      expect(
        within(row).queryByTestId("live-subgoal-loading-indicator"),
      ).toBeNull();
    });

    const evalRows = screen.getAllByTestId("live-eval-row");
    expect(evalRows).toHaveLength(2);
    evalRows.forEach((row) => {
      expect(row).toHaveAttribute("data-status", "pending");
      expect(row).toHaveTextContent("—");
      expect(
        within(row).queryByTestId("live-eval-loading-indicator"),
      ).toBeNull();
    });
  });

  it("flips sub-goals and evals from pending loading rows to graded verdicts and scores while keeping async pending evals scoring", () => {
    const { rerender } = renderRightPane({
      trial: {
        call_execution_id: "call-1",
        state: LIVE_TRIAL_STATE.RUNNING,
      },
      evidence: PENDING_EVIDENCE,
      stageType: LIVE_STAGE_TYPE.CALL,
    });

    expect(screen.getByTestId("live-subgoals-section")).toHaveTextContent(
      "Sub-goals · 0 of 2",
    );

    rerender(
      <ThemeProvider theme={theme}>
        <LiveRunRightPane
          trial={{
            call_execution_id: "call-1",
            state: LIVE_TRIAL_STATE.DONE,
          }}
          evidence={{
            turns: [],
            subgoals: [
              {
                name: "Verify account ownership",
                passed: true,
                result: LIVE_SUBGOAL_RESULT.PASSED,
                reason: "Verified email and last four digits.",
                judged: false,
              },
              {
                name: "Confirm refund policy",
                passed: false,
                result: LIVE_SUBGOAL_RESULT.FAILED,
                reason: "Skipped refund window confirmation.",
                judged: true,
              },
              {
                name: "Preserve add-ons",
                passed: null,
                result: LIVE_SUBGOAL_RESULT.NOT_APPLICABLE,
                reason: null,
                judged: false,
              },
            ],
            evals: [
              {
                id: "eval-1",
                name: "Policy adherence",
                kind: LIVE_EVAL_KIND.EVALUATION,
                score: 0.92,
                passed: true,
                reason: "Followed policy accurately.",
                status: LIVE_EVAL_STATUS.SUCCEEDED,
                required: true,
              },
              {
                id: "eval-2",
                name: "Tone & empathy",
                kind: LIVE_EVAL_KIND.METRIC,
                score: null,
                passed: null,
                reason: null,
                status: LIVE_EVAL_STATUS.PENDING,
                required: false,
              },
              {
                id: "eval-3",
                name: "Compliance check",
                kind: LIVE_EVAL_KIND.CHECKPOINT,
                score: null,
                passed: null,
                reason: null,
                status: LIVE_EVAL_STATUS.TIMED_OUT,
                required: false,
              },
            ],
            recording: null,
            listen: null,
            final: true,
          }}
          stageType={LIVE_STAGE_TYPE.CALL}
        />
      </ThemeProvider>,
    );

    const subgoalsSection = screen.getByTestId("live-subgoals-section");
    expect(subgoalsSection).toHaveTextContent("Sub-goals · 1 of 3");
    const subgoalRows =
      within(subgoalsSection).getAllByTestId("live-subgoal-row");
    expect(subgoalRows[0]).toHaveAttribute("data-status", "passed");
    expect(subgoalRows[0]).toHaveTextContent("passed");
    expect(subgoalRows[1]).toHaveAttribute("data-status", "failed");
    expect(subgoalRows[1]).toHaveTextContent("missed");
    expect(subgoalRows[2]).toHaveAttribute("data-status", "unmeasured");
    expect(subgoalRows[2]).toHaveTextContent("not applicable");

    const evalRows = within(
      screen.getByTestId("live-evals-section"),
    ).getAllByTestId("live-eval-row");
    expect(evalRows[0]).toHaveAttribute("data-status", "scored");
    expect(evalRows[0]).toHaveTextContent("92");
    expect(evalRows[1]).toHaveAttribute("data-status", "loading");
    expect(evalRows[1]).toHaveTextContent("Scoring…");
    expect(
      within(evalRows[1]).getByTestId("live-eval-loading-indicator"),
    ).toBeInTheDocument();
    expect(evalRows[2]).toHaveAttribute("data-status", "pending");
    expect(evalRows[2]).toHaveTextContent("Timed out");
  });

  it("supports retry button when error alert is rendered", () => {
    const onRetry = vi.fn();
    renderRightPane({
      trial: {
        call_execution_id: "call-err",
        state: LIVE_TRIAL_STATE.RUNNING,
      },
      evidence: null,
      isError: true,
      onRetry,
    });
    expect(screen.getByTestId("live-right-pane-error")).toBeInTheDocument();
    expect(screen.getByTestId("live-right-pane-retry")).toBeInTheDocument();
  });
});
