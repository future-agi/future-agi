import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, render, screen } from "src/utils/test-utils";
import StartReviewButton from "src/sections/develop-detail/Review/StartReviewButton";
import { experimentReviewSupported } from "src/sections/develop-detail/Review/reviewQueueApi";

// The queue list as the server sends it: a queue says which runs it reviews in
// `review` (futureagi/model_hub/tests/test_experiment_review_items.py).
const { get } = vi.hoisted(() => ({ get: vi.fn() }));
vi.mock("src/utils/axios", async () => {
  const actual = await vi.importActual("src/utils/axios");
  return { ...actual, default: { get, post: vi.fn() } };
});
vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("src/sections/develop-detail/Review/StartReviewDialog", () => ({
  default: () => null,
}));
vi.mock("src/auth/hooks/use-auth-context", () => {
  const auth = { user: { id: "00000000-0000-4000-8000-0000000000aa" } };
  return { useAuthContext: () => auth, useSafeAuthContext: () => auth };
});

const DATASET = "00000000-0000-4000-8000-000000000001";
const A = "00000000-0000-4000-8000-00000000000a";
const B = "00000000-0000-4000-8000-00000000000b";
const member = (over = {}) => ({
  id: "00000000-0000-4000-8000-000000000005",
  user_id: "00000000-0000-4000-8000-0000000000aa",
  name: "Maya Chen",
  email: "maya@example.com",
  role: "manager",
  roles: ["manager", "reviewer", "annotator"],
  ...over,
});
const queue = (over = {}) => ({
  id: "00000000-0000-4000-8000-000000000002",
  name: "Quality review",
  mode: "standard",
  status: "active",
  dataset: DATASET,
  labels: [
    {
      id: "00000000-0000-4000-8000-000000000003",
      label_id: "00000000-0000-4000-8000-000000000004",
      name: "Overall preference",
      type: "categorical",
      required: true,
      order: 0,
    },
  ],
  annotators: [member()],
  // An admin has every role on every queue, also on one of another person.
  viewer_role: "manager",
  viewer_roles: ["manager", "reviewer", "annotator"],
  item_count: 3,
  completed_count: 1,
  review: {
    kind: "experiment_review",
    mode: "pairwise",
    dataset_id: DATASET,
    run_id: A,
    run_a: A,
    run_b: B,
    blind: true,
  },
  created_at: "2026-12-24T10:00:00Z",
  ...over,
});

let queues;
beforeEach(() => {
  get.mockReset();
  get.mockImplementation(async (url) =>
    url.includes("result-reviews")
      ? { data: { result: { modes: ["rubric", "pairwise"] } } }
      : { data: { count: queues.length, results: queues } },
  );
});

async function openMenu() {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  render(
    <QueryClientProvider client={client}>
      <StartReviewButton datasetId={DATASET} runIds={[A, B]} baselineId={A} />
    </QueryClientProvider>,
  );
  fireEvent.click(screen.getByRole("button", { name: "Review" }));
  expect(await screen.findByText("Pairwise…")).toBeInTheDocument();
}

describe("the review queues of a dataset, as the server lists them", () => {
  it("offers to continue the review of the runs in view", async () => {
    queues = [queue({ review: null, name: "Plain queue" }), queue()];
    await openMenu();
    expect(await screen.findByText("Continue my review")).toBeInTheDocument();
    expect(screen.getByText("Quality review · 2 left")).toBeInTheDocument();
  });

  it("offers nothing to continue for the review of another dataset", async () => {
    const { review } = queue();
    queues = [
      queue({ review: { ...review, dataset_id: "another" } }),
      queue({ review: null }),
    ];
    await openMenu();
    expect(screen.queryByText("Continue my review")).not.toBeInTheDocument();
  });

  it("offers the viewer's own review, not a newer one others work on", async () => {
    const other = { user_id: "00000000-0000-4000-8000-0000000000bb" };
    queues = [
      queue({
        name: "Review of a teammate",
        annotators: [member(other)],
        created_at: "2026-12-24T12:00:00Z",
      }),
      // The viewer is on it, but its rows go to annotators only.
      queue({
        name: "Managed review",
        annotators: [member({ roles: ["manager"] }), member(other)],
        created_at: "2026-12-24T11:00:00Z",
      }),
      queue({ name: "Own review" }),
    ];
    await openMenu();
    expect(await screen.findByText("Own review · 2 left")).toBeInTheDocument();
    expect(screen.getAllByText("Continue my review")).toHaveLength(1);
  });

  it("still starts reviews through the route that stores the answers", () => {
    expect(experimentReviewSupported(false)).toBe(false);
  });
});
