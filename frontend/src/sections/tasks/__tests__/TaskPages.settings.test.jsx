// The spend limit, run condition and result webhook reach the server from New
// task, from the Details tab and from Duplicate, and come back on reload.
import React from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import userEvent from "@testing-library/user-event";
import { act, render, screen, waitFor } from "@testing-library/react";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { useGetTaskData } from "src/sections/common/EvalsTasks/common";
import { enqueueSnackbar } from "src/components/snackbar";
import TaskCreatePage from "../TaskCreatePage";
import TaskDetailPage from "../TaskDetailPage";

const mocks = vi.hoisted(() => ({
  get: vi.fn(),
  post: vi.fn(),
  patch: vi.fn(),
  confirm: vi.fn(),
}));

const UPSTREAM = "22222222-2222-4222-8222-222222222222";
const NEW_ID = "11111111-1111-4111-8111-111111111111";

vi.mock("src/utils/axios", () => ({
  default: { get: mocks.get, post: mocks.post, patch: mocks.patch },
  endpoints: {
    project: {
      getEvalTaskList: () => "/tasks/",
      getEvalTaskDetails: (id) => `/task-details/${id}/`,
      patchEvalTask: () => "/update_eval_task/",
      updateEvalTask: (id) => `/tasks/${id}/`,
      createEvalTask: () => "/eval-task/",
      pauseEvalTask: (id) => `/pause/${id}/`,
      resumeEvalTask: (id) => `/resume/${id}/`,
    },
  },
}));
vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => ({ role: "Admin" }),
}));
vi.mock("src/sections/common/EvalsTasks/common", async (original) => ({
  ...(await original()),
  useGetTaskData: vi.fn(),
}));
vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("src/components/snackbar", () => ({ enqueueSnackbar: vi.fn() }));
vi.mock("../components/task_panels", () => ({
  default: ({ leftPanel }) => <div>{leftPanel}</div>,
}));
vi.mock("../components/TaskHeader", () => ({
  default: ({ actions }) => <div>{actions}</div>,
}));
// The panel's own fields are covered with it; here the three settings' real
// controls sit on the page's real form.
vi.mock("../components/TaskConfigPanel", async () => {
  const { default: Execution } = await import(
    "src/sections/common/EvalsTasks/TaskExecutionFields"
  );
  const { default: Webhook } = await import(
    "src/sections/common/EvalsTasks/TaskWebhookFields"
  );
  return {
    default: ({ control }) => (
      <>
        <Execution control={control} />
        <Webhook control={control} />
      </>
    ),
  };
});
vi.mock("../components/TaskLivePreview", async () => {
  const { forwardRef } = await import("react");
  return { default: forwardRef(() => null) };
});
vi.mock("../components/TaskUsageTab", () => ({ default: () => null }));
vi.mock("src/sections/common/EvalsTasks/EditTaskDrawer/TaskConfirmBox", () => ({
  default: (props) => {
    mocks.confirm(props);
    return props.open ? <div>{props.title}</div> : null;
  },
}));

// One get_eval_details answer (EvalTaskDetailsResultSerializer).
const savedTask = (extra = {}) => ({
  id: "task-1",
  name: "Saved task",
  project_id: "project-1",
  project_name: "Project",
  status: "completed",
  failure_reason: null,
  filters_applied: { project_id: "project-1" },
  created_at: "2026-12-01T00:00:00Z",
  evals_applied: [{ id: "cfg-1", name: "Groundedness", mapping: {} }],
  spans_limit: null,
  sampling_rate: 100,
  sampling_policy: null,
  last_run: null,
  run_type: "continuous",
  row_type: "spans",
  weekly_spend_limit_usd: null,
  spend_limit_reached: false,
  spend_limit_reason: null,
  spend_limit_holds_rows: false,
  run_condition: null,
  webhook_configured: false,
  webhook_condition: null,
  ...extra,
});
const SETTINGS = {
  weekly_spend_limit_usd: "12.5",
  run_condition: {
    task_id: UPSTREAM,
    eval_config_id: "cfg-up",
    operator: "gt",
    value: 0.8,
  },
  webhook_configured: true,
  webhook_condition: { eval_config_id: "cfg-1", operator: "fail", value: null },
};

