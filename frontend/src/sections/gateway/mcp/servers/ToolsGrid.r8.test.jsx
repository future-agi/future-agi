import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { screen } from "@testing-library/react";

import { renderMcp } from "../testing/renderMcp";
import ToolsGrid from "./ToolsGrid";
import { TOOL_STATS_COLUMNS } from "./toolStats";

// The Tools list at 1440: a namespaced tool name and the State chip are not
// cut, and a tool's stats agree with each other (no Errors dash beside an
// error rate, no Last called dash on a tool that was called).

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

const NOW = new Date(2026, 10, 25, 12, 0, 0);

// Stats as some gateways send them: an error rate without an error count,
// and the last call under last_called_at.
const TOOLS = [
  {
    name: "acme-tools__search_tickets",
    server_id: "acme-tools",
    upstream_name: "search_tickets",
    quarantined: false,
    stats: {
      call_count: 128,
      error_rate: 0.031,
      avg_latency_ms: 212.4,
      last_called_at: new Date(2026, 10, 24, 1, 57, 0).toISOString(),
    },
  },
];

const cell = (row, colId) => row.querySelector(`[data-col="${colId}"]`);

beforeEach(() => {
  vi.useFakeTimers({ toFake: ["Date"] });
  vi.setSystemTime(NOW);
});

afterEach(() => {
  vi.useRealTimers();
});

describe("ToolsGrid at desktop width", () => {
  it("gives the tool name and the State chip room to show whole", () => {
    renderMcp(
      <ToolsGrid
        tools={TOOLS}
        isLoading={false}
        statsColumns={TOOL_STATS_COLUMNS}
      />,
    );
    const byId = Object.fromEntries(grid.columnDefs.map((c) => [c.colId, c]));
    // The tool name already carries the upstream name after "__".
    expect(byId.upstream).toBeUndefined();
    expect(byId.name.minWidth).toBeGreaterThanOrEqual(230);
    expect(byId.state.minWidth).toBeGreaterThanOrEqual(130);
  });

  it("counts errors from the error rate and reads last_called_at", () => {
    renderMcp(
      <ToolsGrid
        tools={TOOLS}
        isLoading={false}
        statsColumns={TOOL_STATS_COLUMNS}
      />,
    );
    const [row] = screen.getAllByRole("row");
    expect(cell(row, "errors").textContent).toBe("4");
    expect(cell(row, "error_rate").textContent).toBe("3.1%");
    expect(cell(row, "last_called").textContent).toBe("Nov 24, 01:57 AM");
  });
});
