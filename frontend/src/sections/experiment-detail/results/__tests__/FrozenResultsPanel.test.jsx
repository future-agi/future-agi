// @vitest-environment jsdom
// E753-6: Frozen Experiment Results Snapshot View & Regression Diff Comparison.
// Proves freeze creation, immutable SHA badge display, regression diff summary
// & per-metric deltas, and the 1-click "Regressions only" filter toggle.
import React from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "@testing-library/react";

const api = vi.hoisted(() => ({
  get: vi.fn(),
  post: vi.fn(),
}));

vi.mock("src/utils/axios", () => ({
  default: {
    get: (...args) => api.get(...args),
    post: (...args) => api.post(...args),
  },
}));
vi.mock("src/components/iconify", () => ({ default: () => null }));

import FrozenResultsPanel from "../FrozenResultsPanel";
import { serializeResultsRowsForFreeze } from "src/api/develop/frozen-results";

const EXP_ID = "11111111-1111-4111-8111-111111111111";
const RUN_BASE = "22222222-2222-4222-8222-222222222222";
const RUN_CAND = "33333333-3333-4333-8333-333333333333";
const SNAP_ID = "frz_abcdef1234567890";
const DIGEST =
  "a1b2c3d4e5f60718293a4b5c6d7e8f90a1b2c3d4e5f60718293a4b5c6d7e8f90";

const SAMPLE_SNAPSHOT = {
  snapshot_id: SNAP_ID,
  experiment_id: EXP_ID,
  run_id: RUN_BASE,
  dataset_version_id: "44444444-4444-4444-8444-444444444444",
  label: "Release v1 baseline",
  frozen: true,
  created_at: "2026-12-01T09:00:00Z",
  created_by: "Maya Chen",
  digest_sha256: DIGEST,
  short_sha: DIGEST.slice(0, 12),
  row_count: 3,
  metrics: {
    accuracy: {
      key: "accuracy",
      label: "Accuracy",
      score: 0.85,
      pass_rate: 0.67,
      direction: "higher",
      count: 3,
    },
    faithfulness: {
      key: "faithfulness",
      label: "Faithfulness",
      score: 0.8,
      pass_rate: 1.0,
      direction: "higher",
      count: 3,
    },
    format: {
      key: "format",
      label: "Format",
      score: 0.9,
      pass_rate: 1.0,
      direction: "higher",
      count: 3,
    },
  },
  rows: [
    {
      example_id: "ex-1",
      status: "completed",
      scores: {
        accuracy: { value: 0.9, passed: true, status: "assessed" },
        faithfulness: { value: 0.8, passed: true, status: "assessed" },
      },
    },
    {
      example_id: "ex-2",
      status: "completed",
      scores: {
        accuracy: { value: 0.6, passed: false, status: "assessed" },
        faithfulness: { value: 0.8, passed: true, status: "assessed" },
      },
    },
    {
      example_id: "ex-3",
      status: "completed",
      scores: {
        accuracy: { value: 0.95, passed: true, status: "assessed" },
        faithfulness: { value: 0.8, passed: true, status: "assessed" },
      },
    },
  ],
};

const SAMPLE_DIFF = {
  snapshot_id: SNAP_ID,
  snapshot_label: "Release v1 baseline",
  snapshot_digest: DIGEST,
  frozen: true,
  summary: {
    snapshot_id: SNAP_ID,
    snapshot_digest: DIGEST,
    noise_threshold: 0.01,
    total_rows: 3,
    regressed_count: 1,
    improved_count: 1,
    unchanged_count: 1,
    added_count: 0,
    removed_count: 0,
    net_delta_by_metric: {
      accuracy: -0.08,
      faithfulness: 0.09,
      format: 0.004,
    },
  },
  metric_deltas: [
    {
      metric_key: "accuracy",
      label: "Accuracy",
      direction: "higher",
      baseline: 0.85,
      candidate: 0.77,
      delta: -0.08,
      status: "regressed",
    },
    {
      metric_key: "faithfulness",
      label: "Faithfulness",
      direction: "higher",
      baseline: 0.8,
      candidate: 0.89,
      delta: 0.09,
      status: "improved",
    },
    {
      metric_key: "format",
      label: "Format",
      direction: "higher",
      baseline: 0.9,
      candidate: 0.904,
      delta: 0.004,
      status: "within_noise",
    },
  ],
  row_diffs: [
    {
      example_id: "ex-1",
      baseline_status: "completed",
      candidate_status: "completed",
      baseline_scores: {
        accuracy: { value: 0.9, passed: true, status: "assessed" },
      },
      candidate_scores: {
        accuracy: { value: 0.42, passed: false, status: "assessed" },
      },
      score_deltas: { accuracy: -0.48 },
      metric_statuses: { accuracy: "regressed" },
      delta: -0.48,
      regression_status: "regressed",
    },
    {
      example_id: "ex-2",
      baseline_status: "completed",
      candidate_status: "completed",
      baseline_scores: {
        accuracy: { value: 0.6, passed: false, status: "assessed" },
      },
      candidate_scores: {
        accuracy: { value: 0.92, passed: true, status: "assessed" },
      },
      score_deltas: { accuracy: 0.32 },
      metric_statuses: { accuracy: "improved" },
      delta: 0.32,
      regression_status: "improved",
    },
    {
      example_id: "ex-3",
      baseline_status: "completed",
      candidate_status: "completed",
      baseline_scores: {
        accuracy: { value: 0.95, passed: true, status: "assessed" },
      },
      candidate_scores: {
        accuracy: { value: 0.953, passed: true, status: "assessed" },
      },
      score_deltas: { accuracy: 0.003 },
      metric_statuses: { accuracy: "within_noise" },
      delta: 0.003,
      regression_status: "unchanged",
    },
  ],
};

