import { describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen } from "@testing-library/react";
import TrialChips from "../TrialChips";

const trials = [
  { trialIndex: 1, outcome: "failed" },
  { trialIndex: 2, outcome: "passed" },
];

describe("TrialChips", () => {
  it("marks the picked chip and names each trial's outcome", () => {
    render(<TrialChips trials={trials} picked={2} onPick={() => {}} />);
    expect(
      screen.getByRole("button", { name: "Trial 2, Passed" }),
    ).toHaveAttribute("aria-pressed", "true");
    expect(screen.getByRole("button", { name: "All trials" })).toHaveAttribute(
      "aria-pressed",
      "false",
    );
  });

  it("picks a trial or all, without the click reaching the row", () => {
    const onPick = vi.fn();
    const onRow = vi.fn();
    render(
      <div onClick={onRow}>
        <TrialChips trials={trials} onPick={onPick} />
      </div>,
    );
    fireEvent.click(screen.getByRole("button", { name: "Trial 1, Failed" }));
    expect(onPick).toHaveBeenLastCalledWith(1);
    fireEvent.click(screen.getByRole("button", { name: "All trials" }));
    expect(onPick).toHaveBeenLastCalledWith(null);
    expect(onRow).not.toHaveBeenCalled();
  });
});
