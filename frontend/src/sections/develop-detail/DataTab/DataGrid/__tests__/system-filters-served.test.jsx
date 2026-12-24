// The release build keeps every system filter it is given, and sends it in the
// form get-dataset-table (model_hub/services/dataset_grid_rows.py) applies. That
// read answers 400 to a filter it can't apply, so nothing else may be sent.
import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  act,
  cleanup,
  render,
  renderHook,
  screen,
} from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter } from "react-router-dom";
import { setLaunchOverrideForTest } from "src/launch/launchSwitch";
import { madeRealSurfaceIds } from "src/launch/madeReal";
import { isRealBackend } from "src/sections/develop/realBackendCaps";
import { useDevelopFilterStore } from "../../../states";
import {
  getDataGridFilters,
  getDataGridView,
  useDataGridUrlSync,
  useDataGridView,
  useDataGridViewStore,
} from "../useDataGridView";
import { followSavedRows, revealNewRows } from "../newRowsReveal";

const h = vi.hoisted(() => ({
  notify: vi.fn(),
  comments: vi.fn(),
  assignments: vi.fn(),
  commands: [],
}));
vi.mock("src/sections/common/ux/toast", () => ({ notify: h.notify }));
vi.mock("src/sections/common/CommandPalette/commandRegistry", () => ({
  useRegisterCommands: (_key, commands) => {
    h.commands = commands;
  },
}));
vi.mock("src/api/develop/row-collab", () => ({
  collabError: (_e, fallback) => fallback,
  fetchAssignments: vi.fn(),
  fetchDatasetComments: vi.fn(),
  useAssignments: (...args) => h.assignments(...args),
  useDatasetComments: (...args) => h.comments(...args),
}));
vi.mock("src/sections/common/Collab/AssignDialog", () => ({
  default: () => null,
}));

import CollabFooterLinks from "src/sections/common/Collab/CollabFooterLinks";

const ROW = "0d6a2f5e-6a58-4d5f-9b2e-6f1f6f8f0a01";
const SPLITS = [
  { id: "0d6a2f5e-6a58-4d5f-9b2e-6f1f6f8f0b01", name: "train" },
  { id: "0d6a2f5e-6a58-4d5f-9b2e-6f1f6f8f0b02", name: "test" },
];
const rule = (columnId, value, op = "in", type = "categorical") => ({
  column_id: columnId,
  filter_config: { filter_type: type, filter_op: op, filter_value: value },
});
const open = (id, query, splits = SPLITS) =>
  renderHook(() => useDataGridUrlSync(id, splits), {
    wrapper: ({ children }) => (
      <MemoryRouter initialEntries={[`/dashboard/develop/${id}?${query}`]}>
        {children}
      </MemoryRouter>
    ),
  });
const filtersLink = (list) =>
  `filters=${encodeURIComponent(JSON.stringify(list))}`;

beforeEach(() => {
  vi.clearAllMocks();
  h.commands = [];
  useDataGridViewStore.setState({ views: {} });
  useDevelopFilterStore.getState().resetFilters();
  setLaunchOverrideForTest({
    launch: true,
    showUnreleased: false,
    madeReal: madeRealSurfaceIds(),
  });
  expect(isRealBackend()).toBe(true);
});
afterEach(() => {
  cleanup();
  setLaunchOverrideForTest(null);
  useDevelopFilterStore.getState().resetFilters();
});

describe("system filters in the release build", () => {
  it("reach the table read from every control, in the server's form", () => {
    const { result } = renderHook(() => useDataGridView("ds-all"));
    act(() => {
      result.current.setFailedOnly(true);
      result.current.setCellErrorOnly(true);
      result.current.setSplitIds([SPLITS[0].id, "__none__"]);
      result.current.setRowIds([ROW], "Rows");
      result.current.setStatuses(["archived"]);
      result.current.setTags(["refund"]);
      result.current.setExpression("len(input) > 3");
    });
    expect(getDataGridFilters("ds-all")).toEqual([
      rule("system:row_failed", true, "equals", "boolean"),
      rule("system:cell_error", true, "equals", "boolean"),
      rule("system:splits", [SPLITS[0].id, "__none__"]),
      rule("system:row_ids", [ROW]),
      rule("system:status", ["archived"]),
      rule("system:tags", ["refund"]),
      rule("system:expression", "len(input) > 3", "equals", "text"),
    ]);
    act(() =>
      result.current.setCollabView({
        key: "system:open_comments",
        value: "open",
        label: "Rows with open comments",
      }),
    );
    expect(getDataGridFilters("ds-all")).toContainEqual(
      rule("system:open_comments", ["open"]),
    );
  });

  it("names no unsaved row to the server, and never drops the filter", () => {
    revealNewRows("ds-new", ["imp-1", "new-2"]);
    expect(getDataGridFilters("ds-new")).toEqual([
      rule("system:row_ids", ["00000000-0000-0000-0000-000000000000"]),
    ]);
    // The pill and the pending rows still follow the unsaved ids.
    expect(getDataGridView("ds-new").rowIds).toEqual(["imp-1", "new-2"]);
    revealNewRows("ds-new", ["imp-1", ROW]);
    expect(getDataGridFilters("ds-new")).toEqual([
      rule("system:row_ids", [ROW]),
    ]);
  });
});

