import React from "react";
import { cleanup, render, screen } from "src/utils/test-utils";
import { afterEach, describe, expect, it } from "vitest";
import { LeaderboardGridWithLoadingLine } from "../numbersLoading";

afterEach(cleanup);

// The grid slot is a flex ROW: a loading line that is a sibling of the grid
// would sit in the left gutter and push the table right.
const mount = (loading, legend = false) =>
  render(
    <div data-testid="slot" style={{ display: "flex" }}>
      <LeaderboardGridWithLoadingLine loading={loading} legend={legend}>
        <div data-testid="grid" />
      </LeaderboardGridWithLoadingLine>
    </div>,
  );

describe("Loading runs line sits inside the table's container", () => {
  it("is above the grid, in the same column, so the grid keeps its left edge", () => {
    mount(true);
    const line = screen.getByTestId("lb-loading-line-top");
    const grid = screen.getByTestId("grid");
    expect(line.parentElement.parentElement).toBe(grid.parentElement);
    expect(grid.parentElement).not.toBe(screen.getByTestId("slot"));
    expect(getComputedStyle(grid.parentElement).flexDirection).toBe("column");
    expect(
      line.compareDocumentPosition(grid) & Node.DOCUMENT_POSITION_FOLLOWING,
    ).toBeTruthy();
  });

  it("the grid has the same container loading and settled", () => {
    const loading = mount(true);
    const a = screen.getByTestId("grid").parentElement.tagName;
    loading.unmount();
    mount(false);
    expect(screen.getByTestId("grid").parentElement.tagName).toBe(a);
    expect(screen.queryByTestId("lb-loading-line-top")).toBeNull();
  });

  it("puts the medal legend directly under the table, left-aligned", () => {
    mount(false, true);
    const legend = screen.getByTestId("lb-legend");
    const grid = screen.getByTestId("grid");
    expect(grid.parentElement).toContainElement(legend);
    expect(legend.parentElement.parentElement).toBe(grid.parentElement);
    expect(
      grid.compareDocumentPosition(legend) & Node.DOCUMENT_POSITION_FOLLOWING,
    ).toBeTruthy();
  });

  it("shows the legend only once the numbers are in", () => {
    mount(true, true);
    expect(screen.queryByTestId("lb-legend")).toBeNull();
  });
});
