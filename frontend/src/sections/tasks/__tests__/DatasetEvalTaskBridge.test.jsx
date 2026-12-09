/* eslint-disable react/prop-types */
import React from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { MemoryRouter, Route, Routes, useLocation } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import {
  EVAL_TASK_DATASET_SOURCE_URL,
  buildDatasetTaskCreateUrl,
  evalTaskDatasetProgressUrl,
  evalTaskRunDatasetUrl,
  extractTaskDatasetSource,
  parseDatasetSourceParams,
} from "../datasetSourceApi";
import TaskSourceSelector from "../components/TaskSourceSelector";
import DatasetScoringProgress from "../components/DatasetScoringProgress";
import DatasetEvalTaskBridge from "src/sections/develop-detail/DataTab/DatasetEvalTaskBridge";

const axiosGetMock = vi.hoisted(() => vi.fn());
const axiosPostMock = vi.hoisted(() => vi.fn());
const snackbarMock = vi.hoisted(() => vi.fn());

vi.mock("src/utils/axios", () => ({
  default: {
    get: axiosGetMock,
    post: axiosPostMock,
  },
  endpoints: {
    develop: {
      getDatasets: () => "/model-hub/develop/get-datasets/",
    },
    project: {
      getEvalTaskList: () => "/tracer/eval-task/list_eval_tasks/",
      createEvalTask: () => "/tracer/eval-task/",
    },
  },
}));

vi.mock("src/components/snackbar", () => ({
  enqueueSnackbar: snackbarMock,
}));

vi.mock("src/components/iconify", () => ({
  default: ({ icon }) => <span data-testid="icon">{icon}</span>,
}));

const LocationEcho = () => {
  const loc = useLocation();
  return <div data-testid="current-location">{`${loc.pathname}${loc.search}`}</div>;
};