const RUNS = [
  { run_id: RUN_BASE, label: "#1 Baseline" },
  { run_id: RUN_CAND, label: "#2 Candidate" },
];

let client;
let storedSnapshots;

const renderPanel = (props = {}) =>
  render(
    <QueryClientProvider client={client}>
      <FrozenResultsPanel
        experimentId={EXP_ID}
        runs={RUNS}
        activeRunId={RUN_BASE}
        {...props}
      />
    </QueryClientProvider>,
  );

beforeEach(() => {
  storedSnapshots = [];
  api.get.mockReset().mockImplementation((url, config = {}) => {
    if (url === `/model-hub/experiments/v2/${EXP_ID}/frozen-results/`) {
      return Promise.resolve({
        data: {
          status: true,
          result: { experiment_id: EXP_ID, snapshots: [...storedSnapshots] },
        },
      });
    }
    if (
      url === `/model-hub/experiments/v2/${EXP_ID}/frozen-results/${SNAP_ID}/`
    ) {
      const compareRunId = config?.params?.compare_run_id ?? null;
      return Promise.resolve({
        data: {
          status: true,
          result: {
            snapshot: SAMPLE_SNAPSHOT,
            compare_run_id: compareRunId,
            diff: compareRunId === RUN_CAND ? SAMPLE_DIFF : null,
          },
        },
      });
    }
    throw new Error(`Unexpected GET: ${url}`);
  });
  api.post.mockReset().mockImplementation((url, body) => {
    if (url === `/model-hub/experiments/v2/${EXP_ID}/frozen-results/`) {
      const created = {
        ...SAMPLE_SNAPSHOT,
        label: body?.label || SAMPLE_SNAPSHOT.label,
        run_id: body?.run_id || RUN_BASE,
      };
      storedSnapshots = [created, ...storedSnapshots];
      return Promise.resolve({ data: { status: true, result: created } });
    }
    throw new Error(`Unexpected POST: ${url}`);
  });
  client = new QueryClient({
    defaultOptions: {
      queries: { retry: false, gcTime: 0 },
      mutations: { retry: false },
    },
  });
});

afterEach(() => {
  cleanup();
  client.clear();
});

