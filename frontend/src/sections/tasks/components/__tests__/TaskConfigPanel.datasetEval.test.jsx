import React from "react";
import PropTypes from "prop-types";
import { useForm } from "react-hook-form";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen, waitFor } from "src/utils/test-utils";
import TaskConfigPanel from "../TaskConfigPanel";

const mocks = vi.hoisted(() => ({
  get: vi.fn(),
  post: vi.fn(),
  patch: vi.fn(),
  enqueueSnackbar: vi.fn(),
}));

vi.mock("src/utils/axios", () => ({
  readQuery: mocks.get,
  default: { get: mocks.get, post: mocks.post, patch: mocks.patch },
  endpoints: {
    project: {
      createEvalTaskConfig: () => "/tracer/custom-eval-config/",
      updateEvalTaskConfig: (id) => `/tracer/custom-eval-config/${id}/`,
      getProjectById: (id) => `/projects/${id}`,
      listProjects: () => "/projects/",
    },
  },
}));

vi.mock("src/api/project/project-detail", () => ({
  useGetProjectDetails: () => ({ data: { source: "sdk" }, isSuccess: true }),
}));
vi.mock("src/hooks/useCapabilities", async (original) => ({
  ...(await original()),
  useFeatureAllowed: () => ({ allowed: true, isLoading: false }),
  useFeatureLocked: () => ({ locked: false, isLoading: false }),
  useCapabilities: () => ({ data: undefined, isLoading: false }),
}));
vi.mock("src/hooks/useDeploymentMode", () => ({
  useDeploymentMode: () => ({
    mode: "cloud",
    isCloud: true,
    isOSS: false,
    isEE: false,
  }),
}));
vi.mock("src/utils/Mixpanel", () => ({
  Events: {},
  PropertyName: {},
  trackEvent: vi.fn(),
}));
vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("src/components/snackbar", () => ({
  enqueueSnackbar: mocks.enqueueSnackbar,
}));
vi.mock("src/components/ModalWrapper/ModalWrapper", () => ({
  default: () => null,
}));
vi.mock("../TaskFilterBar", () => ({
  default: ({ toolbarStart }) => toolbarStart || null,
}));
vi.mock("../TaskSchedulingSection", () => ({ default: () => null }));
vi.mock("../task_sampling_section", () => ({ default: () => null }));
vi.mock("src/sections/common/EvalPicker", () => ({
  serializeEvalConfig: (value) => value,
  EvalPickerDrawer: ({ open, onEvalAdded }) =>
    open ? (
      <button
        type="button"
        onClick={() =>
          onEvalAdded({
            name: "Toxicity",
            template_id: "tpl-1",
            config: { threshold: 0.5 },
            mapping: { input: "prompt", output: "response" },
          })
        }
      >
        Save dataset eval
      </button>
    ) : null,
}));

function DatasetPanelHarness({
  sourceType,
  project = "",
  datasetId = "",
  mode = "create",
  readOnly = false,
  evalsDetails = [],
}) {
  const form = useForm({
    defaultValues: {
      name: "Dataset Task",
      sourceType,
      project,
      datasetId,
      rowType: "spans",
      filters: [],
      evalsDetails,
      samplingRate: 100,
      runType: "historical",
    },
  });
  return (
    <TaskConfigPanel
      mode={mode}
      control={form.control}
      getValues={form.getValues}
      setValue={form.setValue}
      readOnly={readOnly}
    />
  );
}

DatasetPanelHarness.propTypes = {
  sourceType: PropTypes.string.isRequired,
  project: PropTypes.string,
  datasetId: PropTypes.string,
  mode: PropTypes.string,
  readOnly: PropTypes.bool,
  evalsDetails: PropTypes.array,
};

describe("TaskConfigPanel dataset-mode evaluation creation", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    mocks.get.mockResolvedValue({ data: { result: [] } });
    mocks.post.mockResolvedValue({
      data: { result: { id: "cfg-1", name: "Toxicity (2)" } },
    });
  });

  it("posts source_type=dataset without project and stores server-returned name", async () => {
    const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    render(
      <QueryClientProvider client={qc}>
        <DatasetPanelHarness sourceType="dataset" project="" datasetId="ds-1" />
      </QueryClientProvider>,
    );

    fireEvent.click(screen.getByRole("button", { name: /add evaluation/i }));
    fireEvent.click(await screen.findByRole("button", { name: "Save dataset eval" }));

    await waitFor(() => {
      expect(mocks.post).toHaveBeenCalledTimes(1);
    });
    const [url, payload] = mocks.post.mock.calls[0];
    expect(url).toBe("/tracer/custom-eval-config/");
    expect(payload.source_type).toBe("dataset");
    expect(payload).not.toHaveProperty("project");
    expect(await screen.findByText("Toxicity (2)")).toBeInTheDocument();
    expect(mocks.enqueueSnackbar).not.toHaveBeenCalled();
  });

  it("still posts project in trace mode without source_type", async () => {
    const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    render(
      <QueryClientProvider client={qc}>
        <DatasetPanelHarness sourceType="trace" project="proj-1" />
      </QueryClientProvider>,
    );

    fireEvent.click(screen.getByRole("button", { name: /add evaluation/i }));
    fireEvent.click(await screen.findByRole("button", { name: "Save dataset eval" }));

    await waitFor(() => {
      expect(mocks.post).toHaveBeenCalledTimes(1);
    });
    const [, payload] = mocks.post.mock.calls[0];
    expect(payload.project).toBe("proj-1");
    expect(payload).not.toHaveProperty("source_type");
  });

  it("shows a saved dataset task read-only: dataset source, no project, no edits", async () => {
    const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    render(
      <QueryClientProvider client={qc}>
        <DatasetPanelHarness
          sourceType="dataset"
          project="proj-1"
          datasetId="ds-1"
          mode="edit"
          readOnly
          evalsDetails={[{ id: "cfg-1", name: "Toxicity" }]}
        />
      </QueryClientProvider>,
    );

    expect(await screen.findByText("Toxicity")).toBeInTheDocument();
    expect(screen.queryByLabelText("Project")).not.toBeInTheDocument();
    expect(screen.queryByText("Run evaluations on")).not.toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: /add evaluation/i }),
    ).not.toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: /remove evaluation/i }),
    ).not.toBeInTheDocument();
    // Run condition and webhook are saved through the trace update path, which
    // would drop the dataset scope.
    expect(screen.queryByText("Run condition")).not.toBeInTheDocument();
    expect(
      screen.queryByText("Result webhook (optional)"),
    ).not.toBeInTheDocument();
  });

  it("keeps run condition, webhook and evaluation edits on a saved trace task", async () => {
    const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    render(
      <QueryClientProvider client={qc}>
        <DatasetPanelHarness
          sourceType="trace"
          project="proj-1"
          mode="edit"
          evalsDetails={[{ id: "cfg-1", name: "Toxicity" }]}
        />
      </QueryClientProvider>,
    );

    expect(await screen.findByText("Toxicity")).toBeInTheDocument();
    expect(screen.getByText("Run condition")).toBeInTheDocument();
    expect(screen.getByText("Result webhook (optional)")).toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: /add evaluation/i }),
    ).toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: /remove evaluation/i }),
    ).toBeInTheDocument();
  });
});
