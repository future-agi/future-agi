import React from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, waitFor } from "@testing-library/react";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { beforeEach, describe, expect, it, vi } from "vitest";
import TaskDetailPage from "../TaskDetailPage";
import { useWatch } from "react-hook-form";
import { useGetTaskData } from "src/sections/common/EvalsTasks/common";

const axiosGetMock = vi.hoisted(() => vi.fn());
const axiosPatchMock = vi.hoisted(() => vi.fn());
const axiosPostMock = vi.hoisted(() => vi.fn());
const useAuthContextMock = vi.hoisted(() => vi.fn(() => ({ role: "Admin" })));

vi.mock("src/utils/axios", async () => {
  const actual = await vi.importActual("src/utils/axios");
  return {
    default: {
      get: axiosGetMock,
      patch: axiosPatchMock,
      post: axiosPostMock,
    },
    endpoints: {
      project: {
        updateEvalTask: (id) => `/tracer/eval-task/${id}/`,
        patchEvalTask: () => "/tracer/eval-task/update_eval_task/",
        pauseEvalTask: (id) =>
          `/tracer/eval-task/pause_eval_task/?eval_task_id=${id}`,
        // The real mapping, so the Resume assertions check the URL the backend
        // serves rather than a copy of it.
        resumeEvalTask: actual.endpoints.project.resumeEvalTask,
        getEvalTaskLogs: actual.endpoints.project.getEvalTaskLogs,
        createEvalTask: () => "/tracer/eval-task/",
      },
    },
  };
});

vi.mock("src/auth/hooks", () => ({
  useAuthContext: useAuthContextMock,
}));

vi.mock("src/sections/common/EvalsTasks/common", async () => {
  const actual = await vi.importActual("src/sections/common/EvalsTasks/common");
  return {
    ...actual,
    useGetTaskData: vi.fn(),
  };
});

vi.mock("src/components/iconify", () => ({
  default: ({ icon }) => <span data-testid="icon">{icon}</span>,
}));

vi.mock("src/components/snackbar", () => ({
  enqueueSnackbar: vi.fn(),
}));

vi.mock("src/components/resizablePanels/ResizablePanels", () => ({
  default: ({ leftPanel, rightPanel }) => (
    <div>
      <div>panels</div>
      {leftPanel}
      {rightPanel}
    </div>
  ),
}));

vi.mock("../components/TaskHeader", () => ({
  default: ({ projectName, datasetName, actions, selectionSummary }) => (
    <div>
      <div data-testid="header-project">{projectName ?? ""}</div>
      <div data-testid="header-dataset">{datasetName ?? ""}</div>
      <div data-testid="header-summary">{selectionSummary}</div>
      <div>{actions}</div>
    </div>
  ),
}));

// Reads the form the page filled, so the test sees which source mode the
// real TaskConfigPanel would open in.
vi.mock("../components/TaskConfigPanel", () => ({
  default: function MockTaskConfigPanel({ control, readOnly }) {
    const [sourceType, datasetId, datasetName, filters] = useWatch({
      control,
      name: ["sourceType", "datasetId", "datasetName", "filters"],
    });
    return (
      <div>
        <div data-testid="form-source">{sourceType || "trace"}</div>
        <div data-testid="form-dataset-id">{datasetId || ""}</div>
        <div data-testid="form-dataset-name">{datasetName || ""}</div>
        <div data-testid="form-filter-count">{(filters || []).length}</div>
        <div data-testid="form-read-only">{String(!!readOnly)}</div>
      </div>
    );
  },
}));

vi.mock("../components/TaskLivePreview", () => {
  const MockTaskLivePreview = React.forwardRef(() => <div>task preview</div>);
  MockTaskLivePreview.displayName = "MockTaskLivePreview";
  return { default: MockTaskLivePreview };
});

vi.mock("../components/TaskUsageTab", () => ({
  default: () => <div>task usage</div>,
}));

vi.mock("../components/sampling_selection_summary", () => ({
  default: () => <div>saved trace selection</div>,
}));

const DATASET_ID = "0b9f1c2e-3d4a-4b5c-8d6e-7f8091a2b3c4";

const renderTaskDetail = (taskId) => {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  return render(
    <QueryClientProvider client={queryClient}>
      <MemoryRouter initialEntries={[`/dashboard/tasks/${taskId}`]}>
        <Routes>
          <Route path="/dashboard/tasks/:taskId" element={<TaskDetailPage />} />
        </Routes>
      </MemoryRouter>
    </QueryClientProvider>,
  );
};

const traceTask = {
  id: "task-trace",
  name: "Trace task",
  project_id: "project-1",
  project_name: "Project One",
  status: "completed",
  filters_applied: { project_id: "project-1" },
  evals_applied: [],
  sampling_rate: 100,
  spans_limit: 100,
  run_type: "continuous",
  row_type: "spans",
};

