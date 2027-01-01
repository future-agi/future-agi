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
    expect(screen.getByText("no_misselling")).toBeInTheDocument();
    expect(screen.getByText("remove-action")).toBeInTheDocument();
  });

  it("shows no warning when the eval is runnable", () => {
    render(<SelectedEvalRow item={selectedEntry(NO_MISSELLING, "cfg-1")} />);

    expect(screen.queryByText(WARNING)).not.toBeInTheDocument();
    expect(screen.getByText("no_misselling")).toBeInTheDocument();
  });

  it("shows no warning when the entry carries no runnable flag", () => {
    const entry = selectedEntry(NO_MISSELLING, "cfg-1");
    delete entry.runnable;
    render(<SelectedEvalRow item={entry} />);

    expect(screen.queryByText(WARNING)).not.toBeInTheDocument();
  });
});

describe("SelectedEvalRow required mark", () => {
  it("shows the shared badge only on a required eval", () => {
    const entry = selectedEntry(NO_MISSELLING, "cfg-1");
    const { rerender } = render(
      <SelectedEvalRow item={{ ...entry, required: true }} />,
    );
    expect(screen.getByTestId("required-eval-marker")).toHaveTextContent(
      "Required",
    );

    rerender(<SelectedEvalRow item={{ ...entry, required: false }} />);
    expect(screen.queryByTestId("required-eval-marker")).toBeNull();
    expect(screen.queryByTestId("optional-eval-marker")).toBeNull();
  });
});
