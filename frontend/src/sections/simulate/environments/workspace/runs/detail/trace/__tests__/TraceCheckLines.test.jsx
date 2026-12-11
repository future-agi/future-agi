import { describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import TraceCheckLines from "../TraceCheckLines";
import StatusFilterChips from "../StatusFilterChips";
import { SUB_GOAL_VERDICT } from "../subGoalTooltip.constants";

const goals = (verdicts) =>
  verdicts.map((passed, index) => ({ name: `goal_${index + 1}`, passed }));

const evals = (verdicts) =>
  verdicts.map((passed, index) => ({
    id: `eval-${index + 1}`,
    name: `eval_${index + 1}`,
    passed,
    status: passed == null ? "pending" : "succeeded",
  }));

describe("TraceCheckLines", () => {
  it("puts the group with a failure first and its failures at the top", () => {
    render(
      <TraceCheckLines
        subGoals={goals([true, true])}
        requiredEvals={evals([true, false])}
      />,
    );

    const groups = screen.getAllByTestId(/^trace-check-group-/);
    expect(groups.map((group) => group.dataset.testid)).toEqual([
      "trace-check-group-evals",
      "trace-check-group-subGoals",
    ]);
    expect(groups[0]).toHaveTextContent("Required evals · 1 of 2 failed");
    expect(within(groups[0]).getAllByText(/^eval_/)[0]).toHaveTextContent(
      "eval_2",
    );
    expect(groups[1]).toHaveTextContent("Sub-goals · all 2 met");
  });

  it("counts only the sub-goals that apply", () => {
    render(
      <TraceCheckLines
        subGoals={[
          ...goals([true, true]),
          { name: "loyalty", passed: null, result: "not_applicable" },
          { name: "confirmation", passed: null, result: "not_applicable" },
        ]}
      />,
    );
    expect(screen.getByTestId("trace-check-group-subGoals")).toHaveTextContent(
      "Sub-goals · all 2 that apply met",
    );
  });

  it("says a call nothing was scored on was not evaluated, not 0 met", () => {
    render(
      <TraceCheckLines notEvaluated subGoals={goals([null, null, null])} />,
    );
    expect(screen.getByTestId("trace-check-group-subGoals")).toHaveTextContent(
      "Sub-goals · not evaluated",
    );
  });

  it("keeps a verdict the harness gave even when the call was not scored", () => {
    render(<TraceCheckLines notEvaluated subGoals={goals([true, null])} />);
    expect(screen.getByTestId("trace-check-group-subGoals")).toHaveTextContent(
      "Sub-goals · 1 of 2 met",
    );
  });

  it("folds a long group and opens it in place", async () => {
    render(
      <TraceCheckLines subGoals={goals([false, true, true, true, true])} />,
    );

    expect(screen.getAllByText(/^goal_/)).toHaveLength(3);
    await userEvent.click(screen.getByRole("button", { name: "Show all" }));
    expect(screen.getAllByText(/^goal_/)).toHaveLength(5);
    expect(screen.getByRole("button", { name: "Hide" })).toBeInTheDocument();
  });

  it("says a finished call had no sub-goals, and stays quiet while it runs", () => {
    const { rerender } = render(<TraceCheckLines />);
    expect(screen.queryByText("No sub-goals")).not.toBeInTheDocument();
    rerender(<TraceCheckLines finished />);
    expect(screen.getByText("No sub-goals")).toBeInTheDocument();
  });

  it("tags a critical sub-goal and puts it first among its state", () => {
    render(
      <TraceCheckLines
        subGoals={[
          { name: "greet", passed: false },
          { name: "refund", passed: false, critical: true },
        ]}
      />,
    );

    const lines = screen.getAllByText(/^(greet|refund)$/);
    expect(lines.map((line) => line.textContent)).toEqual(["refund", "greet"]);
    expect(screen.getAllByText("critical")).toHaveLength(1);
  });

  it("counts the required evals that couldn't score", () => {
    render(
      <TraceCheckLines
        requiredEvals={[
          { id: "e1", name: "gating", passed: null, status: "failed" },
          { id: "e2", name: "tone", passed: null, status: "failed" },
        ]}
      />,
    );

    expect(screen.getByTestId("trace-check-group-evals")).toHaveTextContent(
      "Required evals · 0 of 2 passed · 2 couldn't score",
    );
  });

  it("shows only the count while every check is still waiting", () => {
    render(<TraceCheckLines requiredEvals={evals([null, null, null])} />);

    expect(screen.getByTestId("trace-check-group-evals")).toHaveTextContent(
      "Required evals · 3 waiting",
    );
    expect(screen.queryByText(/^eval_/)).not.toBeInTheDocument();
  });

  it("treats eval status 'error' as couldn't score and shows not measured for unmeasured sub-goals", () => {
    render(
      <TraceCheckLines
        subGoals={[
          { name: "g1", result: "unmeasured", passed: null },
          { name: "g2", result: "unmeasured", passed: null },
        ]}
        requiredEvals={[
          { id: "e1", name: "gating", passed: null, status: "error" },
        ]}
      />,
    );

    expect(screen.getByTestId("trace-check-group-subGoals")).toHaveTextContent(
      "Sub-goals · 2 not measured",
    );
    expect(screen.getByTestId("trace-check-group-evals")).toHaveTextContent(
      "Required evals · 0 of 1 passed · 1 couldn't score",
    );
  });

  it("opens a failed sub-goal tooltip with No reason recorded on keyboard focus", async () => {
    const user = userEvent.setup();
    render(
      <TraceCheckLines
        subGoals={[
          {
            name: "resolves_due_dates",
            display_name: "resolves_due_dates",
            passed: false,
            verdict: SUB_GOAL_VERDICT.FAILED,
            reason: "",
          },
        ]}
      />,
    );

    await user.tab();
    const tooltip = await screen.findByRole("tooltip");
    expect(tooltip).toHaveTextContent("resolves_due_dates");
    expect(tooltip).toHaveTextContent("Failed");
    expect(tooltip).toHaveTextContent("No reason recorded");
  });

  it("shows passed verdict, grader reason, and cited turn on hover", async () => {
    render(
      <TraceCheckLines
        subGoals={[
          {
            name: "assigns_team",
            display_name: "assigns_team",
            passed: true,
            verdict: SUB_GOAL_VERDICT.PASSED,
            reason: "Assigned to support.",
            evidence: ["world_state"],
            cited_turn: 2,
          },
        ]}
      />,
    );

    fireEvent.mouseOver(screen.getByText("assigns_team").parentElement);
    const tooltip = await screen.findByRole("tooltip");
    expect(tooltip).toHaveTextContent("assigns_team");
    expect(tooltip).toHaveTextContent("Passed");
    expect(tooltip).toHaveTextContent("Assigned to support.");
    expect(tooltip).toHaveTextContent("Turn 2");
    expect(tooltip).toHaveTextContent("From the world");
  });

  it("shows skipped verdict and grader reason on hover", async () => {
    render(
      <TraceCheckLines
        subGoals={[
          {
            name: "applies_waiver",
            display_name: "applies_waiver",
            passed: null,
            verdict: SUB_GOAL_VERDICT.SKIPPED,
            result: "not_applicable",
            reason: "No waiver requested.",
          },
        ]}
      />,
    );

    fireEvent.mouseOver(screen.getByText("applies_waiver").parentElement);
    const tooltip = await screen.findByRole("tooltip");
    expect(tooltip).toHaveTextContent("applies_waiver");
    expect(tooltip).toHaveTextContent("Skipped");
    expect(tooltip).toHaveTextContent("No waiver requested.");
  });

  it("shows Grading… on hover when a sub-goal is pending", async () => {
    render(
      <TraceCheckLines
        subGoals={[
          {
            name: "confirms_email",
            display_name: "confirms_email",
            passed: null,
            verdict: SUB_GOAL_VERDICT.PENDING,
            reason: "",
          },
        ]}
      />,
    );

    fireEvent.mouseOver(screen.getByText("confirms_email").parentElement);
    const tooltip = await screen.findByRole("tooltip");
    expect(tooltip).toHaveTextContent("confirms_email");
    expect(tooltip).toHaveTextContent("Grading…");
  });
});

describe("StatusFilterChips", () => {
  it("hides a status with no calls, but keeps All and the selected one", () => {
    render(
      <StatusFilterChips
        value="passed"
        counts={{ all: 3, error: 3, passed: 0, failed: 0 }}
        onChange={() => {}}
      />,
    );

    expect(screen.getByRole("button", { name: "All" })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Error" })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Passed" })).toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: "Failed" }),
    ).not.toBeInTheDocument();
  });

  describe("over several trials", () => {
    const tallied = (name, met, failed, failedIn = []) => ({
      name,
      passed: failed ? false : true,
      trials: { met, failed, total: 3, failedIn },
    });

    it("marks a sub-goal met in some trials as flaky, with each tally", () => {
      render(
        <TraceCheckLines
          subGoals={[
            tallied("owner", 3, 0),
            tallied("closing", 2, 1, [1]),
            tallied("priority", 1, 2, [1, 2]),
            tallied("summary", 0, 3, [1, 2, 3]),
          ]}
        />,
      );
      const group = screen.getByTestId("trace-check-group-subGoals");
      expect(group).toHaveTextContent("Sub-goals · 1 failed · 2 flaky of 4");
      const names = within(group)
        .getAllByText(/^(owner|closing|priority|summary)$/)
        .map((node) => node.textContent);
      expect(names).toEqual(["summary", "closing", "priority"]);
      expect(group).not.toHaveTextContent(/\d\/\d/);
      expect(
        screen.getByLabelText(
          /closing: Flaky.*Met in 2 of 3 trials · failed in trial 1/,
        ),
      ).toBeInTheDocument();
    });

    it("shows no tally for one trial", () => {
      render(<TraceCheckLines subGoals={goals([false, true])} />);
      expect(
        screen.getByTestId("trace-check-group-subGoals"),
      ).toHaveTextContent("Sub-goals · 1 of 2 failed");
      expect(screen.queryByTestId("trace-trial-chips")).toBeNull();
    });

    it("switches the sub-goals to one trial's own and back to all", () => {
      const onRow = vi.fn();
      render(
        <div onClick={onRow}>
          <TraceCheckLines
            subGoals={[tallied("closing", 2, 1, [1])]}
            trials={[
              {
                trialIndex: 1,
                outcome: "failed",
                subGoalResults: [{ name: "closing", passed: false }],
              },
              {
                trialIndex: 2,
                outcome: "passed",
                subGoalResults: [{ name: "closing", passed: true }],
              },
            ]}
          />
        </div>,
      );
      const group = screen.getByTestId("trace-check-group-subGoals");
      expect(group).toHaveTextContent("1 flaky of 1");
      fireEvent.click(screen.getByRole("button", { name: "Trial 1, Failed" }));
      expect(group).toHaveTextContent("Sub-goals · 1 of 1 failed");
      fireEvent.click(screen.getByRole("button", { name: "Trial 2, Passed" }));
      expect(group).toHaveTextContent("Sub-goals · all 1 met");
      fireEvent.click(screen.getByRole("button", { name: "All trials" }));
      expect(group).toHaveTextContent("1 flaky of 1");
      expect(onRow).not.toHaveBeenCalled();
    });

    it("keeps the chips on a trial without sub-goals", () => {
      render(
        <TraceCheckLines
          subGoals={[tallied("closing", 2, 1, [1])]}
          trials={[
            { trialIndex: 1, outcome: "error", subGoalResults: [] },
            { trialIndex: 2, outcome: "passed", subGoalResults: [] },
          ]}
        />,
      );
      fireEvent.click(screen.getByRole("button", { name: /^Trial 1,/ }));
      fireEvent.click(screen.getByRole("button", { name: "All trials" }));
      expect(
        screen.getByTestId("trace-check-group-subGoals"),
      ).toHaveTextContent("1 flaky of 1");
    });
  });
});
