import { describe, expect, it, vi } from "vitest";
import { Table, TableBody, TableRow } from "@mui/material";
import { fireEvent, render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { render as renderWithTheme } from "src/utils/test-utils";

import { CellSkeleton, Field, Score, UnscoredEval } from "../traceCells";
import { SUB_GOAL_VERDICT } from "src/api/simulate-environments/subGoals";
import { mapCallRow } from "src/api/simulate-environments/runCalls";
import { TraceCell } from "../traceRowCells";
import { callRowOutcome } from "../traceTable.constants";

describe("Field (persona cell attribute)", () => {
  it("wraps a long value instead of cutting it off", () => {
    const traits =
      "Detail-oriented, Questioning, Anxious, Impatient, Talks over the agent";
    render(<Field icon="solar:tag-linear" label="Traits" value={traits} />);
    const value = screen.getByText(traits);
    expect(getComputedStyle(value).whiteSpace).not.toBe("nowrap");
    expect(getComputedStyle(value).textOverflow).not.toBe("ellipsis");
  });

  it("renders nothing for an empty value", () => {
    const { container } = render(
      <Field icon="solar:tag-linear" label="Traits" value="" />,
    );
    expect(container).toBeEmptyDOMElement();
  });
});

describe("CellSkeleton", () => {
  // Each bar starts its shimmer cycle when it mounts; offsetting it by how far
  // the page clock is into a cycle keeps bars that mount later in step.
  const phaseAt = (now) => {
    const spy = vi.spyOn(performance, "now").mockReturnValue(now);
    try {
      const { container, unmount } = render(<CellSkeleton />);
      const phase = container
        .querySelector(".MuiSkeleton-root")
        .style.getPropertyValue("--skeleton-phase");
      unmount();
      return phase;
    } finally {
      spy.mockRestore();
    }
  };

  it("starts each bar at the page clock's point in the 2s shimmer cycle", () => {
    expect(phaseAt(12345)).toBe("-345ms");
  });

  it("gives bars mounted a whole number of cycles apart the same phase", () => {
    const early = phaseAt(1880);
    expect(early).toBe("-1880ms");
    expect(phaseAt(1880 + 2000 * 7)).toBe(early);
  });
});

describe("Sub-goal cell tooltips (Score & UnscoredEval)", () => {
  it("shows name, passed verdict, grader reason, and cited evidence on hover", async () => {
    renderWithTheme(
      <Score
        isSubGoal
        result={{
          id: "sg-1",
          kind: "sub_goal",
          name: "resolves_due_dates",
          score: 1,
          passed: true,
          verdict: SUB_GOAL_VERDICT.PASSED,
          reason: "Confirmed the invoice is due on Tuesday.",
          evidence: ["transcript"],
          citedTurn: 3,
        }}
      />,
    );

    fireEvent.mouseOver(screen.getByText("100%"));
    const tooltip = await screen.findByRole("tooltip");
    expect(tooltip).toHaveTextContent("resolves_due_dates");
    expect(tooltip).toHaveTextContent("Passed");
    expect(tooltip).toHaveTextContent(
      "Confirmed the invoice is due on Tuesday.",
    );
    expect(tooltip).toHaveTextContent("Turn 3");
    expect(tooltip).toHaveTextContent("From the transcript");
  });

  it("shows name, failed verdict, grader reason, and cited turn on hover", async () => {
    renderWithTheme(
      <Score
        isSubGoal
        result={{
          id: "sg-2",
          kind: "sub_goal",
          name: "assigns_team",
          score: 0,
          passed: false,
          verdict: SUB_GOAL_VERDICT.FAILED,
          reason: "Routed the ticket to billing instead of support.",
          citedTurn: 5,
        }}
      />,
    );

    fireEvent.mouseOver(screen.getByText("0%"));
    const tooltip = await screen.findByRole("tooltip");
    expect(tooltip).toHaveTextContent("assigns_team");
    expect(tooltip).toHaveTextContent("Failed");
    expect(tooltip).toHaveTextContent(
      "Routed the ticket to billing instead of support.",
    );
    expect(tooltip).toHaveTextContent("Turn 5");
  });

  it("shows skipped verdict and grader reason on unscored sub-goal cells", async () => {
    renderWithTheme(
      <UnscoredEval
        isSubGoal
        columnName="applies_waiver"
        result={{
          id: "sg-3",
          kind: "sub_goal",
          name: "applies_waiver",
          status: "skipped",
          verdict: SUB_GOAL_VERDICT.SKIPPED,
          unscoredResult: "not_applicable",
          reason: "Caller never asked for a waiver.",
        }}
      />,
    );

    fireEvent.mouseOver(screen.getByText("Not scored"));
    const tooltip = await screen.findByRole("tooltip");
    expect(tooltip).toHaveTextContent("applies_waiver");
    expect(tooltip).toHaveTextContent("Skipped");
    expect(tooltip).toHaveTextContent("Caller never asked for a waiver.");
  });

  it("shows No reason recorded when a skipped sub-goal has no stored reason", async () => {
    renderWithTheme(
      <UnscoredEval
        isSubGoal
        columnName="applies_waiver"
        result={{
          id: "sg-3",
          kind: "sub_goal",
          name: "applies_waiver",
          status: "skipped",
          verdict: SUB_GOAL_VERDICT.SKIPPED,
          reason: "",
        }}
      />,
    );

    fireEvent.mouseOver(screen.getByText("Not scored"));
    const tooltip = await screen.findByRole("tooltip");
    expect(tooltip).toHaveTextContent("applies_waiver");
    expect(tooltip).toHaveTextContent("Skipped");
    expect(tooltip).toHaveTextContent("No reason recorded");
  });

  it("shows Grading… while a sub-goal is still grading", async () => {
    const { container } = renderWithTheme(
      <UnscoredEval
        isSubGoal
        columnName="resolves_due_dates"
        result={{
          id: "sg-1",
          kind: "sub_goal",
          name: "resolves_due_dates",
          status: "pending",
          verdict: SUB_GOAL_VERDICT.PENDING,
          reason: "",
        }}
      />,
    );

    const skeleton = container.querySelector(".MuiSkeleton-root");
    expect(skeleton).not.toBeNull();
    fireEvent.mouseOver(skeleton.parentElement);
    const tooltip = await screen.findByRole("tooltip");
    expect(tooltip).toHaveTextContent("resolves_due_dates");
    expect(tooltip).toHaveTextContent("Grading…");
    expect(tooltip).not.toHaveTextContent("No reason recorded");
  });

  it("never renders an empty tooltip when a scored sub-goal has no stored reason", async () => {
    renderWithTheme(
      <Score
        isSubGoal
        result={{
          id: "sg-4",
          kind: "sub_goal",
          name: "confirms_address",
          score: 0,
          passed: false,
          verdict: SUB_GOAL_VERDICT.FAILED,
          reason: "",
        }}
      />,
    );

    fireEvent.mouseOver(screen.getByText("0%"));
    const tooltip = await screen.findByRole("tooltip");
    expect(tooltip).toHaveTextContent("confirms_address");
    expect(tooltip).toHaveTextContent("Failed");
    expect(tooltip).toHaveTextContent("No reason recorded");
  });

  it("opens a scored sub-goal tooltip on keyboard focus", async () => {
    const user = userEvent.setup();
    renderWithTheme(
      <Score
        isSubGoal
        result={{
          id: "sg-1",
          kind: "sub_goal",
          name: "resolves_due_dates",
          score: 0,
          passed: false,
          verdict: SUB_GOAL_VERDICT.FAILED,
          reason: "Quoted wrong due date.",
        }}
      />,
    );

    await user.tab();
    const tooltip = await screen.findByRole("tooltip");
    expect(tooltip).toHaveTextContent("resolves_due_dates");
    expect(tooltip).toHaveTextContent("Failed");
    expect(tooltip).toHaveTextContent("Quoted wrong due date.");
  });

  it("opens a pending sub-goal tooltip on keyboard focus", async () => {
    const user = userEvent.setup();
    renderWithTheme(
      <UnscoredEval
        isSubGoal
        columnName="assigns_team"
        result={{
          id: "sg-2",
          kind: "sub_goal",
          name: "assigns_team",
          status: "pending",
          verdict: SUB_GOAL_VERDICT.PENDING,
        }}
      />,
    );

    await user.tab();
    const tooltip = await screen.findByRole("tooltip");
    expect(tooltip).toHaveTextContent("assigns_team");
    expect(tooltip).toHaveTextContent("Grading…");
  });

  it("derives Failed verdict when an unscored sub-goal failed without a numeric score", async () => {
    renderWithTheme(
      <UnscoredEval
        isSubGoal
        columnName="refund_created"
        result={{
          id: "sg-5",
          kind: "sub_goal",
          name: "refund_created",
          score: null,
          passed: false,
          verdict: SUB_GOAL_VERDICT.FAILED,
          reason: "never refunded",
        }}
      />,
    );

    const cell = screen.getByText("-");
    expect(cell).toHaveAccessibleName("refund_created: Failed. never refunded");
    fireEvent.mouseOver(cell);
    const tooltip = await screen.findByRole("tooltip");
    expect(tooltip).toHaveTextContent("refund_created");
    expect(tooltip).toHaveTextContent("Failed");
    expect(tooltip).not.toHaveTextContent("Skipped");
    expect(tooltip).toHaveTextContent("never refunded");
  });

  it("derives Passed verdict when an unscored sub-goal passed without a numeric score", async () => {
    renderWithTheme(
      <UnscoredEval
        isSubGoal
        columnName="refund_created"
        result={{
          id: "sg-5",
          kind: "sub_goal",
          name: "refund_created",
          score: null,
          passed: true,
          verdict: SUB_GOAL_VERDICT.PASSED,
          reason: "issued full refund",
        }}
      />,
    );

    const cell = screen.getByText("-");
    expect(cell).toHaveAccessibleName(
      "refund_created: Passed. issued full refund",
    );
    fireEvent.mouseOver(cell);
    const tooltip = await screen.findByRole("tooltip");
    expect(tooltip).toHaveTextContent("Passed");
    expect(tooltip).not.toHaveTextContent("Skipped");
    expect(tooltip).toHaveTextContent("issued full refund");
  });

  it("uses scoring-failed wording instead of Skipped when grading failed", async () => {
    renderWithTheme(
      <UnscoredEval
        isSubGoal
        columnName="assigns_team"
        result={{
          id: "sg-6",
          kind: "sub_goal",
          name: "assigns_team",
          score: null,
          status: "failed",
          reason: "",
        }}
      />,
    );

    const cell = screen.getByText("Couldn't score");
    expect(cell).toHaveAccessibleName(
      "assigns_team: Couldn't score. Evaluation failed",
    );
    fireEvent.mouseOver(cell);
    const tooltip = await screen.findByRole("tooltip");
    expect(tooltip).toHaveTextContent("Couldn't score");
    expect(tooltip).toHaveTextContent("Evaluation failed");
    expect(tooltip).not.toHaveTextContent("Skipped");
    expect(tooltip).not.toHaveTextContent("No reason recorded");
  });

  it("uses timed-out wording instead of Skipped when grading timed out", async () => {
    renderWithTheme(
      <UnscoredEval
        isSubGoal
        columnName="assigns_team"
        result={{
          id: "sg-7",
          kind: "sub_goal",
          name: "assigns_team",
          score: null,
          status: "timed_out",
          reason: "",
        }}
      />,
    );

    const cell = screen.getByText("Timed out");
    expect(cell).toHaveAccessibleName(
      "assigns_team: Timed out. Scoring timed out",
    );
    fireEvent.mouseOver(cell);
    const tooltip = await screen.findByRole("tooltip");
    expect(tooltip).toHaveTextContent("Timed out");
    expect(tooltip).toHaveTextContent("Scoring timed out");
    expect(tooltip).not.toHaveTextContent("Skipped");
    expect(tooltip).not.toHaveTextContent("No reason recorded");
  });
});

describe("UnscoredEval sub-goal cell with no entry, by the call's outcome", () => {
  const outcomeOf = (status) =>
    callRowOutcome(
      status === "not_started"
        ? { status: "error", failureCode: "usage_exhausted" }
        : { status },
    );
  const hoverTip = async (props) => {
    renderWithTheme(
      <UnscoredEval isSubGoal columnName="assigns_team" {...props} />,
    );
    fireEvent.mouseOver(screen.getByText("-"));
    return screen.findByRole("tooltip");
  };

  it("gives an errored call's reason", async () => {
    const tip = await hoverTip({
      callOutcome: outcomeOf("error"),
      callReason: "Teardown timed out",
    });
    expect(tip).toHaveTextContent("Teardown timed out");
    expect(tip).not.toHaveTextContent("Not applicable to this scenario");
  });

  it("names an errored call with no reason by its outcome label", async () => {
    const tip = await hoverTip({
      callOutcome: outcomeOf("error"),
      callReason: null,
    });
    expect(tip).toHaveTextContent("Error");
    expect(tip).not.toHaveTextContent("Not applicable to this scenario");
  });

  it("never says a graded failed call failed to run", async () => {
    const tip = await hoverTip({ callOutcome: outcomeOf("failed") });
    expect(tip).toHaveTextContent("Not applicable to this scenario");
    expect(tip).not.toHaveTextContent("the call failed");
  });

  it("says a cancelled call was never evaluated", async () => {
    const tip = await hoverTip({ callOutcome: outcomeOf("cancelled") });
    expect(tip).toHaveTextContent("Not evaluated: the call was cancelled");
  });

  it("keeps a usage-refused call's wording", async () => {
    const tip = await hoverTip({ callOutcome: outcomeOf("not_started") });
    expect(tip).toHaveTextContent("Not evaluated: the call failed");
  });
});

describe("call details with a required eval that couldn't score", () => {
  it("says the eval didn't pass and the call is inconclusive, not failed", async () => {
    const column = { id: "eval-1", kind: "evaluation", name: "gating" };
    const task = mapCallRow(
      {
        id: "call-1",
        scenario: "Refund within 30 days",
        outcome: "inconclusive",
        required_evals_failed: ["gating"],
        scoring_status: "timed_out",
        sub_goal_results: [],
        evaluations: [
          {
            id: "eval-1",
            name: "gating",
            passed: null,
            score: null,
            status: "timed_out",
            required: true,
          },
        ],
      },
      [column],
    );

    renderWithTheme(
      <Table>
        <TableBody>
          <TableRow>
            <TraceCell columnKey="callDetails" task={task} />
          </TableRow>
        </TableBody>
      </Table>,
    );

    expect(screen.getByText("Inconclusive")).toBeVisible();
    fireEvent.mouseOver(screen.getByText("Required eval didn't pass: gating"));
    expect(await screen.findByRole("tooltip")).toHaveTextContent(
      "One that couldn't score leaves a passing call inconclusive.",
    );
  });
});
