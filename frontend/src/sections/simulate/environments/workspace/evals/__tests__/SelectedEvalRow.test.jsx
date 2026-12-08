import { describe, it, expect } from "vitest";
import { render, screen } from "@testing-library/react";
import SelectedEvalRow from "../SelectedEvalRow";
import { EVALS_COPY } from "../evals.constants";
import { NO_MISSELLING, selectedEntry } from "./fixtures/evalEntries";

const WARNING =
  "Can't run here: this environment's artifact level doesn't keep call recordings.";

describe("SelectedEvalRow recording warning", () => {
  it("shows the warning and keeps the row and its action when the eval is not runnable", () => {
    render(
      <SelectedEvalRow
        item={{ ...selectedEntry(NO_MISSELLING, "cfg-1"), runnable: false }}
        action={<button type="button">remove-action</button>}
      />,
    );

    expect(screen.getByText(WARNING)).toBeInTheDocument();
    expect(EVALS_COPY.notRunnableNoRecordings).toBe(WARNING);
    expect(screen.getByText("No misselling")).toBeInTheDocument();
    expect(screen.getByText("remove-action")).toBeInTheDocument();
  });

  it("shows no warning when the eval is runnable", () => {
    render(<SelectedEvalRow item={selectedEntry(NO_MISSELLING, "cfg-1")} />);

    expect(screen.queryByText(WARNING)).not.toBeInTheDocument();
    expect(screen.getByText("No misselling")).toBeInTheDocument();
  });

  it("shows credits / run on chat environments instead of credits / call", () => {
    render(
      <SelectedEvalRow
        item={selectedEntry(NO_MISSELLING, "cfg-1")}
        voice={false}
      />,
    );

    expect(screen.getByText("0.5 credits / run")).toBeInTheDocument();
    expect(screen.queryByText("0.5 credits / call")).toBeNull();
  });

  it("shows no warning when the entry carries no runnable flag", () => {
    const entry = selectedEntry(NO_MISSELLING, "cfg-1");
    delete entry.runnable;
    render(<SelectedEvalRow item={entry} />);

    expect(screen.queryByText(WARNING)).not.toBeInTheDocument();
  });
});