// The shape get_eval_details returns for a task made from a dataset's
// "New eval task for this dataset" (filters_applied holds the source).
const datasetTask = {
  ...traceTask,
  id: "task-dataset",
  name: "Dataset task",
  project_name: "Future_AGI-CREWAI_AGI_Project",
  run_type: "historical",
  filters_applied: {
    project_id: "project-1",
    source_type: "dataset",
    dataset_id: DATASET_ID,
    dataset_name: "codex-catalog-qa",
    dataset_progress: { scored_row_ids: ["r1"], total_rows: 2 },
  },
};

const mockTask = (task) =>
  useGetTaskData.mockReturnValue({
    data: task,
    isLoading: false,
    isError: false,
    error: null,
    isFetching: false,
    refetch: vi.fn(),
  });

describe("TaskDetailPage source mode", () => {
  beforeEach(() => {
    axiosGetMock.mockReset();
    axiosGetMock.mockResolvedValue({
      data: {
        status: true,
        result: {
          total_rows: 2,
          scored_rows: 1,
          failed_rows: 0,
          pending_rows: 1,
          percent_complete: 50,
          status: "running",
          dataset_name: "codex-catalog-qa",
        },
      },
    });
    axiosPatchMock.mockReset();
    axiosPostMock.mockReset();
    useGetTaskData.mockReset();
    useAuthContextMock.mockReturnValue({ role: "Admin" });
  });

  it("opens a dataset-source task in dataset mode, not as a trace task", async () => {
    mockTask(datasetTask);
    renderTaskDetail("task-dataset");

    // Header names the dataset, never the task's backing project.
    expect(screen.getByTestId("header-dataset")).toHaveTextContent(
      "codex-catalog-qa",
    );
    expect(screen.getByTestId("header-project")).toBeEmptyDOMElement();
    expect(screen.queryByText("saved trace selection")).not.toBeInTheDocument();

    // The settings form is in Dataset source mode and read-only, and the
    // dataset keys did not turn into filter chips.
    expect(screen.getByTestId("form-source")).toHaveTextContent("dataset");
    expect(screen.getByTestId("form-dataset-id")).toHaveTextContent(DATASET_ID);
    expect(screen.getByTestId("form-dataset-name")).toHaveTextContent(
      "codex-catalog-qa",
    );
    expect(screen.getByTestId("form-filter-count")).toHaveTextContent("0");
    expect(screen.getByTestId("form-read-only")).toHaveTextContent("true");

    // Right pane: dataset scoring progress instead of a trace row preview.
    expect(screen.queryByText("task preview")).not.toBeInTheDocument();
    expect(screen.getByTestId("dataset-scoring-progress")).toBeInTheDocument();
    await waitFor(() =>
      expect(axiosGetMock).toHaveBeenCalledWith(
        "/tracer/eval-task/task-dataset/dataset-progress/",
      ),
    );
    expect(await screen.findByText(/1 \/ 2 rows scored/)).toBeInTheDocument();
    expect(
      screen.getByRole("link", { name: "codex-catalog-qa" }),
    ).toHaveAttribute("href", `/dashboard/develop/${DATASET_ID}`);

    // Trace-only actions would PATCH the task as a trace task.
    expect(
      screen.queryByRole("button", { name: /Re-run/ }),
    ).not.toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: /Actions/ }),
    ).not.toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: /^Save$/ }),
    ).not.toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: /Test on this row/ }),
    ).not.toBeInTheDocument();
  });

  it.each([
    ["running", /Pause/],
    ["paused", /Resume/],
    ["failed", /Resume/],
  ])(
    "offers trace run controls on a %s trace task but not a dataset task",
    async (status, name) => {
      mockTask({ ...traceTask, status });
      const { unmount } = renderTaskDetail("task-trace");
      expect(screen.getByRole("button", { name })).toBeInTheDocument();
      unmount();

      // Resume starts the trace workflow; the dataset panel re-runs instead.
      mockTask({ ...datasetTask, status });
      renderTaskDetail("task-dataset");
      expect(await screen.findByText(/1 \/ 2 rows scored/)).toBeInTheDocument();
      expect(screen.queryByRole("button", { name })).not.toBeInTheDocument();
      expect(
        screen.getByRole("button", { name: /Run on dataset/ }),
      ).toBeInTheDocument();
    },
  );

  it("keeps a trace task exactly as before", () => {
    mockTask(traceTask);
    renderTaskDetail("task-trace");

    expect(screen.getByTestId("header-project")).toHaveTextContent(
      "Project One",
    );
    expect(screen.getByTestId("header-dataset")).toBeEmptyDOMElement();
    expect(screen.getByText("saved trace selection")).toBeInTheDocument();
    expect(screen.getByTestId("form-source")).toHaveTextContent("trace");
    expect(screen.getByTestId("form-read-only")).toHaveTextContent("false");
    expect(screen.getByText("task preview")).toBeInTheDocument();
    expect(
      screen.queryByTestId("dataset-scoring-progress"),
    ).not.toBeInTheDocument();
    expect(screen.getByRole("button", { name: /Re-run/ })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: /Actions/ })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: /^Save$/ })).toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: /Test on this row/ }),
    ).toBeInTheDocument();
    expect(axiosGetMock).not.toHaveBeenCalledWith(
      expect.stringContaining("dataset-progress"),
    );
  });
});
