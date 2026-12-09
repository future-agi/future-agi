// The Data grid names a row the way the row drawer does: `row_order` is the
// 0-based position, the first row reads 1 (`Row 1` in the drawer), and a
// task suite's first task reads T1. The row data itself stays 0-based.
import React from "react";
import { afterEach, describe, expect, it } from "vitest";
import { cleanup, render } from "src/utils/test-utils";
import { RowCell } from "../ExampleCells";

afterEach(cleanup);

const numberIn = (container) =>
  container.querySelector("[data-row-cell] .MuiTypography-root")?.textContent;

describe("Data grid row number", () => {
  it("reads 1 for the first row of a run", () => {
    const { container } = render(
      <RowCell data={{ example_id: "e0", row_order: 0 }} context={{}} />,
    );
    expect(numberIn(container)).toBe("1");
  });

  it("reads one more than the row's position on every run", () => {
    const data = { example_id: "e7", row_order: 7 };
    const { container } = render(<RowCell data={data} context={{}} />);
    expect(numberIn(container)).toBe("8");
    // The row itself keeps its 0-based position.
    expect(data.row_order).toBe(7);
  });

  it("reads the same number on one leaderboard run's results", () => {
    const { container } = render(
      <RowCell
        data={{ example_id: "e2", row_order: 2 }}
        context={{ rowsFromOne: true }}
      />,
    );
    expect(numberIn(container)).toBe("3");
  });

  it("names a task suite's first task T1", () => {
    const { container } = render(
      <RowCell
        data={{ example_id: "t0", row_order: 0 }}
        context={{ taskSuite: true }}
      />,
    );
    expect(numberIn(container)).toBe("T1");
  });
});
