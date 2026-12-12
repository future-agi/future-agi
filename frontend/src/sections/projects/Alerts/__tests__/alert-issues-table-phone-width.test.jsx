import React from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { act, cleanup, render } from "src/utils/test-utils";

import {
  resetAlertSheetStoreState,
  useAlertSheetStore,
} from "../store/useAlertSheetStore";

// The alert details page lists the alert's issues in a grid of five columns
// after the checkbox column. On a 390 px phone the grid is 318 px wide, and
// shared out by flex the Issue column fell to 36 px: its header read "I", and
// Triggered at and Actions were cut the same way. Below sm every column keeps
// a width its header and its cells read in, and the grid scrolls sideways
// inside itself; from sm up the columns are handed to the grid unchanged.
// jsdom has no layout, so these tests read the widths the grid is given.

// Header text widths in the header font, Inter at 11 px and weight 500, and
// the date's width in the cell font, Inter at 12 px, measured in Chromium and
// rounded up to whole pixels.
const HEADER_TEXT = {
  Issue: 28,
  "Trigger type": 63,
  Status: 34,
  "Triggered at": 63,
  Actions: 41,
};
const DATE_TEXT = 102; // "27-11-2026, 04:56"
// The grid pads every cell and header by 16 px on each side.
const CELL_PADDING = 32;
// The Actions menu button is never narrower than 71 px.
const ACTIONS_BUTTON = 71;
// The checkbox column is 50 px wide.
const SELECTION_COLUMN = 50;
// The issues grid on a 390 px phone.
const PHONE_GRID = 318;

let gridProps;
vi.mock("ag-grid-react", async () => {
  const { forwardRef } = await import("react");
  return {
    AgGridReact: forwardRef(function AgGridReact(props, _ref) {
      gridProps = props;
      return null;
    }),
  };
});
vi.mock("src/utils/ag-grid-setup", () => ({}));
vi.mock("src/utils/axios", () => ({
  default: { get: vi.fn(() => new Promise(() => {})) },
  endpoints: { project: {} },
}));
vi.mock("src/components/svg-color", () => ({ default: () => null }));
vi.mock("src/components/filter", () => ({ ObjectFilterPanel: () => null }));
vi.mock("src/components/ColumnDropdown/ColumnDropdown", () => ({
  default: () => null,
}));
vi.mock("../store/useAlertStore", () => ({
  useAlertStore: () => ({ openSheetView: null, handleProjectChange: vi.fn() }),
}));

import Issues from "../components/AlertsSheetView/Issues";

const realMatchMedia = window.matchMedia;

// A window whose width matches every max-width query up to and including
// MUI's sm breakpoint (599.95px), the way a phone does.
const phoneWindow = (phone) => {
  window.matchMedia = (query) => ({
    matches: phone && /max-width:\s*599\.95px/.test(query),
    media: query,
    onchange: null,
    addListener: () => {},
    removeListener: () => {},
    addEventListener: () => {},
    removeEventListener: () => {},
    dispatchEvent: () => false,
  });
};

const renderIssues = async () => {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  await act(async () => {
    render(
      <QueryClientProvider client={client}>
        <Issues />
      </QueryClientProvider>,
    );
  });
  return gridProps.columnDefs;
};

const columnIn = (defs, name) => defs.find((def) => def.headerName === name);

beforeEach(() => {
  gridProps = undefined;
  resetAlertSheetStoreState();
});

afterEach(() => {
  cleanup();
  window.matchMedia = realMatchMedia;
});

describe("alert details issues grid on a phone", () => {
  it("gives every column room for its whole header below sm", async () => {
    phoneWindow(true);
    const defs = await renderIssues();

    expect(defs.map((def) => def.headerName)).toEqual(Object.keys(HEADER_TEXT));
    for (const [name, text] of Object.entries(HEADER_TEXT)) {
      // A minWidth only holds back a flex column.
      expect(columnIn(defs, name).flex).toBeTruthy();
      expect(columnIn(defs, name).minWidth ?? 0).toBeGreaterThanOrEqual(
        text + CELL_PADDING,
      );
    }
  });

  it("keeps the trigger time and the Actions button whole below sm", async () => {
    phoneWindow(true);
    const defs = await renderIssues();

    expect(columnIn(defs, "Triggered at").minWidth ?? 0).toBeGreaterThanOrEqual(
      DATE_TEXT + CELL_PADDING,
    );
    expect(columnIn(defs, "Actions").minWidth ?? 0).toBeGreaterThanOrEqual(
      ACTIONS_BUTTON + CELL_PADDING,
    );
    // The Issue message keeps the most room, as its two flex shares give it
    // on wider screens.
    const issue = columnIn(defs, "Issue").minWidth ?? 0;
    for (const def of defs) {
      expect(issue).toBeGreaterThanOrEqual(def.minWidth ?? 0);
    }
    // Together the columns are wider than the phone's grid, so the grid
    // scrolls sideways inside itself rather than squeezing them.
    const minimums = defs.reduce(
      (sum, def) => sum + (def.minWidth ?? 0),
      SELECTION_COLUMN,
    );
    expect(minimums).toBeGreaterThan(PHONE_GRID);
  });

  it("hands the grid the sheet's own columns from sm up", async () => {
    phoneWindow(false);
    const defs = await renderIssues();

    expect(defs).toBe(useAlertSheetStore.getState().columnDefs);
    expect(defs.map((def) => [def.headerName, def.minWidth])).toEqual([
      ["Issue", undefined],
      ["Trigger type", 108],
      ["Status", 114],
      ["Triggered at", undefined],
      ["Actions", undefined],
    ]);
  });
});
