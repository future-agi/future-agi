import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { screen } from "@testing-library/react";

import { renderMcp } from "../testing/renderMcp";
import ToolsGrid from "./ToolsGrid";
import { TOOL_STATS_COLUMNS } from "./toolStats";

// G2b (Dates A13/X-3): a tool's last call is an event, so it reads as an
// absolute time in a <time> whose title is the full timestamp. Never "ago".

const grid = vi.hoisted(() => ({ columnDefs: [] }));
vi.mock("ag-grid-react", async () => {
  const { MockAgGrid } = await import("../testing/agGridMock");
  // eslint-disable-next-line react/prop-types
  function RecordingGrid({ columnDefs, ...props }) {
    grid.columnDefs = columnDefs;
    return <MockAgGrid columnDefs={columnDefs} {...props} />;
  }
  return { AgGridReact: RecordingGrid };
});

// Local-time instants, so the runner's zone does not matter.
const local = (...args) => new Date(...args).toISOString();

const tool = (name, lastCalled) => ({
  name: `crm-tools__${name}`,
  server_id: "crm-tools",
  upstream_name: name,
  quarantined: false,
  stats: {
    call_count: lastCalled ? 4 : 0,
    error_count: 0,
    avg_latency_ms: 10,
    error_rate: 0,
    last_called: lastCalled,
    window_days: 30,
  },
});

const LAST_CALLED = {
  justNow: local(2026, 10, 22, 8, 59, 40), // seconds before "now"
  minutes: local(2026, 10, 22, 8, 15, 12), // 45 minutes before
  today: local(2026, 10, 22, 6, 41, 12),
  otherDay: local(2026, 10, 20, 10, 0, 12),
  lastYear: local(2025, 11, 3, 16, 5, 12),
};

beforeEach(() => {
  vi.useFakeTimers({ toFake: ["Date"] });
  vi.setSystemTime(new Date(2026, 10, 22, 9, 0, 0));
});
afterEach(() => vi.useRealTimers());

const lastCell = (row) => row.querySelector('[data-col="last_called"]');

describe("Tools list: Last called (G2b)", () => {
  it("shows each last call as <time> in the ruled format, with the full timestamp as title", () => {
    renderMcp(
      <ToolsGrid
        tools={[
          tool("just_now", LAST_CALLED.justNow),
          tool("minutes", LAST_CALLED.minutes),
          tool("today", LAST_CALLED.today),
          tool("other_day", LAST_CALLED.otherDay),
          tool("last_year", LAST_CALLED.lastYear),
        ]}
        isLoading={false}
        statsColumns={TOOL_STATS_COLUMNS}
      />,
    );
    const rows = screen.getAllByRole("row");
    const expected = [
      ["08:59 AM", /Nov 22, 2026, 08:59:40 AM/],
      ["08:15 AM", /Nov 22, 2026, 08:15:12 AM/],
      ["06:41 AM", /Nov 22, 2026, 06:41:12 AM/],
      ["Nov 20, 10:00 AM", /Nov 20, 2026, 10:00:12 AM/],
      ["Dec 3, 2025, 04:05 PM", /Dec 3, 2025, 04:05:12 PM/],
    ];
    rows.forEach((row, index) => {
      const time = lastCell(row).querySelector("time");
      expect(time).not.toBeNull();
      expect(time).toHaveTextContent(expected[index][0]);
      expect(time.getAttribute("title")).toMatch(expected[index][1]);
      expect(time.getAttribute("dateTime")).toBeTruthy();
      expect(lastCell(row).textContent).not.toMatch(/ago|just now/i);
    });
  });

  it("shows a dash, not a <time>, for a tool never called, and keeps sorting on the stored value", () => {
    renderMcp(
      <ToolsGrid
        tools={[tool("idle", null)]}
        isLoading={false}
        statsColumns={TOOL_STATS_COLUMNS}
      />,
    );
    const [row] = screen.getAllByRole("row");
    expect(lastCell(row).querySelector("time")).toBeNull();
    expect(lastCell(row)).toHaveTextContent("—");
    const column = grid.columnDefs.find((c) => c.colId === "last_called");
    expect(column.valueGetter({ data: tool("x", LAST_CALLED.today) })).toBe(
      LAST_CALLED.today,
    );
  });
});
