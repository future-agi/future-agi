import React from "react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { act, cleanup, renderHook, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";

const { postMock } = vi.hoisted(() => ({
  postMock: vi.fn(),
}));

vi.mock("notistack", () => ({
  enqueueSnackbar: vi.fn(),
}));

vi.mock("src/utils/axios", () => ({
  default: { post: postMock },
  endpoints: {
    develop: {
      evaluateRunRows: () => "/model-hub/run-prompt-for-rows/",
      addColumns: {
        updateDynamicColumn: (id) =>
          `/model-hub/columns/${id}/rerun-operation/`,
      },
    },
  },
}));

vi.mock("src/sections/develop-detail/Context/DevelopDetailContext", () => ({
  useDevelopDetailContext: () => ({
    gridApi: { current: null },
    refreshGrid: vi.fn(),
  }),
}));

vi.mock("../../Versions/PendingChangesGate", () => ({
  usePendingChangesGate: () => vi.fn(),
}));

vi.mock("src/sections/develop/realBackendCaps", () => ({
  gridWritesClassic: () => false,
}));

import { enqueueSnackbar } from "notistack";
import useRowActions from "../useRowActions";

afterEach(() => {
  cleanup();
  postMock.mockReset();
  enqueueSnackbar.mockReset();
});

const rerunOnRow = (column) => {
  const queryClient = new QueryClient({
    defaultOptions: { mutations: { retry: false } },
  });
  const { result } = renderHook(
    () =>
      useRowActions({
        datasetId: "ds-1",
        rowId: "row-99",
        row: { row_meta: { row_order: 1 } },
        columns: [],
        changeSet: { addOp: vi.fn(), revert: vi.fn() },
      }),
    {
      wrapper: ({ children }) => (
        <QueryClientProvider client={queryClient}>
          {children}
        </QueryClientProvider>
      ),
    },
  );
  act(() => {
    result.current.rerun(column);
  });
  return result;
};

describe("useRowActions rerun of a computed column", () => {
  it.each([
    ["classification", "classify"],
    ["extracted_json", "extract_json"],
    ["conditional", "conditional"],
  ])("%s runs its operation on this row only", async (origin, operation) => {
    postMock.mockResolvedValue({
      data: {
        status: true,
        result: {
          message: "started",
          column_id: "col-1",
          status: "running",
          rows: 1,
        },
      },
    });

    rerunOnRow({ id: "col-1", name: "Tone", origin_type: origin });

    await waitFor(() => expect(enqueueSnackbar).toHaveBeenCalledTimes(1));
    expect(postMock.mock.calls).toEqual([
      [
        "/model-hub/columns/col-1/rerun-operation/",
        { operation_type: operation, row_ids: ["row-99"] },
      ],
    ]);
    expect(enqueueSnackbar.mock.calls[0][1].variant).toBe("success");
  });

  it("says why the server refused, and claims no start", async () => {
    postMock.mockRejectedValue({
      statusCode: 400,
      result: "Custom Python code is turned off.",
    });

    const result = rerunOnRow({
      id: "col-1",
      name: "Route",
      origin_type: "conditional",
    });

    await waitFor(() =>
      expect(enqueueSnackbar.mock.calls).toEqual([
        ["Custom Python code is turned off.", { variant: "error" }],
      ]),
    );
    expect(result.current.rerunningId).toBeNull();
  });
});

describe("useRowActions rerun", () => {
  it("posts column.source_id (RunPrompter id) instead of column.id (Column PK) to run-prompt-for-rows", async () => {
    postMock.mockResolvedValue({ data: { result: { columns: ["col-pk-1"] } } });
    const queryClient = new QueryClient({
      defaultOptions: { mutations: { retry: false } },
    });
    const wrapper = ({ children }) => (
      <QueryClientProvider client={queryClient}>{children}</QueryClientProvider>
    );

    const { result } = renderHook(
      () =>
        useRowActions({
          datasetId: "ds-1",
          rowId: "row-99",
          row: { row_meta: { row_order: 1 } },
          columns: [],
          changeSet: { addOp: vi.fn(), revert: vi.fn() },
        }),
      { wrapper },
    );

    act(() => {
      result.current.rerun({
        id: "col-pk-1",
        source_id: "run-prompter-42",
        name: "Prompt Output",
        origin_type: "run_prompt",
      });
    });

    await waitFor(() => {
      expect(postMock).toHaveBeenCalledTimes(1);
    });
    expect(postMock).toHaveBeenCalledWith("/model-hub/run-prompt-for-rows/", {
      run_prompt_ids: ["run-prompter-42"],
      row_ids: ["row-99"],
      selected_all_rows: false,
    });
  });
});
