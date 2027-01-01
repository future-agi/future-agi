import React from "react";
import { useWatch } from "react-hook-form";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import {
  act,
  fireEvent,
  render,
  screen,
  waitFor,
} from "@testing-library/react";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { beforeEach, describe, expect, it, vi } from "vitest";
import TaskDetailPage from "../TaskDetailPage";
import { useGetTaskData } from "src/sections/common/EvalsTasks/common";
import { enqueueSnackbar } from "src/components/snackbar";
import { defaultSamplingPolicy } from "../components/samplingPolicyForm";

const axiosGetMock = vi.hoisted(() => vi.fn());
const axiosPatchMock = vi.hoisted(() => vi.fn());
const axiosPostMock = vi.hoisted(() => vi.fn());
const confirmDialogMock = vi.hoisted(() => vi.fn());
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
  default: ({ name, status, actions, onNameChange }) => (
    <div>
      <div>task header</div>
      <div>{name}</div>
      <div>{status}</div>
      <button
        type="button"
        onClick={() => onNameChange?.("Renamed Inline Task")}
      >
        mock rename
      </button>
      <div>{actions}</div>
    </div>
  ),
}));

vi.mock("../components/TaskConfigPanel", () => ({
  default: function MockTaskConfigPanel({ control, getValues, setValue }) {
    const watchedFilters = useWatch({ control, name: "filters" });
    const watchedEvals = useWatch({ control, name: "evalsDetails" });
    return (
      <div>
        <div>task config</div>
        {control?.register && (
          <>
            <input
              data-testid="test-start-date"
              {...control.register("startDate")}
            />
            <input
              data-testid="test-date-preset"
              {...control.register("datePreset")}
            />
            <input data-testid="test-name" {...control.register("name")} />
            <input
              data-testid="test-sampling-rate"
              {...control.register("samplingRate")}
            />
            <input
              data-testid="test-spend-limit"
              {...control.register("weekly_spend_limit_usd")}
            />
          </>
        )}
        <button
          type="button"
          data-testid="set-test-filters"
          onClick={() =>
            setValue?.(
              "filters",
              [
                {
                  column_id: "model",
                  filter_config: {
                    filter_type: "text",
                    filter_op: "equals",
                    filter_value: "gpt",
                  },
                },
              ],
              { shouldDirty: true },
            )
          }
        >
          set filters
        </button>
        <button
          type="button"
          data-testid="stage-eval-draft"
          onClick={() => {
            const current = getValues?.("evalsDetails") || [];
            const first = current[0] || { id: "eval-1" };
            setValue?.(
              "evalsDetails",
              [
                {
                  ...first,
                  mapping: { text: "output.value" },
                  pendingUpdate: {
                    eval_template: "tpl-1",
                    name: first.name || "Eval 1",
                    model: "gpt-4o",
                    mapping: { text: "output.value" },
                    config: { mapping: { text: "output.value" } },
                    error_localizer: false,
                  },
                },
                ...current.slice(1),
              ],
              { shouldDirty: true },
            );
          }}
        >
          stage eval draft
        </button>
        <button
          type="button"
          data-testid="stage-pin-version"
          onClick={() => {
            const current = getValues?.("evalsDetails") || [];
            const first = current[0] || { id: "eval-1" };
            const pinnedVersionId = "00000000-0000-4000-8000-0000000009a1";
            setValue?.(
              "evalsDetails",
              [
                {
                  ...first,
                  pinned_version: pinnedVersionId,
                  pinned_version_number: "1",
                  pendingUpdate: {
                    eval_template: "tpl-1",
                    name: first.name || "Eval 1",
                    model: "gpt-4o",
                    mapping: first.mapping || { text: "input.value" },
                    config: {
                      mapping: first.mapping || { text: "input.value" },
                    },
                    error_localizer: false,
                    pinned_version: pinnedVersionId,
                  },
                },
                ...current.slice(1),
              ],
              { shouldDirty: true },
            );
          }}
        >
          stage pin version
        </button>
        <button
          type="button"
          data-testid="stage-clear-pin-version"
          onClick={() => {
            const current = getValues?.("evalsDetails") || [];
            const first = current[0] || { id: "eval-1" };
            setValue?.(
              "evalsDetails",
              [
                {
                  ...first,
                  pinned_version: null,
                  pinned_version_number: null,
                  pendingUpdate: {
                    eval_template: "tpl-1",
                    name: first.name || "Eval 1",
                    model: "gpt-4o",
                    mapping: first.mapping || { text: "input.value" },
                    config: {
                      mapping: first.mapping || { text: "input.value" },
                    },
                    error_localizer: false,
                    pinned_version: null,
                  },
                },
                ...current.slice(1),
              ],
              { shouldDirty: true },
            );
          }}
        >
          stage clear pin version
        </button>
        <span data-testid="test-filters">{JSON.stringify(watchedFilters)}</span>
        <span data-testid="test-evals">{JSON.stringify(watchedEvals)}</span>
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

vi.mock("src/sections/common/EvalsTasks/EditTaskDrawer/TaskConfirmBox", () => ({
  default: (props) => {
    confirmDialogMock(props);
    return props.open ? <div>{props.title}</div> : null;
  },
}));

const renderTaskDetail = (taskId = "missing-task") => {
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

const loadedTask = (overrides = {}) => ({
  id: "task-1",
  name: "Original Task",
  project_id: "project-1",
  project_name: "Project One",
  status: "completed",
  filters_applied: {},
  evals_applied: [],
  sampling_rate: 100,
  spans_limit: 100,
  run_type: "continuous",
  row_type: "spans",
  ...overrides,
});

const taskLogs = (status, failureReason = null) => ({
  data: {
    status: true,
    result: {
      status,
      failure_reason: failureReason,
      row_type: "spans",
      success_count: 0,
      errors_count: 0,
      skipped_count: 0,
      warnings_count: 0,
      total_count: 0,
      error_groups: [],
      warning_groups: [],
      error_groups_truncated: false,
      warning_groups_truncated: false,
    },
  },
});

describe("TaskDetailPage", () => {
  beforeEach(() => {
    axiosGetMock.mockReset();
    axiosGetMock.mockResolvedValue(taskLogs("completed"));
    axiosPatchMock.mockReset();
    axiosPatchMock.mockResolvedValue({ data: { result: {} } });
    axiosPostMock.mockReset();
    axiosPostMock.mockResolvedValue({ data: { result: {} } });
    useGetTaskData.mockReset();
    useAuthContextMock.mockReset();
    useAuthContextMock.mockReturnValue({ role: "Admin" });
    confirmDialogMock.mockReset();
    enqueueSnackbar.mockReset();
  });

  it("shows a retryable failure instead of an endless spinner when the task API fails", () => {
    const refetch = vi.fn();
    useGetTaskData.mockReturnValue({
      data: undefined,
      isLoading: false,
      isError: true,
      isFetching: false,
      refetch,
      error: {
        statusCode: 404,
        result: "Eval task not found",
      },
    });

    renderTaskDetail();

    expect(screen.getByText("Task not available")).toBeInTheDocument();
    expect(screen.getByText("Eval task not found")).toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: /Back to Tasks/i }),
    ).toBeEnabled();
    fireEvent.click(screen.getByRole("button", { name: /^retry$/i }));
    expect(refetch).toHaveBeenCalledOnce();
  });

  it("keeps prior task truth visible when a refresh fails and offers retry", () => {
    const refetch = vi.fn();
    useGetTaskData.mockReturnValue({
      data: loadedTask(),
      isLoading: false,
      isFetching: false,
      isError: true,
      error: new Error("refresh failed"),
      refetch,
    });

    renderTaskDetail("task-1");

    expect(screen.getByText("task header")).toBeInTheDocument();
    expect(screen.getByText("panels")).toBeInTheDocument();
    expect(
      screen.getByText(/Existing task details are still shown/i),
    ).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: /^retry$/i }));
    expect(refetch).toHaveBeenCalledOnce();
  });

  it("uses the detail PATCH route for inline rename without requiring edit_type", async () => {
    useGetTaskData.mockReturnValue({
      data: loadedTask(),
      isLoading: false,
      isError: false,
    });

    renderTaskDetail("task-1");
    fireEvent.click(screen.getByRole("button", { name: /mock rename/i }));

    await waitFor(() => {
      expect(axiosPatchMock).toHaveBeenCalledWith("/tracer/eval-task/task-1/", {
        name: "Renamed Inline Task",
      });
    });
  });

  it("renders the detail page with task header and tabs", () => {
    useGetTaskData.mockReturnValue({
      data: loadedTask(),
      isLoading: false,
      isError: false,
    });

    renderTaskDetail("task-1");

    expect(screen.getByText("Original Task")).toBeInTheDocument();
    expect(screen.getByRole("tab", { name: /details/i })).toBeInTheDocument();
    expect(screen.getByRole("tab", { name: /logs/i })).toBeInTheDocument();
    expect(screen.getByRole("tab", { name: /usage/i })).toBeInTheDocument();
  });

  it("pauses a running task from the header", async () => {
    useGetTaskData.mockReturnValue({
      data: loadedTask({ status: "running" }),
      isLoading: false,
      isError: false,
    });

    renderTaskDetail("task-1");
    fireEvent.click(screen.getByRole("button", { name: /pause/i }));

    await waitFor(() => {
      expect(axiosPostMock).toHaveBeenCalledWith(
        "/tracer/eval-task/pause_eval_task/?eval_task_id=task-1",
        {},
      );
    });
  });

  it("resumes a paused task from the header", async () => {
    useGetTaskData.mockReturnValue({
      data: loadedTask({ status: "paused" }),
      isLoading: false,
      isError: false,
    });

    renderTaskDetail("task-1");
    fireEvent.click(screen.getByRole("button", { name: /resume/i }));

    await waitFor(() => {
      expect(axiosPostMock).toHaveBeenCalledWith(
        "/tracer/eval-task/unpause_eval_task/?eval_task_id=task-1",
        {},
      );
    });
  });

  it("resumes a failed task from the header", async () => {
    useGetTaskData.mockReturnValue({
      data: loadedTask({ status: "failed" }),
      isLoading: false,
      isError: false,
    });

    renderTaskDetail("task-1");
    fireEvent.click(screen.getByRole("button", { name: /resume/i }));

    await waitFor(() => {
      expect(axiosPostMock).toHaveBeenCalledWith(
        "/tracer/eval-task/unpause_eval_task/?eval_task_id=task-1",
        {},
      );
    });
  });

  it("refreshes terminal Logs in place only after Resume succeeds", async () => {
    useGetTaskData.mockReturnValue({ data: loadedTask({ status: "failed" }) });
    const reason = "Row selection exceeded its read budget.";
    axiosGetMock
      .mockResolvedValueOnce(taskLogs("failed", reason))
      .mockResolvedValue(taskLogs("pending"));
    axiosPostMock.mockRejectedValueOnce(new Error("Workflow did not start"));
    renderTaskDetail("task-1");
    fireEvent.click(screen.getByRole("tab", { name: /logs/i }));
    expect(await screen.findByText(reason)).toBeVisible();

    const resume = screen.getByRole("button", { name: /resume/i });
    fireEvent.click(resume);
    await waitFor(() =>
      expect(enqueueSnackbar).toHaveBeenCalledWith(
        expect.stringContaining("Failed to resume"),
        { variant: "error" },
      ),
    );
    expect(screen.getByText(reason)).toBeVisible();
    expect(axiosGetMock).toHaveBeenCalledTimes(1);

    fireEvent.click(resume);
    expect(await screen.findByText("Pending")).toBeVisible();
    expect(screen.queryByText(reason)).not.toBeInTheDocument();
    expect(axiosGetMock).toHaveBeenCalledTimes(2);
  });

  it("refreshes open failed Logs after a confirmed Re-run", async () => {
    const reason = "Narrow the time range and retry.";
    useGetTaskData.mockReturnValue({
      data: loadedTask({ status: "failed", evals_applied: [{ id: "eval-1" }] }),
    });
    axiosGetMock
      .mockResolvedValueOnce(taskLogs("failed", reason))
      .mockResolvedValue(taskLogs("pending"));
    renderTaskDetail("task-1");
    fireEvent.click(screen.getByRole("tab", { name: /logs/i }));
    expect(await screen.findByText(reason)).toBeVisible();
    fireEvent.click(screen.getByRole("button", { name: /re-run/i }));
    await screen.findByText("Re-run Task");
    expect(axiosGetMock).toHaveBeenCalledTimes(1);
    await act(async () => {
      confirmDialogMock.mock.calls.at(-1)[0].onConfirm("fresh_run");
    });
    expect(await screen.findByText("Pending")).toBeVisible();
    expect(screen.queryByText(reason)).not.toBeInTheDocument();
    expect(axiosGetMock).toHaveBeenCalledTimes(2);
  });

  it("offers no Resume for a completed task", () => {
    useGetTaskData.mockReturnValue({
      data: loadedTask({ status: "completed" }),
      isLoading: false,
      isError: false,
    });

    renderTaskDetail("task-1");

    expect(
      screen.queryByRole("button", { name: /resume/i }),
    ).not.toBeInTheDocument();
  });

  it("renders the open source button when a trace/span source link is present", () => {
    useGetTaskData.mockReturnValue({
      data: loadedTask({
        filters_applied: {
          trace_id: "trace-123",
        },
      }),
      isLoading: false,
      isError: false,
    });

    renderTaskDetail("task-1");

    expect(
      screen.getByRole("button", { name: /open source/i }),
    ).toBeInTheDocument();
  });

  it("labels the confirm dialog as an update when it comes from Save", async () => {
    useGetTaskData.mockReturnValue({
      data: loadedTask({ evals_applied: [{ id: "eval-1" }] }),
      isLoading: false,
      isError: false,
    });

    renderTaskDetail("task-1");
    fireEvent.click(screen.getByRole("button", { name: /^save$/i }));

    expect(await screen.findByText("Update Task")).toBeInTheDocument();
    expect(confirmDialogMock).toHaveBeenLastCalledWith(
      expect.objectContaining({ confirmText: "Run task" }),
    );
  });

  describe("weekly spend limit", () => {
    const saveAndConfirm = async () => {
      fireEvent.click(screen.getByRole("button", { name: /^save$/i }));
      await screen.findByText("Update Task");
      await act(async () =>
        confirmDialogMock.mock.calls.at(-1)[0].onConfirm("edit"),
      );
      await waitFor(() => expect(axiosPatchMock).toHaveBeenCalledOnce());
      return axiosPatchMock.mock.calls[0][1];
    };

    const renderWithLimit = (limit) => {
      useGetTaskData.mockReturnValue({
        data: loadedTask({
          evals_applied: [{ id: "eval-1" }],
          weekly_spend_limit_usd: limit,
        }),
        isLoading: false,
        isError: false,
      });
      renderTaskDetail("task-1");
    };

    it("shows the saved limit and sends an edited one as decimal text", async () => {
      renderWithLimit("5.000000");
      const input = screen.getByTestId("test-spend-limit");
      expect(input.value).toBe("5");

      fireEvent.change(input, { target: { value: "10" } });
      const body = await saveAndConfirm();
      expect(body.weekly_spend_limit_usd).toBe("10");
    });

    it("sends null when the user clears the limit", async () => {
      renderWithLimit("5.000000");
      fireEvent.change(screen.getByTestId("test-spend-limit"), {
        target: { value: "" },
      });
      const body = await saveAndConfirm();
      expect(body).toHaveProperty("weekly_spend_limit_usd", null);
    });

    it("keeps the saved limit when an unrelated field is saved", async () => {
      renderWithLimit("5.000000");
      fireEvent.change(screen.getByTestId("test-name"), {
        target: { value: "Renamed" },
      });
      const body = await saveAndConfirm();
      expect(body.weekly_spend_limit_usd).toBe("5");
    });

    it("omits the limit for a task that has none", async () => {
      renderWithLimit(null);
      fireEvent.change(screen.getByTestId("test-name"), {
        target: { value: "Renamed" },
      });
      const body = await saveAndConfirm();
      expect(body).not.toHaveProperty("weekly_spend_limit_usd");
    });

    it("copies the saved limit when the task is duplicated", async () => {
      useGetTaskData.mockReturnValue({
        data: loadedTask({
          name: "Limited Task",
          run_type: "historical",
          row_type: "spans",
          spans_limit: 50,
          sampling_rate: 100,
          evals_applied: [{ id: "eval-2" }],
          filters_applied: { project_id: "project-1" },
          weekly_spend_limit_usd: "5.000000",
        }),
        isLoading: false,
        isError: false,
      });
      renderTaskDetail("task-1");

      fireEvent.click(screen.getByRole("button", { name: /actions/i }));
      fireEvent.click(
        await screen.findByRole("menuitem", { name: /duplicate/i }),
      );
      fireEvent.click(await screen.findByRole("button", { name: /^create$/i }));

      await waitFor(() => {
        expect(axiosPostMock).toHaveBeenCalledWith("/tracer/eval-task/", {
          name: "Limited Task-duplicate",
          project: "project-1",
          run_type: "historical",
          row_type: "spans",
          spans_limit: 50,
          sampling_rate: 100,
          evals: ["eval-2"],
          filters: { project_id: "project-1" },
          weekly_spend_limit_usd: "5",
        });
      });
    });
  });

  it("opens the confirm dialog as a re-run when it comes from the header", async () => {
    useGetTaskData.mockReturnValue({
      data: loadedTask({ evals_applied: [{ id: "eval-1" }] }),
      isLoading: false,
      isError: false,
    });

    renderTaskDetail("task-1");
    fireEvent.click(screen.getByRole("button", { name: /re-run/i }));

    expect(await screen.findByText("Re-run Task")).toBeInTheDocument();
    expect(confirmDialogMock).toHaveBeenLastCalledWith(
      expect.objectContaining({ confirmText: "Re-run" }),
    );
  });

  it("submits the same mutation Save uses when Re-run is confirmed", async () => {
    useGetTaskData.mockReturnValue({
      data: loadedTask({ evals_applied: [{ id: "eval-1" }] }),
      isLoading: false,
      isError: false,
    });

    renderTaskDetail("task-1");
    fireEvent.click(screen.getByRole("button", { name: /re-run/i }));

    await screen.findByText("Re-run Task");

    const { onConfirm } = confirmDialogMock.mock.calls.at(-1)[0];
    await act(async () => {
      onConfirm("fresh_run");
    });

    await waitFor(() => {
      expect(axiosPatchMock).toHaveBeenCalledWith(
        "/tracer/eval-task/update_eval_task/",
        expect.objectContaining({
          edit_type: "fresh_run",
          evals: ["eval-1"],
          eval_task_id: "task-1",
        }),
      );
    });
  });

  it("blocks re-running a task that is still going, which would race the live run", () => {
    useGetTaskData.mockReturnValue({
      data: loadedTask({
        status: "running",
        evals_applied: [{ id: "eval-1" }],
      }),
      isLoading: false,
      isError: false,
    });

    renderTaskDetail("task-1");

    expect(screen.getByRole("button", { name: /re-run/i })).toBeDisabled();
  });

  it("sends the user back to Details when a re-run is attempted on an invalid form", async () => {
    useGetTaskData.mockReturnValue({
      data: loadedTask({ evals_applied: [] }),
      isLoading: false,
      isError: false,
    });

    renderTaskDetail("task-1");
    fireEvent.click(screen.getByRole("tab", { name: /logs/i }));
    expect(
      await screen.findByText("Completed — no evaluation runs in this log"),
    ).toBeVisible();

    fireEvent.click(screen.getByRole("button", { name: /re-run/i }));

    await waitFor(() => {
      expect(enqueueSnackbar).toHaveBeenCalledWith(
        "Fix the highlighted fields before running this task.",
        { variant: "error" },
      );
    });
    expect(screen.getByText("panels")).toBeInTheDocument();
  });

  it("reports a re-run, not an update, when the Re-run confirm resolves", async () => {
    useGetTaskData.mockReturnValue({
      data: loadedTask({ evals_applied: [{ id: "eval-1" }] }),
      isLoading: false,
      isError: false,
    });

    renderTaskDetail("task-1");
    fireEvent.click(screen.getByRole("button", { name: /re-run/i }));

    await screen.findByText("Re-run Task");

    const { onConfirm } = confirmDialogMock.mock.calls.at(-1)[0];
    await act(async () => {
      onConfirm("fresh_run");
    });

    await waitFor(() => {
      expect(enqueueSnackbar).toHaveBeenCalledWith("Re-run started", {
        variant: "success",
      });
    });
    expect(enqueueSnackbar).not.toHaveBeenCalledWith(
      "Task updated successfully",
      expect.anything(),
    );
  });

  it("still reports an update, not a re-run, when the Save confirm resolves", async () => {
    useGetTaskData.mockReturnValue({
      data: loadedTask({ evals_applied: [{ id: "eval-1" }] }),
      isLoading: false,
      isError: false,
    });

    renderTaskDetail("task-1");
    fireEvent.click(screen.getByRole("button", { name: /^save$/i }));

    await screen.findByText("Update Task");

    const { onConfirm } = confirmDialogMock.mock.calls.at(-1)[0];
    await act(async () => {
      onConfirm("edit");
    });

    await waitFor(() => {
      expect(enqueueSnackbar).toHaveBeenCalledWith(
        "Task updated successfully",
        { variant: "success" },
      );
    });
    expect(enqueueSnackbar).not.toHaveBeenCalledWith(
      "Re-run started",
      expect.anything(),
    );
  });

  it.each(["save", "duplicate"])(
    "%s normalizes raw numeric predicate drafts at the mutation boundary",
    async (action) => {
      const policy = defaultSamplingPolicy();
      policy.strata = [
        {
          name: "costly",
          rate: 50,
          filters: [{ key: "cost", op: "gt", values: ["0.5"] }],
        },
      ];
      useGetTaskData.mockReturnValue({
        data: loadedTask({
          sampling_policy: policy,
          evals_applied: [{ id: "eval-1" }],
        }),
        isLoading: false,
        isError: false,
      });
      renderTaskDetail("task-1");
      if (action === "save") {
        fireEvent.click(screen.getByRole("button", { name: /^save$/i }));
        await screen.findByText("Update Task");
        await act(async () =>
          confirmDialogMock.mock.calls.at(-1)[0].onConfirm("edit"),
        );
      } else {
        fireEvent.click(screen.getByRole("button", { name: /actions/i }));
        fireEvent.click(
          await screen.findByRole("menuitem", { name: /duplicate/i }),
        );
        fireEvent.click(
          await screen.findByRole("button", { name: /^create$/i }),
        );
      }
      const request = action === "save" ? axiosPatchMock : axiosPostMock;
      await waitFor(() => expect(request).toHaveBeenCalledOnce());
      expect(
        request.mock.calls[0][1].sampling_policy.strata[0].filters[0].values,
      ).toEqual([0.5]);
      expect(policy.strata[0].filters[0].values).toEqual(["0.5"]);
    },
  );

  it.each(["save", "duplicate"])(
    "%s refuses an incomplete numeric predicate even at the mutation boundary",
    async (action) => {
      const policy = defaultSamplingPolicy();
      policy.strata = [
        {
          name: "costly",
          rate: 50,
          filters: [{ key: "cost", op: "gt", values: ["1e-"] }],
        },
      ];
      useGetTaskData.mockReturnValue({
        data: loadedTask({
          sampling_policy: policy,
          evals_applied: [{ id: "eval-1" }],
        }),
        isLoading: false,
        isError: false,
      });
      renderTaskDetail("task-1");
      if (action === "save") {
        // Exercise the confirmation callback itself, independent of the first
        // schema gate (the form may change after the dialog was opened).
        await act(async () =>
          confirmDialogMock.mock.calls.at(-1)[0].onConfirm("edit"),
        );
      } else {
        fireEvent.click(screen.getByRole("button", { name: /actions/i }));
        fireEvent.click(
          await screen.findByRole("menuitem", { name: /duplicate/i }),
        );
        fireEvent.click(
          await screen.findByRole("button", { name: /^create$/i }),
        );
      }
      await waitFor(() =>
        expect(enqueueSnackbar).toHaveBeenCalledWith(expect.any(String), {
          variant: "error",
        }),
      );
      expect(axiosPatchMock).not.toHaveBeenCalled();
      expect(axiosPostMock).not.toHaveBeenCalled();
    },
  );

  it("duplicates a task with converted wire-format filters, date_range, and evals", async () => {
    useGetTaskData.mockReturnValue({
      data: loadedTask({
        name: "Filter Task",
        run_type: "historical",
        row_type: "spans",
        spans_limit: 100,
        sampling_rate: 100,
        evals_applied: [{ id: "eval-1", mapping: { input: "prompt" } }],
        filters_applied: {
          project_id: "project-1",
          start_date: "2026-01-01T00:00:00.000Z",
          end_date: "2026-01-02T00:00:00.000Z",
          filters: [
            {
              column_id: "llm.model_name",
              filter_config: {
                filter_type: "text",
                filter_op: "equals",
                filter_value: "gpt-4",
                col_type: "SPAN_ATTRIBUTE",
              },
            },
          ],
        },
      }),
      isLoading: false,
      isError: false,
    });

    renderTaskDetail("task-1");

    fireEvent.click(screen.getByRole("button", { name: /actions/i }));
    const duplicateItem = await screen.findByRole("menuitem", {
      name: /duplicate/i,
    });
    fireEvent.click(duplicateItem);

    const createButton = await screen.findByRole("button", {
      name: /^create$/i,
    });
    fireEvent.click(createButton);

    await waitFor(() => {
      expect(axiosPostMock).toHaveBeenCalledWith("/tracer/eval-task/", {
        name: "Filter Task-duplicate",
        project: "project-1",
        run_type: "historical",
        row_type: "spans",
        spans_limit: 100,
        sampling_rate: 100,
        evals: ["eval-1"],
        filters: {
          project_id: "project-1",
          date_preset: "custom",
          date_range: ["2026-01-01T00:00:00.000Z", "2026-01-02T00:00:00.000Z"],
          filters: [
            {
              column_id: "llm.model_name",
              filter_config: {
                filter_type: "text",
                filter_op: "equals",
                filter_value: "gpt-4",
                col_type: "SPAN_ATTRIBUTE",
              },
            },
          ],
        },
      });
    });
  });

  it("omits date_range when source task has no saved date range", async () => {
    useGetTaskData.mockReturnValue({
      data: loadedTask({
        name: "Unbounded Task",
        run_type: "historical",
        row_type: "spans",
        spans_limit: 50,
        sampling_rate: 100,
        evals_applied: [{ id: "eval-2" }],
        filters_applied: {
          project_id: "project-1",
        },
      }),
      isLoading: false,
      isError: false,
    });

    renderTaskDetail("task-1");

    fireEvent.click(screen.getByRole("button", { name: /actions/i }));
    const duplicateItem = await screen.findByRole("menuitem", {
      name: /duplicate/i,
    });
    fireEvent.click(duplicateItem);

    const createButton = await screen.findByRole("button", {
      name: /^create$/i,
    });
    fireEvent.click(createButton);

    await waitFor(() => {
      expect(axiosPostMock).toHaveBeenCalledWith("/tracer/eval-task/", {
        name: "Unbounded Task-duplicate",
        project: "project-1",
        run_type: "historical",
        row_type: "spans",
        spans_limit: 50,
        sampling_rate: 100,
        evals: ["eval-2"],
        filters: {
          project_id: "project-1",
        },
      });
    });
  });

  it("disables Duplicate action when user lacks ADD_TASKS_ALERTS permission", async () => {
    useAuthContextMock.mockReturnValue({ role: "Viewer" });
    useGetTaskData.mockReturnValue({
      data: loadedTask({ evals_applied: [{ id: "eval-1" }] }),
      isLoading: false,
      isError: false,
    });

    renderTaskDetail("task-1");

    fireEvent.click(screen.getByRole("button", { name: /actions/i }));
    const duplicateItem = await screen.findByRole("menuitem", {
      name: /duplicate/i,
    });
    expect(duplicateItem).toHaveAttribute("aria-disabled", "true");
  });

  it("includes date_range when unbounded source task has live date edits in the form", async () => {
    useGetTaskData.mockReturnValue({
      data: loadedTask({
        name: "Unbounded Task",
        run_type: "historical",
        row_type: "spans",
        spans_limit: 50,
        sampling_rate: 100,
        evals_applied: [{ id: "eval-3" }],
        filters_applied: {
          project_id: "project-1",
        },
      }),
      isLoading: false,
      isError: false,
    });

    renderTaskDetail("task-1");

    // Live edit the startDate in the form
    const dateInput = screen.getByTestId("test-start-date");
    fireEvent.change(dateInput, {
      target: { value: "2026-03-01T00:00:00.000Z" },
    });

    fireEvent.click(screen.getByRole("button", { name: /actions/i }));
    const duplicateItem = await screen.findByRole("menuitem", {
      name: /duplicate/i,
    });
    fireEvent.click(duplicateItem);

    const createButton = await screen.findByRole("button", {
      name: /^create$/i,
    });
    fireEvent.click(createButton);

    await waitFor(() => {
      expect(axiosPostMock).toHaveBeenCalledWith(
        "/tracer/eval-task/",
        expect.objectContaining({
          name: "Unbounded Task-duplicate",
          project: "project-1",
          run_type: "historical",
          row_type: "spans",
          spans_limit: 50,
          sampling_rate: 100,
          evals: ["eval-3"],
          filters: expect.objectContaining({
            project_id: "project-1",
            date_range: expect.any(Array),
          }),
        }),
      );
    });
  });

  it("allows editing task name in dialog before creating duplicate", async () => {
    useGetTaskData.mockReturnValue({
      data: loadedTask({
        name: "Source Task",
        evals_applied: [{ id: "eval-1" }],
      }),
      isLoading: false,
      isError: false,
    });

    renderTaskDetail("task-1");

    fireEvent.click(screen.getByRole("button", { name: /actions/i }));
    const duplicateItem = await screen.findByRole("menuitem", {
      name: /duplicate/i,
    });
    fireEvent.click(duplicateItem);

    const input = await screen.findByLabelText(/task name/i);
    expect(input).toHaveValue("Source Task-duplicate");

    fireEvent.change(input, { target: { value: "Custom Duplicated Task" } });
    expect(input).toHaveValue("Custom Duplicated Task");

    const createButton = screen.getByRole("button", { name: /^create$/i });
    fireEvent.click(createButton);

    await waitFor(() => {
      expect(axiosPostMock).toHaveBeenCalledWith(
        "/tracer/eval-task/",
        expect.objectContaining({
          name: "Custom Duplicated Task",
        }),
      );
    });
  });

  it("validates required task name and shows inline error when empty", async () => {
    useGetTaskData.mockReturnValue({
      data: loadedTask({
        name: "Source Task",
        evals_applied: [{ id: "eval-1" }],
      }),
      isLoading: false,
      isError: false,
    });

    renderTaskDetail("task-1");

    fireEvent.click(screen.getByRole("button", { name: /actions/i }));
    const duplicateItem = await screen.findByRole("menuitem", {
      name: /duplicate/i,
    });
    fireEvent.click(duplicateItem);

    const input = await screen.findByLabelText(/task name/i);
    fireEvent.change(input, { target: { value: "   " } });

    await waitFor(() => {
      expect(screen.getByText("Task name is required")).toBeInTheDocument();
    });

    const createButton = screen.getByRole("button", { name: /^create$/i });
    expect(createButton).toBeDisabled();
  });

  it("validates 255 character limit and shows inline error when name is too long", async () => {
    useGetTaskData.mockReturnValue({
      data: loadedTask({
        name: "Source Task",
        evals_applied: [{ id: "eval-1" }],
      }),
      isLoading: false,
      isError: false,
    });

    renderTaskDetail("task-1");

    fireEvent.click(screen.getByRole("button", { name: /actions/i }));
    const duplicateItem = await screen.findByRole("menuitem", {
      name: /duplicate/i,
    });
    fireEvent.click(duplicateItem);

    const input = await screen.findByLabelText(/task name/i);
    const longName = "a".repeat(256);
    fireEvent.change(input, { target: { value: longName } });

    await waitFor(() => {
      expect(
        screen.getByText("Task name must not exceed 255 characters"),
      ).toBeInTheDocument();
    });

    const createButton = screen.getByRole("button", { name: /^create$/i });
    expect(createButton).toBeDisabled();
  });

  it("immediately marks form invalid when initial default name exceeds 255 characters", async () => {
    const longOriginalName = "a".repeat(250); // with '-duplicate' (10 chars), total is 260 chars > 255
    useGetTaskData.mockReturnValue({
      data: loadedTask({
        name: longOriginalName,
        evals_applied: [{ id: "eval-1" }],
      }),
      isLoading: false,
      isError: false,
    });

    renderTaskDetail("task-1");

    fireEvent.click(screen.getByRole("button", { name: /actions/i }));
    const duplicateItem = await screen.findByRole("menuitem", {
      name: /duplicate/i,
    });
    fireEvent.click(duplicateItem);

    await waitFor(() => {
      expect(
        screen.getByText("Task name must not exceed 255 characters"),
      ).toBeInTheDocument();
    });

    const createButton = screen.getByRole("button", { name: /^create$/i });
    expect(createButton).toBeDisabled();
  });

  it("closes duplicate dialog without duplicating when Cancel button is clicked", async () => {
    useGetTaskData.mockReturnValue({
      data: loadedTask({
        name: "Source Task",
        evals_applied: [{ id: "eval-1" }],
      }),
      isLoading: false,
      isError: false,
    });

    renderTaskDetail("task-1");

    fireEvent.click(screen.getByRole("button", { name: /actions/i }));
    const duplicateItem = await screen.findByRole("menuitem", {
      name: /duplicate/i,
    });
    fireEvent.click(duplicateItem);

    const cancelButton = await screen.findByRole("button", { name: /cancel/i });
    fireEvent.click(cancelButton);

    await waitFor(() => {
      expect(screen.queryByText("Duplicate Task")).not.toBeInTheDocument();
    });

    expect(axiosPostMock).not.toHaveBeenCalled();
  });

  it("polls only pending tasks and running historical tasks, not running continuous tasks", () => {
    useGetTaskData.mockReturnValue({
      data: loadedTask({ status: "running", run_type: "continuous" }),
      isLoading: false,
      isError: false,
    });

    renderTaskDetail("task-1");

    const options = useGetTaskData.mock.calls.at(-1)?.[1];
    expect(typeof options?.refetchInterval).toBe("function");
    expect(
      options.refetchInterval({
        state: {
          data: { data: { result: { status: "running", run_type: "continuous" } } },
        },
      }),
    ).toBe(false);
    expect(
      options.refetchInterval({
        state: {
          data: { data: { result: { status: "running", run_type: "historical" } } },
        },
      }),
    ).toBe(4000);
    expect(
      options.refetchInterval({
        state: {
          data: { data: { result: { status: "pending", run_type: "continuous" } } },
        },
      }),
    ).toBe(4000);
  });

  it("does not re-hydrate startDate or wipe edits on a last_run-only refetch", () => {
    vi.useFakeTimers();
    try {
      vi.setSystemTime(new Date("2026-04-01T10:00:00Z"));
      const first = loadedTask({
        status: "running",
        run_type: "continuous",
        last_run: "2026-04-01T09:55:00Z",
      });
      useGetTaskData.mockReturnValue({
        data: first,
        isLoading: false,
        isError: false,
      });

      const queryClient = new QueryClient({
        defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
      });
      const renderUi = () => (
        <QueryClientProvider client={queryClient}>
          <MemoryRouter initialEntries={["/dashboard/tasks/task-1"]}>
            <Routes>
              <Route
                path="/dashboard/tasks/:taskId"
                element={<TaskDetailPage />}
              />
            </Routes>
          </MemoryRouter>
        </QueryClientProvider>
      );
      const view = render(renderUi());

      const initialStartDate = screen.getByTestId("test-start-date").value;
      fireEvent.change(screen.getByTestId("test-name"), {
        target: { value: "Edited" },
      });
      fireEvent.click(screen.getByTestId("set-test-filters"));
      expect(screen.getByTestId("test-name").value).toBe("Edited");
      expect(screen.getByTestId("test-filters").textContent).toContain("gpt");

      vi.setSystemTime(new Date("2026-04-01T10:00:05Z"));
      useGetTaskData.mockReturnValue({
        data: loadedTask({
          status: "running",
          run_type: "continuous",
          last_run: "2026-04-01T10:00:05Z",
        }),
        isLoading: false,
        isError: false,
      });
      view.rerender(renderUi());

      expect(screen.getByTestId("test-start-date").value).toBe(initialStartDate);
      expect(screen.getByTestId("test-name").value).toBe("Edited");
      expect(screen.getByTestId("test-filters").textContent).toContain("gpt");
    } finally {
      vi.useRealTimers();
    }
  });

  it("re-hydrates the form when saved config fields change", () => {
    useGetTaskData.mockReturnValue({
      data: loadedTask({ sampling_rate: 100, name: "Original Task" }),
      isLoading: false,
      isError: false,
    });
    const queryClient = new QueryClient({
      defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
    });
    const renderUi = () => (
      <QueryClientProvider client={queryClient}>
        <MemoryRouter initialEntries={["/dashboard/tasks/task-1"]}>
          <Routes>
            <Route path="/dashboard/tasks/:taskId" element={<TaskDetailPage />} />
          </Routes>
        </MemoryRouter>
      </QueryClientProvider>
    );
    const view = render(renderUi());
    expect(screen.getByTestId("test-sampling-rate").value).toBe("100");

    useGetTaskData.mockReturnValue({
      data: loadedTask({ sampling_rate: 50, name: "Renamed Inline Task" }),
      isLoading: false,
      isError: false,
    });
    view.rerender(renderUi());

    expect(screen.getByTestId("test-sampling-rate").value).toBe("50");
    expect(screen.getByTestId("test-name").value).toBe("Renamed Inline Task");
  });

  it("keeps edits across an identical refetch and subsequent last_run-only refetch", () => {
    const initialTask = loadedTask({
      status: "running",
      run_type: "continuous",
      last_run: "2026-04-01T09:55:00Z",
    });
    useGetTaskData.mockReturnValue({
      data: initialTask,
      isLoading: false,
      isError: false,
    });
    const queryClient = new QueryClient({
      defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
    });
    const renderUi = () => (
      <QueryClientProvider client={queryClient}>
        <MemoryRouter initialEntries={["/dashboard/tasks/task-1"]}>
          <Routes>
            <Route path="/dashboard/tasks/:taskId" element={<TaskDetailPage />} />
          </Routes>
        </MemoryRouter>
      </QueryClientProvider>
    );
    const view = render(renderUi());

    fireEvent.change(screen.getByTestId("test-name"), {
      target: { value: "Edited Name" },
    });
    expect(screen.getByTestId("test-name").value).toBe("Edited Name");

    // Identical taskDetails object rerender.
    view.rerender(renderUi());
    expect(screen.getByTestId("test-name").value).toBe("Edited Name");

    // Subsequent last_run-only refetch.
    useGetTaskData.mockReturnValue({
      data: loadedTask({
        status: "running",
        run_type: "continuous",
        last_run: "2026-04-01T10:05:00Z",
      }),
      isLoading: false,
      isError: false,
    });
    view.rerender(renderUi());
    expect(screen.getByTestId("test-name").value).toBe("Edited Name");
  });

  it("Save keeps the saved relative window when it was not edited", async () => {
    const savedWindow = [
      "2025-12-23T04:35:34.252Z",
      "2026-12-24T00:00:00.000Z",
    ];
    useGetTaskData.mockReturnValue({
      data: loadedTask({
        run_type: "historical",
        spans_limit: 10,
        evals_applied: [{ id: "eval-1" }],
        filters_applied: {
          project_id: "project-1",
          date_preset: "12m",
          date_range: savedWindow,
        },
      }),
      isLoading: false,
      isError: false,
    });

    renderTaskDetail("task-1");
    fireEvent.click(screen.getByRole("button", { name: /^save$/i }));
    await screen.findByText("Update Task");

    const { onConfirm } = confirmDialogMock.mock.calls.at(-1)[0];
    await act(async () => {
      onConfirm("edit_rerun");
    });

    await waitFor(() => expect(axiosPatchMock).toHaveBeenCalledOnce());
    const [, body] = axiosPatchMock.mock.calls[0];
    expect(body.filters.date_range).toEqual(savedWindow);
    expect(body.filters.date_preset).toBe("12m");
  });

  it("Save sends a new window after the user picks a preset", async () => {
    const savedWindow = [
      "2025-12-23T04:35:34.252Z",
      "2026-12-24T00:00:00.000Z",
    ];
    useGetTaskData.mockReturnValue({
      data: loadedTask({
        run_type: "historical",
        spans_limit: 10,
        evals_applied: [{ id: "eval-1" }],
        filters_applied: {
          project_id: "project-1",
          date_preset: "12m",
          date_range: savedWindow,
        },
      }),
      isLoading: false,
      isError: false,
    });

    renderTaskDetail("task-1");
    fireEvent.change(screen.getByTestId("test-date-preset"), {
      target: { value: "30D" },
    });
    fireEvent.click(screen.getByRole("button", { name: /^save$/i }));
    await screen.findByText("Update Task");

    const { onConfirm } = confirmDialogMock.mock.calls.at(-1)[0];
    await act(async () => {
      onConfirm("edit_rerun");
    });

    await waitFor(() => expect(axiosPatchMock).toHaveBeenCalledOnce());
    const [, body] = axiosPatchMock.mock.calls[0];
    expect(body.filters.date_range).not.toEqual(savedWindow);
    expect(body.filters.date_preset).toBe("30d");
  });

  it("Re-run re-anchors a relative preset", async () => {
    const savedWindow = [
      "2025-12-23T04:35:34.252Z",
      "2026-12-24T00:00:00.000Z",
    ];
    useGetTaskData.mockReturnValue({
      data: loadedTask({
        run_type: "historical",
        spans_limit: 10,
        evals_applied: [{ id: "eval-1" }],
        filters_applied: {
          project_id: "project-1",
          date_preset: "12m",
          date_range: savedWindow,
        },
      }),
      isLoading: false,
      isError: false,
    });

    renderTaskDetail("task-1");
    fireEvent.click(screen.getByRole("button", { name: /re-run/i }));
    await screen.findByText("Re-run Task");

    const { onConfirm } = confirmDialogMock.mock.calls.at(-1)[0];
    await act(async () => {
      onConfirm("edit_rerun");
    });

    await waitFor(() => expect(axiosPatchMock).toHaveBeenCalledOnce());
    const [, body] = axiosPatchMock.mock.calls[0];
    expect(body.filters.date_range[0]).not.toBe(savedWindow[0]);
    expect(body.filters.date_preset).toBe("12m");
  });

  it("sends eval_config_updates on Save and clears pendingUpdate on success", async () => {
    useGetTaskData.mockReturnValue({
      data: loadedTask({
        status: "paused",
        evals_applied: [
          {
            id: "eval-1",
            name: "Eval 1",
            mapping: { text: "input.value" },
          },
        ],
      }),
      isLoading: false,
      isError: false,
    });

    renderTaskDetail("task-1");
    fireEvent.click(screen.getByTestId("stage-eval-draft"));

    // Leaving/before saving sends no direct config PATCH.
    expect(axiosPatchMock).not.toHaveBeenCalled();

    fireEvent.click(screen.getByRole("button", { name: /^save$/i }));
    await screen.findByText("Update Task");

    const { onConfirm } = confirmDialogMock.mock.calls.at(-1)[0];
    await act(async () => {
      onConfirm("edit_rerun");
    });

    await waitFor(() => expect(axiosPatchMock).toHaveBeenCalledOnce());
    const [url, body] = axiosPatchMock.mock.calls[0];
    expect(url).toBe("/tracer/eval-task/update_eval_task/");
    expect(body.evals).toEqual(["eval-1"]);
    expect(body.eval_config_updates).toEqual([
      {
        id: "eval-1",
        eval_template: "tpl-1",
        name: "Eval 1",
        model: "gpt-4o",
        mapping: { text: "output.value" },
        config: { mapping: { text: "output.value" } },
        error_localizer: false,
      },
    ]);

    await waitFor(() => {
      const evals = JSON.parse(screen.getByTestId("test-evals").textContent);
      expect(evals[0]?.pendingUpdate).toBeUndefined();
    });
  });

  it("forwards pinned_version in eval_config_updates on Save when pinning a version", async () => {
    const pinnedVersionId = "00000000-0000-4000-8000-0000000009a1";
    useGetTaskData.mockReturnValue({
      data: loadedTask({
        status: "paused",
        evals_applied: [
          {
            id: "eval-1",
            name: "Eval 1",
            mapping: { text: "input.value" },
            pinned_version: null,
            pinned_version_number: null,
          },
        ],
      }),
      isLoading: false,
      isError: false,
    });

    renderTaskDetail("task-1");
    fireEvent.click(screen.getByTestId("stage-pin-version"));

    expect(axiosPatchMock).not.toHaveBeenCalled();

    fireEvent.click(screen.getByRole("button", { name: /^save$/i }));
    await screen.findByText("Update Task");

    const { onConfirm } = confirmDialogMock.mock.calls.at(-1)[0];
    await act(async () => {
      onConfirm("edit_rerun");
    });

    await waitFor(() => expect(axiosPatchMock).toHaveBeenCalledOnce());
    const [url, body] = axiosPatchMock.mock.calls[0];
    expect(url).toBe("/tracer/eval-task/update_eval_task/");
    expect(body.eval_config_updates).toEqual([
      {
        id: "eval-1",
        eval_template: "tpl-1",
        name: "Eval 1",
        model: "gpt-4o",
        mapping: { text: "input.value" },
        config: { mapping: { text: "input.value" } },
        error_localizer: false,
        pinned_version: pinnedVersionId,
      },
    ]);

    await waitFor(() => {
      const evals = JSON.parse(screen.getByTestId("test-evals").textContent);
      expect(evals[0]?.pendingUpdate).toBeUndefined();
      expect(evals[0]?.pinned_version).toBe(pinnedVersionId);
    });
  });

  it("forwards pinned_version: null in eval_config_updates on Save when clearing to Default version", async () => {
    const pinnedVersionId = "00000000-0000-4000-8000-0000000009a1";
    useGetTaskData.mockReturnValue({
      data: loadedTask({
        status: "paused",
        evals_applied: [
          {
            id: "eval-1",
            name: "Eval 1",
            mapping: { text: "input.value" },
            pinned_version: pinnedVersionId,
            pinned_version_number: 1,
          },
        ],
      }),
      isLoading: false,
      isError: false,
    });

    renderTaskDetail("task-1");
    fireEvent.click(screen.getByTestId("stage-clear-pin-version"));

    fireEvent.click(screen.getByRole("button", { name: /^save$/i }));
    await screen.findByText("Update Task");

    const { onConfirm } = confirmDialogMock.mock.calls.at(-1)[0];
    await act(async () => {
      onConfirm("edit_rerun");
    });

    await waitFor(() => expect(axiosPatchMock).toHaveBeenCalledOnce());
    const [url, body] = axiosPatchMock.mock.calls[0];
    expect(url).toBe("/tracer/eval-task/update_eval_task/");
    expect(body.eval_config_updates).toHaveLength(1);
    expect(body.eval_config_updates[0]).toEqual({
      id: "eval-1",
      eval_template: "tpl-1",
      name: "Eval 1",
      model: "gpt-4o",
      mapping: { text: "input.value" },
      config: { mapping: { text: "input.value" } },
      error_localizer: false,
      pinned_version: null,
    });
    expect(Object.hasOwn(body.eval_config_updates[0], "pinned_version")).toBe(
      true,
    );

    await waitFor(() => {
      const evals = JSON.parse(screen.getByTestId("test-evals").textContent);
      expect(evals[0]?.pendingUpdate).toBeUndefined();
      expect(evals[0]?.pinned_version).toBeNull();
    });
  });

  it("preserves pending evaluator draft across a poll refetch on a pending task", () => {
    useGetTaskData.mockReturnValue({
      data: loadedTask({
        status: "pending",
        name: "Pending Task",
        evals_applied: [
          {
            id: "eval-1",
            name: "Eval 1",
            mapping: { text: "input.value" },
          },
        ],
      }),
      isLoading: false,
      isError: false,
    });

    const queryClient = new QueryClient({
      defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
    });
    const { rerender } = render(
      <QueryClientProvider client={queryClient}>
        <MemoryRouter initialEntries={["/dashboard/tasks/task-1"]}>
          <Routes>
            <Route path="/dashboard/tasks/:taskId" element={<TaskDetailPage />} />
          </Routes>
        </MemoryRouter>
      </QueryClientProvider>,
    );

    fireEvent.click(screen.getByTestId("stage-eval-draft"));

    // Simulate a refetch whose saved config signature changes.
    useGetTaskData.mockReturnValue({
      data: loadedTask({
        status: "pending",
        name: "Pending Task Updated",
        evals_applied: [
          {
            id: "eval-1",
            name: "Eval 1",
            mapping: { text: "input.value" },
          },
        ],
      }),
      isLoading: false,
      isError: false,
    });

    rerender(
      <QueryClientProvider client={queryClient}>
        <MemoryRouter initialEntries={["/dashboard/tasks/task-1"]}>
          <Routes>
            <Route path="/dashboard/tasks/:taskId" element={<TaskDetailPage />} />
          </Routes>
        </MemoryRouter>
      </QueryClientProvider>,
    );

    const evals = JSON.parse(screen.getByTestId("test-evals").textContent);
    expect(evals[0]?.pendingUpdate?.mapping).toEqual({ text: "output.value" });
    expect(evals[0]?.mapping).toEqual({ text: "output.value" });
  });

  it("refuses Duplicate while an evaluator draft is unsaved", async () => {
    useGetTaskData.mockReturnValue({
      data: loadedTask({
        name: "Source Task",
        evals_applied: [{ id: "eval-1", name: "Eval 1" }],
      }),
      isLoading: false,
      isError: false,
    });

    renderTaskDetail("task-1");
    fireEvent.click(screen.getByTestId("stage-eval-draft"));

    fireEvent.click(screen.getByRole("button", { name: /actions/i }));
    const duplicateItem = await screen.findByRole("menuitem", {
      name: /duplicate/i,
    });
    fireEvent.click(duplicateItem);

    const createButton = await screen.findByRole("button", {
      name: /^create$/i,
    });
    fireEvent.click(createButton);

    await waitFor(() => {
      expect(enqueueSnackbar).toHaveBeenCalledWith(
        "Save the task or discard the evaluator changes before duplicating it.",
        { variant: "error" },
      );
    });
    expect(axiosPostMock).not.toHaveBeenCalled();
  });
});