const show = (task) =>
  useGetTaskData.mockReturnValue({
    data: task,
    isLoading: false,
    isError: false,
  });

const mount = (path) =>
  render(
    <QueryClientProvider
      client={
        new QueryClient({
          defaultOptions: {
            queries: { retry: false },
            mutations: { retry: false },
          },
        })
      }
    >
      <MemoryRouter initialEntries={[path]}>
        <Routes>
          <Route path="/dashboard/tasks/create" element={<TaskCreatePage />} />
          <Route path="/dashboard/tasks/:taskId" element={<TaskDetailPage />} />
        </Routes>
      </MemoryRouter>
    </QueryClientProvider>,
  );

// Save, choose the action in the dialog, and hand back the request body.
async function save(user) {
  await user.click(screen.getByRole("button", { name: /^save$/i }));
  await screen.findByText("Update Task");
  await act(async () => mocks.confirm.mock.lastCall[0].onConfirm("edit_rerun"));
  await waitFor(() => expect(mocks.patch).toHaveBeenCalled());
  return mocks.patch.mock.lastCall[1];
}

beforeEach(() => {
  vi.clearAllMocks();
  localStorage.clear();
  // Creating a task opens its page, which starts out loading.
  useGetTaskData.mockReturnValue({
    data: undefined,
    isLoading: true,
    isError: false,
  });
  mocks.patch.mockResolvedValue({ data: { status: true, result: {} } });
  mocks.post.mockResolvedValue({
    data: { status: true, result: { id: NEW_ID } },
  });
  mocks.get.mockImplementation(async (url) =>
    url === "/tasks/"
      ? {
          data: {
            result: {
              table: [
                { id: UPSTREAM, name: "Gatekeeper", row_type: "spans" },
                { id: "task-1", name: "Saved task", row_type: "spans" },
                { id: "by-session", name: "Sessions", row_type: "sessions" },
              ],
            },
          },
        }
      : {
          data: {
            result: {
              id: UPSTREAM,
              name: "Gatekeeper",
              evals_applied: [{ id: "cfg-up", name: "Decider" }],
            },
          },
        },
  );
});

describe("New task", () => {
  const draft = {
    name: "New task",
    project: "project-1",
    rowType: "spans",
    runType: "continuous",
    filters: [],
    evalsDetails: [{ id: "cfg-1", name: "Groundedness" }],
  };
  const open = () => {
    localStorage.setItem(
      "task-draft-d1",
      JSON.stringify({ savedAt: Date.now(), values: draft }),
    );
    mount("/dashboard/tasks/create?draft=d1");
    return userEvent.setup();
  };

  it("sends the limit, the condition and the webhook", async () => {
    const user = open();
    await user.type(screen.getByLabelText("Weekly spend limit"), "12.50");
    await user.click(screen.getByRole("button", { name: /Run condition/ }));
    await user.click(screen.getByRole("combobox", { name: "Task" }));
    // Only a task over the same rows can decide for this one.
    expect(
      await screen.findByRole("option", { name: "Gatekeeper" }),
    ).toBeInTheDocument();
    expect(screen.queryByRole("option", { name: "Sessions" })).toBeNull();
    await user.click(screen.getByRole("option", { name: "Gatekeeper" }));
    await user.click(screen.getByRole("combobox", { name: "Evaluation" }));
    await user.click(await screen.findByRole("option", { name: "Decider" }));
    await user.selectOptions(screen.getByLabelText("Condition"), "eq");
    await user.type(screen.getByLabelText("Value"), "true");
    await user.type(
      screen.getByLabelText("Webhook URL"),
      "https://hooks.example.com/a?token=t",
    );
    await user.selectOptions(
      screen.getByLabelText("Webhook evaluation"),
      "cfg-1",
    );
    await user.selectOptions(screen.getByLabelText("Webhook operator"), "fail");

    await user.click(screen.getByRole("button", { name: "Create task" }));
    await waitFor(() => expect(mocks.post).toHaveBeenCalled());
    const [url, body] = mocks.post.mock.lastCall;
    expect(url).toBe("/eval-task/");
    expect(body).toMatchObject({
      weekly_spend_limit_usd: "12.5",
      run_condition: {
        task_id: UPSTREAM,
        eval_config_id: "cfg-up",
        operator: "eq",
        value: true,
      },
      webhook_url: "https://hooks.example.com/a?token=t",
      webhook_condition: {
        eval_config_id: "cfg-1",
        operator: "fail",
        value: null,
      },
    });
  });

  it("sends none of them untouched", async () => {
    const user = open();
    await user.click(screen.getByRole("button", { name: "Create task" }));
    await waitFor(() => expect(mocks.post).toHaveBeenCalled());
    const [, body] = mocks.post.mock.lastCall;
    for (const key of [
      "weekly_spend_limit_usd",
      "run_condition",
      "webhook_url",
      "webhook_condition",
    ])
      expect(body).not.toHaveProperty(key);
  });

  it("keeps the webhook address out of the browser's draft", async () => {
    const user = open();
    await user.type(screen.getByLabelText("Weekly spend limit"), "7");
    await user.type(
      screen.getByLabelText("Webhook URL"),
      "https://hooks.example.com/a?token=planted",
    );
    await waitFor(() =>
      expect(localStorage.getItem("task-draft-d1")).toContain(
        '"weekly_spend_limit_usd":"7"',
      ),
    );
    await new Promise((resolve) => {
      setTimeout(resolve, 400);
    });
    expect(localStorage.getItem("task-draft-d1")).not.toContain("planted");
  });
});

