// get-dataset-table (model_hub/views/develop_dataset.py) skips every
// `system:*` filter, so a launch build keeps none in the grid's view: nothing
// can say the rows are filtered while every row shows.
import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { act, cleanup, render, renderHook, screen } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter } from "react-router-dom";
import { setLaunchOverrideForTest } from "src/launch/launchSwitch";
import { useDevelopFilterStore } from "../../../states";
import {
  getDataGridFilters,
  getDataGridView,
  useDataGridUrlSync,
  useDataGridView,
  useDataGridViewStore,
} from "../useDataGridView";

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

const LAUNCH = { launch: true, showUnreleased: false };
const rowIds = {
  column_id: "system:row_ids",
  filter_config: {
    filter_type: "categorical",
    filter_op: "in",
    filter_value: ["r1", "r2"],
    label: "Failure mode",
  },
};
const ownColumn = {
  column_id: "3f0c",
  filter_config: {
    filter_type: "text",
    filter_op: "contains",
    filter_value: "refund",
  },
};
const hydrate = (id, list) =>
  renderHook(() => useDataGridUrlSync(id, []), {
    wrapper: ({ children }) => (
      <MemoryRouter
        initialEntries={[
          `/dashboard/develop/${id}?filters=${encodeURIComponent(JSON.stringify(list))}`,
        ]}
      >
        {children}
      </MemoryRouter>
    ),
  });

beforeEach(() => {
  vi.clearAllMocks();
  h.commands = [];
  useDataGridViewStore.setState({ views: {} });
  useDevelopFilterStore.getState().resetFilters();
});
afterEach(() => {
  cleanup();
  setLaunchOverrideForTest(null);
  useDevelopFilterStore.getState().resetFilters();
});

describe("system filters in a launch build", () => {
  it("are kept by no setter", () => {
    setLaunchOverrideForTest(LAUNCH);
    const { result } = renderHook(() => useDataGridView("ds-hidden"));
    act(() => {
      result.current.setFailedOnly(true);
      result.current.setRowIds(["r1"], "Rows");
      result.current.setStatuses(["archived"]);
      result.current.setTags(["refund"]);
      result.current.setCollabView({ key: "system:assigned_to", value: "me" });
      result.current.setSplitIds(["split-train"]);
      result.current.setExpression("len(input) > 3");
      result.current.setSort([{ colId: "3f0c", sort: "asc" }]);
    });
    expect(getDataGridFilters("ds-hidden")).toEqual([]);
    expect(getDataGridView("ds-hidden")).toMatchObject({
      failedOnly: false,
      rowIds: [],
      statuses: [],
      tags: [],
      collab: null,
      splitIds: [],
      expression: null,
      sort: [{ colId: "3f0c", sort: "asc" }],
    });
  });

  it("a link that names its rows keeps its column filters and says all rows show", () => {
    setLaunchOverrideForTest(LAUNCH);
    hydrate("ds-link", [rowIds, ownColumn]);
    const ids = getDataGridFilters("ds-link").map((f) => f.column_id);
    expect(ids).toEqual(["3f0c"]);
    expect(h.notify).toHaveBeenCalledExactlyOnceWith(
      expect.stringContaining("All rows are shown."),
      expect.objectContaining({ variant: "info" }),
    );
  });

  it("a link with column filters alone says nothing", () => {
    setLaunchOverrideForTest(LAUNCH);
    hydrate("ds-column-link", [ownColumn]);
    expect(h.notify).not.toHaveBeenCalled();
  });

  it("still work where the surfaces show", () => {
    hydrate("ds-shown", [rowIds]);
    expect(getDataGridView("ds-shown").rowIds).toEqual(["r1", "r2"]);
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
  const mount = () => {
    h.comments.mockReturnValue({ data: comments });
    h.assignments.mockReturnValue({ data: assignments });
    render(
      <QueryClientProvider client={new QueryClient()}>
        <CollabFooterLinks
          datasetId="ds-1"
          gridView={{ setRowIds: vi.fn(), setCollabView: vi.fn() }}
          selection={{ selectAll: false, toggledNodes: ["r1"], count: 1 }}
        />
      </QueryClientProvider>,
    );
  };
  const offered = () => h.commands.filter((c) => c.when()).map((c) => c.id);

  it("are hidden with the filters they set; assigning the selection stays", () => {
    setLaunchOverrideForTest(LAUNCH);
    mount();
    expect(screen.queryByTestId("footer-collab")).not.toBeInTheDocument();
    expect(offered()).toEqual(["rows.assignSelected"]);
    expect(h.comments.mock.calls.at(-1)[2]).toEqual({ enabled: false });
  });

  it("show where the table read serves them", () => {
    mount();
    expect(screen.getByTestId("footer-open-comments")).toBeInTheDocument();
    expect(screen.getByTestId("footer-assigned-menu")).toBeInTheDocument();
    expect(offered()).toContain("rows.showOpenComments");
  });
});
