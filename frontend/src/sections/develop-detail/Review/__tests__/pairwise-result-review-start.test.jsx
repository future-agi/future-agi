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
  post: vi.fn(),
  queues: [],
  labels: [],
  capability: { modes: ["rubric", "pairwise"] },
}));
vi.mock("../resultReviewApi", () => ({
  useResultReviewCapabilities: () => ({
    data: mocks.capability,
    isLoading: false,
  }),
  sendResultsToReview: mocks.submit,
}));
vi.mock("../reviewQueueApi", () => ({
  experimentReviewSupported: () => false,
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
    data: {
      results: [
        { run_id: "run-a", label: "#1", status: "Completed" },
        { run_id: "run-b", label: "#2", status: "Completed" },
      ],
    },
  }),
}));
vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => ({ user: { id: "reviewer" } }),
}));
vi.mock("src/utils/axios", () => ({
  default: { post: mocks.post, get: vi.fn() },
  endpoints: {},
}));
vi.mock("src/api/annotation-labels/annotation-labels", () => ({
  annotationLabelEndpoints: { create: "/labels/" },
  useAnnotationLabelsList: () => ({ data: { results: mocks.labels } }),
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

const PAIR_LABEL = {
  id: "preference",
  name: "Overall preference",
  settings: { kind: "pairwise" },
};

function mount() {
  const onClose = vi.fn();
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  render(
    <QueryClientProvider client={client}>
      <StartReviewDialog
        open
        datasetId="dataset"
        runA="run-a"
        runB="run-b"
        mode="pairwise"
        onClose={onClose}
      />
    </QueryClientProvider>,
  );
  return onClose;
}

beforeEach(() => {
  vi.clearAllMocks();
  mocks.queues = [];
  mocks.labels = [PAIR_LABEL];
  mocks.capability = { modes: ["rubric", "pairwise"] };
  mocks.submit.mockResolvedValue({
    queue_id: "queue",
    name: "Pair review",
    added: 1,
  });
});

describe("pairwise review on a server that stores result reviews", () => {
  it("offers Pairwise in the Review menu", () => {
    const client = new QueryClient();
    render(
      <QueryClientProvider client={client}>
        <StartReviewButton
          datasetId="dataset"
          runIds={["run-a", "run-b"]}
          baselineId="run-a"
        />
      </QueryClientProvider>,
    );
    fireEvent.click(screen.getByRole("button", { name: "Review" }));
    fireEvent.click(screen.getByText("Pairwise…"));
    expect(screen.getByRole("dialog")).toBeInTheDocument();
  });

  it("sends both runs, blind, with the preference label", async () => {
    const close = mount();
    fireEvent.change(screen.getByLabelText("Queue Name"), {
      target: { value: "Pair review" },
    });
    fireEvent.click(screen.getByRole("button", { name: "Add to queue" }));
    await waitFor(() => expect(close).toHaveBeenCalledOnce());
    expect(mocks.submit).toHaveBeenCalledWith("dataset", {
      name: "Pair review",
      mode: "pairwise",
      run_id: "run-a",
      run_b_id: "run-b",
      blind: true,
      example_ids: ["example"],
      label_ids: ["preference"],
      instructions: "",
    });
    expect(mocks.create).not.toHaveBeenCalled();
  });

  it("creates the preference label when the workspace has none", async () => {
    mocks.labels = [];
    mocks.post.mockResolvedValue({ data: { result: { id: "made" } } });
    const close = mount();
    fireEvent.change(screen.getByLabelText("Queue Name"), {
      target: { value: "Pair review" },
    });
    fireEvent.click(screen.getByRole("button", { name: "Add to queue" }));
    await waitFor(() => expect(close).toHaveBeenCalledOnce());
    expect(mocks.post).toHaveBeenCalledOnce();
    expect(mocks.post.mock.calls[0][1].settings.kind).toBe("pairwise");
    expect(mocks.submit.mock.calls[0][1].label_ids).toEqual(["made"]);
  });

  it("adds to an existing queue in the queue's own run order", async () => {
    mocks.queues = [
      {
        id: "existing",
        name: "Saved pair review",
        status: "active",
        item_count: 2,
        completed_count: 2,
        labels: [{ id: "binding", label_id: "preference" }],
        metadata: {
          kind: "experiment_review",
          mode: "pairwise",
          dataset_id: "dataset",
          run_a: "run-b",
          run_b: "run-a",
          blind: true,
        },
      },
    ];
    const close = mount();
    fireEvent.click(screen.getByRole("button", { name: "Add to queue" }));
    await waitFor(() => expect(close).toHaveBeenCalledOnce());
    const body = mocks.submit.mock.calls[0][1];
    expect(body).toMatchObject({
      mode: "pairwise",
      run_id: "run-b",
      run_b_id: "run-a",
      blind: true,
      queue_id: "existing",
      label_ids: ["preference"],
    });
  });

  it("adds to an open queue as open: the server refuses the other choice", async () => {
    mocks.queues = [
      {
        id: "existing",
        name: "Open pair review",
        status: "active",
        item_count: 2,
        completed_count: 2,
        labels: [{ id: "binding", label_id: "preference" }],
        metadata: {
          kind: "experiment_review",
          mode: "pairwise",
          dataset_id: "dataset",
          run_id: "run-a",
          run_a: "run-a",
          run_b: "run-b",
          blind: false,
        },
      },
    ];
    const close = mount();
    const blind = screen.getByRole("checkbox", { name: /Blind review/ });
    expect(blind).not.toBeChecked();
    expect(blind).toBeDisabled();
    fireEvent.click(screen.getByRole("button", { name: "Add to queue" }));
    await waitFor(() => expect(close).toHaveBeenCalledOnce());
    expect(mocks.submit.mock.calls[0][1].blind).toBe(false);
  });

  it("offers no links for people outside the workspace", () => {
    mount();
    expect(screen.getByRole("dialog")).not.toHaveTextContent(/outside/i);
  });
});