describe("a view of many picked rows", () => {
  const ids = (n) =>
    Array.from(
      { length: n },
      (_, i) => `0d6a2f5e-6a58-4d5f-9b2e-${String(i).padStart(12, "0")}`,
    );

  it("narrows to as many rows as one read can name", () => {
    revealNewRows("ds-many", ids(150));
    const [filter] = getDataGridFilters("ds-many");
    expect(filter.filter_config.filter_value).toHaveLength(150);
    const url = encodeURIComponent(JSON.stringify([filter]));
    expect(url.length).toBeLessThan(8000);
    expect(h.notify).not.toHaveBeenCalled();
  });

  it("says so instead of failing the whole grid past that", () => {
    // 200 imported rows show by their temporary ids; saving them gives real ones.
    const temp = Array.from({ length: 200 }, (_, i) => `imp-${i}`);
    revealNewRows("ds-saved", temp);
    expect(getDataGridView("ds-saved").rowIds).toHaveLength(200);
    const saved = ids(200);
    followSavedRows(
      "ds-saved",
      Object.fromEntries(temp.map((id, i) => [id, saved[i]])),
    );
    expect(getDataGridFilters("ds-saved")).toEqual([]);
    expect(getDataGridView("ds-saved").rowIds).toEqual([]);
    expect(h.notify).toHaveBeenCalledExactlyOnceWith(
      expect.stringContaining("up to 150 picked rows"),
      expect.objectContaining({ variant: "warning" }),
    );
  });
});

describe("links with filters", () => {
  it("open their rows, their splits by name and their expression", () => {
    open(
      "ds-link",
      `${filtersLink([rule("system:row_ids", [ROW])])}&splits=train,none&expr=${encodeURIComponent('tags = "x"')}`,
    );
    expect(getDataGridView("ds-link")).toMatchObject({
      rowIds: [ROW],
      splitIds: [SPLITS[0].id, "__none__"],
      expression: 'tags = "x"',
    });
    expect(h.notify).not.toHaveBeenCalled();
  });

  it("say which split is gone instead of showing every row silently", () => {
    open("ds-gone", "splits=train,old");
    expect(getDataGridView("ds-gone").splitIds).toEqual([SPLITS[0].id]);
    expect(h.notify).toHaveBeenCalledExactlyOnceWith(
      expect.stringContaining("no split named old"),
      expect.objectContaining({ variant: "warning" }),
    );
  });

  it.each([
    ["schema failures", rule("system:invalid", true, "equals", "boolean")],
    ["a source no row records", rule("system:source_kind", "file", "equals")],
  ])("leave out %s, which the table can't answer, and say so", (_name, f) => {
    open("ds-unknown", filtersLink([f, rule("system:status", ["draft"])]));
    expect(getDataGridFilters("ds-unknown")).toEqual([
      rule("system:status", ["draft"]),
    ]);
    expect(h.notify).toHaveBeenCalledExactlyOnceWith(
      expect.stringContaining("was left out"),
      expect.objectContaining({ variant: "warning" }),
    );
  });

  it("keep a recorded source", () => {
    const trace = rule("system:source_kind", "trace", "equals");
    open("ds-trace", filtersLink([trace]));
    expect(getDataGridFilters("ds-trace")).toEqual([trace]);
    expect(h.notify).not.toHaveBeenCalled();
  });
});

describe("the footer's comment and assignment links", () => {
  const ME = { id: "u1", name: "Reviewer" };
  // The summaries of dataset_collab_comments.py and dataset_collab_assignments.py.
  const comments = {
    rows: [],
    row_ids: ["r1"],
    total_open: 3,
    open_rows: 1,
    mentions_of_me: 1,
    mention_row_ids: ["r1"],
  };
  const assignments = {
    assignments: [],
    row_ids: ["r1"],
    counts: { open: 2, overdue: 0, done: 0, unassigned: 1 },
    open_rows: 2,
    people: [{ ...ME, open: 2, rows: 2 }],
    limits: { max_rows: 500 },
    members: [ME],
    me: { ...ME, perms: { view: true, edit: true } },
  };

  it("show in the release and open live views of the grid", () => {
    h.comments.mockReturnValue({ data: comments });
    h.assignments.mockReturnValue({ data: assignments });
    const gridView = { setRowIds: vi.fn(), setCollabView: vi.fn() };
    render(
      <QueryClientProvider client={new QueryClient()}>
        <CollabFooterLinks
          datasetId="ds-1"
          gridView={gridView}
          selection={{ selectAll: false, toggledNodes: ["r1"], count: 1 }}
        />
      </QueryClientProvider>,
    );
    act(() => screen.getByTestId("footer-open-comments").click());
    act(() => screen.getByTestId("footer-mentions").click());
    act(() => screen.getByTestId("footer-assigned-to-me").click());
    expect(
      gridView.setCollabView.mock.calls.map(([v]) => [v.key, v.value]),
    ).toEqual([
      ["system:open_comments", "open"],
      ["system:open_comments", "mentions_me"],
      ["system:assigned_to", "me"],
    ]);
    expect(h.commands.filter((c) => c.when()).map((c) => c.id)).toEqual([
      "rows.showOpenComments",
      "rows.showMentions",
      "rows.showAssignedToMe",
      "rows.assignSelected",
    ]);
  });
});
