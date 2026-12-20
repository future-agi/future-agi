/* eslint-disable react/prop-types */
import React from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { enqueueSnackbar } from "src/components/snackbar";
import DeleteConfirmation from "./DeleteConfirmation";
import TaskListView from "./TaskListView";

const axiosGetMock = vi.hoisted(() => vi.fn());
const axiosPostMock = vi.hoisted(() => vi.fn());

vi.mock("src/utils/axios", async () => {
  const actual = await vi.importActual("src/utils/axios");
  return {
    default: {
      get: axiosGetMock,
      post: axiosPostMock,
    },
    endpoints: {
      project: {
        getEvalTaskList: () => "/project-tasks",
        getEvalTasksWithProjectName: () => "/workspace-tasks",
        markEvalsDeleted: () => "/delete-tasks",
        pauseEvalTask: (taskId) => `/tasks/${taskId}/pause`,
        resumeEvalTask: actual.endpoints.project.resumeEvalTask,
      },
    },
  };
});

vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => ({ role: "admin" }),
}));

vi.mock("src/utils/rolePermissionMapping", () => ({
  PERMISSIONS: { ADD_TASKS_ALERTS: "add-tasks-alerts" },
  RolePermission: {
    OBSERVABILITY: { "add-tasks-alerts": { admin: true } },
  },
}));

vi.mock("src/components/snackbar", () => ({
  enqueueSnackbar: vi.fn(),
}));

vi.mock("src/components/iconify", () => ({
  default: ({ icon }) => <span data-testid="icon" data-icon={icon} aria-hidden="true" />,
}));

vi.mock("src/components/FormSearchField/FormSearchField", () => ({
  default: ({ searchQuery, onChange }) => (
    <input aria-label="Search tasks" value={searchQuery} onChange={onChange} />
  ),
}));

vi.mock("src/components/data-table", () => ({
  DataTable: ({ data, rowSelection, onRowSelectionChange }) => (
    <div>
      {data.map((row) => (
        <label key={row.id}>
          <input
            type="checkbox"
            aria-label={`Select ${row.name}`}
            checked={Boolean(rowSelection?.[row.id])}
            onChange={(e) =>
              onRowSelectionChange((prev) => {
                const next = { ...prev };
                if (e.target.checked) next[row.id] = true;
                else delete next[row.id];
                return next;
              })
            }
          />
          {row.name}
        </label>
      ))}
    </div>
  ),
  DataTablePagination: () => null,
}));

const task = (id, status = "running") => ({
  id,
  name: `Task ${id}`,
  status,
  sampling_rate: 100,
  evals_applied: [],
  filters_applied: {},
});

const taskPage = (table) => ({
  data: {
    status: true,
    result: { table, metadata: { total_rows: table.length } },
  },
});

const renderTaskList = () => {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  return render(
    <QueryClientProvider client={queryClient}>
      <TaskListView onCreateTask={vi.fn()} onRowClick={vi.fn()} />
    </QueryClientProvider>,
  );
};

describe("TaskListView — task deletion feedback and bulk dialog wording", () => {
  beforeEach(() => {
    axiosGetMock.mockReset();
    axiosPostMock.mockReset();
    enqueueSnackbar.mockReset();
  });

  it("shows the server error message and closes the dialog when deleting a task fails", async () => {
    axiosGetMock.mockResolvedValue(taskPage([task("t1", "running")]));
    axiosPostMock.mockRejectedValue({
      response: {
        data: {
          message: "Cannot delete running eval tasks. Pause them first.",
        },
      },
    });

    renderTaskList();
    fireEvent.click(await screen.findByLabelText("Select Task t1"));
    fireEvent.click(screen.getByRole("button", { name: /^Delete$/i }));

    const dialog = await screen.findByRole("dialog");
    expect(within(dialog).getByText("Delete Task")).toBeInTheDocument();
    expect(
      within(dialog).getByText(/delete this task\?/i),
    ).toBeInTheDocument();

    fireEvent.click(within(dialog).getByRole("button", { name: /^Delete$/i }));

    await waitFor(() => {
      expect(enqueueSnackbar).toHaveBeenCalledWith(
        "Cannot delete running eval tasks. Pause them first.",
        { variant: "error" },
      );
    });
    await waitFor(() => {
      expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
    });
  });

  it("names how many tasks will be deleted in the bulk delete confirmation dialog", async () => {
    axiosGetMock.mockResolvedValue(
      taskPage([task("t1", "paused"), task("t2", "paused")]),
    );

    renderTaskList();
    fireEvent.click(await screen.findByLabelText("Select Task t1"));
    fireEvent.click(screen.getByLabelText("Select Task t2"));
    fireEvent.click(screen.getByRole("button", { name: /^Delete$/i }));

    const dialog = await screen.findByRole("dialog");
    expect(within(dialog).getByText("Delete 2 Tasks")).toBeInTheDocument();
    expect(
      within(dialog).getByText(/delete the selected 2 tasks\?/i),
    ).toBeInTheDocument();
  });

  it("renders custom title/content and pluralizes from selectedItems in DeleteConfirmation", () => {
    const { rerender } = render(
      <DeleteConfirmation
        open
        onClose={vi.fn()}
        onConfirm={vi.fn()}
        selectedItems={["a", "b", "c"]}
      />,
    );

    expect(screen.getByText("Delete 3 Tasks")).toBeInTheDocument();
    expect(
      screen.getByText(/delete the selected 3 tasks\?/i),
    ).toBeInTheDocument();

    rerender(
      <DeleteConfirmation
        open
        onClose={vi.fn()}
        onConfirm={vi.fn()}
        title="Custom delete heading"
        content="Custom delete body"
      />,
    );

    expect(screen.getByText("Custom delete heading")).toBeInTheDocument();
    expect(screen.getByText("Custom delete body")).toBeInTheDocument();
  });
});
