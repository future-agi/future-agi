import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { screen, within } from "@testing-library/react";

import { renderMcp } from "../testing/renderMcp";
import ToolsGrid from "./ToolsGrid";
import { STATS_WINDOW_NOTE, TOOL_STATS_COLUMNS } from "./toolStats";

// Gateway fix 1, item c2: a tool the gateway refused twice and ran once
// reads Calls 3, Denied 2, Errors 0 (agentcc/services/mcp_tool_stats.py now
// counts denied calls in call_count and sends them as denied_count), and the
// header note says what each column counts.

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
const NOW = new Date(2026, 10, 29, 12, 0, 0);

// Two denials and one success of echo, as the stats read sends them.
const ECHO = {
  name: "demo__echo",
  server_id: "demo",
  upstream_name: "echo",
  quarantined: false,
  stats: {
    call_count: 3,
    denied_count: 2,
    error_count: 0,
    avg_latency_ms: 12,
    error_rate: 0,
    // The last attempt was a denial: it still counts as the last call.
    last_called: new Date(2026, 10, 29, 9, 5, 0).toISOString(),
    window_days: 30,
  },
};

// One denial, one success and one sent call that failed: the error rate is
// the failure's share of all three calls.
const MIXED = {
  name: "demo__lookup",
  server_id: "demo",
  upstream_name: "lookup",
  quarantined: false,
  stats: {
    call_count: 3,
    denied_count: 1,
    error_count: 1,
    avg_latency_ms: 40,
    error_rate: 1 / 3,
    last_called: new Date(2026, 10, 29, 10, 0, 0).toISOString(),
    window_days: 30,
  },
};

// A read from before the stats sent denied_count.
const OLD_READ = {
  name: "demo__legacy",
  server_id: "demo",
  upstream_name: "legacy",
  quarantined: false,
  stats: {
    call_count: 5,
    error_count: 0,
    avg_latency_ms: 8,
    error_rate: 0,
    last_called: null,
    window_days: 30,
  },
};

const STATS_COLS = [
  "calls",
  "errors",
  "denied",
  "avg_latency",
  "error_rate",
  "last_called",
];

const cell = (row, colId) => row.querySelector(`[data-col="${colId}"]`);
const statCells = (row) =>
  STATS_COLS.map((colId) => cell(row, colId)?.textContent ?? null);
const column = (colId) => TOOL_STATS_COLUMNS.find((c) => c.colId === colId);

const original = window.matchMedia;
function setNarrow(narrow) {
  window.matchMedia = vi.fn((query) => ({
    matches: narrow && /max-width:\s*639/.test(query),
    media: query,
    onchange: null,
    addListener: () => {},
    removeListener: () => {},
    addEventListener: () => {},
    removeEventListener: () => {},
    dispatchEvent: () => false,
  }));
}

beforeEach(() => {
  vi.useFakeTimers({ toFake: ["Date"] });
  vi.setSystemTime(NOW);
});

afterEach(() => {
  vi.useRealTimers();
  window.matchMedia = original;
});

describe("Tools list: denied calls", () => {
  it("puts a Denied column right after Errors", () => {
    renderMcp(
      <ToolsGrid
        tools={[ECHO]}
        isLoading={false}
        statsColumns={TOOL_STATS_COLUMNS}
      />,
    );
    expect(grid.columnDefs.map((c) => c.headerName)).toEqual([
      "Tool",
      "Server",
      "Description",
      "Calls (30 days)",
      "Errors",
      "Denied",
      "Avg latency",
      "Error rate",
      "Last called",
      "State",
    ]);
  });

  it("reads two denials and one success of echo as Calls 3, Errors 0, Denied 2", () => {
    renderMcp(
      <ToolsGrid
        tools={[ECHO]}
        isLoading={false}
        statsColumns={TOOL_STATS_COLUMNS}
      />,
    );
    const [row] = screen.getAllByRole("row");
    expect(statCells(row)).toEqual([
      "3",
      "0",
      "2",
      "12.0 ms",
      "0.0%",
      "09:05 AM",
    ]);
  });

  it("keeps denials out of Errors and the error rate over all calls", () => {
    renderMcp(
      <ToolsGrid
        tools={[MIXED]}
        isLoading={false}
        statsColumns={TOOL_STATS_COLUMNS}
      />,
    );
    const [row] = screen.getAllByRole("row");
    expect(statCells(row).slice(0, 5)).toEqual([
      "3",
      "1",
      "1",
      "40.0 ms",
      "33.3%",
    ]);
  });

  it("reads denied_count straight from the stats and formats it as a count", () => {
    const denied = column("denied");
    expect(denied).toBeDefined();
    expect(denied.headerName).toBe("Denied");
    const value = denied.valueGetter({ data: ECHO });
    expect(value).toBe(2);
    expect(denied.valueFormatter({ value, data: ECHO })).toBe("2");
    const many = { stats: { call_count: 4000, denied_count: 1234 } };
    expect(
      denied.valueFormatter({ value: denied.valueGetter({ data: many }) }),
    ).toBe("1,234");
  });

  it("shows a dash for Denied on a read without denied_count, never a made-up zero", () => {
    renderMcp(
      <ToolsGrid
        tools={[OLD_READ, { ...ECHO, name: "demo__bare", stats: undefined }]}
        isLoading={false}
        statsColumns={TOOL_STATS_COLUMNS}
      />,
    );
    const [old, bare] = screen.getAllByRole("row");
    expect(cell(old, "denied").textContent).toBe("—");
    expect(cell(old, "calls").textContent).toBe("5");
    expect(cell(bare, "denied").textContent).toBe("—");
  });

  it("shows Denied on a tool's card below 640px", () => {
    setNarrow(true);
    renderMcp(
      <ToolsGrid
        tools={[ECHO]}
        isLoading={false}
        statsColumns={TOOL_STATS_COLUMNS}
      />,
    );
    const [card] = screen.getAllByTestId("stacked-row-card");
    expect(
      within(card).getByText(/Calls \(30 days\) 3 · Errors 0 · Denied 2 · /),
    ).toBeInTheDocument();
  });
});

describe("Tools list: the stats header note", () => {
  it("says calls include denied calls and what Denied and Errors count", () => {
    expect(STATS_WINDOW_NOTE).toBe(
      "Last 30 days, from this organization's stored tool calls. " +
        "Calls include denied calls; Denied counts calls the gateway refused; " +
        "Errors counts calls that were sent and failed. " +
        "Only an organization Owner or Admin sees other people's calls.",
    );
    expect(STATS_WINDOW_NOTE).not.toMatch(/not counted/i);
  });

  it("puts the note on every stats column, Denied included", () => {
    expect(TOOL_STATS_COLUMNS.map((c) => c.colId)).toContain("denied");
    for (const col of TOOL_STATS_COLUMNS) {
      expect(col.headerTooltip).toBe(STATS_WINDOW_NOTE);
    }
  });
});
