import React from "react";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import DatasetEvalTaskBridge from "../DatasetEvalTaskBridge";

const axiosGetMock = vi.fn();
const axiosPostMock = vi.fn();

vi.mock("react-router-dom", () => ({
  useLocation: () => ({ pathname: "/dashboard/develop/ds-1", search: "" }),
  useNavigate: () => vi.fn(),
  useParams: () => ({ dataset: "ds-1" }),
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

  it('requests list_eval_tasks with source_type "dataset" when opening Attach & run existing task', async () => {
    render(<DatasetEvalTaskBridge datasetId="ds-1" datasetName="Orders" />);

    fireEvent.click(screen.getByTestId("dataset-run-eval-task-btn"));
    fireEvent.click(screen.getByText("Attach & run existing task"));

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
