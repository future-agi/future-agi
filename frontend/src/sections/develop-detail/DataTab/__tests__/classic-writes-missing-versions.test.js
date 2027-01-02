import { beforeEach, describe, expect, it, vi } from "vitest";

const post = vi.fn(() => Promise.resolve({ data: { status: true } }));

vi.mock("src/utils/axios", () => ({
  default: { post: (...args) => post(...args) },
  endpoints: {
    develop: {
      updateCellValue: (id) => `/model-hub/develops/${id}/update_cell_value/`,
    },
  },
}));

vi.mock("notistack", async (orig) => ({
  ...(await orig()),
  enqueueSnackbar: vi.fn(),
}));

import {
  usesClassicDatasetWrites,
  versionSaveServed,
  versionedGridWritesOn,
} from "../dataAccessGate";
import { onCellValueChangedWrapper } from "../common";
import { versionedCellEdit } from "../Versions/versionedCellEdit";
import { useChangeSetStore } from "../Versions/changeSetStore";

describe("classic writes when versions backend is absent", () => {
  const datasetId = "ds-classic-fallback";
  const withVersions = { develop: { versions: { list: () => "/v" } } };

  beforeEach(() => {
    post.mockClear();
    useChangeSetStore.setState({ sets: {} });
  });

  it("treats non-test missing versions endpoint as classic even if registry claims dataset.versions", () => {
    vi.stubEnv("MODE", "production");
    try {
      expect(usesClassicDatasetWrites(true, {})).toBe(true);
      expect(usesClassicDatasetWrites(false, { develop: {} })).toBe(true);
    } finally {
      vi.unstubAllEnvs();
    }
  });

  it("keeps the real backend on classic writes with the versions routes present until versioned writes are opted in", () => {
    vi.stubEnv("MODE", "production");
    try {
      expect(versionedGridWritesOn()).toBe(false);
      expect(usesClassicDatasetWrites(false, withVersions)).toBe(true);
    } finally {
      vi.unstubAllEnvs();
    }
  });

  it("stages edits only when opted in and the contract serves Save version", () => {
    const real = { stagedWorld: false };
    expect(
      versionedGridWritesOn({ ...real, optIn: false, saveServed: true }),
    ).toBe(false);
    expect(
      versionedGridWritesOn({ ...real, optIn: true, saveServed: false }),
    ).toBe(false);
    expect(
      versionedGridWritesOn({ ...real, optIn: true, saveServed: true }),
    ).toBe(true);
    // The prototype and unit tests keep staged writes.
    expect(
      versionedGridWritesOn({
        stagedWorld: true,
        optIn: false,
        saveServed: false,
      }),
    ).toBe(true);
    expect(usesClassicDatasetWrites(false, withVersions)).toBe(false);
  });

  it("reads Save version from the contract's methods for the versions route", () => {
    expect(versionSaveServed(["get"])).toBe(false);
    expect(versionSaveServed(["get", "post"])).toBe(true);
    expect(versionSaveServed([])).toBe(false);
  });

  it("posts text edits and document uploads immediately when classicWrites is enabled", () => {
    const queryClient = { invalidateQueries: vi.fn() };
    const rowNode = {
      data: {
        row_id: "ROW_1",
        COL_TEXT: { cell_value: "before" },
        COL_DOC: { cell_value: "" },
      },
    };
    const api = {
      getRowNode: (id) => (id === "ROW_1" ? rowNode : null),
      refreshCells: vi.fn(),
      refreshServerSide: vi.fn(),
      isDestroyed: () => false,
    };
    const handler = versionedCellEdit({
      datasetId,
      fallback: onCellValueChangedWrapper(queryClient, datasetId),
      mediaPending: true,
      classicWrites: true,
    });

    handler({
      type: "cellValueChanged",
      source: "edit",
      api,
      data: rowNode.data,
      column: {
        colId: "COL_TEXT",
        colDef: { dataType: "text", headerName: "prompt" },
      },
      oldValue: "before",
      newValue: "after",
    });

    handler({
      api,
      data: rowNode.data,
      column: {
        colId: "COL_DOC",
        colDef: { dataType: "document", headerName: "doc" },
      },
      newValue: "data:application/pdf;base64,JVBERi0=",
      fileName: "sample.pdf",
    });

    expect(useChangeSetStore.getState().getOps(datasetId)).toEqual([]);
    expect(post).toHaveBeenCalledTimes(2);
    expect(post).toHaveBeenNthCalledWith(
      1,
      `/model-hub/develops/${datasetId}/update_cell_value/`,
      { column_id: "COL_TEXT", row_id: "ROW_1", new_value: "after" },
    );
    expect(post).toHaveBeenNthCalledWith(
      2,
      `/model-hub/develops/${datasetId}/update_cell_value/`,
      {
        column_id: "COL_DOC",
        row_id: "ROW_1",
        new_value: "data:application/pdf;name=sample.pdf;base64,JVBERi0=",
      },
    );
  });
});
