// Duplicate row follows the write mode of the Row view's fields: where an edit
// saves at once, the copy is saved at once too, so it can be edited.
import React from "react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { act, cleanup, renderHook, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";

const h = vi.hoisted(() => ({
  post: vi.fn(),
  remove: vi.fn(),
  refreshGrid: vi.fn(),
  snack: vi.fn(),
  notify: vi.fn(),
  classicWrites: true,
}));

vi.mock("notistack", () => ({ enqueueSnackbar: h.snack }));
vi.mock("src/sections/common/ux/toast", () => ({ notify: h.notify }));
vi.mock("src/utils/axios", () => ({
  default: { post: h.post, delete: h.remove },
  endpoints: {
    develop: {
      duplicateDatasetRows: (id) => `/model-hub/datasets/${id}/duplicate-rows/`,
      deleteDatasetRow: (id) => `/model-hub/develops/${id}/delete_row/`,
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

const renderActions = ({ rowId = "row-1", ops = [], datasetRows } = {}) => {
  const queryClient = new QueryClient();
  if (datasetRows)
    queryClient.setQueryData(["dataset-detail", "ds-1", 0, [], [], ""], {
      data: { result: { metadata: { total_rows: datasetRows } } },
    });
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

  // A version snapshots at most 100,000 rows and 128 MiB of text
  // (dataset_version_save.py), and the page cannot know the text size.
  describe("deleting the row of a versioned dataset", () => {
    it("stages the delete only where edits are versioned", () => {
      h.classicWrites = false;
      const { result, changeSet } = renderActions({ datasetRows: 100_000 });
      expect(result.current.deletesNow).toBe(false);
      act(() => result.current.remove());
      expect(h.remove).not.toHaveBeenCalled();
      expect(changeSet.addOp).toHaveBeenCalledWith({
        op: "delete_rows",
        row_ids: ["row-1"],
      });
    });

    it.each([
      ["when field edits save at once", true, 20_000],
      ["above the row limit", false, 100_001],
    ])("deletes at once %s", async (_label, classicWrites, datasetRows) => {
      h.classicWrites = classicWrites;
      // DeleteRowView's answer (develop_dataset.py).
      h.remove.mockResolvedValue({
        data: { status: true, result: "Row deleted successfully" },
      });
      const { result, changeSet } = renderActions({ datasetRows });
      expect(result.current.deletesNow).toBe(true);
      const onDeleted = vi.fn();
      await act(() => result.current.remove({ onDeleted }));
      expect(h.remove).toHaveBeenCalledExactlyOnceWith(
        "/model-hub/develops/ds-1/delete_row/",
        { data: { row_ids: ["row-1"], selected_all_rows: false } },
      );
      expect(onDeleted).toHaveBeenCalledTimes(1);
      expect(changeSet.addOp).not.toHaveBeenCalled();
      // Final: the toast offers no Undo.
      expect(h.notify).toHaveBeenCalledExactlyOnceWith("This row deleted", {
        key: "row-delete",
        variant: "success",
      });
    });

    it("waits for other unsaved changes", () => {
      const { result, changeSet } = renderActions({
        datasetRows: 20_000,
        ops: [{ op: "update_cell", row_id: "row-2", column_id: "col-q" }],
      });
      act(() => result.current.remove());
      expect(h.remove).not.toHaveBeenCalled();
      expect(changeSet.addOp).not.toHaveBeenCalled();
      expect(h.notify).toHaveBeenCalledWith(
        expect.stringMatching(/^Save or discard your unsaved changes first/),
        expect.objectContaining({ variant: "info" }),
      );
    });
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
