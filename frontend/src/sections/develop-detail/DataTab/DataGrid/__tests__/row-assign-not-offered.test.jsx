// The launch registry ships row comments and row assignments, so the cell
// menu keeps both entries, Assign row to… opens the dialog, the page reads
// the comments and assignments routes, and an assign request is sent.
import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { renderHook, waitFor } from "@testing-library/react";
import axios from "src/utils/axios";
import { buildCellContextMenu } from "../gridContextMenu";
import {
  assignRowOrSay,
  rowAssigningOffered,
  rowCommentsOffered,
  setCollabOfferForTest,
} from "src/sections/common/Collab/collabOffer";
import {
  fetchAssignments,
  fetchDatasetComments,
  useAssignments,
  useCreateAssignments,
  useDatasetComments,
  useRowComments,
} from "src/api/develop/row-collab";

const params = () => ({
  column: {
    getColDef: () => ({ col: { id: "c1" }, headerName: "Input" }),
    getColId: () => "c1",
  },
  node: { data: { row_id: "r1", row_meta: { split_ids: [] } } },
  value: "hello",
});
const handlers = () => ({
  filterTo: vi.fn(),
  exclude: vi.fn(),
  showAllIn: vi.fn(),
  openRow: vi.fn(),
  copyValue: vi.fn(),
  copyRowLink: vi.fn(),
  addToQueue: vi.fn(),
  toggleSplit: vi.fn(),
  manageSplits: vi.fn(),
  commentOnRow: vi.fn(),
  assignRow: vi.fn(),
  translateCell: vi.fn(),
});
const wrapper = ({ children }) => (
  <QueryClientProvider
    client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}
  >
    {children}
  </QueryClientProvider>
);
const routeCalls = (spy) =>
  spy.mock.calls.filter(([url]) =>
    /\/(comments|assignments)\//.test(String(url)),
  );

let get;
let post;
beforeEach(() => {
  setCollabOfferForTest({ all: false, madeReal: [] });
  get = vi.spyOn(axios, "get").mockResolvedValue({ data: { result: {} } });
  post = vi.spyOn(axios, "post").mockResolvedValue({ data: { result: {} } });
});
afterEach(() => {
  setCollabOfferForTest(null);
  vi.restoreAllMocks();
});

describe("cell menu where row comments and assignments are offered", () => {
  it("the registry offers both in this build", () => {
    expect(rowCommentsOffered()).toBe(true);
    expect(rowAssigningOffered()).toBe(true);
  });

  it("keeps Comment on row and Assign row to… in the menu, both enabled", () => {
    const items = buildCellContextMenu(params(), {
      handlers: handlers(),
      collab: { canAssign: true },
    });
    const comment = items.find((i) => i?.name === "Comment on row");
    const assign = items.find((i) => i?.name === "Assign row to…");
    expect(comment).toBeTruthy();
    expect(assign).toBeTruthy();
    expect(Boolean(comment.disabled)).toBe(false);
    expect(Boolean(assign.disabled)).toBe(false);
  });

  it("Assign row to… opens the dialog without a made-real claim", () => {
    const open = vi.fn();
    const say = vi.fn();
    assignRowOrSay("r1", { open, say });
    expect(open).toHaveBeenCalledTimes(1);
    expect(open).toHaveBeenCalledWith("r1");
    expect(say).not.toHaveBeenCalled();
  });

  it("opens the dialog where assigning is offered", () => {
    setCollabOfferForTest({
      all: false,
      madeReal: ["dataset.collab.assignments"],
    });
    const open = vi.fn();
    const say = vi.fn();
    assignRowOrSay("r1", { open, say });
    expect(open).toHaveBeenCalledWith("r1");
    expect(say).not.toHaveBeenCalled();
  });

  it("reads the comments and assignments routes", async () => {
    renderHook(() => useAssignments("d1", { status: "open" }), { wrapper });
    renderHook(() => useDatasetComments("d1", { status: "all" }), { wrapper });
    renderHook(() => useRowComments("d1", "r1", { enabled: true }), {
      wrapper,
    });
    await waitFor(() =>
      expect(routeCalls(get).length).toBeGreaterThanOrEqual(3),
    );
    const urls = routeCalls(get).map(([url]) => String(url));
    expect(urls.some((u) => /assignments\//.test(u))).toBe(true);
    expect(urls.some((u) => /comments\//.test(u))).toBe(true);
    expect(await fetchAssignments("d1", { assignee: "me" })).toEqual({});
    expect(await fetchDatasetComments("d1", { status: "open" })).toEqual({});
  });

  it("an assign request is sent", async () => {
    const { result } = renderHook(() => useCreateAssignments("d1"), {
      wrapper,
    });
    await result.current.mutateAsync({ row_ids: ["r1"], assignee_id: "u1" });
    const sent = routeCalls(post);
    expect(sent).toHaveLength(1);
    expect(sent[0][1]).toEqual({ row_ids: ["r1"], assignee_id: "u1" });
  });
});
