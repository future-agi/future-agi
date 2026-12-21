import React from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import axios from "src/utils/axios";

vi.mock("src/utils/axios", () => ({
  default: { get: vi.fn(), post: vi.fn() },
  endpoints: {
    develop: {
      eval: {
        addCompareEval: (id) => `/model-hub/datasets/${id}/compare-datasets/add-eval/`,
      },
    },
  },
}));
vi.mock("notistack", () => ({ enqueueSnackbar: vi.fn() }));
vi.mock("src/api/develop/develop-detail", () => ({
  useGetJsonColumnSchema: () => ({ data: {} }),
}));
vi.mock("src/components/custom-dialog/confirm-dialog", () => ({
  default: () => null,
}));
vi.mock("../CompareEvaluationListPage", () => ({
  // eslint-disable-next-line react/prop-types
  default: ({ setEvaluationTypeOpen }) => (
    <button type="button" onClick={() => setEvaluationTypeOpen(true)}>
      Open picker
    </button>
  ),
}));
vi.mock("../../Common/EvaluationType/EvaluationTypes", () => ({
  // eslint-disable-next-line react/prop-types
  default: ({ onOptionClick }) => (
    <button
      type="button"
      onClick={() => onOptionClick({ id: "tpl-1", name: "Accuracy" })}
    >
      Pick template
    </button>
  ),
}));
vi.mock("../../Common/ConfiguredEvaluationType/ConfiguredEvaluationType", () => ({
  default: () => null,
}));
vi.mock("../../Common/EvaluationConfigure/EvaluationConfigureForm", () => ({
  // eslint-disable-next-line react/prop-types
  default: ({ handleFormSave }) => (
    <button
      type="button"
      onClick={() =>
        handleFormSave({
          name: "Accuracy",
          config: { mapping: { output: "col-1" } },
          run: false,
        })
      }
    >
      Save compare eval
    </button>
  ),
}));

import RunCompareEvaluation from "../RunCompareEvaluation";

describe("RunCompareEvaluation query cache invalidation", () => {
  beforeEach(() => {
    vi.clearAllMocks();
  });

  afterEach(() => {
    cleanup();
  });

  it("invalidates compare-user-eval-list with TanStack Query v5 filter object on save", async () => {
    axios.post.mockResolvedValue({ data: { result: "success" } });
    const queryClient = new QueryClient({
      defaultOptions: { mutations: { retry: false } },
    });
    const invalidateSpy = vi.spyOn(queryClient, "invalidateQueries");
    const compareRefreshGrid = vi.fn();

    render(
      <QueryClientProvider client={queryClient}>
        <ThemeProvider theme={createTheme()}>
          <RunCompareEvaluation
            open
            onClose={vi.fn()}
            allColumns={[{ field: "col-1", headerName: "Output" }]}
            datasetId="ds-1"
            selectedDatasets={["ds-1", "ds-2"]}
            isCompareDataset
            datasetInfo={[]}
            commonColumn={["Output"]}
            baseColumn="Input"
            compareRefreshGrid={compareRefreshGrid}
          />
        </ThemeProvider>
      </QueryClientProvider>,
    );

    fireEvent.click(screen.getByText("Open picker"));
    fireEvent.click(screen.getByText("Pick template"));
    fireEvent.click(screen.getByText("Save compare eval"));

    await waitFor(() => {
      expect(invalidateSpy).toHaveBeenCalledWith({
        queryKey: ["develop", "compare-user-eval-list", ["ds-1", "ds-2"], true],
      });
    });
    expect(compareRefreshGrid).toHaveBeenCalledWith({ route: [] }, true);
  });
});
