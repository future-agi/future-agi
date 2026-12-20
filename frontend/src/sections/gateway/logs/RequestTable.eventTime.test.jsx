import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { render, screen, within } from "src/utils/test-utils";
import RequestTable from "./RequestTable";
import { mountedGrids } from "./__tests__/fakeAgGrid";
import { columnOf } from "./__tests__/gridFit";
import {
  EVENT_TIME_CELL_STYLE,
  EVENT_TIME_COLUMN_MIN_WIDTH,
} from "../utils/eventTime";

vi.mock("ag-grid-react", () => import("./__tests__/fakeAgGrid"));

// Dates ruling: an event reads "06:41 AM" today, "Nov 20, 10:00 AM" another
// day, the year only when it is not this year, in a <time> whose title is the
// full timestamp. The Logs Timestamp column used "Nov 24 03:50:32.304".
const NOW = new Date(2026, 10, 24, 12, 0, 0);
const TODAY = new Date(2026, 10, 24, 6, 41, 12, 370);
const EARLIER = new Date(2026, 10, 20, 10, 0, 7, 450);
const LAST_YEAR = new Date(2025, 5, 2, 15, 45, 0, 0);

const row = (id, date) => ({
  id,
  request_id: `request-${id}`,
  model: "gpt-4o-mini",
  provider: "openai",
  status_code: 200,
  latency_ms: 456,
  cost: "0.001000",
  started_at: date.toISOString(),
  metadata: null,
});

const mockState = {
  data: {
    results: [row("a", TODAY), row("b", EARLIER), row("c", LAST_YEAR)],
    count: 3,
  },
  isLoading: false,
  error: null,
  refetch: vi.fn(),
};
vi.mock("./hooks/useRequestLogs", () => ({ default: () => mockState }));

const props = {
  filters: {},
  setFilter: vi.fn(),
  setFilters: vi.fn(),
  onSelectLog: vi.fn(),
  onClearFilters: vi.fn(),
};

beforeEach(() => {
  vi.useFakeTimers({ toFake: ["Date"] });
  vi.setSystemTime(NOW);
});
afterEach(() => vi.useRealTimers());

const timeIn = (date) =>
  document.querySelector(`time[datetime="${date.toISOString()}"]`);

describe("Logs Timestamp column, ruled event time", () => {
  it.each([
    ["today", TODAY, "06:41 AM"],
    ["another day this year", EARLIER, "Nov 20, 10:00 AM"],
    ["another year", LAST_YEAR, "Jun 2, 2025, 03:45 PM"],
  ])(
    "reads %s as an absolute time with a full-timestamp title",
    (_n, date, text) => {
      render(<RequestTable {...props} />);
      const time = timeIn(date);
      expect(time).not.toBeNull();
      expect(time.textContent).toBe(text);
      expect(time.getAttribute("title")).toContain(String(date.getFullYear()));
      expect(time.getAttribute("title")).toMatch(/:\d{2} (AM|PM)/);
    },
  );

  it("shows no millisecond string in any row", () => {
    render(<RequestTable {...props} />);
    const grid = within(screen.getByTestId("ag-grid"));
    expect(grid.queryByText(/\d{2}:\d{2}:\d{2}\.\d{3}/)).toBeNull();
    expect(document.body.textContent).not.toMatch(/\d{2}:\d{2}:\d{2}\.\d{3}/);
  });

  it("uses the shared event-time cell style, so a long date breaks instead of being cut", () => {
    render(<RequestTable {...props} />);
    const cell = timeIn(EARLIER).parentElement;
    const css = getComputedStyle(cell);
    expect(css.whiteSpace).toBe(EVENT_TIME_CELL_STYLE.whiteSpace);
    expect(css.display).toBe(EVENT_TIME_CELL_STYLE.display);
  });

  it("keeps the column wide enough for the ruled text, sorted by the stored instant", () => {
    render(<RequestTable {...props} />);
    const [grid] = mountedGrids();
    const col = columnOf(grid, "builtin:startedAt");
    expect(col.minWidth).toBeGreaterThanOrEqual(
      EVENT_TIME_COLUMN_MIN_WIDTH + 32,
    );
    expect(col.sortable).toBe(true);
    expect(col.sort).toBe("desc");
  });
});
