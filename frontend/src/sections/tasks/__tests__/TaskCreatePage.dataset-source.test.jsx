import React from "react";
import userEvent from "@testing-library/user-event";
import { useWatch } from "react-hook-form";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { render, screen, waitFor } from "src/utils/test-utils";
import axios from "src/utils/axios";
import TaskCreatePage from "../TaskCreatePage";
import { EVAL_TASK_DATASET_SOURCE_URL } from "../datasetSourceApi";

const harness = vi.hoisted(() => ({
  navigate: vi.fn(),
  searchParams: new URLSearchParams(),
  draft: null,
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
    initialValues: harness.draft,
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
  default: function MockTaskConfigPanel({ control, getValues, setValue }) {
    const watched = useWatch({ control });
    const vals = { ...getValues(), ...watched };
    return (
      <div data-testid="mock-config-panel">
        <span data-testid="form-source-type">{vals.sourceType}</span>
        <span data-testid="form-dataset-id">{vals.datasetId}</span>
        <span data-testid="form-dataset-name">{vals.datasetName}</span>
        <span data-testid="form-dataset-version">{vals.datasetVersionId}</span>
        <span data-testid="form-row-ids">
          {Array.isArray(vals.rowIds) ? vals.rowIds.join(",") : ""}
        </span>
        <span data-testid="form-project">{vals.project}</span>
        <span data-testid="form-row-type">{vals.rowType}</span>
        <button
          type="button"
          data-testid="switch-to-dataset"
          onClick={() => {
            setValue("sourceType", "dataset", { shouldDirty: true });
            setValue("datasetId", DATASET_UUID, { shouldDirty: true });
            setValue("datasetName", "Support Golden Set", {
              shouldDirty: true,
            });
          }}
        >
          Switch to Dataset
        </button>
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
      </div>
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

const TASK_UUID = "11111111-1111-4111-8111-111111111111";
const DATASET_UUID = "22222222-2222-4222-8222-222222222222";
const VERSION_UUID = "33333333-3333-4333-8333-333333333333";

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

describe("TaskCreatePage dataset source prefill", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    harness.searchParams = new URLSearchParams();
    harness.draft = null;
  });

  it("opens a dataset source link as a live-trace task and never submits a dataset payload", async () => {
    harness.searchParams = new URLSearchParams({
      source: "dataset",
      datasetId: DATASET_UUID,
      datasetName: "Support Golden Set",
      datasetVersionId: VERSION_UUID,
      rowIds: "row-1,row-2,row-3",
      project: "proj-live-1",
      returnTo: `/dashboard/develop/${DATASET_UUID}`,
    });
    axios.post.mockResolvedValue({
      data: { status: true, result: { id: TASK_UUID } },
    });

    renderCreate();

    expect(screen.getByTestId("form-source-type")).toHaveTextContent("trace");
    expect(screen.getByTestId("form-dataset-id")).toBeEmptyDOMElement();
    expect(screen.getByTestId("form-dataset-name")).toBeEmptyDOMElement();
    expect(screen.getByTestId("form-dataset-version")).toBeEmptyDOMElement();
    expect(screen.getByTestId("form-row-ids")).toBeEmptyDOMElement();
    expect(screen.getByTestId("form-project")).toHaveTextContent("proj-live-1");

    const user = userEvent.setup();
    await user.click(screen.getByTestId("fill-name"));
    await user.click(screen.getByRole("button", { name: "Create task" }));

    await waitFor(() => expect(axios.post).toHaveBeenCalledTimes(1));
    const [url, payload] = axios.post.mock.calls[0];
    expect(url).toBe("/tracer/eval-task/");
    expect(payload).toMatchObject({
      name: "Dataset Eval Task",
      project: "proj-live-1",
      run_type: "historical",
    });
    expect(payload).not.toHaveProperty("dataset_id");
    expect(payload).not.toHaveProperty("row_ids");
    // Opened from the dataset (returnTo set): Create goes back there.
    expect(harness.navigate).toHaveBeenCalledWith(
      `/dashboard/develop/${DATASET_UUID}`,
    );
  });

  it("opens the live-trace form for a link that only names a dataset", () => {
    harness.searchParams = new URLSearchParams({ datasetId: DATASET_UUID });

    renderCreate();

    expect(screen.getByTestId("form-source-type")).toHaveTextContent("trace");
  });

  it("opens the live-trace form for a saved dataset draft", () => {
    harness.draft = {
      name: "Saved draft",
      sourceType: "dataset",
      datasetId: DATASET_UUID,
      project: "",
    };

    renderCreate();

    expect(screen.getByTestId("form-source-type")).toHaveTextContent("trace");
  });

  it("preserves existing live-trace prefill and submission behavior", async () => {
    harness.searchParams = new URLSearchParams({
      project: "proj-live-1",
      startDate: "2026-01-01",
      endDate: "2026-01-31",
    });
    axios.post.mockResolvedValue({
      data: { status: true, result: { id: TASK_UUID } },
    });

    renderCreate();

    expect(screen.getByTestId("form-source-type")).toHaveTextContent("trace");
    expect(screen.getByTestId("form-project")).toHaveTextContent("proj-live-1");
    expect(screen.getByTestId("form-row-type")).toHaveTextContent("spans");

    const user = userEvent.setup();
    await user.click(screen.getByTestId("fill-name"));
    await user.click(screen.getByRole("button", { name: "Create task" }));

    await waitFor(() => expect(axios.post).toHaveBeenCalledTimes(1));
    const [url, payload] = axios.post.mock.calls[0];
    expect(url).toBe("/tracer/eval-task/");
    expect(payload).toMatchObject({
      name: "Dataset Eval Task",
      project: "proj-live-1",
      row_type: "spans",
      run_type: "historical",
    });
    expect(payload).not.toHaveProperty("dataset_id");
  });

  it("clears stale trace-mode project and omits project from payload when switching from Trace mode to Dataset mode", async () => {
    harness.draft = {
      sourceType: "trace",
      project: "stale-proj",
      rowType: "spans",
    };
    axios.post.mockResolvedValue({
      data: { status: true, result: { id: TASK_UUID } },
    });

    renderCreate();

    expect(screen.getByTestId("form-source-type")).toHaveTextContent("trace");
    expect(screen.getByTestId("form-project")).toHaveTextContent("stale-proj");

    const user = userEvent.setup();
    await user.click(screen.getByTestId("switch-to-dataset"));

    await waitFor(() => {
      expect(screen.getByTestId("form-source-type")).toHaveTextContent(
        "dataset",
      );
      expect(screen.getByTestId("form-project")).toHaveTextContent("");
    });

    await user.click(screen.getByTestId("fill-name"));
    await user.click(screen.getByRole("button", { name: "Create task" }));

    await waitFor(() => expect(axios.post).toHaveBeenCalledTimes(1));
    const [url, payload] = axios.post.mock.calls[0];
    expect(url).toBe(EVAL_TASK_DATASET_SOURCE_URL);
    expect(payload).toMatchObject({
      name: "Dataset Eval Task",
      dataset_id: DATASET_UUID,
      dataset_name: "Support Golden Set",
      run_immediately: true,
    });
    expect(payload).not.toHaveProperty("project");
  });
});
