/* eslint-disable react/prop-types */
// View > Columns offers Comments and Assigned to in a deployment (not only in
// a prototype build), hidden until a person ticks them, and their cells show
// the server's answers from one read per dataset. The answers have the shape
// of CommentSummaryResultSerializer and AssignmentListResultSerializer
// (model_hub/serializers/dataset_collab_*.py).
import React from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import {
  act,
  cleanup,
  render,
  renderHook,
  screen,
  waitFor,
} from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

const http = vi.hoisted(() => ({ get: vi.fn() }));
vi.mock("src/utils/axios", async (original) => ({
  ...(await original()),
  default: http,
}));

import { setCollabOfferForTest } from "src/sections/common/Collab/collabOffer";
import { AssignedCell, CommentsCell } from "../CollabCells";
import { COLLAB_COLUMN } from "../collabColumns";
import useDataGridLayout from "../useDataGridLayout";

const DATASET = "8b1c0f6e-0000-4000-8000-00000000d5f0";
const ME = { id: "u-1", name: "Maya Chen" };
const COMMENTS = {
  rows: [
    {
      row_id: "row-1",
      n: 0,
      open: 2,
      resolved: 1,
      total: 3,
      latest_at: "2026-12-24T18:00:00Z",
    },
  ],
  row_ids: ["row-1"],
  total_open: 2,
  open_rows: 1,
  mentions_of_me: 0,
  mention_row_ids: [],
};
const assignment = (over) => ({
  id: "a-1",
  dataset_id: DATASET,
  row_id: "row-1",
  example_id: null,
  run_id: null,
  assignee: ME,
  assigned_by: ME,
  note: "",
  due_at: null,
  status: "open",
  batch_id: "asgb:1",
  created_at: "2026-12-24T18:00:00Z",
  updated_at: "2026-12-24T18:00:00Z",
  done_at: null,
  done_by: null,
  ...over,
});
const ASSIGNMENTS = {
  assignments: [
    assignment(),
    // A result of a run: not an assignment of the row itself.
    assignment({ id: "a-2", row_id: "row-2", run_id: "run-1" }),
  ],
  row_ids: ["row-1", "row-2"],
  counts: { open: 2, overdue: 0, done: 0, unassigned: 1 },
  open_rows: 2,
  people: [{ ...ME, open: 2, rows: 2 }],
  limits: { max_rows: 1000 },
  members: [],
  me: { ...ME, perms: { view: true, edit: true } },
};

let client;
const wrapper = ({ children }) => (
  <QueryClientProvider client={client}>{children}</QueryClientProvider>
);
const reads = (part) =>
  http.get.mock.calls.filter(([url]) => String(url).includes(part)).length;
const settle = () =>
  act(async () => {
    await new Promise((resolve) => setTimeout(resolve, 0));
  });

beforeEach(() => {
  setCollabOfferForTest({ all: false });
  window.localStorage.clear();
  // Every read is stale at once here, as it is five seconds later in the app.
  client = new QueryClient({
    defaultOptions: { queries: { retry: false, staleTime: 0 } },
  });
  http.get.mockReset();
  http.get.mockImplementation(async (url) => ({
    data: {
      status: true,
      result: String(url).includes("/assignments/") ? ASSIGNMENTS : COMMENTS,
    },
  }));
});
afterEach(() => {
  cleanup();
  client.clear();
  setCollabOfferForTest(null);
});

describe("Comments and Assigned to in View > Columns", () => {
  it("are offered hidden, and shown when ticked", () => {
    const { result } = renderHook(
      () => useDataGridLayout(DATASET, { commands: false }),
      { wrapper },
    );
    const offered = result.current.catalog
      .filter((c) => Object.values(COLLAB_COLUMN).includes(c.id))
      .map((c) => c.label);
    expect(offered).toEqual(["Comments", "Assigned to"]);
    expect(result.current.visibleIds).not.toContain(COLLAB_COLUMN.comments);
    expect(result.current.visibleIds).not.toContain(COLLAB_COLUMN.assigned);
    expect(result.current.isDefault).toBe(true);
    act(() => result.current.show(COLLAB_COLUMN.comments));
    expect(result.current.visibleIds).toContain(COLLAB_COLUMN.comments);
    expect(result.current.visibleIds).not.toContain(COLLAB_COLUMN.assigned);
    act(() => result.current.reset());
  });
});

describe.each([
  ["Comments", CommentsCell, "/comments/", "2 open · 1 resolved"],
  ["Assigned to", AssignedCell, "/assignments/", "Maya Chen"],
])("the %s cells", (_label, Cell, path, text) => {
  const Cells = ({ ids }) =>
    ids.map((id) => (
      <div key={id} data-testid={id}>
        <Cell data={{ row_id: id }} datasetId={DATASET} />
      </div>
    ));

  it("show each row's value from one read, also while the grid scrolls", async () => {
    const { rerender } = render(<Cells ids={["row-1", "row-2", "row-3"]} />, {
      wrapper,
    });
    expect(await screen.findByText(text)).toBeInTheDocument();
    expect(screen.getByTestId("row-1")).toHaveTextContent(text);
    expect(screen.getByTestId("row-2")).toHaveTextContent("–");
    // Scrolled on and back: new cells, no new read.
    rerender(<Cells ids={["row-4", "row-5"]} />);
    await settle();
    rerender(<Cells ids={["row-1"]} />);
    await settle();
    expect(screen.getByTestId("row-1")).toHaveTextContent(text);
    expect(reads(path)).toBe(1);
  });

  it("read again after a change is saved", async () => {
    render(<Cells ids={["row-1"]} />, { wrapper });
    await screen.findByText(text);
    await act(() => client.invalidateQueries());
    await waitFor(() => expect(reads(path)).toBe(2));
  });

  it("say that the read failed instead of showing an empty row", async () => {
    http.get.mockRejectedValue({ statusCode: 500 });
    const { rerender } = render(<Cells ids={["row-1"]} />, { wrapper });
    expect(await screen.findByText("Couldn't load")).toBeInTheDocument();
    rerender(<Cells ids={["row-1", "row-2"]} />);
    await settle();
    expect(screen.getByTestId("row-2")).toHaveTextContent("Couldn't load");
    expect(reads(path)).toBe(1);
  });
});
