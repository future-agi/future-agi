import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, render, screen, waitFor } from "src/utils/test-utils";
import StartReviewDialog from "../StartReviewDialog";
import StartReviewButton from "../StartReviewButton";

const mocks = vi.hoisted(() => ({
  submit: vi.fn(),
  create: vi.fn(),
  status: vi.fn(),
  queues: [],
  capability: { modes: ["rubric"] },
  loading: false,
  generic: false,
  role: undefined,
}));
vi.mock("../resultReviewApi", () => ({
  useResultReviewCapabilities: () => ({
    data: mocks.capability,
    isLoading: mocks.loading,
  }),
  sendResultsToReview: mocks.submit,
}));
vi.mock("../reviewQueueApi", () => ({
  experimentReviewSupported: () => mocks.generic,
  createQueueQuiet: mocks.create,
  addQueueItemsQuiet: vi.fn(),
  setQueueStatusQuiet: mocks.status,
  refreshQueues: vi.fn(),
}));
vi.mock("src/api/develop/review", () => ({
  useExperimentReviewQueues: () => ({ data: mocks.queues }),
  useResultExampleIds: () => ({ data: { total: 1 } }),
  useResultSummary: () => ({ data: null }),
  fetchResultExampleIds: async () => ({ example_ids: ["example"] }),
  fetchNextReviewItemId: async () => "item",
}));
vi.mock("src/api/develop/runs", () => ({
  useDatasetRuns: () => ({
    data: { results: [{ run_id: "run", label: "#1", status: "Completed" }] },
  }),
}));
vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => ({ user: { id: "reviewer" }, role: mocks.role }),
}));
vi.mock("src/api/annotation-labels/annotation-labels", () => ({
  annotationLabelEndpoints: {},
  useAnnotationLabelsList: () => ({
    data: { results: [{ id: "quality", name: "Quality" }] },
  }),
}));
vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("src/sections/annotations/queues/components/label-picker", () => ({
  default: () => null,
}));
vi.mock("src/sections/annotations/queues/components/annotator-picker", () => ({
  default: () => null,
}));
vi.mock("../CorrectionsOption", () => ({ default: () => null }));
vi.mock("../OutsideReviewersSection", () => ({
  OutsideReviewersStart: () => null,
}));
vi.mock("../outsideInvites", () => ({ sendOutsideInvites: vi.fn() }));
vi.mock("src/sections/common/ux/toast", () => ({ default: vi.fn() }));

function mount(mode = "rubric") {
  const onClose = vi.fn();
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  render(
    <QueryClientProvider client={client}>
      <StartReviewDialog
        open
        datasetId="dataset"
        runB="run"
        mode={mode}
        onClose={onClose}
      />
    </QueryClientProvider>,
  );
  return onClose;
}

beforeEach(() => {
  vi.clearAllMocks();
  window.history.replaceState({}, "", "/");
  mocks.queues = [];
  mocks.loading = false;
  mocks.generic = false;
  mocks.role = undefined;
  mocks.capability = { modes: ["rubric"] };
  mocks.submit.mockResolvedValue({
    queue_id: "queue",
    name: "Quality review",
    added: 1,
  });
});

function mountButton(props = {}) {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  const element = () => (
    <QueryClientProvider client={client}>
      <StartReviewButton datasetId="dataset" runIds={["run"]} {...props} />
    </QueryClientProvider>
  );
  const view = render(element());
  return () => view.rerender(element());
}

describe("review entrypoint capabilities", () => {
  it("opens server-backed rubric reviews without generic metadata support", () => {
    mountButton();
    fireEvent.click(screen.getByRole("button", { name: "Review" }));
    expect(screen.queryByText("Pairwise…")).not.toBeInTheDocument();
    fireEvent.click(screen.getByText("Rubric…"));
    expect(screen.getByRole("dialog")).toBeInTheDocument();
  });

  it("preserves rubric deep-link intent while capabilities load", async () => {
    window.history.replaceState({}, "", "/?review=rubric&keep=1");
    mocks.capability = null;
    mocks.loading = true;
    const rerender = mountButton({ initialMode: "rubric" });
    expect(window.location.search).toContain("review=rubric");
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
    mocks.capability = { modes: ["rubric"] };
    mocks.loading = false;
    rerender();
    await waitFor(() => expect(screen.getByRole("dialog")).toBeInTheDocument());
    expect(window.location.search).toBe("?keep=1");
  });

  it("does not launch unsupported modes or discard other query parameters", () => {
    window.history.replaceState({}, "", "/?review=pairwise&keep=1");
    mountButton({ initialMode: "pairwise", runIds: ["run", "other"] });
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
    expect(window.location.search).toBe("?keep=1");
  });

  it("retains prototype pairwise and rubric entries without server capabilities", () => {
    mocks.generic = true;
    mocks.capability = null;
    mocks.loading = true;
    mountButton();
    fireEvent.click(screen.getByRole("button", { name: "Review" }));
    expect(screen.getByText("Pairwise…")).toBeInTheDocument();
    expect(screen.getByText("Rubric…")).toBeInTheDocument();
  });
});

