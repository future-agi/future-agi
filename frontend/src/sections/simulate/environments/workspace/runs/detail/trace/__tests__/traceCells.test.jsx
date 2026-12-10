import { afterEach, describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { render as renderWithTheme } from "src/utils/test-utils";

import { CellSkeleton, Field, Score, UnscoredEval } from "../traceCells";
import { SUB_GOAL_VERDICT } from "../subGoalTooltip.constants";

describe("Field (persona cell attribute)", () => {
  it("wraps a long value instead of cutting it off", () => {
    const traits = "Detail-oriented, Questioning, Anxious, Impatient, Talks over the agent";
    render(<Field icon="solar:tag-linear" label="Traits" value={traits} />);
    const value = screen.getByText(traits);
    expect(getComputedStyle(value).whiteSpace).not.toBe("nowrap");
    expect(getComputedStyle(value).textOverflow).not.toBe("ellipsis");
  });

  it("renders nothing for an empty value", () => {
    const { container } = render(<Field icon="solar:tag-linear" label="Traits" value="" />);
    expect(container).toBeEmptyDOMElement();
  });
});

describe("CellSkeleton", () => {
  afterEach(() => vi.restoreAllMocks());

  // Each bar starts its shimmer cycle when it mounts; offsetting it by how far
  // the page clock is into a cycle keeps bars that mount later in step.
  const phaseAt = (now) => {
    vi.spyOn(performance, "now").mockReturnValue(now);
    const { container, unmount } = render(<CellSkeleton />);
    const phase = container
      .querySelector(".MuiSkeleton-root")
      .style.getPropertyValue("--skeleton-phase");
    unmount();
    return phase;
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
    expect(tooltip).toHaveTextContent("Confirmed the invoice is due on Tuesday.");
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
});
