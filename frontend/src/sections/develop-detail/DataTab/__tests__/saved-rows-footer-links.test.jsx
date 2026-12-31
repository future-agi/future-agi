// The footer of a saved version: its table (dataset_version_table.py) refuses
// the live comment, assignment and failed-rows filters, but it can be narrowed
// to the rows named by id.
import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import {
  act,
  cleanup,
  fireEvent,
  renderWithRouter,
  screen,
  waitFor,
} from "src/utils/test-utils";
import { setLaunchOverrideForTest } from "src/launch/launchSwitch";
import { madeRealSurfaceIds } from "src/launch/madeReal";
import { getDatasetQueryKey } from "src/api/develop/develop-detail";
import {
  getDataGridFilters,
  useDataGridViewStore,
} from "../DataGrid/useDataGridView";
import { useAsOfViewStore } from "../Versions/versionedSource";

const h = vi.hoisted(() => ({
  notify: vi.fn(),
  fetchComments: vi.fn(),
  fetchAssigned: vi.fn(),
  gridApi: {
    getGridOption: () => ({ totalRowCount: 9, filteredRowCount: 9 }),
    getDisplayedRowCount: () => 9,
    getLastDisplayedRowIndex: () => 8,
    addEventListener: () => {},
    removeEventListener: () => {},
    isDestroyed: () => false,
  },
}));
vi.mock("../../Context/DevelopDetailContext", () => ({
  useDevelopDetailContext: () => ({ gridApi: { current: h.gridApi } }),
}));
vi.mock("src/sections/common/Datasets/datasetKind", () => ({
  useDatasetKind: () => ({ kind: "rows" }),
}));
vi.mock("src/api/develop/dataset-versions", async (importOriginal) => ({
  ...(await importOriginal()),
  useDatasetVersions: () => ({
    data: [
      { id: "v-6", number: 6, row_count: 9 },
      { id: "v-5", number: 5, row_count: 8 },
    ],
  }),
}));
vi.mock("src/sections/common/ux/toast", () => ({ notify: h.notify }));
vi.mock("src/sections/common/Collab/AssignDialog", () => ({
  default: () => null,
}));
// The summaries of dataset_collab_comments.py and dataset_collab_assignments.py.
vi.mock("src/api/develop/row-collab", () => ({
  collabError: (_e, fallback) => fallback,
  fetchAssignments: h.fetchAssigned,
  fetchDatasetComments: h.fetchComments,
  useAssignments: () => ({
    data: {
      assignments: [],
      row_ids: [],
      counts: { open: 1, overdue: 0, done: 0, unassigned: 0 },
      open_rows: 1,
      people: [],
      me: { id: "u1", name: "Reviewer", perms: { view: true, edit: true } },
    },
  }),
  useDatasetComments: () => ({
    data: {
      rows: [],
      row_ids: ["r1"],
      total_open: 3,
      open_rows: 1,
      mentions_of_me: 0,
      mention_row_ids: [],
    },
  }),
}));

import DataTabStatusBar from "../DataTabStatusBar";

const DATASET = "dataset-a";
const ROW = "0d6a2f5e-6a58-4d5f-9b2e-6f1f6f8f0a01";
let client;
const open = (query = "") =>
  renderWithRouter(
    <QueryClientProvider client={client}>
      <DataTabStatusBar datasetId={DATASET} versioned />
    </QueryClientProvider>,
    { route: `/dashboard/develop/${DATASET}${query}` },
  );
const failedLink = () => screen.queryByRole("button", { name: "3 fail" });

beforeEach(() => {
  vi.clearAllMocks();
  setLaunchOverrideForTest({
    launch: true,
    showUnreleased: false,
    madeReal: madeRealSurfaceIds(),
  });
  client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  client.setQueryData(getDatasetQueryKey(DATASET, 0, [], [], ""), {
    data: {
      result: {
        table: [],
        column_config: [],
        metadata: { total_rows: 9, counts: { failed_rows: 3 } },
      },
    },
  });
  useDataGridViewStore.setState({ views: {} });
  useAsOfViewStore.setState({ views: {} });
});
afterEach(() => {
  cleanup();
  client.clear();
  useDataGridViewStore.setState({ views: {} });
  useAsOfViewStore.setState({ views: {} });
  setLaunchOverrideForTest(null);
  window.history.replaceState(null, "", "/");
});

describe("the footer links", () => {
  it("open live views of the latest rows", () => {
    open();
    expect(failedLink()).toBeInTheDocument();
    fireEvent.click(screen.getByTestId("footer-open-comments"));
    expect(getDataGridFilters(DATASET).map((f) => f.column_id)).toEqual([
      "system:open_comments",
    ]);
    expect(h.fetchComments).not.toHaveBeenCalled();
  });

  it("name the rows they show over a saved version", async () => {
    h.fetchComments.mockResolvedValue({ row_ids: [ROW] });
    open("?version=5");
    expect(failedLink()).toBeNull();
    fireEvent.click(screen.getByTestId("footer-open-comments"));
    await waitFor(() =>
      expect(getDataGridFilters(DATASET)).toEqual([
        {
          column_id: "system:row_ids",
          filter_config: {
            filter_type: "categorical",
            filter_op: "in",
            filter_value: [ROW],
          },
        },
      ]),
    );
  });

  it("say so when no row is left to show, instead of showing every row", async () => {
    h.fetchAssigned.mockResolvedValue({ row_ids: [] });
    open("?version=5");
    fireEvent.click(screen.getByTestId("footer-assigned-to-me"));
    await waitFor(() =>
      expect(h.notify).toHaveBeenCalledExactlyOnceWith(
        "No rows to show: Rows assigned to you.",
        { variant: "info" },
      ),
    );
    expect(getDataGridFilters(DATASET)).toEqual([]);
  });

  it("treat the rows added since a version as saved rows", async () => {
    h.fetchComments.mockResolvedValue({ row_ids: [ROW] });
    open();
    act(() => useAsOfViewStore.getState().setView(DATASET, { addedSince: 5 }));
    expect(failedLink()).toBeNull();
    fireEvent.click(screen.getByTestId("footer-open-comments"));
    await waitFor(() =>
      expect(getDataGridFilters(DATASET).map((f) => f.column_id)).toEqual([
        "system:row_ids",
      ]),
    );
  });
});