describe("server-backed review dialog", () => {
  it("submits selected results atomically instead of creating a generic queue", async () => {
    const close = mount();
    fireEvent.change(screen.getByLabelText("Queue Name"), {
      target: { value: "Quality review" },
    });
    fireEvent.click(screen.getByRole("button", { name: "Add to queue" }));
    await waitFor(() => expect(close).toHaveBeenCalledOnce());
    expect(mocks.submit).toHaveBeenCalledWith("dataset", {
      name: "Quality review",
      mode: "rubric",
      run_id: "run",
      example_ids: ["example"],
      label_ids: ["quality"],
      instructions: "",
    });
    expect(mocks.create).not.toHaveBeenCalled();
  });
  it("resumes pending work without sending an empty result selection", async () => {
    mocks.queues = [
      {
        id: "existing",
        name: "Saved review",
        status: "paused",
        item_count: 2,
        completed_count: 0,
        labels: [{ id: "binding", label_id: "quality" }],
        metadata: {
          kind: "experiment_review",
          mode: "rubric",
          dataset_id: "dataset",
          run_id: "run",
        },
      },
    ];
    const close = mount();
    fireEvent.click(screen.getByRole("button", { name: "Add to queue" }));
    await waitFor(() => expect(close).toHaveBeenCalledOnce());
    expect(mocks.status).toHaveBeenCalledWith("existing", "active");
    expect(mocks.submit).not.toHaveBeenCalled();
    expect(mocks.create).not.toHaveBeenCalled();
  });
  it("keeps pairwise disabled without advertising unimplemented support", () => {
    mount("pairwise");
    expect(
      screen.getByRole("button", { name: "Start reviewing" }),
    ).toBeDisabled();
    expect(
      screen.getByText(
        "This server supports rubric review. Choose Rubric to review a run.",
      ),
    ).toBeInTheDocument();
  });
  it("does not enable reviews until the server confirms provenance support", () => {
    mocks.capability = null;
    mount();
    expect(screen.getByRole("button", { name: "Add to queue" })).toBeDisabled();
    expect(mocks.submit).not.toHaveBeenCalled();
  });
});

describe("the review dialog by role", () => {
  const REASON =
    "Viewers can't start a review or add rows to one. Ask a workspace admin for Member access.";
  const queue = (status) => ({
    id: "existing",
    name: "Saved review",
    status,
    item_count: 2,
    completed_count: 0,
    labels: [{ id: "binding", label_id: "quality" }],
    metadata: {
      kind: "experiment_review",
      mode: "rubric",
      dataset_id: "dataset",
      run_id: "run",
    },
  });
  const start = () => screen.getByRole("button", { name: "Start reviewing" });

  it.each(["workspace_viewer", "Viewer"])(
    "keeps a new review off for %s, with the reason",
    (role) => {
      mocks.role = role;
      mount();
      expect(start()).toBeDisabled();
      expect(
        screen.getByRole("button", { name: "Add to queue" }),
      ).toBeDisabled();
      expect(screen.getByText(REASON)).toBeInTheDocument();
    },
  );

  it("keeps reopening a paused queue off for a Viewer", () => {
    mocks.role = "workspace_viewer";
    mocks.queues = [queue("paused")];
    mount();
    expect(start()).toBeDisabled();
    expect(screen.getByText(REASON)).toBeInTheDocument();
  });

  it("lets a Viewer review the rows waiting in an active queue, without a write", async () => {
    mocks.role = "workspace_viewer";
    mocks.queues = [queue("active")];
    const close = mount();
    expect(screen.queryByText(REASON)).not.toBeInTheDocument();
    fireEvent.click(start());
    await waitFor(() => expect(close).toHaveBeenCalledOnce());
    expect(mocks.status).not.toHaveBeenCalled();
    expect(mocks.submit).not.toHaveBeenCalled();
    expect(mocks.create).not.toHaveBeenCalled();
  });

  it.each(["workspace_member", "Member"])("lets %s start one", async (role) => {
    mocks.role = role;
    const close = mount();
    expect(screen.queryByText(REASON)).not.toBeInTheDocument();
    fireEvent.change(screen.getByLabelText("Queue Name"), {
      target: { value: "Quality review" },
    });
    fireEvent.click(start());
    await waitFor(() => expect(close).toHaveBeenCalledOnce());
    expect(mocks.submit).toHaveBeenCalledTimes(1);
  });
});
