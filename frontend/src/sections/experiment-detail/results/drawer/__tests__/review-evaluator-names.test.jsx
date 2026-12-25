// The Review tab names the evaluators of a row as the Compare tab does. The
// server keys a run's scores by evaluator id (results_grid.result_cell) and
// names them in the summary's `metrics` (results_catalog metric defs).
import React from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { describe, expect, it, vi } from "vitest";
import { renderWithRouter, screen } from "src/utils/test-utils";

vi.mock("src/utils/axios", async (original) => ({
  ...(await original()),
  default: { get: vi.fn(() => new Promise(() => {})), post: vi.fn() },
}));
vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => ({ user: { id: "user-1" }, role: "Member" }),
}));
vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("src/sections/common/ValueViewer/ValueViewer", () => ({
  default: () => null,
}));
vi.mock("src/sections/common/ValueViewer/useValueViewMode", () => ({
  default: () => ["text"],
}));
vi.mock("src/sections/common/Runs/runColors", () => ({
  useRunColors: () => ({}),
}));
vi.mock("src/sections/common/Collab/RunCommentsSection", () => ({
  default: () => null,
}));
vi.mock("src/api/annotation-labels/annotation-labels", () => ({
  useAnnotationLabelsList: () => ({ data: { results: [] }, isLoading: false }),
}));
vi.mock("src/api/develop/review", async (original) => ({
  ...(await original()),
  useReviewQueueFor: () => ({ queue: null }),
}));

import ReviewTab from "../ReviewTab";

const JUDGE = "5897c8a3-df82-461e-a285-ffb58ce934d4";
const SHORT = "cde8fc92-5e88-47cd-9897-8177a5afd22d";
const GONE = "1de8fc92-5e88-47cd-9897-8177a5afd22d";
const RUNS = [
  { run_id: "e7010d3d-28f6-58ec-95b5-dad30c662ef2", label: "#3" },
  { run_id: "841ae4ce-ee85-5dbb-8ea1-e3351087654e", label: "#4" },
];
const score = (value, extra) => ({
  value,
  n: 1,
  status: "assessed",
  rule: "assessed_trial_mean",
  total_trials: 1,
  error_trials: 0,
  trials: [value === 1],
  ...extra,
});
const result = (scores) => ({ status: "completed", output: "echo", scores });
const metric = (key, name, output_type) => ({
  key,
  name,
  output_type,
  choice_scores: null,
  higher_is_better: true,
});
const SUMMARY = {
  metrics: [
    metric(JUDGE, "Judge", "pass_fail"),
    metric(SHORT, "Short answer", "score"),
  ],
};

const show = (first, second, summary = SUMMARY) =>
  renderWithRouter(
    <QueryClientProvider client={new QueryClient()}>
      <ReviewTab
        datasetId="dataset-1"
        row={{
          example_id: "ex-1",
          results: {
            [RUNS[0].run_id]: result(first),
            [RUNS[1].run_id]: result(second),
          },
        }}
        runs={RUNS}
        baselineId={RUNS[0].run_id}
        focusedRunId={RUNS[1].run_id}
        summary={summary}
      />
    </QueryClientProvider>,
    { route: "/?row=ex-1" },
  );

describe("The scores on the Review tab", () => {
  it("carry the evaluators' names and values, never their ids", () => {
    const { container } = show(
      { [JUDGE]: score(1), [SHORT]: score(0.25) },
      { [JUDGE]: score(0), [SHORT]: score(1) },
    );
    expect(screen.getByText("Judge · Pass")).toBeInTheDocument();
    expect(screen.getByText("Judge · Fail")).toBeInTheDocument();
    expect(screen.getByText("Short answer · 0.25")).toBeInTheDocument();
    expect(container.textContent.toLowerCase()).not.toMatch(/5897c8a3|cde8fc/);
  });

  it("leave out an id no evaluator names", () => {
    const { container } = show(
      { [JUDGE]: score(1), [GONE]: score(1) },
      { [GONE]: score(0) },
    );
    expect(screen.getByText("Judge · Pass")).toBeInTheDocument();
    expect(container.textContent.toLowerCase()).not.toContain("1de8fc92");
  });

  it("keep the words of a key that is a name", () => {
    show(
      { "eval:task_completion": { value: 1, display: "Pass" } },
      {},
      undefined,
    );
    expect(screen.getByText("Task completion · Pass")).toBeInTheDocument();
  });
});
