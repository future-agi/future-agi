/* eslint-disable react/prop-types */
import React from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import TaskCreatePage from "../TaskCreatePage";
import TaskDetailPage from "../TaskDetailPage";
import {
  EVAL_TASK_DATASET_SOURCE_URL,
  evalTaskDatasetProgressUrl,
  evalTaskRunDatasetUrl,
} from "../datasetSourceApi";

const state = vi.hoisted(() => ({
  axiosGet: vi.fn(),
  axiosPost: vi.fn(),
  axiosPatch: vi.fn(),
  navigate: vi.fn(),
  taskData: null,
  refetch: vi.fn(),
  searchParams: new URLSearchParams(),
}));

vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => ({ role: "Admin" }),
}));

vi.mock("react-router", async (importOriginal) => ({
  ...(await importOriginal()),
  useNavigate: () => state.navigate,
}));

vi.mock("react-router-dom", async (importOriginal) => ({
  ...(await importOriginal()),
  useSearchParams: () => [state.searchParams],
}));

vi.mock("src/utils/axios", async (importOriginal) => {
  const actual = await importOriginal();
  return {
    ...actual,
    default: {
      get: state.axiosGet,
      post: state.axiosPost,
      patch: state.axiosPatch,
    },
  };
});

vi.mock("../hooks/useTaskDraft", () => ({
  useTaskDraft: () => ({
    initialValues: null,
    save: vi.fn(),
    clear: vi.fn(),
  }),
}));

vi.mock("../hooks/useObserveProjects", () => ({
  useObserveProjects: () => ({
    projectsList: [],
    projectsListLoaded: true,
    noObserveProjects: true,
  }),
}));

vi.mock("src/sections/common/EvalsTasks/common", async (importOriginal) => {
  const actual = await importOriginal();
  return {
    ...actual,
    useGetTaskData: () => ({
      data: state.taskData,
      isLoading: false,
      isError: false,
      isFetching: false,
      refetch: state.refetch,
    }),
  };
});

vi.mock("src/components/resizablePanels/ResizablePanels", () => ({
  default: ({ leftPanel, rightPanel }) => (
    <div>
      {leftPanel}
      {rightPanel}
    </div>
  ),
}));

vi.mock("../components/TaskHeader", () => ({
  default: ({ name }) => <div>{name}</div>,
}));

vi.mock("../components/TaskLivePreview", async () => {
  const ReactModule = await import("react");
  return { default: ReactModule.forwardRef(() => <div>preview</div>) };
});

vi.mock("../components/TaskConfigPanel", async () => {
  const { default: TaskSourceSelector } = await import(
    "../components/TaskSourceSelector"
  );
  const { useWatch } = await import("react-hook-form");
  function MinimalPanel({ control, setValue }) {
    const name = useWatch({ control, name: "name" }) || "";
    const sourceType = useWatch({ control, name: "sourceType" }) || "trace";
    const datasetId = useWatch({ control, name: "datasetId" }) || "";
    const datasetName = useWatch({ control, name: "datasetName" }) || "";
    const rowIds = useWatch({ control, name: "rowIds" }) || null;
    const columnMapping = useWatch({ control, name: "columnMapping" }) || {};
    return (
      <div>
        <input
          aria-label="Task name"
          value={name}
          onChange={(e) => setValue("name", e.target.value)}
        />
        <TaskSourceSelector
          sourceType={sourceType}
          onSourceTypeChange={(v) => setValue("sourceType", v)}
          datasetId={datasetId}
          datasetName={datasetName}
          rowIds={rowIds}
          columnMapping={columnMapping}
          onDatasetChange={(ds) => {
            setValue("datasetId", ds?.id || "");
            setValue("datasetName", ds?.name || "");
          }}
          onColumnMappingChange={(m) => setValue("columnMapping", m)}
          datasets={[
            { id: "ds-111", name: "Checkout Golden", row_count: 15 },
          ]}
        />
      </div>
    );
  }
  return { default: MinimalPanel };
});

vi.mock("src/sections/common/EvalsTasks/TaskLogsView", () => ({
  default: () => <div>logs</div>,
}));
vi.mock("../components/TaskUsageTab", () => ({
  default: () => <div>usage</div>,
}));
vi.mock("../components/SamplingAuditPanel", () => ({
  default: () => <div>audit</div>,
}));
vi.mock("../components/sampling_selection_summary", () => ({
  default: () => null,
}));
vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("src/components/snackbar", () => ({ enqueueSnackbar: vi.fn() }));

