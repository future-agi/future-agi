// Duplicate row follows the write mode of the Row view's fields: where an edit
// saves at once, the copy is saved at once too, so it can be edited.
import React from "react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { act, cleanup, renderHook, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";

const h = vi.hoisted(() => ({
  post: vi.fn(),
  refreshGrid: vi.fn(),
  snack: vi.fn(),
  classicWrites: true,
}));

vi.mock("notistack", () => ({ enqueueSnackbar: h.snack }));
vi.mock("src/utils/axios", () => ({
  default: { post: h.post },
  endpoints: {
    develop: {
      duplicateDatasetRows: (id) => `/model-hub/datasets/${id}/duplicate-rows/`,
    },
  },
}));
vi.mock("src/sections/develop-detail/Context/DevelopDetailContext", () => ({
  useDevelopDetailContext: () => ({
    gridApi: { current: null },
    refreshGrid: h.refreshGrid,
  }),
}));
vi.mock("../../Versions/PendingChangesGate", () => ({
  usePendingChangesGate: () => vi.fn(),
}));
// A launch build: dataset.versions is claimed and shown, so the capability
// says versioned; the shared write-mode gate decides per case.
vi.mock("src/sections/develop/realBackendCaps", () => ({
  gridWritesClassic: () => false,
}));
vi.mock("../../dataAccessGate", async (importOriginal) => ({
  ...(await importOriginal()),
  usesClassicDatasetWrites: () => h.classicWrites,
}));

import useRowActions from "../useRowActions";

const COLUMNS = [{ id: "col-q", name: "question", origin_type: "OTHERS" }];

const renderActions = ({ rowId = "row-1", ops = [] } = {}) => {
  const queryClient = new QueryClient();
  const wrapper = ({ children }) => (
    <QueryClientProvider client={queryClient}>{children}</QueryClientProvider>
  );
  const changeSet = { ops, addOp: vi.fn(), revert: vi.fn() };
  const { result } = renderHook(
    () =>
      useRowActions({
        datasetId: "ds-1",
        rowId,
        row: { "col-q": { cell_value: "hello" } },
        columns: COLUMNS,
        changeSet,
      }),
    { wrapper },
  );
  return { result, changeSet };
};

afterEach(() => {
  cleanup();
  vi.clearAllMocks();
  h.classicWrites = true;
});

describe("useRowActions duplicate", () => {
  it("saves the copy at once when field edits save at once", async () => {
    h.post.mockResolvedValue({ data: { result: { new_row_ids: ["row-2"] } } });
    const { result, changeSet } = renderActions();

    act(() => result.current.duplicate());

    expect(h.post).toHaveBeenCalledExactlyOnceWith(
      "/model-hub/datasets/ds-1/duplicate-rows/",
      { row_ids: ["row-1"], num_copies: 1, selected_all_rows: false },
    );
    await waitFor(() => expect(h.refreshGrid).toHaveBeenCalledTimes(1));
    expect(changeSet.addOp).not.toHaveBeenCalled();
  });

  it("keeps the copy pending when the row itself is not saved yet", () => {
    const { result, changeSet } = renderActions({
      rowId: "imp-1",
      ops: [{ op: "add_row", temp_id: "imp-1", cells: { "col-q": "hello" } }],
    });

    act(() => result.current.duplicate());

    expect(h.post).not.toHaveBeenCalled();
    expect(changeSet.addOp).toHaveBeenCalledWith(
      expect.objectContaining({ op: "add_row", cells: { "col-q": "hello" } }),
    );
  });

  it("keeps the copy pending where edits are versioned", () => {
    h.classicWrites = false;
    const { result, changeSet } = renderActions();

    act(() => result.current.duplicate());

    expect(h.post).not.toHaveBeenCalled();
    expect(changeSet.addOp).toHaveBeenCalledWith(
      expect.objectContaining({ op: "add_row" }),
    );
  });
});
