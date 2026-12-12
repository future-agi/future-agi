// The results footer while the rows load: it says they are loading, never
// "Rows 0" over the grid's skeleton rows.
import React from "react";
import { afterEach, describe, expect, it } from "vitest";
import { cleanup, screen } from "@testing-library/react";
import { render } from "src/utils/test-utils";
import { ResultsStatusLine } from "../ExperimentStatusBar";

afterEach(cleanup);

describe("results status line", () => {
  it("says the rows are loading instead of Rows 0", () => {
    render(<ResultsStatusLine loading />);
    const count = screen.getByTestId("results-rows-count");
    expect(count).toHaveTextContent("Loading rows…");
    expect(count).toHaveAttribute("aria-busy", "true");
    expect(screen.queryByText(/Rows 0/)).toBeNull();
  });

  it("counts the rows once they are in", () => {
    render(<ResultsStatusLine total={12} />);
    expect(screen.getByTestId("results-rows-count")).toHaveTextContent(
      "Rows 12",
    );
  });

  it("still says Rows 0 for a loaded empty result", () => {
    render(<ResultsStatusLine total={0} />);
    expect(screen.getByTestId("results-rows-count")).toHaveTextContent(
      "Rows 0",
    );
  });
});
