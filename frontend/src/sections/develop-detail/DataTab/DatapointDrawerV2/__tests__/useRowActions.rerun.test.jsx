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

import useRowActions from "../useRowActions";

afterEach(() => {
  cleanup();
  postMock.mockReset();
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