describe("the Details tab", () => {
  it("shows a saved task's settings and saves them unchanged", async () => {
    show(savedTask(SETTINGS));
    mount("/dashboard/tasks/task-1");
    const user = userEvent.setup();
    await waitFor(() =>
      expect(screen.getByLabelText("Weekly spend limit")).toHaveValue("12.5"),
    );
    await waitFor(() =>
      expect(screen.getByRole("combobox", { name: "Task" })).toHaveValue(
        "Gatekeeper",
      ),
    );
    expect(screen.getByLabelText("Value")).toHaveValue("0.8");

    const body = await save(user);
    expect(body).toMatchObject({
      edit_type: "edit_rerun",
      weekly_spend_limit_usd: "12.5",
      run_condition: SETTINGS.run_condition,
      webhook_condition: SETTINGS.webhook_condition,
    });
    // The address was never read, so it is left as it is.
    expect(body).not.toHaveProperty("webhook_url");
  });

  it.each([
    ["continuous", /A change applies to rows that arrive from now on/],
    ["historical", /Rows left out earlier are checked again on every run/],
  ])(
    "says what a changed condition does on a %s task",
    async (run_type, text) => {
      show(savedTask({ ...SETTINGS, run_type, spans_limit: 100 }));
      mount("/dashboard/tasks/task-1");
      expect(await screen.findByText(text)).toBeInTheDocument();
    },
  );

  it("gives the webhook's signing secret to copy", async () => {
    show(savedTask({ ...SETTINGS, webhook_signing_secret: "whsec_planted" }));
    mount("/dashboard/tasks/task-1");
    const user = userEvent.setup();
    const copy = await screen.findByRole("button", {
      name: "Copy signing secret",
    });
    await user.click(copy);
    await waitFor(() => expect(copy).toHaveTextContent("Copied"));
    expect(await navigator.clipboard.readText()).toBe("whsec_planted");
    // The secret itself is not on the page, and no save sends it.
    expect(screen.queryByText(/whsec_planted/)).toBeNull();
    expect(JSON.stringify(await save(user))).not.toContain("whsec_planted");
  });

  it("offers no secret to a person who may not edit the task", async () => {
    show(savedTask({ ...SETTINGS, webhook_signing_secret: null }));
    mount("/dashboard/tasks/task-1");
    expect(await screen.findByTestId("task-webhook-saved")).toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: "Copy signing secret" }),
    ).toBeNull();
  });

  it("clears what is emptied", async () => {
    show(savedTask(SETTINGS));
    mount("/dashboard/tasks/task-1");
    const user = userEvent.setup();
    const limit = await screen.findByLabelText("Weekly spend limit");
    await waitFor(() => expect(limit).toHaveValue("12.5"));
    await user.clear(limit);
    const task = screen.getByRole("combobox", { name: "Task" });
    await waitFor(() => expect(task).toHaveValue("Gatekeeper"));
    await user.clear(task);
    await user.click(screen.getByRole("button", { name: "Clear webhook" }));

    expect(await save(user)).toMatchObject({
      weekly_spend_limit_usd: null,
      run_condition: null,
      webhook_url: "",
      webhook_condition: null,
    });
  });

  it("keeps an amount being typed while the task's status is polled", async () => {
    show(savedTask({ status: "running" }));
    const view = mount("/dashboard/tasks/task-1");
    const user = userEvent.setup();
    const limit = await screen.findByLabelText("Weekly spend limit");
    await user.type(limit, "20");
    show(savedTask({ status: "completed", last_run: "2026-12-24T00:00:00Z" }));
    view.rerender(
      <QueryClientProvider client={new QueryClient()}>
        <MemoryRouter initialEntries={["/dashboard/tasks/task-1"]}>
          <Routes>
            <Route
              path="/dashboard/tasks/:taskId"
              element={<TaskDetailPage />}
            />
          </Routes>
        </MemoryRouter>
      </QueryClientProvider>,
    );
    expect(screen.getByLabelText("Weekly spend limit")).toHaveValue("20");
  });

  it("keeps an amount being typed when Falcon changes the task", async () => {
    const page = (client = new QueryClient()) => (
      <QueryClientProvider client={client}>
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
    show(savedTask());
    const view = render(page());
    const user = userEvent.setup();
    await user.type(await screen.findByLabelText("Weekly spend limit"), "20");

    show(savedTask({ run_condition: SETTINGS.run_condition }));
    view.rerender(page());
    expect(await screen.findByLabelText("Value")).toHaveValue("0.8");
    expect(screen.getByLabelText("Weekly spend limit")).toHaveValue("20");
  });

  it("says why a task was paused by its limit", async () => {
    show(
      savedTask({
        ...SETTINGS,
        run_type: "historical",
        spans_limit: 100,
        status: "paused",
        spend_limit_reached: true,
        spend_limit_reason: "limit_reached",
        spend_limit_holds_rows: true,
      }),
    );
    mount("/dashboard/tasks/task-1");
    expect(await screen.findByRole("status")).toHaveTextContent(
      /Weekly spend limit reached.*resume the task/,
    );
  });

  it("shows the server's reason for a refused condition", async () => {
    mocks.patch.mockRejectedValue({
      response: {
        status: 400,
        data: {
          status: false,
          message:
            "run_condition: These tasks would wait for each other. Choose another task.",
        },
      },
    });
    show(savedTask(SETTINGS));
    mount("/dashboard/tasks/task-1");
    await save(userEvent.setup());
    await waitFor(() =>
      expect(enqueueSnackbar).toHaveBeenCalledWith(
        "These tasks would wait for each other. Choose another task.",
        { variant: "error" },
      ),
    );
  });

  it("copies the limit and the condition, and says the webhook address is not copied", async () => {
    show(savedTask(SETTINGS));
    mount("/dashboard/tasks/task-1");
    const user = userEvent.setup();
    await waitFor(() =>
      expect(screen.getByLabelText("Weekly spend limit")).toHaveValue("12.5"),
    );
    await user.click(screen.getByRole("button", { name: /actions/i }));
    await user.click(
      await screen.findByRole("menuitem", { name: /duplicate/i }),
    );
    expect(
      await screen.findByText(/saved webhook URL is not copied/),
    ).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: /^create$/i }));
    await waitFor(() => expect(mocks.post).toHaveBeenCalled());
    const [, body] = mocks.post.mock.lastCall;
    expect(body).toMatchObject({
      weekly_spend_limit_usd: "12.5",
      run_condition: SETTINGS.run_condition,
    });
    expect(body).not.toHaveProperty("webhook_url");
    expect(body).not.toHaveProperty("webhook_condition");
  });
});
