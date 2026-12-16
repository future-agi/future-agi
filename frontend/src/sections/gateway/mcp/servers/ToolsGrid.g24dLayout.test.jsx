import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { fireEvent, screen, within } from "@testing-library/react";

import { renderMcp } from "../testing/renderMcp";
import ToolsGrid from "./ToolsGrid";
import { TOOL_STATS_COLUMNS } from "./toolStats";

const grid = vi.hoisted(() => ({ props: null }));
vi.mock("ag-grid-react", async () => {
  const { MockAgGrid } = await import("../testing/agGridMock");
  return {
    AgGridReact: (props) => {
      grid.props = props;
      return MockAgGrid(props);
    },
  };
});

const TOOLS = [
  {
    name: "crm-tools__find_account",
    server_id: "crm-tools",
    upstream_name: "find_account",
    description: "Find an account by name",
    quarantined: false,
  },
  {
    name: "support-tools__create_ticket",
    server_id: "support-tools",
    upstream_name: "create_ticket",
    quarantined: true,
  },
];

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
  grid.props = null;
});
afterEach(() => {
  window.matchMedia = original;
});

describe("Tools list layout (G-24d)", () => {
  it("stacks the tools as cards below 640px, with no grid", () => {
    setNarrow(true);
    renderMcp(<ToolsGrid tools={TOOLS} isLoading={false} />);
    expect(screen.queryByTestId("ag-grid")).toBeNull();
    const cards = screen.getAllByTestId("stacked-row-card");
    expect(cards).toHaveLength(2);
    expect(
      within(cards[0]).getByText("crm-tools__find_account"),
    ).toBeInTheDocument();
    expect(within(cards[0]).getByText(/crm-tools$/)).toBeInTheDocument();
    expect(within(cards[1]).getByText("Quarantined")).toBeInTheDocument();
  });

  it("shows card skeletons, not a grid, while loading below 640px", () => {
    setNarrow(true);
    renderMcp(<ToolsGrid tools={[]} isLoading />);
    expect(screen.getByTestId("stacked-cards-skeleton")).toBeInTheDocument();
    expect(screen.queryByTestId("ag-grid")).toBeNull();
  });

  it("opens a card's tool details like a grid row", () => {
    setNarrow(true);
    renderMcp(<ToolsGrid tools={TOOLS} isLoading={false} runtimeOff />);
    fireEvent.click(screen.getAllByTestId("stacked-row-card")[0]);
    expect(
      screen.getAllByText("crm-tools__find_account").length,
    ).toBeGreaterThan(1);
  });

  it("keeps the grid at 640px and up, with columns that fit a 1440 pane", () => {
    setNarrow(false);
    renderMcp(
      <ToolsGrid
        tools={TOOLS}
        isLoading={false}
        statsColumns={TOOL_STATS_COLUMNS}
      />,
    );
    expect(screen.getByTestId("ag-grid")).toBeInTheDocument();
    const total = grid.props.columnDefs.reduce(
      (sum, col) => sum + (col.minWidth || 0),
      0,
    );
    expect(total).toBeLessThanOrEqual(1150);
  });
});
