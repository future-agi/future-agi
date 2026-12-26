// Assigning a split: the cells change when the server has answered the save.
// The table is read again after it, which on a busy server takes seconds, so
// here that read never ends.
import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { QueryClient, useQuery } from "@tanstack/react-query";
import {
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
} from "src/utils/test-utils";

const mocks = vi.hoisted(() => ({
  get: vi.fn(),
  post: vi.fn(),
  refreshGrid: vi.fn(),
  gridApi: { current: null },
}));
vi.mock("src/utils/axios", () => ({
  default: { get: mocks.get, post: mocks.post },
  endpoints: {
    develop: {
      splits: { list: (id) => `/model-hub/datasets/${id}/splits/` },
    },
  },
}));
vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("src/sections/common/ux/toast", () => ({ notify: vi.fn() }));
vi.mock("../../../Context/DevelopDetailContext", () => ({
  useDevelopDetailContext: () => ({
    gridApi: mocks.gridApi,
    refreshGrid: mocks.refreshGrid,
  }),
}));

const { default: AssignSplitsMenu } = await import("../AssignSplitsMenu");
const { showSplitMembership } = await import("../../DataGrid/dataGridView");

const LIST = "/model-hub/datasets/DS/splits/";
const split = (id, name) => ({
  id,
  name,
  color: "secondary",
  description: "",
  row_count: 0,
  experiment_count: 0,
});
// get-dataset-table's row: the values by column id, and `row_meta`.
const row = (id, splitIds) => ({
  row_id: id,
  order: 0,
  "col-1": { cell_value: "4", status: "pass" },
  row_meta: { split_ids: splitIds, source: { type: "upload" } },
});

let nodes;
let splits;
let anchor;
let client;
const grid = (rows) => {
  nodes = Object.fromEntries(
    rows.map((data) => {
      const node = { data };
      node.updateData = vi.fn((next) => {
        node.data = next;
      });
      return [data.row_id, node];
    }),
  );
  return { isDestroyed: () => false, getRowNode: (id) => nodes[id] };
};
const idsOf = (id) => nodes[id].data.row_meta.split_ids;

// The page's own table read, still waiting after every invalidation.
const TableRead = () => {
  useQuery({
    queryKey: ["dataset-detail", "DS", 0],
    queryFn: () => new Promise(() => {}),
    initialData: {},
  });
  return null;
};
const open = (rowIds, rowSplits) =>
  render(
    <>
      <TableRead />
      <AssignSplitsMenu
        datasetId="DS"
        anchorEl={anchor}
        onClose={vi.fn()}
        rowIds={rowIds}
        rowSplits={rowSplits}
      />
    </>,
    { queryClient: client },
  );

beforeEach(() => {
  client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  splits = [split("S-train", "train"), split("S-hard", "hard")];
  mocks.get.mockReset().mockImplementation(() =>
    Promise.resolve({
      data: { status: true, result: { splits, no_split_count: 2 } },
    }),
  );
  mocks.post.mockReset().mockImplementation((url, body) => {
    if (url === `${LIST}membership/`)
      return Promise.resolve({
        data: { status: true, result: { updated: body.row_ids.length } },
      });
    const made = split("S-new", body.name);
    splits = [...splits, made];
    return Promise.resolve({ data: { status: true, result: made } });
  });
  mocks.refreshGrid.mockReset();
  mocks.gridApi.current = grid([
    row("r1", []),
    row("r2", ["S-hard"]),
    row("r3", []),
  ]);
  anchor = document.createElement("button");
  document.body.appendChild(anchor);
});
afterEach(() => {
  cleanup();
  client.clear();
  anchor.remove();
});

describe("Splits cells after a save", () => {
  it("shows the split on the assigned rows while the table is still read", async () => {
    open(["r1", "r2"], [[], ["S-hard"]]);
    fireEvent.click(await screen.findByText("train"));
    await waitFor(() => expect(idsOf("r1")).toEqual(["S-train"]));
    expect(idsOf("r2")).toEqual(["S-hard", "S-train"]);
    expect(nodes.r3.updateData).not.toHaveBeenCalled();
    // The values and the rest of the row stay.
    expect(nodes.r1.data["col-1"].cell_value).toBe("4");
    expect(nodes.r1.data.row_meta.source).toEqual({ type: "upload" });
    await waitFor(() => expect(mocks.refreshGrid).toHaveBeenCalledTimes(1));
  });

  it("takes the split off after unassigning", async () => {
    open(["r2"], [["S-hard"]]);
    fireEvent.click(await screen.findByText("hard"));
    await waitFor(() => expect(idsOf("r2")).toEqual([]));
    expect(mocks.post).toHaveBeenCalledWith(`${LIST}membership/`, {
      row_ids: ["r2"],
      add: [],
      remove: ["S-hard"],
    });
  });

  it("assigns a new split without waiting for the table, its name being known", async () => {
    open(["r1"], [[]]);
    await screen.findByText("train");
    const field = screen.getByPlaceholderText("Find or create a split…");
    fireEvent.change(field, { target: { value: "fresh" } });
    fireEvent.keyDown(field, { key: "Enter" });
    await waitFor(() => expect(idsOf("r1")).toEqual(["S-new"]));
    const list = client.getQueryData(["dataset-splits", "DS"]);
    expect(list.data.result.splits.map((s) => s.name)).toContain("fresh");
  });

  it("reads a page again that was asked for before the save", async () => {
    const asked = [];
    const readPage = () =>
      client.fetchQuery({
        queryKey: ["dataset-detail", "DS", 1],
        queryFn: () =>
          new Promise((resolve) => {
            asked.push(resolve);
          }),
      });
    const early = readPage().catch(() => "cancelled");
    open(["r1"], [[]]);
    fireEvent.click(await screen.findByText("train"));
    await waitFor(() => expect(mocks.refreshGrid).toHaveBeenCalled());
    const late = readPage();
    expect(asked).toHaveLength(2);
    asked[1]("rows after the save");
    expect(await late).toBe("rows after the save");
    expect(await early).toBe("cancelled");
  });

  it("changes nothing when the server refuses", async () => {
    mocks.post.mockRejectedValue({
      status: false,
      result: "Write access denied to this workspace",
    });
    open(["r1"], [[]]);
    fireEvent.click(await screen.findByText("train"));
    await waitFor(() => expect(mocks.post).toHaveBeenCalled());
    await waitFor(() => expect(screen.getByText("train")).toBeVisible());
    expect(idsOf("r1")).toEqual([]);
    expect(mocks.refreshGrid).not.toHaveBeenCalled();
  });
});

describe("showSplitMembership", () => {
  it("skips rows that are not loaded, a gone grid, and takes rows without row_meta", () => {
    const api = grid([{ row_id: "old", order: 0 }]);
    nodes.stub = { updateData: vi.fn() };
    const add = { add: ["S-train"], remove: [] };
    showSplitMembership(api, ["old", "stub", "elsewhere"], add);
    expect(idsOf("old")).toEqual(["S-train"]);
    expect(nodes.stub.updateData).not.toHaveBeenCalled();
    expect(() => showSplitMembership(null, ["old"], add)).not.toThrow();
    expect(() =>
      showSplitMembership({ ...api, isDestroyed: () => true }, ["old"], {
        add: [],
        remove: ["S-train"],
      }),
    ).not.toThrow();
    expect(idsOf("old")).toEqual(["S-train"]);
  });
});