describe("E729-5 Dataset -> Eval Tasks Bridge", () => {
  beforeEach(() => {
    vi.clearAllMocks();
  });

  afterEach(() => {
    cleanup();
  });

  it("builds and parses dataset eval task prefill URLs cleanly", () => {
    const url = buildDatasetTaskCreateUrl({
      datasetId: "ds-123",
      datasetName: "Support QA",
      datasetVersionId: "ver-9",
      rowIds: ["row-1", "row-2"],
      returnTo: "/dashboard/develop/ds-123",
    });

    expect(url).toContain("/dashboard/tasks/create?");
    const params = new URLSearchParams(url.split("?")[1]);
    const parsed = parseDatasetSourceParams(params);
    expect(parsed).toEqual({
      sourceType: "dataset",
      datasetId: "ds-123",
      datasetName: "Support QA",
      datasetVersionId: "ver-9",
      rowIds: ["row-1", "row-2"],
    });

    expect(
      extractTaskDatasetSource({
        filters_applied: {
          source_type: "dataset",
          dataset_id: "ds-123",
          dataset_name: "Support QA",
          column_mapping: { input: "prompt" },
        },
      }),
    ).toEqual({
      sourceType: "dataset",
      datasetId: "ds-123",
      datasetName: "Support QA",
      datasetVersionId: "",
      rowIds: null,
      columnMapping: { input: "prompt" },
    });
  });

  it("switches TaskSourceSelector to Dataset, picks dataset, and edits column mapping", async () => {
    axiosGetMock.mockResolvedValue({
      data: {
        result: {
          datasets: [
            { id: "ds-1", name: "Golden QA", row_count: 25 },
            { id: "ds-2", name: "Safety Suite", row_count: 10 },
          ],
        },
      },
    });

    const onSourceTypeChange = vi.fn();
    const onDatasetChange = vi.fn();
    const onColumnMappingChange = vi.fn();

    const Wrapper = () => {
      const [sourceType, setSourceType] = React.useState("trace");
      const [datasetId, setDatasetId] = React.useState("");
      const [datasetName, setDatasetName] = React.useState("");
      const [mapping, setMapping] = React.useState({});
      return (
        <QueryClientProvider client={new QueryClient()}>
          <TaskSourceSelector
            sourceType={sourceType}
            onSourceTypeChange={(next) => {
              setSourceType(next);
              onSourceTypeChange(next);
            }}
            datasetId={datasetId}
            datasetName={datasetName}
            onDatasetChange={(ds) => {
              setDatasetId(ds?.id || "");
              setDatasetName(ds?.name || "");
              onDatasetChange(ds);
            }}
            columnMapping={mapping}
            onColumnMappingChange={(next) => {
              setMapping(next);
              onColumnMappingChange(next);
            }}
          />
        </QueryClientProvider>
      );
    };

    render(<Wrapper />);
    fireEvent.click(screen.getByRole("tab", { name: /Dataset/i }));
    expect(onSourceTypeChange).toHaveBeenCalledWith("dataset");

    const select = await screen.findByLabelText(/Select dataset/i);
    fireEvent.change(select, { target: { value: "ds-1" } });
    expect(onDatasetChange).toHaveBeenCalledWith(
      expect.objectContaining({ id: "ds-1", name: "Golden QA" }),
    );

    fireEvent.click(screen.getByRole("button", { name: /Add column mapping/i }));
    const varInput = screen.getByLabelText(/Eval input variable 1/i);
    const colInput = screen.getByLabelText(/Dataset column 1/i);
    fireEvent.change(varInput, { target: { value: "input" } });
    fireEvent.change(colInput, { target: { value: "prompt" } });

    expect(onColumnMappingChange).toHaveBeenLastCalledWith({ input: "prompt" });
  });

  it("renders DatasetScoringProgress and triggers Run on dataset", async () => {
    axiosGetMock.mockResolvedValue({
      data: {
        result: {
          dataset_id: "ds-99",
          dataset_name: "Billing regressions",
          total_rows: 10,
          scored_rows: 4,
          failed_rows: 1,
          pending_rows: 5,
          percent_complete: 50,
          status: "running",
        },
      },
    });
    axiosPostMock.mockResolvedValue({
      data: {
        result: {
          dataset_id: "ds-99",
          dataset_name: "Billing regressions",
          total_rows: 10,
          scored_rows: 10,
          failed_rows: 0,
          pending_rows: 0,
          percent_complete: 100,
          status: "completed",
          newly_scored_rows: 6,
          skipped_existing_rows: 4,
        },
      },
    });

    const onProgressUpdated = vi.fn();
    render(
      <MemoryRouter>
        <DatasetScoringProgress
          taskId="task-77"
          datasetSource={{
            datasetId: "ds-99",
            datasetName: "Billing regressions",
          }}
          initialProgress={{
            total_rows: 10,
            scored_rows: 4,
            failed_rows: 1,
            pending_rows: 5,
            percent_complete: 50,
            status: "running",
          }}
          onProgressUpdated={onProgressUpdated}
        />
      </MemoryRouter>,
    );

    expect(screen.getByText(/Dataset Scoring Progress/i)).toBeInTheDocument();
    expect(screen.getByText(/4 \/ 10 rows scored/i)).toBeInTheDocument();
    expect(screen.getByText(/50% complete/i)).toBeInTheDocument();
    expect(axiosGetMock).toHaveBeenCalledWith(evalTaskDatasetProgressUrl("task-77"));

    fireEvent.click(screen.getByRole("button", { name: /Run on dataset/i }));

    await waitFor(() => {
      expect(axiosPostMock).toHaveBeenCalledWith(evalTaskRunDatasetUrl("task-77"), {
        force_rescore: false,
      });
    });
    expect(await screen.findByText(/10 \/ 10 rows scored/i)).toBeInTheDocument();
    expect(screen.getByText(/100% complete/i)).toBeInTheDocument();
    expect(onProgressUpdated).toHaveBeenCalled();
  });

  it("navigates 1-click from DataTab DatasetEvalTaskBridge to pre-filled TaskCreatePage and supports attaching an existing task", async () => {
    axiosGetMock.mockResolvedValue({
      data: {
        result: {
          table: [
            { id: "task-existing-1", name: "Hallucination Guard" },
          ],
        },
      },
    });
    axiosPostMock.mockResolvedValue({
      data: {
        result: {
          id: "task-existing-1",
          progress: { total_rows: 12, scored_rows: 12, percent_complete: 100 },
        },
      },
    });

    render(
      <MemoryRouter initialEntries={["/dashboard/develop/ds-500"]}>
        <Routes>
          <Route
            path="/dashboard/develop/:dataset"
            element={
              <>
                <DatasetEvalTaskBridge
                  datasetId="ds-500"
                  datasetName="Customer Support Set"
                  selectedRowIds={["row-a", "row-b"]}
                />
                <LocationEcho />
              </>
            }
          />
          <Route path="/dashboard/tasks/create" element={<LocationEcho />} />
          <Route path="/dashboard/tasks/:taskId" element={<LocationEcho />} />
        </Routes>
      </MemoryRouter>,
    );

    // 1-click menu -> Create Eval Task pre-fills datasetId, datasetName, rowIds!
    fireEvent.click(screen.getByRole("button", { name: /Run Eval Task/i }));
    fireEvent.click(
      await screen.findByRole("menuitem", { name: /New Eval Task for this dataset/i }),
    );

    await waitFor(() => {
      const loc = screen.getByTestId("current-location").textContent;
      expect(loc).toContain("/dashboard/tasks/create?");
      expect(loc).toContain("source=dataset");
      expect(loc).toContain("datasetId=ds-500");
      expect(loc).toContain("datasetName=Customer+Support+Set");
      expect(loc).toContain("rowIds=row-a%2Crow-b");
    });

    cleanup();

    // Test attaching an existing task directly from the bridge!
    render(
      <MemoryRouter initialEntries={["/dashboard/develop/ds-500"]}>
        <Routes>
          <Route
            path="/dashboard/develop/:dataset"
            element={
              <>
                <DatasetEvalTaskBridge
                  datasetId="ds-500"
                  datasetName="Customer Support Set"
                />
                <LocationEcho />
              </>
            }
          />
          <Route path="/dashboard/tasks/:taskId" element={<LocationEcho />} />
        </Routes>
      </MemoryRouter>,
    );

    fireEvent.click(screen.getByRole("button", { name: /Run Eval Task/i }));
    fireEvent.click(
      await screen.findByRole("menuitem", { name: /Attach & run existing task/i }),
    );

    const taskOption = await screen.findByRole("button", {
      name: /Hallucination Guard/i,
    });
    fireEvent.click(taskOption);

    await waitFor(() => {
      expect(axiosPostMock).toHaveBeenCalledWith(EVAL_TASK_DATASET_SOURCE_URL, {
        task_id: "task-existing-1",
        dataset_id: "ds-500",
        dataset_name: "Customer Support Set",
        run_immediately: true,
      });
    });
    expect(screen.getByTestId("current-location").textContent).toBe(
      "/dashboard/tasks/task-existing-1",
    );
  });
});