describe("E729-5 TaskCreatePage & TaskDetailPage dataset integration", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    state.searchParams = new URLSearchParams();
    state.taskData = null;
  });

  afterEach(() => {
    cleanup();
  });

  it("prefills TaskCreatePage from dataset URL params and submits even with zero Observe projects", async () => {
    state.searchParams = new URLSearchParams(
      "source=dataset&datasetId=ds-111&datasetName=Checkout+Golden&rowIds=r1,r2",
    );
    state.axiosPost.mockResolvedValue({
      data: { result: { id: "new-ds-task-1" } },
    });

    render(
      <QueryClientProvider client={new QueryClient()}>
        <MemoryRouter>
          <TaskCreatePage />
        </MemoryRouter>
      </QueryClientProvider>,
    );

    expect(screen.getByLabelText("Task name")).toHaveValue(
      "Eval: Checkout Golden",
    );
    expect(screen.getByText(/Scoped to 2 selected rows/i)).toBeInTheDocument();

    const createBtn = screen.getByRole("button", { name: "Create task" });
    expect(createBtn).toBeEnabled();

    fireEvent.click(createBtn);

    await waitFor(() => {
      expect(state.axiosPost).toHaveBeenCalledWith(
        EVAL_TASK_DATASET_SOURCE_URL,
        expect.objectContaining({
          source_type: "dataset",
          name: "Eval: Checkout Golden",
          dataset_id: "ds-111",
          dataset_name: "Checkout Golden",
          row_ids: ["r1", "r2"],
          run_immediately: true,
        }),
      );
    });
    expect(state.navigate).toHaveBeenCalledWith("/dashboard/tasks/new-ds-task-1");
  });

  it("renders DatasetScoringProgress on TaskDetailPage for dataset-sourced tasks", async () => {
    state.taskData = {
      id: "task-ds-42",
      name: "Eval: Checkout Golden",
      project_id: "proj-1",
      project_name: "Default Project",
      status: "running",
      run_type: "historical",
      row_type: "spans",
      source_type: "dataset",
      filters_applied: {
        source_type: "dataset",
        dataset_id: "ds-111",
        dataset_name: "Checkout Golden",
      },
      dataset_source: {
        source_type: "dataset",
        dataset_id: "ds-111",
        dataset_name: "Checkout Golden",
      },
      dataset_progress: {
        dataset_id: "ds-111",
        dataset_name: "Checkout Golden",
        total_rows: 15,
        scored_rows: 6,
        failed_rows: 0,
        pending_rows: 9,
        percent_complete: 40,
        status: "running",
      },
      evals_applied: [],
    };
    state.axiosGet.mockResolvedValue({
      data: { result: state.taskData.dataset_progress },
    });
    state.axiosPost.mockResolvedValue({
      data: {
        result: {
          ...state.taskData.dataset_progress,
          scored_rows: 15,
          pending_rows: 0,
          percent_complete: 100,
          status: "completed",
        },
      },
    });

    render(
      <QueryClientProvider client={new QueryClient()}>
        <MemoryRouter initialEntries={["/dashboard/tasks/task-ds-42"]}>
          <Routes>
            <Route path="/dashboard/tasks/:taskId" element={<TaskDetailPage />} />
          </Routes>
        </MemoryRouter>
      </QueryClientProvider>,
    );

    expect(screen.getByTestId("dataset-scoring-progress")).toBeInTheDocument();
    expect(screen.getByText(/6 \/ 15 rows scored/i)).toBeInTheDocument();
    expect(screen.getByText(/40% complete/i)).toBeInTheDocument();
    expect(state.axiosGet).toHaveBeenCalledWith(
      evalTaskDatasetProgressUrl("task-ds-42"),
    );

    fireEvent.click(screen.getByRole("button", { name: /Run on dataset/i }));

    await waitFor(() => {
      expect(state.axiosPost).toHaveBeenCalledWith(
        evalTaskRunDatasetUrl("task-ds-42"),
        { force_rescore: false },
      );
    });
    expect(await screen.findByText(/15 \/ 15 rows scored/i)).toBeInTheDocument();
  });
});
