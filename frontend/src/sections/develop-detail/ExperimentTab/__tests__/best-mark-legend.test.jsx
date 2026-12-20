// The medal on a best value explains itself: hovering or reading it says what
// it marks.
import React from "react";
import { cleanup, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it } from "vitest";
import { BestMark } from "../LeaderboardSummaryCells";

afterEach(cleanup);

const run = { run_id: "r5", label: "#5", experiment_ordinal: null };

describe("best value medal", () => {
  it("says what the icon-only medal marks", () => {
    render(<BestMark run={run} iconOnly />);
    const medal = screen.getByLabelText("#5 best");
    const holder = medal.closest("[title]");
    expect(holder).not.toBeNull();
    expect(holder.getAttribute("title")).toBe(
      "Best value in this column among the runs shown",
    );
  });

  it("says what the labelled medal marks", () => {
    render(<BestMark run={run} />);
    const holder = screen.getByText("#5 best").closest("[title]");
    expect(holder.getAttribute("title")).toBe(
      "Best value in this column among the runs shown",
    );
  });
});
