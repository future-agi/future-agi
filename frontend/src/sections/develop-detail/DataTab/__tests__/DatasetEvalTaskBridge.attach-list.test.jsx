import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { cleanup, render, screen, waitFor } from "src/utils/test-utils";

const { axiosGetMock, axiosPostMock } = vi.hoisted(() => ({
  axiosGetMock: vi.fn(),
  axiosPostMock: vi.fn(),
}));

vi.mock("src/utils/axios", () => ({
  default: {
    get: (...args) => axiosGetMock(...args),
    post: (...args) => axiosPostMock(...args),
  },
  endpoints: {
    project: {
      getEvalTaskList: () => "/tracer/eval-task/list_eval_tasks/",
    },
  },
}));

vi.mock("src/components/snackbar", () => ({
  enqueueSnackbar: vi.fn(),
}));

import DatasetEvalTaskBridge from "../DatasetEvalTaskBridge";

describe("DatasetEvalTaskBridge attach dialog list", () => {
  beforeEach(() => {
    axiosGetMock.mockReset();
    axiosPostMock.mockReset();
    axiosGetMock.mockResolvedValue({
      data: {
        result: {
          table: [
            { id: "task-ds-1", name: "Dataset Eval Task", status: "pending" },
          ],
        },
      },
    });
  });

  afterEach(() => {
    cleanup();
  });

  it('requests list_eval_tasks with source_type "dataset" when opening Attach & run existing task', async () => {
    render(
      <DatasetEvalTaskBridge
        datasetId="ds-1"
        datasetName="Orders"
        onClose={vi.fn()}
        onCreateNew={vi.fn()}
      />,
    );

    await waitFor(() => {
      expect(axiosGetMock).toHaveBeenCalledWith(
        "/tracer/eval-task/list_eval_tasks/",
        {
          params: { page_number: 0, page_size: 25, source_type: "dataset" },
        },
      );
    });
    expect(await screen.findByText("Dataset Eval Task")).toBeInTheDocument();
  });
});
