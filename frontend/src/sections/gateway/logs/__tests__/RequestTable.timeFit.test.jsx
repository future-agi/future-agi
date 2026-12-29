import React from "react";
import { describe, expect, it, vi } from "vitest";
import { render } from "src/utils/test-utils";

import RequestTable from "../RequestTable";
import { EVENT_TIME_COLUMN_MIN_WIDTH } from "../../utils/eventTime";
import { mountedGrids } from "./fakeAgGrid";
import {
  CELL_PADDING_PX,
  columnOf,
  gridBudget1440,
  minimumGridWidth,
} from "./gridFit";

vi.mock("ag-grid-react", () => import("./fakeAgGrid"));
vi.mock("../hooks/useRequestLogs", () => ({
  default: () => ({
    data: { results: [{ id: "a", cost: "0.000005" }], count: 1 },
    isLoading: false,
    error: null,
    refetch: vi.fn(),
  }),
}));

// The ruled event time is up to "Dec 31, 2025, 11:59 PM", which the cell
// breaks over two lines; the column keeps room for the longer half
// (EVENT_TIME_COLUMN_MIN_WIDTH) plus the cell padding, so nothing is cut.
const LOG_TIME_PX = EVENT_TIME_COLUMN_MIN_WIDTH;

const renderTable = () => {
  render(
    <RequestTable
      filters={{}}
      setFilter={vi.fn()}
      setFilters={vi.fn()}
      onSelectLog={vi.fn()}
    />,
  );
  const [grid] = mountedGrids();
  return grid;
};

describe("Logs grid, Timestamp column", () => {
  it("keeps a whole event time (broken over two lines if long) at its minimum width", () => {
    const time = columnOf(renderTable(), "builtin:startedAt");
    expect(time.minWidth).toBeGreaterThanOrEqual(LOG_TIME_PX + CELL_PADDING_PX);
  });

  it("still fits the default columns at 1440 px without scrolling sideways", () => {
    expect(minimumGridWidth(renderTable())).toBeLessThanOrEqual(
      gridBudget1440(),
    );
  });
});