describe("E753-6 FrozenResultsPanel", () => {
  it("freezes a snapshot with an optional label and renders the immutable SHA badge", async () => {
    renderPanel();

    expect(await screen.findByText(/No frozen snapshots yet/i)).toBeVisible();

    const labelInput = screen.getByLabelText(/Snapshot label/i);
    fireEvent.change(labelInput, { target: { value: "Release v1 baseline" } });
    fireEvent.click(screen.getByRole("button", { name: /Freeze snapshot/i }));

    await waitFor(() => expect(api.post).toHaveBeenCalledTimes(1));
    expect(api.post).toHaveBeenCalledWith(
      `/model-hub/experiments/v2/${EXP_ID}/frozen-results/`,
      expect.objectContaining({
        run_id: RUN_BASE,
        label: "Release v1 baseline",
      }),
    );

    const badge = await screen.findByTestId("frozen-immutable-badge");
    expect(badge).toHaveTextContent(`Frozen · ${DIGEST.slice(0, 12)}`);
    expect(badge).toHaveTextContent(/2026-12-01/);
  });

  it("freezes a run by its id alone, without the live rows or metrics", async () => {
    renderPanel({
      liveRows: [
        {
          example_id: "ex-10",
          results: { [RUN_BASE]: { status: "completed", scores: {} } },
        },
      ],
      liveMetrics: { accuracy: { score: 0.9 } },
    });

    expect(await screen.findByText(/No frozen snapshots yet/i)).toBeVisible();
    fireEvent.click(screen.getByRole("button", { name: /Freeze snapshot/i }));

    await waitFor(() => expect(api.post).toHaveBeenCalledTimes(1));
    const [, body] = api.post.mock.calls[0];
    expect(body.run_id).toBe(RUN_BASE);
    expect(body).not.toHaveProperty("rows");
    expect(body).not.toHaveProperty("metrics");
  });

  it("displays regression diff summary, per-metric delta chips, and toggles Regressions only", async () => {
    storedSnapshots = [SAMPLE_SNAPSHOT];
    renderPanel();

    // Immutable badge shows for the selected frozen snapshot
    expect(
      await screen.findByTestId("frozen-immutable-badge"),
    ).toHaveTextContent(`Frozen · ${DIGEST.slice(0, 12)}`);

    // Select candidate run to compare against the frozen snapshot
    const compareSelect = screen.getByLabelText(/Compare against run/i);
    fireEvent.change(compareSelect, { target: { value: RUN_CAND } });

    await waitFor(() =>
      expect(api.get).toHaveBeenCalledWith(
        `/model-hub/experiments/v2/${EXP_ID}/frozen-results/${SNAP_ID}/`,
        expect.objectContaining({
          params: expect.objectContaining({ compare_run_id: RUN_CAND }),
        }),
      ),
    );

    // Summary counts
    expect(await screen.findByTestId("summary-regressed")).toHaveTextContent(
      /Regressed.*1/i,
    );
    expect(screen.getByTestId("summary-improved")).toHaveTextContent(
      /Improved.*1/i,
    );
    expect(screen.getByTestId("summary-unchanged")).toHaveTextContent(
      /Unchanged.*1/i,
    );

    // Per-metric delta chips (regressed, improved, within_noise)
    const accChip = screen.getByTestId("metric-delta-accuracy");
    expect(accChip).toHaveAttribute("data-status", "regressed");
    expect(accChip).toHaveTextContent(/-0\.08/);

    const faithChip = screen.getByTestId("metric-delta-faithfulness");
    expect(faithChip).toHaveAttribute("data-status", "improved");
    expect(faithChip).toHaveTextContent(/\+0\.09/);

    const fmtChip = screen.getByTestId("metric-delta-format");
    expect(fmtChip).toHaveAttribute("data-status", "within_noise");

    // All 3 rows visible initially in the side-by-side comparison table
    const table = screen.getByTestId("regression-diff-table");
    expect(within(table).getByTestId("diff-row-ex-1")).toBeVisible();
    expect(within(table).getByTestId("diff-row-ex-2")).toBeVisible();
    expect(within(table).getByTestId("diff-row-ex-3")).toBeVisible();

    // 1-click "Regressions only" filter toggle hides improved & unchanged rows
    const toggle = screen.getByRole("button", { name: /Regressions only/i });
    expect(toggle).toHaveAttribute("aria-pressed", "false");
    fireEvent.click(toggle);
    expect(toggle).toHaveAttribute("aria-pressed", "true");

    expect(within(table).getByTestId("diff-row-ex-1")).toBeVisible();
    expect(within(table).queryByTestId("diff-row-ex-2")).toBeNull();
    expect(within(table).queryByTestId("diff-row-ex-3")).toBeNull();

    // Toggling off restores all rows
    fireEvent.click(toggle);
    expect(toggle).toHaveAttribute("aria-pressed", "false");
    expect(within(table).getByTestId("diff-row-ex-2")).toBeVisible();
    expect(within(table).getByTestId("diff-row-ex-3")).toBeVisible();
  });

  it("names evaluators and rows, never by their ids, and calls an undirected move a change", async () => {
    // The keys a run's snapshot really has: evaluator ids, with the name as
    // `label` and no direction for one that declares none.
    const TOXICITY = "a9caf794-4bea-483d-a1b5-848b21bd3a47";
    const TONE = "b1caf794-4bea-483d-a1b5-848b21bd3a48";
    const OFF_PAGE = "9c1d923f-c94f-4a34-b43a-986b272e4426";
    const scores = (toxicity, tone) => ({
      [TOXICITY]: { value: toxicity, passed: null, status: "assessed" },
      [TONE]: { value: tone, passed: null, status: "assessed" },
    });
    const row = (example_id, regression_status, after) => ({
      example_id,
      baseline_status: "completed",
      candidate_status: "completed",
      baseline_scores: scores(0.2, 0.3),
      candidate_scores: after,
      score_deltas: {},
      metric_statuses: {},
      delta: null,
      regression_status,
    });
    const frozenMetric = (key, label, direction, score) => ({
      [key]: { key, label, score, pass_rate: null, direction, count: 2 },
    });
    const snapshot = {
      ...SAMPLE_SNAPSHOT,
      metrics: {
        ...frozenMetric(TOXICITY, "Toxicity", "lower", 0.2),
        ...frozenMetric(TONE, "Tone", null, 0.3),
      },
    };
    storedSnapshots = [snapshot];
    const list = api.get.getMockImplementation();
    api.get.mockImplementation((url, config) =>
      config?.params?.compare_run_id
        ? Promise.resolve({
            data: {
              status: true,
              result: {
                snapshot,
                compare_run_id: RUN_CAND,
                diff: {
                  ...SAMPLE_DIFF,
                  summary: { ...SAMPLE_DIFF.summary, changed_count: 1 },
                  metric_deltas: [
                    {
                      metric_key: TOXICITY,
                      label: "Toxicity",
                      direction: "lower",
                      baseline: 0.2,
                      candidate: null,
                      delta: null,
                      status: "within_noise",
                    },
                    {
                      metric_key: TONE,
                      label: "Tone",
                      direction: null,
                      baseline: 0.3,
                      candidate: 0.6,
                      delta: 0.3,
                      status: "changed",
                    },
                  ],
                  row_diffs: [
                    row("ex-1", "regressed", scores(0.8, 0.3)),
                    row(OFF_PAGE, "changed", scores(0.2, 0.9)),
                  ],
                },
              },
            },
          })
        : list(url, config),
    );
    renderPanel({ liveRows: [{ example_id: "ex-1", row_order: 4 }] });

    expect(await screen.findByText("Toxicity: 0.20")).toBeVisible();
    fireEvent.change(screen.getByLabelText(/Compare against run/i), {
      target: { value: RUN_CAND },
    });
    const table = await screen.findByTestId("regression-diff-table");
    const cells = (id) =>
      within(within(table).getByTestId(`diff-row-${id}`))
        .getAllByRole("cell")
        .map((c) => c.textContent);
    expect(cells("ex-1")).toEqual([
      "5",
      "Toxicity: 0.20 · Tone: 0.30",
      "Toxicity: 0.80 · Tone: 0.30",
      "—",
      "Regressed",
    ]);
    expect(cells(OFF_PAGE)[4]).toBe("Changed");
    expect(screen.getByTestId(`metric-delta-${TONE}`)).toHaveTextContent(
      "Tone: +0.30 (Changed)",
    );
    expect(screen.getByTestId(`metric-delta-${TOXICITY}`)).toHaveTextContent(
      "Toxicity: not compared",
    );
    expect(screen.getByTestId("summary-changed")).toHaveTextContent(
      "Changed: 1",
    );
    const text = document.body.textContent;
    expect(text).not.toContain(TOXICITY);
    expect(text).not.toContain(TONE);
  });

  it("disables freezing in read-only mode while still allowing snapshot inspection", async () => {
    storedSnapshots = [SAMPLE_SNAPSHOT];
    renderPanel({ readOnly: true });

    expect(await screen.findByTestId("frozen-immutable-badge")).toBeVisible();
    expect(
      screen.getByRole("button", { name: /Freeze snapshot/i }),
    ).toBeDisabled();
  });

  it("serializes live results rows cleanly for freezing", () => {
    const serialized = serializeResultsRowsForFreeze(
      [
        {
          example_id: "ex-10",
          results: {
            [RUN_BASE]: {
              status: "completed",
              scores: {
                accuracy: { value: 0.91, passed: true, status: "assessed" },
              },
            },
          },
        },
      ],
      RUN_BASE,
    );
    expect(serialized).toEqual([
      {
        example_id: "ex-10",
        status: "completed",
        scores: {
          accuracy: { value: 0.91, passed: true, status: "assessed" },
        },
      },
    ]);
    expect(serializeResultsRowsForFreeze([], RUN_BASE)).toBeUndefined();
  });
});
