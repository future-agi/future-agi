import React from "react";
import userEvent from "@testing-library/user-event";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { render, screen, waitFor } from "src/utils/test-utils";
import axios from "src/utils/axios";
import { closeSnackbar, enqueueSnackbar } from "src/components/snackbar";
import TaskCreatePage from "../TaskCreatePage";

const TASK_UUID = "11111111-1111-4111-8111-111111111111";
const DATASET_UUID = "22222222-2222-4222-8222-222222222222";
const DATASET_PATH = `/dashboard/develop/${DATASET_UUID}?tab=data`;
const TASK_PATH = `/dashboard/tasks/${TASK_UUID}`;

const harness = vi.hoisted(() => ({
  navigate: vi.fn(),
  searchParams: new URLSearchParams(),
}));

vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => ({ role: "Admin" }),
}));

vi.mock("react-router", async (importOriginal) => ({
  ...(await importOriginal()),
  useNavigate: () => harness.navigate,
}));

vi.mock("react-router-dom", async (importOriginal) => ({
  ...(await importOriginal()),
  useSearchParams: () => [harness.searchParams],
}));

vi.mock("src/utils/axios", () => ({
  default: { post: vi.fn() },
  endpoints: {
    project: { createEvalTask: () => "/tracer/eval-task/" },
  },
}));

vi.mock("../hooks/useTaskDraft", () => ({
  useTaskDraft: () => ({
    initialValues: null,
    save: vi.fn(),
    clear: vi.fn(),
  }),
}));

vi.mock("src/components/resizablePanels/ResizablePanels", () => ({
  default: ({ leftPanel, rightPanel }) => (
    <div>
      {leftPanel}
      {rightPanel}
    </div>
  ),
}));

vi.mock("../components/TaskHeader", () => ({ default: () => null }));
vi.mock("../components/TaskConfigPanel", () => ({
  default: function MockTaskConfigPanel({ setValue }) {
    return (
      <button
        type="button"
        data-testid="fill-name"
        onClick={() => {
          setValue("name", "Dataset Eval Task");
          setValue("evalsDetails", [
            { id: "77777777-7777-4777-8777-777777777777", name: "Accuracy" },
          ]);
        }}
      >
        Fill Name
      </button>
    );
  },
}));
vi.mock("../components/TaskLivePreview", async () => {
  const ReactModule = await import("react");
  return { default: ReactModule.forwardRef(() => null) };
});
vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("src/components/snackbar", () => ({
  enqueueSnackbar: vi.fn(),
  closeSnackbar: vi.fn(),
}));

const renderCreate = () =>
  render(
    <QueryClientProvider
      client={
        new QueryClient({ defaultOptions: { mutations: { retry: false } } })
      }
    >
      <TaskCreatePage />
    </QueryClientProvider>,
  );

const openFromDataset = (extra = {}) => {
  harness.searchParams = new URLSearchParams({
    source: "dataset",
    datasetId: DATASET_UUID,
    datasetName: "Support Golden Set",
    project: "proj-live-1",
    ...extra,
  });
};

const createTask = async () => {
  const user = userEvent.setup();
  await user.click(screen.getByTestId("fill-name"));
  await user.click(screen.getByRole("button", { name: "Create task" }));
  await waitFor(() => expect(harness.navigate).toHaveBeenCalledTimes(1));
};

describe("Task Create destination after a successful create", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    axios.post.mockResolvedValue({
      data: { status: true, result: { id: TASK_UUID } },
    });
  });

  it("goes back to the dataset when opened from one", async () => {
    openFromDataset({ returnTo: DATASET_PATH });
    renderCreate();

    await createTask();

    expect(harness.navigate).toHaveBeenCalledWith(DATASET_PATH);
    expect(harness.navigate).not.toHaveBeenCalledWith(TASK_PATH);
  });

  it("keeps the success toast and adds a View task action", async () => {
    openFromDataset({ returnTo: DATASET_PATH });
    renderCreate();

    await createTask();

    expect(enqueueSnackbar).toHaveBeenCalledTimes(1);
    const [message, options] = enqueueSnackbar.mock.calls[0];
    expect(message).toBe("Task saved. Check its status on the task page.");
    expect(options.variant).toBe("success");
    expect(typeof options.action).toBe("function");

    harness.navigate.mockClear();
    render(options.action("toast-1"));
    await userEvent
      .setup()
      .click(screen.getByRole("button", { name: "View task" }));

    expect(closeSnackbar).toHaveBeenCalledWith("toast-1");
    expect(harness.navigate).toHaveBeenCalledWith(TASK_PATH);

    await userEvent
      .setup()
      .click(screen.getByRole("button", { name: "Dismiss" }));
    expect(closeSnackbar).toHaveBeenCalledTimes(2);
  });

  it("still opens the task page when there is no returnTo", async () => {
    openFromDataset();
    renderCreate();

    await createTask();

    expect(harness.navigate).toHaveBeenCalledWith(TASK_PATH);
    const [, options] = enqueueSnackbar.mock.calls[0];
    expect(options).toEqual({ variant: "success" });
  });

  it.each(["//evil.example", "https://evil.example", "/\\evil.example"])(
    "ignores an unsafe returnTo and opens the task page (returnTo=%j)",
    async (returnTo) => {
      openFromDataset({ returnTo });
      renderCreate();

      await createTask();

      expect(harness.navigate).toHaveBeenCalledWith(TASK_PATH);
      expect(harness.navigate).not.toHaveBeenCalledWith(returnTo);
    },
  );

  it("stays on the form when creation is unconfirmed", async () => {
    openFromDataset({ returnTo: DATASET_PATH });
    axios.post.mockResolvedValue({ data: { status: false } });
    renderCreate();

    const user = userEvent.setup();
    await user.click(screen.getByTestId("fill-name"));
    await user.click(screen.getByRole("button", { name: "Create task" }));

    await waitFor(() =>
      expect(enqueueSnackbar).toHaveBeenCalledWith(
        "Creation unconfirmed. Check Tasks before creating another.",
        { variant: "warning" },
      ),
    );
    expect(harness.navigate).not.toHaveBeenCalled();
  });
});
